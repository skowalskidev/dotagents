#!/usr/bin/env python3
"""kpi.py: the KPIS.md metrics, computed from Claude Code session transcripts.

Load-independent counts decide; wall minutes are reported beside them, never alone (KPIS.md).
A request runs from one message Simon typed to the next. Delegated workers and automated pipeline
sessions are excluded; subagent transcripts are not read, so delegated work shows as agents, not turns. What counts as typed is owned by
bin/typed_messages.py typed_messages (bin/session_learning.py reuses the same reader).

Commands:
  kpi.py session <sid | transcript path> [--record]   one session's metrics (JSON); --record appends
                                                      them to state/kpi-history.jsonl
  kpi.py trend [--days N]                             the last N days against the N before, over
                                                      sessions with 3+ typed messages (default 14)

No command text, prompt text or tool input is ever printed or stored: only counts and categories.
"""
import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
CONFIG = Path(os.environ.get("AGENT_HOME") or HOME / ".agents")
CODE = Path(__file__).resolve().parents[1]
PROJECTS = Path(os.environ.get("CLAUDE_PROJECTS_DIR") or HOME / ".claude" / "projects")  # Claude Code's, not the config's
HISTORY = Path(os.environ.get("AGENT_KPI_HISTORY") or CONFIG / "state" / "kpi-history.jsonl")
# Transcripts are streamed line by line, so size costs time, not memory: a 171 MB orchestrator transcript
# parses in about 2 s. The old 64 MB cap (whole-file read_text) left out every multi-day orchestrator, the
# sessions with the most typed asks (11 of the 14-day window on 2026-12-10, a 648-message orchestrator among them).
MAX_TRANSCRIPT = 4 * 1024 * 1024 * 1024
DAY = 86400

# A check: a test, type or lint run whose rerun on unchanged inputs only repeats its answer.
CHECK = re.compile(r"\.test\.(py|ts|js|sh)\b|\bvitest\b|deno (task )?test|\bplaywright\b|\bpytest\b|\bjest\b"
                   r"|(npm|pnpm|yarn|bun) (run )?test\b|xcodebuild\b[^|;&]*\btest|test-without-building"
                   r"|swift test|go test|cargo test|\btsc\b|typecheck|deno (check|lint)|\beslint\b")
TASK_OUTPUT = re.compile(r"/tasks/[A-Za-z0-9_-]+\.output")
WAIT_LOOP = re.compile(r"\b(until|while)\b|\bsleep\b")
# A check whose result depends on state outside the repo (a browser, a simulator, a seeded stack): never cached.
STATEFUL = re.compile(r"\bplaywright\b|xcodebuild|test-without-building|\bcypress\b|\bdetox\b|\be2e\b")
# A segment that only reads or names a file runs no check, even when a test file is in it.
READERS = {"cat", "grep", "rg", "sed", "head", "tail", "less", "wc", "echo", "printf", "ls", "git", "find",
           "awk", "jq", "diff", "stat", "file", "open", "code", "vim", "nano"}
# A Bash command that changes inputs the way an Edit does.
MUTATES = re.compile(r"\bsed\b[^|;&]*\s-i\b|\bgit (merge|pull|checkout|switch|rebase|reset|stash|apply|cherry-pick|restore)\b"
                     r"|--write\b|--fix\b|\b(black|gofmt|swiftformat)\b|ruff format|dart format|(npm|pnpm|yarn|bun) (install|add|i)\b"
                     r"|\bpatch\b|\bmv\b|\bcp\b|\brm\b|>\s*[^&\s]"
                     r"|\.write_text\(|\.write\(|open\([^)]*['\"][wa]")
SEGMENT = re.compile(r"&&|\|\||;|\n")
ENV_PREFIX = re.compile(r"^(\s*[A-Za-z_][A-Za-z0-9_]*=\S*(\s+|$))*")
# A command substitution runs its own command: `n=$(grep x a.test.py)` is a grep, not a check. `$((` is
# arithmetic and stays in its segment.
SUBSTITUTION = re.compile(r"\$\((?!\()|`")
# Quoted text is an argument, never the program: `gate "vitest passed"` runs no test.
QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")


