#!/usr/bin/env python3
"""Good work our own guards stopped, and how often each guard was right (KPIS.md § Guards). A number, never a refusal.

  guard_precision.py report [--days 7]                  wrong, right and unknown stops, and each guard's share of right ones
  guard_precision.py read [N] [--newest]                stops nobody judged yet or one session called wrong, those that ran later first: id, guard, what it said,
                                                        transcript. --newest: the last ones first, to find a stop somebody has just reported
  guard_precision.py mark <id> right|wrong "<why>"      what the reader found

RIGHT: going ahead would have caused the harm the guard names. Only a reader can say so.
WRONG: the work was fine. A reader says so, or the same command ran later, unchanged: that counts in the number and takes no guard out.
Everything else is unknown, and unknown is never right. A restarted or forked chat carries the old records along, so one stop stands in
several transcripts: it counts once. The number is a floor: it reads this machine's event log
(bin/config_events.py), which holds what a hook refused, not what a program or a sentence in a rule held back.

night() is the nightly step. It takes a guard out of hooks/bash-guards.py on this machine when it was wrong too often since its last
change, or never right in 90 days, and writes that to state/guards-out.json. Delete the guard's entry there and it runs again: only stops
from then on count against it. What speaks against a guard is read, with a reason, by the nightly run or by two sessions, never by one agent. A
handler of contracts/bash_guards.json with `hard_stop` (the harm it prevents) is never taken out, by this file or by the runner.
"""
import argparse
import collections
import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import config_events  # noqa: E402

ROOT = HERE.parent
DAY = 86400
QUARTER = 90 * DAY   # https://sre.google/sre-book/monitoring-distributed-systems/: rarely exercised, less than once a quarter
FEW = 10             # below this many judged stops a share says nothing: more wrong than right decides
WRONG_SHARE = 0.1    # https://abseil.io/resources/swe-book/html/ch20.html: under 10% effective false positives
NIGHT = "nightly"
READ = 5             # the newest stops somebody must have read before "never right" counts


def _json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.{os.getpid()}.part")   # two runs can save at once
    part.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    os.replace(part, path)


def guards(root=ROOT):
    """{guard: the harm it prevents, or "" when it can leave}."""
    return {h["command"].split()[0].split("/.agents/")[-1]: h.get("hard_stop", "") for h in _json(root / "contracts/bash_guards.json")["handlers"]}


def stops(since, state):
    """Each stop once, with `copies`: its records in every transcript that holds it. A copy keeps the time and the uuid of the answer; two
    stops never share both, and two answers in one record differ in their words. Its id is the first copy's, so a mark stays."""
    out = {}
    for r in config_events.query(("hook_block",), since, state / "config-events"):
        if r.get("outcome") != "denied" or r.get("hook_event") != "PreToolUse":
            continue
        one = out.setdefault((r["ts"], r["source_ref"]["uuid"], r["reason"]), dict(r, copies=[]))
        one["copies"].append(r)
        if one["component"] == config_events.UNATTRIBUTED:
            one["component"] = r["component"]   # the copy read when the guard's words were known names it
    return list(out.values())


def ran_later(some, state):
    """The ids of the stops whose command ran later, unchanged, in one of the chats that hold them. 90 days of chats are gigabytes, so what
    was read stays in guard-ran-later.json: per transcript its bytes read, and per stop its answer with the hash of its call, or true once that ran."""
    import blocked_work
    chats, path = collections.defaultdict(list), state / "guard-ran-later.json"
    for r in some:
        for copy in r["copies"]:
            chats[copy["source_ref"]["file"]].append(copy)
    known, unsaved = _json(path), 0
    for name, rows in chats.items():
        for root in blocked_work.roots():
            try:
                size = (root / name).stat().st_size
                old = known.get(name) or {}
                if not old or old["read"] > size:
                    old = {"read": size, "stops": {}}
                kept, new = old["stops"], [r for r in rows if r["id"] not in old["stops"]]
                if not new and (size == old["read"] or not any(isinstance(call, list) for call in kept.values())):
                    break
                calls = blocked_work.calls(root / name, min([r["source_ref"]["offset"] for r in new] + [old["read"]]))
            except OSError:
                continue
            same = [hashlib.sha1("\0".join((c["tool"], c["command"] or c["target"])).encode("utf-8", "replace")).hexdigest() for c in calls]
            last = {key: i for i, key in enumerate(same) if not calls[i]["refused"]}
            at = {c["answer"]: i for i, c in enumerate(calls)}
            for r in new:   # None: a file written by a tool, whose text may have been another one
                i = at.get(r["source_ref"]["uuid"])
                kept[r["id"]] = [r["source_ref"]["uuid"], same[i]] if i is not None and (calls[i]["command"] or calls[i]["target"].startswith("call:")) else None
            for one, call in kept.items():
                if isinstance(call, list) and last.get(call[1], -1) > at.get(call[0], -1):   # -1: the stop stands before the part read now
                    kept[one] = True
            known[name] = {"read": size, "stops": kept}
            unsaved += size
            if unsaved > 1 << 30:   # a first run that somebody ends goes on from here
                _save(path, known)
                unsaved = 0
            break
    if unsaved:
        _save(path, known)
    return {r["id"] for r in some if any((known.get(c["source_ref"]["file"]) or {"stops": {}})["stops"].get(c["id"]) is True for c in r["copies"])}


