#!/usr/bin/env python3
"""The plan check: one strong, fresh, read-only look at a plan before its build starts, and once at the end.

contracts/agent_roles.json `checks.plan` is its one definition; the Orchestrator, the Reviewer, config work and the nightly
run call it here, on their own plans too (22 Dec 2026: the Orchestrator started a fix while the work it should learn from
was still running). It sees only the texts handed to it, never the chat, and approves nothing: a caller that disagrees
says why and goes on, and every approval, guard and judge a plan needs stays.

  auditor.py ask --caller orchestrator|reviewer|config|nightly --moment before|end --words FILE --plan FILE
                 [--evidence FILE]        prints the findings, then the advice; exit 0 with or without findings, 3 no answer
  auditor.py mark <id> <number> right|wrong      what became of a finding, once it is known
  auditor.py miss <id> "<what it did not say>"   Simon or an agent caught it: saved as a case the next version must catch
  auditor.py cases                               run the saved cases again after changing the instructions (one run each)
  auditor.py tick --root DIR                     the run nobody has to start (bin/supervisor.py): `before` once 3 or more new
                                                 steps stand in a plan and have not begun, `end` once a day on a plan that changed;
                                                 the findings go to the plan's Orchestrator, a check that could not run is written down
  auditor.py report [--days 14]                  runs, findings right and wrong, misses, time and tokens, per caller

Records stay in state/auditor (his words are private, the repo is public).
"""
import argparse
import datetime as dt
import fcntl
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import agent_setup  # noqa: E402

STATE = Path(os.environ.get("AGENT_AUDITOR_STATE") or Path.home() / ".agents" / "state" / "auditor")
LOG, CASES = STATE / "log.jsonl", STATE / "cases"
KINDS = ("premature", "missing", "wrong-order", "misses-ask", "misses-kpi")
CAP = 60_000   # characters per text: a plan and its evidence, not a transcript
TIMEOUT_S = 600


def role():
    return json.loads((HERE.parent / "contracts" / "agent_roles.json").read_text())["checks"]["plan"]


def brief(words, plan, evidence, moment):
    parts = [("HIS WORDS, VERBATIM", words), ("THE PLAN, IN ORDER", plan), ("THE EVIDENCE", evidence or "none given"),
             ("THE KPIS", (HERE.parent / "KPIS.md").read_text())]
    for name, text in parts:
        if len(text) > CAP:
            raise SystemExit(f"auditor: {name.lower()} is {len(text)} characters, over {CAP}; hand it the plan, not the transcript")
    return "\n\n".join([role()["moments"][moment]] + [f"=== {name} ===\n{text.strip()}" for name, text in parts])