def check_segments(cmd):
    """The segments of a shell command that run a check (not read or name one), with the cd in effect.
    The one parser both bin/kpi.py and hooks/check-cache-guard.py use."""
    out, cwd = [], ""
    for raw in SEGMENT.split(SUBSTITUTION.sub("\n", cmd)):
        seg = ENV_PREFIX.sub("", raw.strip().rstrip(")").strip())
        words = seg.split()
        if not words:
            continue
        if words[0] == "cd" and len(words) > 1:
            cwd = words[1]
            continue
        if words[0] in READERS or not CHECK.search(QUOTED.sub("", seg.split("|")[0])):
            continue
        out.append((cwd, re.sub(r"\s+", " ", seg.split("|")[0].strip())))
    return out


# A status read a waiter repeats: a PR, a run, a worker's screen, the fleet, a remote ref.
STATUS_READ = re.compile(r"\bgh (pr|run) (view|checks|list|status)\b|\bgh api\b|\bhc (read|ls)\b|\bherdr-app ls\b"
                         r"|\bgit (fetch|ls-remote)\b|config_land_queue\.py (--root \S+ )?status\b")
SLEEP_LOOP = re.compile(r"\b(until|while|for)\b[\s\S]*\bsleep\b")


# A heredoc: the line that opens it (up to the end of that line), its delimiter, and its body up to the
# line holding only the delimiter.
HEREDOC = re.compile(r"(?P<head>[^\n]*<<-?\s*(?P<q>['\"]?)(?P<tag>\w+)(?P=q)[^\n]*\n)(?P<body>[\s\S]*?)^\s*(?P=tag)\s*$",
                     re.M)
SHELL_READER = re.compile(r"(?:^|[;&|(]\s*|\s)(?:ba|z|da|k)?sh\b(?!\s+-c)[^<]*<<")


def shell_code(cmd):
    """The command with each heredoc body dropped unless a shell runs it: a body a program reads (python -,
    cat > file) is data, so a loop written in it is no loop the shell runs."""
    return HEREDOC.sub(lambda m: m.group(0) if SHELL_READER.search(m.group("head")) else m.group("head"), cmd)


def is_poll(cmd):
    """A wait done by re-reading: a loop on a background task's output file, or a sleep loop around a status
    read. The event-driven waits replace it: the harness notification, `hc wait --children any|all`,
    `hc wait <t>`, `gh run watch`, `gh pr checks --watch`, `gh pr merge --auto`. Judged on
    shell_code, so a heredoc a program reads as data never counts."""
    cmd = shell_code(cmd)
    return bool((TASK_OUTPUT.search(cmd) and WAIT_LOOP.search(cmd))
                or (STATUS_READ.search(cmd) and SLEEP_LOOP.search(cmd)))
STOP_BLOCK = re.compile(r"Stop hook (feedback|blocking error)")
# A reply that corrects delivered work: the rework signal of DORA's change-fail and rework rates.
# A reply saying an ask was missed or has to be repeated: the ask-coverage SLI (KPIS.md).
REASK = re.compile(r"still (missing|not there|hasn'?t)|you (missed|forgot|skipped)|i (already |did )?asked|as i (said|asked)"
                   r"|(i )?already (told|said|asked)|i told you|like i (said|told)|what i (just )?told you|did you ignore"
                   r"|didn'?t (do|add|include|implement)|in case you missed|not done yet|where is the", re.I)
CORRECTION = re.compile(r"^\s*(no\b|nope\b|wrong\b|that'?s (not|wrong)|you (didn'?t|did not|forgot|missed)"
                        r"|still (not|broken|doesn'?t|wrong)|why (did|didn'?t|is it|isn'?t)|fix (that|it|this)\b"
                        r"|it'?s (still|not) |doesn'?t work|not what i)", re.I)
EDITS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def _typed_reader():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_guard", CODE / "bin" / "typed_messages.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.own_text


def _parse_ts(value):
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_TI = None


