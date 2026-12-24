#!/usr/bin/env python3
"""noticed.py: what Simon himself would have noticed in the last day, in six numbers he complained about.

  noticed.py [--days N] [--record]    print each result with its count, its limit and whether it holds
                                      (--record: also one row per result in orchestrator-log.jsonl, t=noticed,
                                      and which replies they were, without words, in noticed-replies.jsonl beside it)
  noticed.py line                     the misses of the last recorded day in one line; nothing when all hold

A check that a script ran says nothing about its outcome (24 Dec 2026: about three of four real-use checks counted only
that). Each number here is read from what reached him, through the parser that already owns it: reply length and his part
(reply_shape.py), links (hooks/bare-reference-guard.py), asks he typed again (kpi.py), merges he ordered
(decision_ledger.py) and the machine a worker started on (the placement rows). Only counts are stored, never his words.

mainstream: Google SRE workbook, https://sre.google/workbook/implementing-slos/ (measure what the user sees as good events
over all events); Python stdlib. No package reads these local chats.
"""
import argparse
import importlib.util
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
DAY = 86400
KEEP_DAYS = 14
ORDER_LATE_S = 2 * 3600  # a merge he ordered and still waits for; the slowest of 26 took 3 h 21 min
# result -> (its name for a reader, the share or count that may miss it)
LIMITS = {"long-replies": ("replies over the length he set", 0.05), "part-missing": ("replies that do not open with what he has to do", 0.02), "missing-links": ("replies with an item that has no link", 0.02),
          "asked-again": ("asks he had to type again", 0.02), "late-merges": ("merges he ordered, repeated or open over 2 h", 0),
          "wrong-machine": ("workers started on his Mac for work any machine can do, or on one that does not fit", 0)}


def guard():
    spec = importlib.util.spec_from_file_location("bare_reference_guard", HERE.parent / "hooks/bare-reference-guard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def replies(days, now, kept=None):
    """(long, with a missing link, without his part first, all): the replies to prompts he typed. `kept` collects which ones, without any words."""
    import reply_shape
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - days * DAY))
    rows = [row for found in reply_shape.replay(days, since)[2].values() for row in found]
    refs = guard().bare_references
    found = [dict(at=at, chat=chat, long=wrong.get("long", ""), part="part" in wrong, unlinked=sorted(set(refs(reply))))
             for at, reply, prompt, chat in rows for wrong in [reply_shape.problems(reply, prompt)]]
    if kept is not None:
        kept += sorted((row for row in found if row["long"] or row["unlinked"] or row["part"]), key=lambda row: row["at"])
    return sum(bool(row["long"]) for row in found), sum(bool(row["unlinked"]) for row in found), sum(row["part"] for row in found), len(found)


def save_list(kept, now):
    """Which replies they were: time, chat, how long, which items had no link. Private to this machine and never his words."""
    path = list_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    old = [line for line in path.read_text().splitlines() if json.loads(line)["read"] > now - KEEP_DAYS * DAY]
    path.write_text("\n".join(old + [json.dumps(dict(row, read=now)) for row in kept]) + "\n")


def list_path():
    import orchestrator_log
    return Path(orchestrator_log.log_path()).with_name("noticed-replies.jsonl")


def asked_again(days, now):
    import kpi
    current = kpi.trend(days, now)["current"]
    count = current.get("requests", 0)
    return round((current.get("coverage") or {}).get("reAskRate", 0) * count), count


def late_merges(days, now):
    """Orders he typed twice, and orders that name a PR and still wait: (missed, all orders of the window)."""
    import decision_ledger
    import obligations
    roots = {decision_ledger.root_of(Path(p).resolve().parent.parent) for p in obligations.registered()}
    if not roots:
        raise LookupError("no repository with orders is registered")
    states = [decision_ledger.replay(root) for root in sorted(roots)]
    done = decision_ledger.order_metrics(states, now - days * DAY)
    waiting = 0
    for row in (d for state in states for d in state.values()):
        typed = decision_ledger._instant(str(row.get("ts") or ""))
        if (row.get("action") == "merge" and row.get("kind") != "standing" and row.get("pr") and typed
                and row["status"] in ("pending", "queued") and not decision_ledger.for_work(row)):
            waiting += typed.timestamp() < now - ORDER_LATE_S
    return done["repeated"] + waiting, done["merged"] + done["repeated"] + waiting


