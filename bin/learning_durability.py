#!/usr/bin/env python3
"""The durability gate every learning passes before it is written as config or memory.

Why: the end-of-session learning and in-session memory writes turned situational instructions into
standing rules. A one-night provider switch made because one subscription's limits were closing in was
saved as "new tasks use Codex", and the config would have learned "we prefer OpenAI". The config keeps
only long-term rules; what is true because of the current state is acted on in the session and dropped.

Classes (one per candidate learning):
  PERMANENT    a standing rule that still holds next month in a different task. Lands.
  SITUATIONAL  true now because of current state: quota or usage limits, machine load, today's
               priorities, a temporary outage, a deadline, one PR. Acted on in the session only; when a
               general mechanism sits behind it, that mechanism is proposed as a new candidate instead
               (e.g. "when one subscription nears its limit, start new tasks on the one with headroom,
               reading both meters", never "prefer OpenAI").
  ONE-OFF      a single instruction for this task. Dropped from learning.

How: an independent model reasons over each candidate (bin/haiku_judge.py kind learning-durability, the
cheapest adequate tier on the subscription, never the session's own model), given the candidate, the
deciding-word hints this module finds and, for a memory write, Simon's newest typed messages. The cue
scan below is the prefilter and the fallback when no verdict comes back (judge off, timeout): a task-scope
cue makes ONE-OFF, a transient time or state cue makes SITUATIONAL, no cue keeps PERMANENT.

CLI:
  learning_durability.py classify "<candidate>" ["<candidate>" ...]   one hand-back line per candidate
  learning_durability.py classify --json < candidates.json            [{"text": ...}] -> rows as JSON
  Exit 0 when every candidate is PERMANENT, 1 when any is not (the caller writes only PERMANENT rows).
  learning_durability.py sweep [--end]   every order of Simon's that stands on this machine, with its words and date. An order for an
                                         occasion ends with it (quota_resume.OCCASION_S at most); one that holds back a merge, money,
                                         access, a message or production never does, and an unclear one counts as such a hold.
                                         Changes nothing without --end, and then only what limits our own work, after a backup.
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
import time
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
CLASSES = ("PERMANENT", "SITUATIONAL", "ONE-OFF")

# A candidate scoped to one task, PR or run: the instruction ends with the task.
TASK_CUE = re.compile(
    r"\b(for|in|on) this (task|pr|pull request|ticket|branch|session|run|batch|change)\b"
    r"|\b(just|only) (this|for) (once|time)\b|\bthis one time\b", re.I)
# A candidate whose reason is the current moment or a transient state.
TIME_CUE = re.compile(
    r"\b(right now|tonight|today|this (morning|afternoon|evening|week|weekend|sprint)|at this point"
    r"|at the moment|for now|for the time being|for today|temporarily|until (the )?(reset|tomorrow|monday|"
    r"tuesday|wednesday|thursday|friday|weekend|deadline|demo|release))\b", re.I)
STATE_CUE = re.compile(
    r"\b(limits?|quota|usage|credits?|allowance)\b[^.;]{0,30}\b(closing in|near(ly)?|almost|running (out|low)"
    r"|low|hit|exhausted|maxed|used up|out)\b"
    r"|\b(closing in|running low|is down|outage|under (heavy )?load|load is (high|\d+)|deadline|before the demo)\b",
    re.I)


def cues(text: str) -> list:
    """[(kind, matched words)] for every deciding-word hint in the candidate, task scope first."""
    out = []
    for kind, rx in (("task", TASK_CUE), ("time", TIME_CUE), ("state", STATE_CUE)):
        out += [(kind, m.group(0)) for m in rx.finditer(text or "")]
    return out


def fallback(text: str) -> dict:
    """The deterministic class when no model verdict exists."""
    found = cues(text)
    if any(k == "task" for k, _ in found):
        cls = "ONE-OFF"
    elif found:
        cls = "SITUATIONAL"
    else:
        cls = "PERMANENT"
    cue = found[0][1] if found else ""
    reason = f'cue "{cue}"' if cue else "no transient or task-scope cue"
    return {"class": cls, "cue": cue, "mechanism": "", "reason": reason, "source": "cues"}


def _judge():
    spec = importlib.util.spec_from_file_location("_haiku_judge", CODE / "bin" / "haiku_judge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.judge


def classify(text: str, asked: list = None, judge=None) -> dict:
    """{"text", "class", "cue", "mechanism", "reason", "source", "lands"}; never raises."""
    base = fallback(text)
    data = {"candidate": text, "hints": [w for _, w in cues(text)], "asked": list(asked or [])[-6:]}
    try:
        verdict = (judge or _judge())("learning-durability", data)
    except Exception:
        verdict = {"ok": None}
    got = verdict.get("data") if isinstance(verdict.get("data"), dict) else {}
    cls = str(got.get("class", "")).upper().replace("ONE_OFF", "ONE-OFF").replace("ONEOFF", "ONE-OFF")
    if isinstance(verdict.get("ok"), bool) and cls in CLASSES and (cls == "PERMANENT") == verdict["ok"]:
        row = {"class": cls, "cue": str(got.get("cue", ""))[:120], "mechanism": str(got.get("mechanism", ""))[:300],
               "reason": verdict.get("reason", ""), "source": verdict.get("source", "model")}
    else:
        row = base
    if row["class"] != "SITUATIONAL":
        row["mechanism"] = ""
    return {"text": text, **row, "lands": row["class"] == "PERMANENT"}


def line(row: dict) -> str:
    """The hand-back line Simon reads to overrule: class, deciding words, candidate, proposal."""
    out = f'{row["class"]}: "{row["text"]}" ({row["reason"] or row["cue"]})'
    if row.get("mechanism"):
        out += f'; durable version to classify next: "{row["mechanism"]}"'
    return ' '.join(out.split())


OWN_LIMITS = ("floor_pct_left", "workers_floor_pct_left", "reserve_role")   # a plan's own numbers: one number holds for all since


def standing() -> list:
    """[{"kind", "date", "words", "ends", "why"}] for every order that stands here. `ends`: it only limits our own work and its
    occasion is over; everything else stays and is for the lead to read."""
    sys.path.insert(0, str(CODE / "bin"))
    import decision_ledger
    import machine_allocator
    import obligations
    import quota_resume
    import subscription_balance
    rows, read = [], quota_resume.read_json
    until = lambda row: "ends by itself " + time.strftime("%d %b %H:%M", time.localtime(row["until"]))  # noqa: E731

    def add(kind, words, at="", ends=False, why="stays until he lifts it"):
        rows.append({"kind": kind, "date": time.strftime("%Y-%m-%d", time.localtime(at)) if isinstance(at, (int, float)) else str(at)[:10],
                     "words": " ".join(str(words).split()), "ends": ends, "why": why})

    data = read(subscription_balance.subs_path(), {}) or {}
    for plan in data.get("subscriptions", []):
        for key in OWN_LIMITS:
            if key in plan:
                add("plan number", f"{plan.get('plan') or plan.get('provider')}: {key} {plan[key]}", ends=True, why="one number holds for every plan")
    for key in ("note", "parked"):
        if key in data:
            add("plan note", data[key], ends=True, why="words for an occasion that is over; nothing reads them")
    if data.get("prefer"):
        over = subscription_balance.preference_over()
        add("provider first", data["prefer"], ends=over, why="its time is over" if over else until(data["prefer"]))
    if data.get("switch_orders"):
        add("chats stay on their provider", f"switch_orders {data['switch_orders']}")
    for row in quota_resume.said_stops():
        add("typed limit", f"{row['runtime']} {row['pct']:g}: {row['words']}", row.get("at", ""), why=until(row))
    beside = machine_allocator.registry_path().with_name
    for name, kind in (("queue-pause.json", "queue pause"), ("queue-order.json", "queue order"), ("sleep-order.json", "quiet order")):
        row = read(beside(name), {}) or {}
        if row and (row.get("until") or time.time() + 1) > time.time() and row.get("quiet") is not False:
            add(kind, row.get("reason") or f"{row.get('machine', '')} is quiet", row.get("at") or row.get("ordered_at") or "",
                why=until(row) if row.get("until") else "stays until he lifts it")
    for change in ((read(quota_resume.home() / "state" / "allocator-thresholds.json", {}) or {}).get("history") or []):
        if re.search(r"\b(simon|typed)\b", str(change.get("evidence")), re.I):
            add("threshold", f"{change.get('key')} {change.get('to')}: {change.get('evidence')}", change.get("at", ""))
    for root in sorted({Path(ledger).parent.parent for ledger in obligations.registered()}):
        if not (root / decision_ledger.STORE).exists():
            continue
        for row in decision_ledger.replay(root).values():
            if row.get("status") in ("recorded", "active", "pending"):
                add(f"{row.get('kind') if row.get('kind') == 'standing' else 'decision'} {row.get('action')}",
                    f"{row.get('pr') or ''} {row.get('quote')}", row.get("ts", ""))
    for path in sorted(Path.home().glob(".claude*/projects/*/memory/*.md")):
        found = re.search(r"^description:(.*)$", path.read_text(errors="replace"), re.M)
        if found and cues(found[1]):
            add("memory", f"{path.name}: {found[1]}", path.stat().st_mtime, why="speaks of a time; read it and decide")
    return rows


def end_occasions() -> str:
    """Take the numbers, notes and words whose occasion is over out of the private plan list; a copy of it is kept. Returns its path."""
    import subscription_balance
    source, kept = subscription_balance.subs_path(), Path.home() / ".local/state/agents/backups"
    kept.mkdir(parents=True, exist_ok=True)
    copy = kept / time.strftime("subscriptions-before-sweep-%d%b-%H%M%S.json")
    copy.touch(mode=0o600)
    copy.write_text(source.read_text())
    over = subscription_balance.preference_over()

    def edit(data):
        for plan in data["subscriptions"]:
            for key in OWN_LIMITS:
                plan.pop(key, None)
        for key in ("note", "parked", *(["prefer"] if over else [])):
            data.pop(key, None)
        return True
    subscription_balance.change_list(edit)
    return str(copy)


def sweep(end: bool) -> int:
    rows = standing()
    for row in sorted(rows, key=lambda r: (not r["ends"], r["kind"], r["date"])):
        print(f"{'ENDS ' if row['ends'] else 'STAYS'} {row['kind']} | {row['date'] or 'no date'} | {row['words'][:300]} | {row['why']}")
    over = sum(r["ends"] for r in rows)
    print(f"{over} end, {len(rows) - over} stay. " + (f"Ended; the list as it was: {end_occasions()}" if end and over else
                                                       "Nothing was changed" + ("; --end ends the first group." if over else ".")))
    return 0


def main(argv) -> int:
    if argv[1:2] == ["sweep"] and set(argv[2:]) <= {"--end"}:
        return sweep("--end" in argv)
    if len(argv) < 2 or argv[1] != "classify":
        print(__doc__.strip().split("CLI:")[1], file=sys.stderr)
        return 2
    if argv[2:3] == ["--json"]:
        rows = [classify(c["text"] if isinstance(c, dict) else str(c)) for c in json.load(sys.stdin)]
        print(json.dumps(rows, indent=1))
    else:
        rows = [classify(t) for t in argv[2:]]
        print("\n".join(line(r) for r in rows))
    return 0 if all(r["lands"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