def verdicts(some, state):
    """{stop id: its mark}, whichever copy was marked: a log built anew can hold another copy first."""
    marks = _json(state / "guard-verdicts.json")
    return {r["id"]: marks[c["id"]] for r in some for c in reversed(r["copies"]) if c["id"] in marks}


def left_out(since):
    """How many records of stops stand in the chats of other logins on this machine, which the event log does not read."""
    import blocked_work
    n = 0
    for root in blocked_work.roots():
        if root.resolve() == Path(config_events.PROJECTS).resolve():
            continue
        for name in config_events._transcripts(str(root)):
            with contextlib.suppress(OSError):
                if os.path.getmtime(name) < since:
                    continue
                with open(name, "rb") as chat:
                    for row in (json.loads(x) for x in chat if b'"PreToolUse:' in x and b'"is_error":true' in x and x.endswith(b"\n")):
                        content = (row.get("message") or {}).get("content")
                        n += (config_events.parse_ts(row.get("timestamp")) or 0) >= since and any(
                            config_events._DENY_HEAD.match(config_events._text(b)) for b in (content if isinstance(content, list) else ()) if isinstance(b, dict))
    return n


def judged(some, state, root=ROOT):
    """{stop id: "right", "wrong", "unknown" or "later"}. `later` is unknown too: the command of a hard stop, or of a guard that is
    gone, ran later unchanged, maybe because the yes or the repair came first, so a reader decides."""
    marks, can_leave = verdicts(some, state), {g for g, harm in guards(root).items() if not harm}
    later = ran_later([r for r in some if r["id"] not in marks], state)
    return {r["id"]: marks[r["id"]]["verdict"] if r["id"] in marks else "unknown" if r["id"] not in later
            else "wrong" if r["component"] in can_leave else "later" for r in some}


def report(days=7, state=ROOT / "state", root=ROOT, now=None):
    since = (now or time.time()) - days * DAY
    some = stops(since, state)
    said = judged(some, state, root)
    by = collections.defaultdict(collections.Counter)
    for r in some:
        by[r["component"]][said[r["id"]]] += 1
    return {"days": days, "left_out": left_out(since), **{k: sum(c[k] for c in by.values()) for k in ("wrong", "right", "unknown", "later")}, "by": {g: dict(c) for g, c in by.items()}}


def line(got):
    """The one number, with what nobody knows beside it."""
    return (f"good work stopped by guards, {got['days']:g} days: {got['wrong']} known (goal 0), {got['right']} right stops, "
            f"{got['unknown'] + got['later']} unjudged ({got['later']} ran later unchanged)"
            + (f"; not the whole: left out are the chats of other logins on this machine, records of stops there: {got['left_out']}" if got["left_out"] else ""))


def _changed(root, part, *first):
    """When the guard's file last changed, or with `first` when it came."""
    got = subprocess.run(["git", "-C", str(root), "log", *first, "--format=%ct", "--", part], capture_output=True, text=True).stdout.split()
    return float(got[-1] if first else got[0]) if got else None


def _enough(wrong, marks):
    """Whether more than one agent read these wrong stops and wrote why: the nightly run one of them, or two sessions."""
    who = {by for r in wrong for by in marks.get(r["id"], {}).get("by") or {}}
    return NIGHT in who or len(who) > 1


def leaving(state=ROOT / "state", root=ROOT, now=None):
    """{guard: why it leaves}."""
    now = now or time.time()
    out, gone, before = {}, _json(state / "guards-out.json"), _json(state / "guards-taken-out.json")
    some = stops(now - QUARTER, state)
    marks = verdicts(some, state)
    logs = [config_events.parse_ts(r["ts"]) for r in config_events.query(("hook_block",), 0, state / "config-events")]
    for guard, harm in guards(root).items():
        came = _changed(root, guard, "--diff-filter=A")
        if harm or guard in gone or came is None or not logs:
            continue
        back = before.get(guard, 0)  # it was out and somebody took it back: what was held against it then is settled
        own = sorted((r for r in some if r["component"] == guard and config_events.parse_ts(r["ts"]) > back), key=lambda r: r["ts"])
        said, changed = judged(own, state, root), _changed(root, guard)
        if back and not own:
            continue
        said = {i: verdict if verdict != "wrong" or i in marks else "unknown" for i, verdict in said.items()}  # it ran again, but nobody read it
        bad = lambda rows: [r for r in rows if said[r["id"]] == "wrong"]  # noqa: E731
        now_on = [r for r in own if config_events.parse_ts(r["ts"]) >= changed]
        wrong, right = len(bad(now_on)), sum(said[r["id"]] == "right" for r in now_on)
        if wrong > (WRONG_SHARE * (wrong + right) if wrong + right >= FEW else right) and _enough(bad(now_on), marks):
            out[guard] = f"wrong in {wrong} of {wrong + right} judged stops"
        elif (now - max(came, min(logs), back) >= QUARTER and "right" not in said.values() and all(said[r["id"]] == "wrong" for r in own[-READ:])
              and (not own or _enough(bad(own), marks))):
            out[guard] = f"no right stop in 90 days, {len(own)} stops"
    return out