def wrong_machine(days, now, path):
    """Workers started on the Mac for work any machine can do, or on a machine that does not fit their work."""
    missed = total = 0
    with open(path, encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if '"placement"' not in line or '"started"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("t") != "placement" or row.get("phase") != "started" or (row.get("epoch") or 0) < now - days * DAY:
                continue
            total += 1
            missed += row.get("platform_receipt_matches") is False or (
                row.get("os") == "macos" and row.get("placement_needs") in ("any", "linux"))
    return missed, total


def measure(days=1, now=None, kept=None):
    """[row per result]; a source that cannot be read is said so and never counts as good."""
    import orchestrator_log
    now, out = now or time.time(), []

    def add(result, read):
        name, limit = LIMITS[result]
        try:
            missed, total = read()
        except Exception as why:  # noqa: BLE001 - one unreadable source never hides the other results
            out.append(dict(result=result, name=name, limit=limit, unread=type(why).__name__, holds=False))
            return
        value = missed if not limit else round(missed / total, 3) if total else 0
        out.append(dict(result=result, name=name, missed=missed, total=total, value=value, limit=limit, holds=value <= limit))
    shown = []

    def read_replies(index):
        if not shown:
            shown.append(replies(days, now, kept))
        return shown[0][index], shown[0][-1]
    add("long-replies", lambda: read_replies(0))
    add("missing-links", lambda: read_replies(1))
    add("part-missing", lambda: read_replies(2))
    add("asked-again", lambda: asked_again(days, now))
    add("late-merges", lambda: late_merges(days, now))
    add("wrong-machine", lambda: wrong_machine(days, now, orchestrator_log.log_path()))
    return out


def record(rows, now=None):
    import orchestrator_log
    now = now or time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    kept = [dict({k: v for k, v in row.items() if k != "name"}, t="noticed", at=stamp, epoch=now) for row in rows]
    orchestrator_log._append(kept, orchestrator_log.log_path())
    return kept


def text(row):
    if row.get("unread"):
        return f"{LIMITS[row['result']][0]}: not readable ({row['unread']})"
    return f"{LIMITS[row['result']][0]}: {row['missed']} of {row['total']}"


def last_day(now):
    """{result: its last recorded row up to now}."""
    import orchestrator_log
    last = {}
    with open(orchestrator_log.log_path(), encoding="utf-8", errors="replace") as lines:
        for raw in lines:
            if '"t": "noticed"' in raw:
                row = json.loads(raw)
                if row["epoch"] <= now:
                    last[row["result"]] = row
    return last


def breaches(now=None):
    """[(result, when, what)] for each result that missed on its last measured day, or that nobody measured for 2 days: a
    rule he set about it is broken, or unproven (bin/ask_audit.py)."""
    now = now or time.time()
    try:
        last = last_day(now)
    except (OSError, ValueError):
        last = {}
    out = []
    for result, (name, _) in LIMITS.items():
        row = last.get(result)
        if not row or now - row["epoch"] > 2 * DAY:
            out.append((result, now, f"{name}: not measured in the last 2 days"))
        elif not row["holds"]:
            out.append((result, row["epoch"], text(row) + " on the last measured day"))
    return out


def holding(now=None):
    """[(result, when, what)] for each result that stayed within its limit on its last measured day, at most 2 days ago."""
    now = now or time.time()
    try:
        last = last_day(now)
    except (OSError, ValueError):
        return []
    return [(result, row["epoch"], text(row) + " on the last measured day") for result in LIMITS
            if (row := last.get(result)) and row["holds"] and now - row["epoch"] <= 2 * DAY]


def line(now=None):
    """The misses of the last recorded day, for the day's line under the status table."""
    now = now or time.time()
    try:
        last = last_day(now)
    except (OSError, ValueError):
        return ""
    if last and now - max(row["epoch"] for row in last.values()) > 2 * DAY:
        return "What he would notice: not measured for 2 days."
    misses = [text(row) for row in last.values() if not row["holds"]]
    return "What he would notice, last day: " + "; ".join(misses) + "." if misses else ""


def main(argv=None):
    p = argparse.ArgumentParser(description="What Simon himself would have noticed in the last day.")
    p.add_argument("mode", nargs="?", choices=("show", "line"), default="show")
    p.add_argument("--days", type=float, default=1)
    p.add_argument("--record", action="store_true")
    a = p.parse_args(argv)
    if a.mode == "line":
        print(line())
        return 0
    kept = []
    rows = measure(a.days, kept=kept)
    if a.record:
        record(rows)
        save_list(kept, time.time())
    for row in rows:
        print(("ok    " if row["holds"] else "MISS  ") + text(row))
    return 0


if __name__ == "__main__":
    sys.exit(main())