def _text(content):
    """bin/transcript_index.py content_text, the one owner of typed-text extraction."""
    global _TI
    if _TI is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_kpi_transcript_index", CODE / "bin" / "transcript_index.py")
        _TI = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_TI)
    return _TI.content_text(content)


def _is_typed(entry, own_text):
    if entry.get("type") == "attachment":  # a message queued mid-turn (bin/typed_messages.py typed_messages)
        att = entry.get("attachment") or {}
        origin = att.get("origin") if isinstance(att.get("origin"), dict) else {}
        if (att.get("type") == "queued_command" and not att.get("isMeta") and att.get("commandMode") != "task-notification"
                and origin.get("kind") not in ("task-notification", "peer")):
            return own_text(_text(att.get("prompt") or ""))  # a block list when the message holds an image
        return ""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain") or entry.get("isCompactSummary") or (
            entry.get("origin") and (entry.get("origin") or {}).get("kind") != "human"):
        return ""
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
        return ""
    return own_text(_text(content))


def session_metrics(path, own_text=None):
    """Per-request counts for one transcript; None when it is unreadable or too large."""
    path = Path(path)
    try:
        if path.stat().st_size > MAX_TRANSCRIPT:
            return None
        lines = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return None
    own_text = own_text or _typed_reader()
    requests, cur = [], None
    last_run, last_edit, step, seen_ids = {}, 0, 0, set()
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        stamp = _parse_ts(e.get("timestamp", "")) if e.get("timestamp") else None
        typed = _is_typed(e, own_text)
        if typed:
            later = bool(requests)
            cur = {"start": stamp, "end": stamp, "turns": set(), "tools": 0, "repeats": 0, "stops": 0,
                   "polls": 0, "agents": 0, "edits": 0, "tokensOut": 0,
                   "correction": bool(later and CORRECTION.search(typed)), "reask": bool(later and REASK.search(typed))}
            requests.append(cur)
            continue
        if cur is None:
            continue
        if stamp:
            cur["end"] = stamp
        message = e.get("message") or {}
        if e.get("type") == "assistant":
            mid = message.get("id")
            if mid:
                cur["turns"].add(mid)
                if mid not in seen_ids:
                    seen_ids.add(mid)
                    cur["tokensOut"] += int((message.get("usage") or {}).get("output_tokens") or 0)
            for item in message.get("content") or []:
                if not isinstance(item, dict) or item.get("type") != "tool_use":
                    continue
                step += 1
                cur["tools"] += 1
                name, tin = item.get("name", ""), item.get("input") or {}
                if name in EDITS:
                    cur["edits"] += 1
                    last_edit = step
                elif name in ("Agent", "Task"):
                    cur["agents"] += 1
                elif name == "Bash":
                    cmd = str(tin.get("command", ""))
                    if is_poll(cmd):
                        cur["polls"] += 1
                    for key in check_segments(cmd):
                        if STATEFUL.search(key[1]):
                            continue
                        if key in last_run and last_run[key] > last_edit:
                            cur["repeats"] += 1
                        last_run[key] = step
                    if MUTATES.search(cmd):
                        last_edit = step
        elif STOP_BLOCK.search(_text(message.get("content")) or str(e.get("content", ""))):
            cur["stops"] += 1
    lines.close()
    out = []
    for r in requests:
        out.append({"turns": len(r["turns"]), "tools": r["tools"], "repeats": r["repeats"], "stops": r["stops"],
                    "polls": r["polls"], "agents": r["agents"], "edits": r["edits"], "correction": r["correction"],
                    "reask": r["reask"], "tokensOut": r["tokensOut"],
                    "wallMin": round(((r["end"] or 0) - (r["start"] or 0)) / 60, 2) if r["start"] else None})
    return out


# KPIS.md SLOs, the SLI <= target form (Google SRE book). Keys are summarize() paths.
SLOS = {
    "coverage.reAskRate": 0.02,
    "coverage.skillRoutingMissRate": 0.05,
    "quality.reworkRate": 0.05,
    "speed.turnsMedian": 5,
    "speed.turnsP90": 30,
    "speed.stopBlocksPerRequest": 0.3,
    "speed.polls": 0,
    "speed.repeatedChecks": 0,
    "speed.subagentsPerSmallRequest": 0.1,
}