def check_runs(root):
    """The runs of the check of his asks on this folder, as bin/ask_audit.py wrote them down (ask-runs.jsonl)."""
    try:
        got = [json.loads(line) for line in (STATE / "ask-runs.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        return [r for r in got if Path(r["root"]).resolve() == Path(root).resolve()]
    except (OSError, ValueError, KeyError, TypeError):
        return []


STALE_S = 30 * 3600  # a day, the longest wait between two runs, and six hours: a good run older than this is an outage


def waiting(mine):
    """{login's name: what waits there} as the newest run that says anything about that login left it (bin/ask_audit.py one_run)."""
    last = {}
    for r in mine:
        last.update(r.get("by") or {})
    return {name: g for name, g in last.items() if g.get("waits")}


def waits_words(g):
    return f"{g['waits']} wait" + (f" until {time.strftime('%d %b %H:%M', time.localtime(g['until']))}, its plan is near its limit" if g.get("until") else "")


def down_line(root, now=None):
    """The one line a list of this folder starts with while nobody is checking his asks: since when, and why. The latest run
    failed, or the last good one is old, whatever stopped the next; or it was good only for the messages of some logins.
    '' otherwise, and for a folder that is not checked."""
    mine = check_runs(root)
    good = max((r["at"] for r in mine if r.get("ok")), default=None)
    failed = bool(mine) and not mine[-1].get("ok")
    if not failed and (good is None or (now or time.time()) - good < STALE_S):
        left = waiting(mine)
        return "" if not left else (f"{sum(g['waits'] for g in left.values())} of his messages were not checked: "
                                    + "; ".join(f"{name}: {waits_words(g)}" for name, g in left.items()) + ". Nothing is closed or hidden by this.")
    why = f"the check fails ({mine[-1].get('error') or 'some model calls failed'})" if failed else "no run of the check since then"
    return ("His asks were last checked " + (time.strftime("%d %b %H:%M", time.localtime(good)) if good else "never")
            + f": {why}. Nothing is closed or hidden by this.")


def model(system, text, tier=None, stub=None, login=None):
    """(the answer's JSON object or None, {seconds, tokens}); one fresh call with no tools and no chat. `login`: the Claude folder that pays and
    reads, '' for the default one; no key or token in the environment stands in for it. None: whatever this process runs on."""
    started = time.monotonic()
    if stub is not None:  # tests
        raw, usage = stub, {}
    else:
        argv = [str(HERE / "claude-launch.py"), "-p", "--safe-mode", *agent_setup.launch_flags("anthropic", tier or role()["model_role"]),
                "--tools", "", "--no-session-persistence", "--output-format", "json", "--system-prompt", system]
        env = dict(os.environ)
        if login is not None:
            import boundaries
            for name in (*boundaries.KEY_ENV["claude"], boundaries.LOGIN_ENV["claude"]):
                env.pop(name, None)
            env.update({boundaries.LOGIN_ENV["claude"]: login} if login else {})
        try:
            p = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=TIMEOUT_S, cwd=tempfile.gettempdir(),
                               env={**env, "AGENT_DELEGATED_WORKER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
            out = json.loads(p.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            return None, {"seconds": round(time.monotonic() - started), "error": type(e).__name__}
        raw, usage = ("" if out.get("is_error") else out.get("result") or ""), out.get("usage") or {}
    meta = {"seconds": round(time.monotonic() - started), "tokens": sum(v for v in usage.values() if isinstance(v, int))}
    try:
        got = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
        return (got, meta) if isinstance(got, dict) else (None, {**meta, "error": "unreadable"})
    except ValueError:
        return None, {**meta, "error": "unreadable"}


def call(text):
    """(findings and advice, {seconds, tokens}); the answer is None when no usable one came back."""
    got, meta = model(role()["instructions"], text, stub=os.environ.get("AGENT_AUDITOR_STUB"))
    try:
        findings = [{k: str(f[k]).strip() for k in ("kind", "step", "why", "fix")} for f in got["findings"]]
        advice = [str(a).strip() for a in got.get("advice") or []]
    except (KeyError, TypeError, AttributeError):
        return None, {"error": "unreadable", **meta}
    return {"findings": [f for f in findings if f["kind"] in KINDS],
            "advice": advice + [f"{f['step']}: {f['why']}" for f in findings if f["kind"] not in KINDS]}, meta


def log(row):
    """Whether the row was kept."""
    try:
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(os.open(LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **row}, ensure_ascii=False) + "\n")
        return True
    except OSError as e:
        print(f"auditor: not recorded ({type(e).__name__})", file=sys.stderr)
        return False


def rows():
    try:
        return [json.loads(line) for line in LOG.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return []


def ask(a):
    texts = {k: Path(getattr(a, k)).read_text(encoding="utf-8") if getattr(a, k) else "" for k in ("words", "plan", "evidence")}
    run = uuid.uuid4().hex[:8]
    got, meta = call(brief(texts["words"], texts["plan"], texts["evidence"], a.moment))
    kept = log({"run": run, "caller": a.caller, "moment": a.moment, "texts": texts, **meta, **(got or {"failed": True})})
    if got is None:
        print(f"auditor {run}: no answer ({meta.get('error')}). Go on without it and say so.")
        return 3
    print(f"auditor {run}: {len(got['findings'])} finding(s), {meta['seconds']} s")
    for i, f in enumerate(got["findings"], 1):
        print(f"{i}. {f['kind']} | {f['step']}\n   why: {f['why']}\n   fix: {f['fix']}")
    if got["advice"]:
        print("Advice, holds nothing: " + "; ".join(got["advice"]))
    if got["findings"] and kept:
        print(f"Take each one or say why not, then record it: auditor.py mark {run} <number> right|wrong")
    return 0


def find(run):
    row = next((r for r in rows() if r.get("run") == run and "caller" in r), None)
    if not row:
        raise SystemExit(f"auditor: no run {run}")
    return row


def mark(a):
    row = find(a.run)
    if not 1 <= a.number <= len(row.get("findings") or []):
        raise SystemExit(f"auditor: run {a.run} has {len(row.get('findings') or [])} finding(s)")
    return 0 if log({"mark": a.run, "number": a.number, "right": a.verdict == "right"}) else 1


def miss(a):
    row = find(a.run)
    CASES.mkdir(parents=True, exist_ok=True)
    (CASES / f"{a.run}.json").write_text(json.dumps({"moment": row["moment"], "texts": row["texts"], "must_say": a.what},
                                                    ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    log({"miss": a.run, "what": a.what})
    print(f"saved as a case: {CASES / (a.run + '.json')}. Change the instructions in contracts/agent_roles.json, then `auditor.py cases`.")
    return 0


def cases(_):
    for path in sorted(CASES.glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        got, _meta = call(brief(case["texts"]["words"], case["texts"]["plan"], case["texts"]["evidence"], case["moment"]))
        print(f"{path.stem} must say: {case['must_say']}")
        for f in (got or {"findings": []})["findings"]:
            print(f"  {f['kind']} | {f['step']}: {f['why']}")
        if got is None:
            print("  no answer")
    return 0


NEW_STEPS, DAY_S, TRIES, WORDS_CAP, LOG_CAP, LINE_CAP = 3, 24 * 3600, 3, 40_000, 30_000, 240
LOG_LINE = re.compile(r"\s*[-*] (?:\[.\] )?(?:\*\*)?(?:\d{4}-\d\d-\d\d|\d{1,2} [A-Z][a-z]{2}\b|\d\d:\d\d\b)")  # "- 14:05 ...", "- 2026-01-31: ..."


def dashboards():
    spec = importlib.util.spec_from_file_location("workflow_dashboard", HERE / "workflow-dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def plan_text(state, room=CAP - 100, stats=None):
    """Keep whole text or cap long fields at one common length, preserving main's 400/300 floors when they fit.

    All markers count against room. Marker removal at a field's full length makes size discontinuous,
    so search the monotone intervals between field lengths and floors instead of one global bisection.
    """
    fields = [(i, key, str(s.get(key) or ''), floor) for i, s in enumerate(state['sections'])
              for key, floor in (('summary', 400), ('next', 300))]
    def render(level=None, floors=True):
        sections, shortened = [dict(s) for s in state['sections']], []
        for i, key, value, floor in fields:
            kept = len(value) if level is None else min(len(value), max(floor if floors else 0, level))
            sections[i][key] = value[:kept] + (f' [{key} shortened; full text remains in the plan]' if kept < len(value) else '')
            if key == 'summary' and kept < len(value):
                shortened.append(kept)
        text = '\n'.join(f"{i}. [{s['status']}] {s['title']}: {s['summary']}"
                         + (f" Next: {s['next']}" if s['next'] else '') for i, s in enumerate(sections, 1))
        return text, shortened
    text, shortened = render()
    floors_fit = True
    if room is not None and len(text) > max(0, room):
        room = max(0, room)
        floors_fit = len(render(0)[0]) <= room
        levels = sorted({0, *(len(value) for _, _, value, _ in fields),
                         *(min(len(value), floor) for _, _, value, floor in fields if floors_fit)}, reverse=True)
        cache = {}
        def candidate(level):
            if level not in cache:
                cache[level] = render(level, floors_fit)
            return cache[level]
        chosen = 0
        for index, high in enumerate(levels):
            if len(candidate(high)[0]) <= room:
                chosen = high
                break
            if index + 1 == len(levels):
                continue
            low, upper = levels[index + 1] + 1, high - 1
            if low <= upper and len(candidate(low)[0]) <= room:
                while low < upper:
                    middle = (low + upper + 1) // 2
                    if len(candidate(middle)[0]) <= room:
                        low = middle
                    else:
                        upper = middle - 1
                chosen = low
                break
        text, shortened = candidate(chosen)
        if len(text) > room:
            marker = '\n[Plan text shortened to fit the audit input budget; full text remains in the plan]'
            text = text[:max(0, room - len(marker))] + marker[:room]
            shortened = [0]  # even the floors and markers cannot fit; never claim a retained prefix
    if stats is not None:
        stats.update(summary_shortened=bool(shortened), min_shortened_summary_chars=min(shortened, default=0), floors_fit=floors_fit)
    return text


def his_words(root, since, until):
    """What he typed about this project, newest kept when it is too long."""
    import ask_audit
    texts, room = [], WORDS_CAP
    for m in sorted(ask_audit.read_chats(str(root), since, until)[0], key=lambda m: -m["t"]):
        room -= len(m["text"])
        if room < 0:
            texts.append("(older messages left out)")
            break
        texts.append(f"{dt.datetime.fromtimestamp(m['t']).astimezone().isoformat(timespec='minutes')}: {m['text']}")
    return "\n\n".join(reversed(texts))


def plan_log(content, room=LOG_CAP):
    """The dated lines agents add below the plan, the newest ones that fit: the steps alone never show what was done."""
    kept = []
    for line in reversed(content.splitlines()):
        if LOG_LINE.match(line):
            room -= len(line[:LINE_CAP]) + 1
            if room < 0:
                break
            kept.append(line.strip()[:LINE_CAP])
    return "\n".join(reversed(kept))


def evidence(root, until, named=""):
    """What GitHub says about each pull request he or the plan names, then who is at work and what became of each ask.
    The newest first; what `named` brings is never cut off."""
    import ask_audit
    prs, line = ask_audit.pull_requests(str(root), until), lambda d: f"[{d['id']}] {d['state']}: " + (
        d["text"].split("\n")[0][:120] if d.get("kind") in ("pr", "commit") else " ".join(d["text"].split())[:240])
    numbers = set(re.findall(r"(?:#|/pull/|\bPR )(\d{1,6})\b", named))
    first = [line(d) for d in prs if str(d["number"]) in numbers]
    docs = ask_audit.workers(until) + [d for d in prs if str(d["number"]) not in numbers] + ask_audit.commits(until) + ask_audit.rows(str(root), until)
    lines = [line(d) for d in sorted(docs, key=lambda d: -(d.get("t") or 0))]
    while lines and sum(map(len, lines)) > WORDS_CAP - sum(map(len, first)):
        lines = lines[:len(lines) * 3 // 4]
    return "\n".join(first + lines)


def due(state, kept, now):
    """The look this plan needs now: 'before', 'end' or None."""
    fresh = [s["id"] for s in state["sections"] if s["status"] in ("todo", "blocked") and s["id"] not in kept["steps"]]
    if len(fresh) >= NEW_STEPS:
        return "before"
    return "end" if now - kept["end"] >= DAY_S and plan_text(state) != kept["text"] else None


def deliver(root, kept, send):
    """Findings wait here until the plan's Orchestrator is there to take them; nobody is started for them."""
    if kept["waiting"]:
        try:
            if send(str(root), "config" if Path(root).resolve() == CONFIG.resolve() else "project", kept["waiting"][0]):
                kept["waiting"].pop(0)
        except (Exception, SystemExit) as error:
            print(f"auditor: not delivered ({type(error).__name__})", file=sys.stderr)


CONFIG = Path.home() / ".agents"


BOX = re.compile(r"^\s*[-*] \[([ xX])\] (.+)$", re.M)
LIST_MIN = 3  # a file with fewer open boxes is no plan


def tell_gone(kept, path, root, gone):
    log({"caller": "config" if Path(root).resolve() == CONFIG.resolve() else "orchestrator", "by": "itself", "plan": path.name, "skipped": f"{len(gone)} open rows gone"})
    kept["waiting"].append(f"[from the plan check] {path.name}: {len(gone)} open row(s) left the plan without DONE: " + "; ".join(t[:120] for t in gone[:12])
                           + ". Put each back, or write a line under Decisions with the row's title and Simon's own words that drop it, and name it to him.")


def look_at_boxes(path, root, kept):
    """A plan kept as a list of `- [ ]` lines: an open line that is neither ticked nor there any more is named, and so is a list that
    is gone. On 26 Dec 2026 such a list was rewritten without 17 of its rows, and the check read only the other form of plan."""
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    gone = [t for t in kept.get("boxes", []) if t not in text]
    kept["boxes"] = [t.strip()[:100] for mark, t in BOX.findall(text) if mark == " "]
    if gone:
        tell_gone(kept, path, root, gone)


def shrunk(kept, state):
    """Rows that were open at the last look and stand nowhere in the plan now: a plan gets smaller by DONE or by his words alone."""
    open_now = {s["id"]: s["title"] for s in state["sections"] if s["status"] != "done"}
    here = {s["id"] for s in state["sections"]} | {s["title"] for s in state["sections"]}
    gone = [title for sid, title in kept.get("open", {}).items() if sid not in here and title not in here]
    kept["open"] = open_now
    return gone


def look(path, root, kept, now, send):
    content, _, state = dashboards().read_plan(path)
    gone = [title for title in shrunk(kept, state) if title not in content]  # a line in its Decisions that names the row and his words is enough
    if gone:
        tell_gone(kept, path, root, gone)
    moment = due(state, kept, now)
    if not moment:
        return
    import quota_resume
    where = {"caller": "config" if Path(root).resolve() == CONFIG.resolve() else "orchestrator", "moment": moment, "by": "itself", "plan": path.name}
    if quota_resume.soft_stop("claude"):
        if kept.get("skipped") != moment:
            log({**where, "skipped": "the subscription is near its limit"})
        kept["skipped"] = moment
        return
    words = his_words(root, now - (3 if moment == "before" else 1) * DAY_S, now)
    legacy = '\n'.join(f"{i}. [{s['status']}] {s['title']}: {' '.join(str(s.get('summary') or '').split())[:400]}"
                       + (f" Next: {' '.join(str(s['next']).split())[:300]}" if s.get('next') else '')
                       for i, s in enumerate(state['sections'], 1))
    notes = plan_log(content, min(LOG_CAP, max(0, CAP - 100 - len(legacy))))
    room = CAP - 100 - len(notes) - (len("\n\nTHE PLAN'S OWN LOG\n") if notes else 0)
    plan_stats = {}
    raw_steps, steps = plan_text(state, room=None), plan_text(state, room=room, stats=plan_stats)
    texts = {"words": words, "plan": steps + (f"\n\nTHE PLAN'S OWN LOG\n{notes}" if notes else ""), "evidence": evidence(root, now, words + "\n" + steps)}
    got, meta = call(brief(texts["words"], texts["plan"], texts["evidence"], moment))
    import orchestrator_log
    orchestrator_log.signal('auditor-plan-input', long_summary=any(len(str(s.get('summary') or '')) > 400 for s in state['sections']),
                            fits=len(raw_steps) <= room, whole_summaries=all(str(s.get('summary') or '') in steps for s in state['sections']),
                            audited=got is not None, plan_chars=len(texts['plan']), **plan_stats)
    run = uuid.uuid4().hex[:8]
    kept["tries"] = 0 if got else kept["tries"] + 1
    log({"run": run, **where, "texts": texts, **meta, **(got or {"failed": True})})
    if not got and kept["tries"] < TRIES:
        return  # the next pass tries it again
    if not got:
        log({**where, "skipped": f"no answer {TRIES} times"})
    kept.update(tries=0, skipped="", text=plan_text(state))
    if moment == "before":
        kept["steps"] = [s["id"] for s in state["sections"]]
    else:
        kept["end"] = now
    if got and got["findings"]:
        kept["waiting"].append(
            f"[from the plan check] {path.name}, {'before new steps start' if moment == 'before' else 'end of the day'}. It holds nothing up: take each one or "
            f"write why not, then record it with python3 ~/.agents/bin/auditor.py mark {run} <number> right|wrong\n"
            + "\n".join(f"{i}. {f['kind']}, {f['step']}: {f['why']} Fix: {f['fix']}" for i, f in enumerate(got["findings"], 1)))


def live_send(root, scope, message):
    """True on delivery. The plan check starts nobody: with no live owner its findings wait."""
    import ask_audit
    return ask_audit.role_send(root, scope, message, wake=False)


def tick(a, now=None, send=None):
    """Every plan of this project and of the config that changed in the last day. One pass at a time; a bad plan never hides the next."""
    import ask_audit
    if ask_audit.quiet():
        return 0
    now, send, store = now or time.time(), send or live_send, STATE / "plans.json"
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(STATE / "plans.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        plans = json.loads(store.read_text(encoding="utf-8")) if store.exists() else {}
        for root in dict.fromkeys((Path(a.root), CONFIG)):
            folder, known = root / ".context", {Path(p) for p, kept in plans.items() if kept.get("boxes")}
            for path in sorted({*folder.glob("*.md"), *(p for p in known if p.parent == folder)}):
                kept, plan = plans.get(str(path)), path.name.endswith("-plan.md")
                if path.exists() and now - path.stat().st_mtime > DAY_S and not (kept or {}).get("waiting"):
                    continue
                if not plan and not kept and len([1 for mark, _ in BOX.findall(path.read_text(encoding="utf-8", errors="replace")) if mark == " "]) < LIST_MIN:
                    continue
                kept = kept or {"steps": [], "end": now, "text": "", "tries": 0, "waiting": [], "error": ""}
                try:
                    look(path, root, kept, now, send) if plan else look_at_boxes(path, root, kept)
                    kept["error"] = ""
                except (OSError, ValueError, KeyError, TypeError, SystemExit, subprocess.SubprocessError) as error:
                    why = f"{type(error).__name__}: {error}"[:200]
                    if why != kept["error"]:
                        log({"caller": "config" if root == CONFIG else "orchestrator", "by": "itself", "plan": path.name, "skipped": why})
                    kept["error"] = why
                deliver(root, kept, send)
                plans[str(path)] = kept
                new = STATE / f"plans.json.{os.getpid()}"
                with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                    json.dump(plans, f, ensure_ascii=False)
                os.replace(new, store)
    return 0


def summary(days, now=None):
    since = ((now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(days=days)).isoformat()
    # one verdict per finding: the last one marked
    verdict = {(r["mark"], r["number"]): r["right"] for r in rows() if "mark" in r}
    missed = {r["miss"] for r in rows() if "miss" in r}
    out = {}
    for r in rows():
        if "caller" not in r or r["at"] < since:
            continue
        got = out.setdefault(r["caller"], dict.fromkeys(("runs", "failed", "findings", "right", "wrong", "misses", "seconds", "tokens", "skipped"), 0))
        if "skipped" in r:
            got["skipped"] += 1
            continue
        got["runs"] += 1
        got["failed"] += bool(r.get("failed"))
        got["findings"] += len(r.get("findings") or [])
        got["misses"] += r["run"] in missed
        for n in range(1, len(r.get("findings") or []) + 1):
            if (r["run"], n) in verdict:
                got["right" if verdict[r["run"], n] else "wrong"] += 1
        for k in ("seconds", "tokens"):
            got[k] += r.get(k) or 0
    return out


def report(a):
    got = summary(a.days)
    print(f"auditor, last {a.days} days" + ("" if got else ": no runs"))
    for caller, n in sorted(got.items()):
        print(f"{caller}: {n['runs']} runs ({n['failed']} failed), {n['findings']} findings: {n['right']} right, {n['wrong']} wrong, "
              f"{n['findings'] - n['right'] - n['wrong']} not marked; {n['misses']} runs missed something; {n['seconds']} s, {n['tokens']} tokens"
              + (f"; {n['skipped']} SKIPPED" if n["skipped"] else ""))
    try:
        plans = json.loads((STATE / "plans.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        plans = {}
    for path, kept in plans.items():
        if kept.get("waiting"):
            print(f"  {len(kept['waiting'])} finding message(s) waiting, not yet delivered to a live owner: {path}")
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=a.days)).isoformat()
    for r in [r for r in rows() if "skipped" in r and r["at"] >= since][-5:]:
        print(f"  skipped {r['at']}: {r['plan']} {r.get('moment', '')}, {r['skipped']}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("ask")
    q.add_argument("--caller", required=True, choices=role()["callers"])
    q.add_argument("--moment", required=True, choices=sorted(role()["moments"]))
    q.add_argument("--words", required=True)
    q.add_argument("--plan", required=True)
    q.add_argument("--evidence", default="")
    q = sub.add_parser("mark")
    q.add_argument("run")
    q.add_argument("number", type=int)
    q.add_argument("verdict", choices=("right", "wrong"))
    q = sub.add_parser("miss")
    q.add_argument("run")
    q.add_argument("what")
    sub.add_parser("cases")
    sub.add_parser("tick").add_argument("--root", required=True)
    sub.add_parser("report").add_argument("--days", type=int, default=14)
    a = p.parse_args(argv)
    return {"ask": ask, "mark": mark, "miss": miss, "cases": cases, "tick": tick, "report": report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