def night(state=ROOT / "state", root=ROOT, now=None):
    """Take out what leaves, keep the number in the row of the day, and say both."""
    import orchestrator_log
    now, gone = now or time.time(), leaving(state, root, now)
    if gone:
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        _save(state / "guards-out.json", {**_json(state / "guards-out.json"), **{g: {"at": at, "why": why} for g, why in gone.items()}})
        _save(state / "guards-taken-out.json", {**_json(state / "guards-taken-out.json"), **{g: now for g in gone}})
    got = report(7, state, root, now)
    orchestrator_log.signal("guard-refusals", **{k: got[k] for k in ("days", "wrong", "right", "unknown", "later", "by")}, out=gone)
    return line(got) + "".join(f"; taken out: {g} ({why})" for g, why in gone.items())


def morning(state=ROOT / "state", now=None):
    """What a night of the last day took out, for the first line he sees; "" when nothing left."""
    new = {g: v["why"] for g, v in _json(state / "guards-out.json").items() if config_events.parse_ts(v["at"]) > (now or time.time()) - DAY}
    return "".join(f" Guard taken out: {g} ({why})." for g, why in new.items())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    does = parser.add_subparsers(dest="do", required=True)
    does.add_parser("report").add_argument("--days", type=float, default=7)
    read = does.add_parser("read")
    read.add_argument("n", nargs="?", type=int, default=20)
    read.add_argument("--newest", action="store_true")
    mark = does.add_parser("mark")
    mark.add_argument("stop")
    mark.add_argument("verdict", choices=("right", "wrong"))
    mark.add_argument("why")
    args, state = parser.parse_args(argv), Path(os.environ.get("AGENT_GUARD_STATE") or ROOT / "state")
    if args.do != "mark":
        config_events.update(state=state / "config-events", budget_s=20)   # the log was last filled at some session's end: a stop of now is not in it
    if args.do == "report":
        got = report(args.days, state)
        print(line(got))
        for guard, c in sorted(got["by"].items(), key=lambda x: -sum(x[1].values())):
            known = c.get("right", 0) + c.get("wrong", 0)
            print(f"  {guard}: right {c.get('right', 0)} of {known} judged, {c.get('unknown', 0) + c.get('later', 0)} unknown, {c.get('later', 0)} of them ran later unchanged")
        for guard, row in _json(state / "guards-out.json").items():
            print(f"  out since {row['at']}: {guard} ({row['why']})")
    elif args.do == "read":
        some = stops(time.time() - QUARTER, state)
        harm, marks = guards(), verdicts(some, state)
        left = [r for r in some if r["component"] in harm and (r["id"] not in marks or not harm[r["component"]] and marks[r["id"]]["verdict"] == "wrong" and not _enough([r], marks))]
        said = {} if args.newest else judged(left, state)
        for r in sorted(left, key=lambda r: (not harm[r["component"]], said[r["id"]] in ("later", "wrong"), r["ts"]) if said else r["ts"], reverse=True)[:args.n]:
            print(f"{r['id'][:12]} {r['ts']} {r['component']}: {' '.join(str(r['reason']).split())[:200]} [{r['source_ref']['file']} @{r['source_ref']['offset']}]")
    else:
        some = [r for r in stops(time.time() - QUARTER, state) if any(c["id"].startswith(args.stop) for c in r["copies"])]
        full = [r["id"] for r in some]
        if len(full) != 1:
            parser.error(f"{len(full)} stops start with {args.stop}")
        import nightly_landing  # the processes above this one say whether the night started it; a variable anybody can set does not
        me = NIGHT if nightly_landing.origin() == "nightly" else os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
        marks = _json(state / "guard-verdicts.json")
        was = verdicts(some, state).get(full[0]) or {}
        by = {**(was.get("by") or {} if was.get("verdict") == args.verdict else {}), **({me: args.why[:300]} if me and args.why.strip() else {})}
        _save(state / "guard-verdicts.json", {**marks, full[0]: {"verdict": args.verdict, "why": args.why[:300], "at": time.time(), "by": by}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