def _orchestrator_log():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import orchestrator_log
    return orchestrator_log


def session_load_balancing(path, state=None, now=None):
    """This session's load-balancing misses (KPIS.md § Units, Load balancing): orchestrator-log rows from the
    transcript's first timestamp to now, through orchestrator_log.lb_metrics, the one owner of the SLIs and SLOs."""
    olog = _orchestrator_log()
    log = Path(state / "orchestrator-log.jsonl") if state else Path(olog.log_path())
    start = first_stamp(path)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    since = time.strftime(fmt, time.gmtime(start)) if start else ""
    until = time.strftime(fmt, time.gmtime(now or time.time()))
    return olog.lb_metrics(_jsonl(log), since, until)


def slo_report(summary):
    """{sli: {"value", "target", "met"}} for every SLO the summary carries."""
    out = {}
    for key, target in SLOS.items():
        group, name = key.split(".")
        value = (summary.get(group) or {}).get(name)
        if value is not None:
            out[key] = {"value": value, "target": target, "met": value <= target}
    return out


def summarize(requests):
    """The KPIS.md table for a list of request records."""
    if not requests:
        return {"requests": 0}
    def med(key):
        values = [r[key] for r in requests if r[key] is not None]
        return statistics.median(values) if values else None
    def p90(key):
        values = sorted(r[key] for r in requests if r[key] is not None)
        return values[min(len(values) - 1, int(0.9 * len(values)))] if values else None
    small = [r for r in requests if r["edits"] <= 5]
    return {
        "requests": len(requests),
        "coverage": {"reAskRate": round(sum(r["reask"] for r in requests) / len(requests), 3)},
        "quality": {"reworkRate": round(sum(r["correction"] for r in requests) / len(requests), 3)},
        "speed": {
            "turnsMedian": med("turns"), "turnsP90": p90("turns"),
            "toolsMedian": med("tools"), "toolsP90": p90("tools"),
            "repeatedChecks": sum(r["repeats"] for r in requests),
            "stopBlocksPerRequest": round(sum(r["stops"] for r in requests) / len(requests), 3),
            "polls": sum(r["polls"] for r in requests),
            "subagentsPerSmallRequest": round(sum(r["agents"] for r in small) / len(small), 3) if small else 0,
            "outputTokensMedian": med("tokensOut"),
            "wallMinMedian": med("wallMin"),
        },
    }


_SKILL_MATCH = None


def skill_routing(path, own_text=None):
    """{"matched", "honored"}: skills bin/skill_match.py matched in the session's requests and how many ran or were
    declined in one line; None when the matcher cannot load."""
    global _SKILL_MATCH
    try:
        if _SKILL_MATCH is None:
            import importlib.util
            spec = importlib.util.spec_from_file_location("_skill_match", CODE / "bin" / "skill_match.py")
            _SKILL_MATCH = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(_SKILL_MATCH)
        own_text = own_text or _typed_reader()
        return _SKILL_MATCH.adherence(path, lambda entry: _is_typed(entry, own_text))
    except Exception:
        return None


def add_skill_routing(summary, counts):
    """Put the skill-routing SLI (missed / matched) into a summary's coverage group."""
    if summary.get("requests") and counts and counts["matched"]:
        summary.setdefault("coverage", {})["skillRoutingMissRate"] = round(
            (counts["matched"] - counts["honored"]) / counts["matched"], 3)
        summary["coverage"]["skillRoutingMatched"] = counts["matched"]
    return summary


def with_slos(summary):
    if summary.get("requests"):
        summary["slo"] = slo_report(summary)
    return summary


def transcript_for(sid_or_path):
    p = Path(sid_or_path)
    if p.is_file():
        return p
    hits = list(PROJECTS.glob(f"*/{sid_or_path}.jsonl"))
    return hits[0] if hits else None


def automated(path):
    """Sessions a program prompts (bin/session_learning.py automatedSessionPaths) never count."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_sl", CODE / "bin" / "session_learning.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return bool(mod.automated_root(Path(path)))
    except Exception:
        return False


def first_stamp(path):
    """The transcript's first timestamp: a resumed old session belongs to the window it started in."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for _, line in zip(range(50), handle):
                try:
                    stamp = _parse_ts(json.loads(line).get("timestamp", ""))
                except (ValueError, AttributeError):
                    continue
                if stamp:
                    return stamp
    except OSError:
        pass
    return None


def delegated(sid):
    """A session bin/session_learning.py recorded as a delegated worker or automated: its prompts are no one's typing."""
    record = CONFIG / "state" / "session-learning" / f"{sid}.json"
    try:
        source = json.loads(record.read_text()).get("source", "")
    except (OSError, ValueError):
        return False
    return source.startswith(("delegated worker", "automated session path"))


def trend(days, now=None):
    """Every session Simon typed in (one message or more), bucketed by when it started."""
    now = now or time.time()
    own_text = _typed_reader()
    windows = {"current": [], "previous": []}
    routed = {name: {"matched": 0, "honored": 0} for name in windows}
    excluded = {"delegatedOrAutomated": 0, "unreadableOrOverCap": 0}
    for path in PROJECTS.glob("*/*.jsonl"):
        started = first_stamp(path)
        if not started:
            continue
        age = now - started
        window = "current" if age < days * DAY else "previous" if age < 2 * days * DAY else None
        if not window:
            continue
        if delegated(path.stem) or automated(path):
            excluded["delegatedOrAutomated"] += 1
            continue
        reqs = session_metrics(path, own_text)
        if reqs is None:
            excluded["unreadableOrOverCap"] += 1
        elif reqs:
            windows[window].extend(reqs)
            counts = skill_routing(path, own_text)
            for key in ("matched", "honored"):
                routed[window][key] += (counts or {}).get(key, 0)
    return {**{name: with_slos(add_skill_routing(summarize(reqs), routed[name])) for name, reqs in windows.items()},
            "excludedSessions": excluded}

STATE = Path(__file__).resolve().parent.parent / "state"


def _jsonl(path):
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


def _gh_pr(repo, pr):
    try:
        p = subprocess.run(["gh", "pr", "view", str(pr), "-R", repo, "--json", "createdAt,mergedAt"],
                           capture_output=True, text=True, timeout=20)
        return json.loads(p.stdout) if p.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}


def units(days=7, with_gh=False, state=STATE, now=None, gh_pr=_gh_pr):
    """One view over every unit's own record, judged together (KPIS.md § Units): the finish-line verdicts and
    post-deploy follow-ups, placement and rebalancing, heavy-step admission, split or whole. With --with-gh it
    adds the whole-system SLI, PR opened to merged for finish-line merges, and the finish-line wrong count."""
    now = now or time.time()
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - days * DAY))
    out = {"windowDays": days}
    verdicts = [r for r in _jsonl(state / "finish-line-verdicts.jsonl") if r.get("at", "") >= since]
    fl = {"verdicts": len(verdicts), "merge": 0, "close": 0, "flag": 0,
          "followUps": sum(1 for r in verdicts if str(r.get("reason", "")).lower().startswith("follow-up"))}
    for r in verdicts:
        key = str(r.get("verdict", "")).lower()
        if key in fl:
            fl[key] += 1
    if with_gh:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import finish_line_ledger
        fl["wrong"] = sum(1 for r in verdicts
                          if finish_line_ledger.classify(r, finish_line_ledger.gh_facts(r["repo"], r["pr"]))[1] is False)
        hours = []
        for r in verdicts:
            if r.get("verdict") != "MERGE":
                continue
            pr = gh_pr(r["repo"], r["pr"])
            if pr.get("createdAt") and pr.get("mergedAt"):
                hours.append((_parse_ts(pr["mergedAt"]) - _parse_ts(pr["createdAt"])) / 3600)
        out["wholeSystem"] = {"prOpenToMergedHoursMedian": round(statistics.median(hours), 1) if hours else None,
                              "merges": len(hours)}
    out["finishLine"] = fl
    rows = [r for r in _jsonl(state / "orchestrator-log.jsonl") if r.get("at", "") >= since]
    per = {}
    for r in rows:
        m = per.setdefault(r.get("machine", "?"), {"working": 0, "idle": 0, "waits": 0})
        if r.get("t") == "snap" and r.get("status") in ("working", "idle"):
            m[r["status"]] += 1
        elif r.get("t") == "wait":
            m["waits"] += 1
    idle = [name for name, m in per.items() if m["idle"] > m["working"]]
    waiting = [name for name, m in per.items() if m["waits"]]
    done = {r["space"]: r for r in rows if r.get("t") == "moved"}
    moves = [r for r in rows if r.get("t") == "move" and r.get("space") in done]
    out["placement"] = {"idleWhileAnotherWaited": len([n for n in idle if any(w != n for w in waiting)]),
                        "movesFinished": len(moves),
                        "movesThatLostTime": sum(1 for r in moves
                                                 if r["handoff_s"] + done[r["space"]]["actual_s"] >= r["stay_s"])}
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import orchestrator_log
    out["reviewBelt"] = orchestrator_log.belt_metrics(rows)
    out["loadBalancing"] = orchestrator_log.lb_metrics(rows)
    tele = [r for r in _jsonl(state / "local-capacity" / "telemetry.jsonl")
            if r.get("event") == "deferred" and r.get("time", 0) >= now - days * DAY]
    out["admission"] = {"deferred": len(tele),
                        "waitHours": round(sum(r.get("wait_seconds", 0) or 0 for r in tele) / 3600, 1),
                        "handOffs": sum(1 for r in _jsonl(state / "local-capacity" / "telemetry.jsonl")
                                        if str(r.get("event", "")).startswith("handoff") and r.get("time", 0) >= now - days * DAY)}
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import obligations
    out["obligations"] = obligations.stats([Path(p).read_text(encoding="utf-8") for p in obligations.registered()],
                                           obligations.events())
    import outcome_verification
    asks=[]
    ledgers={Path(p) for p in obligations.registered()}
    ledgers.update(state.glob('remote-evidence/*/agents/.intent-ledger/*.md'))
    for path in sorted(ledgers):
        text=path.read_text(encoding='utf-8')
        asks.extend(obligations.ask_verdicts([a for a in obligations.ledger_asks(text) if a[0]>=now-days*DAY],text,now))
    records=outcome_verification.read()
    for proof in state.glob('remote-evidence/*/agents/state/outcomes.json'):
        try:
            for key,row in json.loads(proof.read_text()).items():
                old=records.get(key,{})
                freshness=lambda r:max([r.get('registered_at',0)]+[h.get('at',0) for h in r.get('history',[])])
                if freshness(row)>freshness(old):records[key]=row
        except (OSError,ValueError):
            continue
    out['outcomes']=outcome_verification.metrics(asks,records)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("session")
    s.add_argument("target")
    s.add_argument("--record", action="store_true")
    t = sub.add_parser("trend")
    t.add_argument("--days", type=int, default=14)
    u = sub.add_parser("units", help="every unit's own SLIs in one view, plus the whole-system SLI with --with-gh")
    u.add_argument("--days", type=int, default=7)
    u.add_argument("--with-gh", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "session":
        path = transcript_for(a.target)
        reqs = session_metrics(path) if path else None
        if reqs is None:
            print(f"kpi: no readable transcript for {a.target}", file=sys.stderr)
            return 1
        summary = with_slos(add_skill_routing(
            {"session": Path(path).stem, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **summarize(reqs)},
            skill_routing(path)))
        summary["loadBalancing"] = session_load_balancing(path)
        print(json.dumps(summary, indent=1))
        if a.record:
            HISTORY.parent.mkdir(parents=True, exist_ok=True)
            with open(HISTORY, "a", encoding="utf-8") as f:
                f.write(json.dumps(summary) + "\n")
        return 0
    if a.cmd == "units":
        print(json.dumps(units(a.days, a.with_gh), indent=1))
        return 0
    print(json.dumps(trend(a.days), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
