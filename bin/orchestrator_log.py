#!/usr/bin/env python3
"""What the orchestrator measures so placement tunes itself (/sk:orchestrator-status).

  orchestrator_log.py snapshot            read `herdr-app ls` once; one row per agent terminal (machine, space, status)
  orchestrator_log.py wait --machine M --space S --seconds N --reason "<why>"
                                          a task that waited for placement or a lease before it ran
  orchestrator_log.py move --from A --to B --space S --handoff-s H --stay-s X --move-s Y
                                          a task moved off a saturated machine (machine_allocator.py should-move)
  orchestrator_log.py moved --space S --actual-s N
                                          the moved task finished N seconds after its pickup
  orchestrator_log.py dispatch --machine M --space S --kind K --queued-s N [--moves N]
  orchestrator_log.py finish --machine M --space S --kind K --runtime-s N --outcome done|failed|moved [--moves N]
                                          one metrics row per dispatch and per finish (machine, task type, queued
                                          wait, runtime, moves, outcome)
  orchestrator_log.py set-threshold --key K --value V --evidence "<measured finding>"
                                          tune a balancing threshold (machine_allocator.py THRESHOLDS); refused
                                          without evidence; the change and its evidence are kept
  orchestrator_log.py belt --item I --event ready|served|finished|merged|held --priority P
                                          one review-belt event (/sk:meta-reviewer-conveyor-belt-review-priority-queue);
                                          priority 1 is the highest; a fixed item logs `ready` again at its original priority
  orchestrator_log.py asked               the Notification hook for a permission dialog: one row `permission-asked` with the
                                          chat, the tool and whether it was a worker; never the command itself
  orchestrator_log.py room [--minutes 60] [--json]
                                          minute by minute: which machine had room, and whether queued work or a heavy step that fits stood
                                          waiting beside it (room_minutes); read only
  orchestrator_log.py summary [--hours 24]
                                          per machine: share of agent terminals working vs idle, waits and their median;
                                          the load-balancing misses (lb_metrics) over the same window

Event-driven: the orchestrator runs `snapshot` on each status answer and each dispatch; no daemon. Rows go to the
untracked state/orchestrator-log.jsonl (they carry space names; AGENT_ORCHESTRATOR_LOG overrides the path). The
end-of-session learning reads `summary`: a machine whose agents sit idle while another machine's tasks wait is a
placement defect to repair. bin/machine_allocator.py appends `cap` rows (each place, fill and status read) and `live`
rows (route, ack, re-route); lb_metrics turns them into the KPIS.md load-balancing SLIs.
"""
import argparse
import datetime as dt
import fcntl
import json
import math
import os
import re
import statistics
import subprocess
import sys
import time

LOG = os.environ.get("AGENT_ORCHESTRATOR_LOG") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "state", "orchestrator-log.jsonl")


def log_path() -> str:
    return os.environ.get("AGENT_ORCHESTRATOR_LOG") or LOG
AGENT_APPS = ("claude-code", "codex")


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_at(value) -> str:
    """A row's `at` as the log's ISO-Z text: an epoch number (a writer that logged time.time()) converts, any other
    non-text value is "" so a cutoff comparison never raises."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return value if isinstance(value, str) else ""


LOCK_WAIT = None  # seconds the writes of this process may still wait, all together, for another program's lock; None: until it is free
MISSED: list = []  # the files that got no row because of that


class Busy(OSError):
    """Another program held the file's lock for longer than this one may wait."""


def _lock(fh, kind: int) -> None:
    """flock, which waits without end, unless LOCK_WAIT is set: a program the host stops after a limit sets it."""
    global LOCK_WAIT
    if LOCK_WAIT is None:
        fcntl.flock(fh, kind)
        return
    began = time.monotonic()
    try:
        while True:
            try:
                fcntl.flock(fh, kind | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() - began >= LOCK_WAIT:
                    MISSED.append(fh.name)
                    raise Busy(f"{fh.name} is locked by another program") from None
                time.sleep(0.02)
    finally:
        LOCK_WAIT = max(0, LOCK_WAIT - (time.monotonic() - began))


def _append(rows: list, path: str) -> None:
    """Under a shared lock: bin/state_retention.py puts a shorter file in this one's place while it holds the lock alone,
    so a writer that opened the old file opens again and no row is lost. A line an ended writer left half written is closed
    first, and everything goes out in one write, so neither row swallows the other. A last line without its end can also be
    another writer's row on its way (Linux shows a write in progress): only a writer that holds the lock alone closes it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data, lock = "".join(json.dumps(row) + "\n" for row in rows).encode(), fcntl.LOCK_SH
    while True:
        with open(path, "ab+", buffering=0) as fh:
            _lock(fh, lock)
            if not os.path.samestat(os.fstat(fh.fileno()), os.stat(path)):
                continue
            size = os.fstat(fh.fileno()).st_size
            if data and size and os.pread(fh.fileno(), 1, size - 1) != b"\n":
                if lock == fcntl.LOCK_SH:
                    lock = fcntl.LOCK_EX  # waits until every writer on its way is done, then looks again
                    continue
                data = b"\n" + data
            while data:
                data = data[fh.write(data):]
            return


def signal(kind: str, **fields) -> None:
    """One row a later check in real use reads (`Acceptance:` in a landing). Side work: it never raises and never stops its caller."""
    try:
        _append([dict(t=kind, at=_now(), epoch=dt.datetime.now().timestamp(), **fields)], log_path())
    except Exception:  # noqa: BLE001
        pass


def asked(payload) -> None:
    """One row per permission dialog somebody had to answer, so "it keeps asking me" is a number (Simon, 24 Dec 2026)."""
    if isinstance(payload, dict) and payload.get("notification_type") == "permission_prompt":
        tool = re.search(r"\bto use ([\w.-]{1,80})", str(payload.get("message") or ""))
        signal("permission-asked", sid=str(payload.get("session_id") or "")[:36], tool=tool.group(1).rstrip(".") if tool else "",
               worker=os.environ.get("AGENT_DELEGATED_WORKER") == "1")


def terminals(ls: dict) -> list:
    """(machine, space, status) for every agent terminal in a `herdr-app ls` answer; a space with no machine
    is local."""
    out = []
    for space in (ls or {}).get("spaces", []) or []:
        machine = space.get("machine") or "local"
        for tab in space.get("tabs", []) or []:
            for term in tab.get("terminals", []) or []:
                if term.get("app") in AGENT_APPS:
                    out.append((machine, str(space.get("name") or space.get("id") or "?"), str(term.get("status") or "unknown")))
    return out


def snapshot(path: str = LOG, ls: dict = None) -> list:
    if ls is None:
        try:
            p = subprocess.run(["herdr-app", "ls"], capture_output=True, text=True, timeout=20)
        except FileNotFoundError:
            raise SystemExit("no Herdr app on this machine; the home machine takes the snapshot. Nothing recorded") from None
        if p.returncode:
            raise SystemExit("herdr-app ls failed; nothing recorded")
        ls = json.loads(p.stdout)
    at = _now()
    rows = [{"t": "snap", "at": at, "machine": m, "space": s, "status": st} for m, s, st in terminals(ls)]
    _append(rows, path)
    return rows


def wait(machine: str, space: str, seconds: float, reason: str, path: str = LOG) -> dict:
    if seconds < 0 or not reason.strip():
        raise SystemExit("a wait needs seconds >= 0 and a reason")
    row = {"t": "wait", "at": _now(), "machine": machine, "space": space, "seconds": round(seconds, 1), "reason": reason}
    _append([row], path)
    return row


def move(source: str, target: str, space: str, handoff_s: float, stay_s: float, move_s: float, path: str = LOG) -> dict:
    row = {"t": "move", "at": _now(), "machine": source, "to": target, "space": space, "handoff_s": round(handoff_s, 1),
           "stay_s": round(stay_s), "move_s": round(move_s)}
    _append([row], path)
    return row


def moved(space: str, actual_s: float, path: str = LOG) -> dict:
    row = {"t": "moved", "at": _now(), "space": space, "actual_s": round(actual_s)}
    _append([row], path)
    return row


def dispatch(machine: str, space: str, kind: str, queued_s: float, moves: int = 0, path: str = LOG) -> dict:
    row = {"t": "dispatch", "at": _now(), "machine": machine, "space": space, "kind": kind,
           "queued_s": round(queued_s, 1), "moves": moves}
    _append([row], path)
    return row


def finish(machine: str, space: str, kind: str, runtime_s: float, outcome: str, moves: int = 0, path: str = LOG) -> dict:
    if outcome not in ("done", "failed", "moved"):
        raise SystemExit("outcome is done, failed or moved")
    row = {"t": "finish", "at": _now(), "machine": machine, "space": space, "kind": kind,
           "runtime_s": round(runtime_s), "outcome": outcome, "moves": moves}
    _append([row], path)
    return row


BELT_EVENTS = ("ready", "served", "finished", "merged", "held")


def belt(item: str, event: str, priority: int, path: str = LOG) -> dict:
    if event not in BELT_EVENTS:
        raise SystemExit("event is one of " + ", ".join(BELT_EVENTS))
    row = {"t": "belt", "at": _now(), "item": item, "event": event, "priority": int(priority)}
    _append([row], path)
    return row


def _secs(a: str, b: str) -> float:
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return (dt.datetime.strptime(b, fmt) - dt.datetime.strptime(a, fmt)).total_seconds()


def belt_metrics(rows: list) -> dict:
    """The review belt's KPIS.md rows from its events: Simon's idle wait between items (finished -> next served),
    priority inversions (an item served while a higher-priority one was ready), and lead time from first ready to
    merged, for priority 1 and for the rest."""
    events = sorted((r for r in rows if r.get("t") == "belt"), key=lambda r: r["at"])
    waiting, first_ready, lead, idle, inversions, last_finish = {}, {}, {"top": [], "rest": []}, [], 0, None
    for r in events:
        item, event, prio = r["item"], r["event"], r.get("priority", 99)
        if event == "ready":
            waiting[item] = prio
            first_ready.setdefault(item, r["at"])
        elif event == "served":
            if waiting and prio > min(waiting.values()):
                inversions += 1
            waiting.pop(item, None)
            if last_finish:
                idle.append(max(0.0, _secs(last_finish, r["at"])))
                last_finish = None
        elif event == "finished":
            last_finish = r["at"]
        elif event == "merged" and item in first_ready:
            lead["top" if prio == 1 else "rest"].append(_secs(first_ready[item], r["at"]) / 3600)
        if event in ("merged", "held"):
            waiting.pop(item, None)
    med = lambda xs: round(statistics.median(xs), 1) if xs else None
    return {"items": len(first_ready), "idleWaitSMedian": med(idle), "idleWaitSMax": max(idle) if idle else None,
            "priorityInversions": inversions, "leadHoursTopMedian": med(lead["top"]),
            "leadHoursRestMedian": med(lead["rest"])}


LB_GAP_CAP_S = 4 * 3600  # one pair of reads counts at most this long: a longer gap is a missing record, not a fact
LB_SLOS = {"liveQueuedSMax": 120, "idleWhileParkedMin": 10, "overloadMin": 15}


LB_KINDS = ("cap", "live", "observation-event", "observation-sample")
OVERLOAD_FRESH_S = 180


def measured_overload(values):
    """Measured saturation, not the admission decision (which can include promised cores).
    The existing usage histogram owns the processor lines. A missing full reason leaves
    memory unknown; low available RAM alone proves no pressure on a Mac.
    """
    from usage_history import SATURATED_CPU, OVERLOAD_LOAD

    def number(key, upper=None):
        v = values.get(key)
        return v if type(v) in (int, float) and math.isfinite(v) and v >= 0 and (upper is None or v <= upper) else None

    cpu, load = number("cpu_percent", 100), number("load_per_vcpu")
    processor = (cpu >= SATURATED_CPU if cpu is not None else None)
    if load is not None and load > OVERLOAD_LOAD:
        processor = True
    reason = values.get("full")
    memory = (isinstance(reason, str) and (reason.startswith("the machine chokes:")
              or reason == "macOS memory pressure critical"
              or reason.startswith("available memory ") and "kernel" in reason))
    if processor is True or memory:
        return True
    if processor is False and isinstance(reason, str) and (not reason or reason.startswith("the processor is full:")):
        return False
    return None


def overload_metrics(rows, start="", end="~"):
    """One timeline per machine; merge same-time publications before pairing, never bridge a gap.
    Coverage and totals are machine-minutes, not elapsed fleet wall time.
    """
    per = {str(r["machine"]): {} for r in rows if r.get("t") == "cap" and r.get("machine")}
    positive, last_cap = {}, {}
    for r in sorted((r for r in rows if r.get("t") == "cap" and r.get("machine")), key=lambda r: r["at"]):
        machine = str(r["machine"])
        prev = last_cap.get(machine)
        last_cap[machine] = r
        if prev and prev.get("over") is True and r.get("over") is True:
            try:
                a, b = (dt.datetime.fromisoformat(one["at"].replace("Z", "+00:00")).timestamp() for one in (prev, r))
            except (ValueError, TypeError):
                continue
            if b > a:
                # Preserve the existing cap-only positive memory evidence. It never
                # establishes complete coverage or a passing overload SLO.
                positive.setdefault(machine, []).append((a, min(b, a + LB_GAP_CAP_S)))
    for r in sorted(rows, key=lambda r: r.get("t") == "observation-sample"):
        part = str(r.get("part") or "")
        if r.get("t") not in LB_KINDS[2:] or not part.startswith("balancer/") or not part[9:]:
            continue
        values = r.get("values")
        if not isinstance(values, dict):
            continue
        try:
            at = dt.datetime.fromisoformat(r["at"].replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError):
            continue
        # The provisional event and completed sample share a timestamp. Merge fields,
        # so a provisional publication never erases a completed full reason.
        per.setdefault(part[9:], {}).setdefault(at, {}).update(values)
    each = {}
    for machine, timeline in per.items():
        reads = sorted(timeline.items())
        if not reads:
            cap_times = [r["at"] for r in rows if r.get("t") == "cap" and str(r.get("machine")) == machine]
            bounds = (start or min(cap_times), max(cap_times) if end == "~" else end)
            try:
                window = max(0, _secs(*bounds)) / 60
            except (ValueError, TypeError):
                window = 0.0
            each[machine] = {"reads": 0, "pairs": 0, "knownPairs": 0, "overloadMin": None,
                             "coveredMin": 0.0, "windowMin": round(window, 1), "coverage": 0.0 if window else None,
                             "fullMin": None, "fullCoveredMin": 0.0, "complete": False}
            continue
        covered = over = full = full_covered = 0.0
        known = pairs = 0
        for (a, va), (b, vb) in zip(reads, reads[1:]):
            gap = b - a
            if not 0 < gap <= OVERLOAD_FRESH_S:
                continue
            pairs += 1
            sa, sb = measured_overload(va), measured_overload(vb)
            if sa is not None and sb is not None:
                known += 1
                covered += gap
                if sa and sb:
                    over += gap
                    positive.setdefault(machine, []).append((a, b))
            if isinstance(va.get("full"), str) and isinstance(vb.get("full"), str):
                full_covered += gap
                if va["full"] and vb["full"]:
                    full += gap
        began, ended = reads[0][0], reads[-1][0]
        for bound, first in ((start, True), (end, False)):
            try:
                stamp = dt.datetime.fromisoformat(bound.replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                continue
            if first:
                began = stamp
            else:
                ended = stamp
        window = max(0, ended - began)
        each[machine] = {"reads": len(reads), "pairs": pairs, "knownPairs": known,
                         "overloadMin": round(over / 60, 1) if known else None,
                         "coveredMin": round(covered / 60, 1), "windowMin": round(window / 60, 1),
                         "coverage": round(covered / window, 4) if window else None,
                         "fullMin": round(full / 60, 1) if full_covered else None,
                         "fullCoveredMin": round(full_covered / 60, 1),
                         "complete": bool(window and covered >= window)}
    total_seconds = 0.0
    for machine, intervals in positive.items():
        seconds, edge = 0.0, float("-inf")
        for a, b in sorted(intervals):
            seconds += max(0, b - max(a, edge))
            edge = max(edge, b)
        each[machine]["overloadMin"] = round(seconds / 60, 1)
        total_seconds += seconds
    known = bool(positive) or any(v["knownPairs"] for v in each.values())
    complete = bool(each) and all(v["complete"] for v in each.values())
    window = sum(v["windowMin"] for v in each.values())
    covered = sum(v["coveredMin"] for v in each.values())
    return {"overloadMin": round(total_seconds / 60, 1) if known else None, "perMachine": each,
            "overloadSeconds": total_seconds if known else None,
            "overloadCoveredMin": round(sum(v["coveredMin"] for v in each.values()), 1),
            "overloadWindowMin": round(window, 1), "overloadCoverage": round(covered / window, 4) if window else None,
            "fullMin": round(sum(v["fullMin"] or 0 for v in each.values()), 1) if any(v["fullMin"] is not None for v in each.values()) else None,
            "overloadComplete": complete}


def lb_metrics(rows: list, start: str = "", end: str = "~") -> dict:
    """The KPIS.md load-balancing SLIs over rows with start <= at <= end:
    - liveQueuedSMax / liveQueuedSMedian / liveOverAck: seconds each live item (Simon waiting on it now) sat before an
      agent acknowledged it or it was re-routed to the orchestrator; liveOverAck counts those over 120 s;
    - idleWhileParkedMin: minutes a machine could take one more task (with its reserve slot) while work sat parked,
      summed over consecutive `cap` reads of the same machine that both say free and parked. A row that says how much
      work only `waiting` for room there is counts that: a row held for another reason starts on no machine;
    - capOverloadMin: legacy cap-only memory-thrash minutes, retained separately;
    - overloadMin: the union of positive cap memory evidence and measured overload over fresh paired balancer observations,
      with per-machine coverage. A fullness decision alone proves no processor overload.
    Each SLI is checked against LB_SLOS in `slo`."""
    rows = [dict(r, at=_iso_at(r.get("at", ""))) for r in rows]
    rows = [r for r in rows if start <= r["at"] <= end]
    live = [float(r.get("queued_s", 0)) for r in rows if r.get("t") == "live"]
    idle = over = 0.0
    pairs, last = 0, {}
    for r in sorted((r for r in rows if r.get("t") == "cap"), key=lambda r: r["at"]):
        prev = last.get(r["machine"])
        last[r["machine"]] = r
        if not prev:
            continue
        pairs += 1
        gap = min(LB_GAP_CAP_S, max(0.0, _secs(prev["at"], r["at"])))
        if prev.get("free") and r.get("free") and prev.get("waiting", prev.get("parked")) and r.get("waiting", r.get("parked")):
            idle += gap
        if prev.get("over") and r.get("over"):
            over += gap
    out = {"liveItems": len(live), "liveQueuedSMax": max(live) if live else 0,
           "liveQueuedSMedian": statistics.median(live) if live else None,
           "liveOverAck": sum(1 for s in live if s > LB_SLOS["liveQueuedSMax"]),
           "idleWhileParkedMin": round(idle / 60, 1), "capOverloadMin": round(over / 60, 1)}
    out.update(overload_metrics(rows, start, end))
    caps = sum(1 for r in rows if r.get("t") == "cap")
    out["capReads"], out["capPairs"] = caps, pairs  # a pair: two readings of one machine, and only between them there are minutes to count
    # No `cap` rows means nothing was measured, never a met SLO: on 2026-12-10 the log was absent through 80
    # worker launches and the summary still read every load-balancing SLO as met.
    out["slo"] = {k: {"value": out[k], "target": t,
                      "met": None if k != "liveQueuedSMax" and not pairs else out[k] <= t}
                  for k, t in LB_SLOS.items() if k != "overloadMin"}
    value = out["overloadMin"]
    out["slo"]["overloadMin"] = {"value": value, "target": LB_SLOS["overloadMin"],
        "met": False if out["overloadSeconds"] is not None and out["overloadSeconds"] > 60 * LB_SLOS["overloadMin"] else True if out["overloadComplete"] else None}
    return out


ROOM_FRESH_S = 180                      # an older reading says nothing about a machine
STAYS, TRAVELS = ("simulator",), ("unit-test", "browser-test")  # a step's kinds: never on another machine, and surely; of the rest nobody knows


def room_minutes(reads: dict, steps: dict, order: list, until: float, minutes: int) -> list:
    """What the balancer left undone, one dict a minute. `reads`: {machine: [(epoch, "room"|"full"|"asleep"|None, [ids of queued work that fits
    there])]}, by time. `steps`: {machine: [[kind, from, to]] of its line, or None unread}. `order`: the workers, strongest first.
    - `row`: one of the first two had room while a row that fits stood there from one reading to the next;
    - `step`: [from, kind, to] of a step in one machine's line while another had room and no line of its own;
    - `unread`: one of the first two had no reading younger than ROOM_FRESH_S, which counts as a miss: nobody knows."""
    out = []
    for back in range(minutes, 0, -1):
        now = until - 60 * back
        state, stood = {}, {}
        for machine, rows in reads.items():
            at = max((i for i, r in enumerate(rows) if r[0] <= now), default=None)
            fresh = at is not None and now - rows[at][0] <= ROOM_FRESH_S
            state[machine] = rows[at][1] if fresh else None
            stood[machine] = set(rows[at][2]) & set(rows[at + 1][2]) if fresh and at + 1 < len(rows) else set()
        line = {m: [kind for kind, began, end in rows or () if began <= now < end] for m, rows in steps.items()}
        first = order[:2]
        out.append({"at": now, "state": state, "line": line, "unread": [m for m in first if state.get(m) is None],
                    "row": sorted(set().union(*(stood[m] for m in first if state.get(m) == "room"))),
                    "step": [[m, kind, other] for m, kinds in line.items() for kind in sorted(set(kinds)) if kind not in STAYS
                             for other in order if other != m and state.get(other) == "room" and not line.get(other)]})
    return out


def missed(minute: dict) -> bool:
    return bool(minute["row"] or minute["unread"] or any(kind in TRAVELS for _, kind, _ in minute["step"]))


def _newest(path: str, cutoff: str, kinds: tuple) -> list:
    """_rows from `cutoff` on, out of the end of the log alone, taken twice as long until it reaches back that far: the file is a third of a GB."""
    import tempfile
    size, part = os.path.getsize(path), 16 << 20
    while True:
        with open(path, "rb") as log, tempfile.NamedTemporaryFile() as piece:
            log.seek(max(0, size - part))
            if part < size:
                log.readline()
            piece.write(log.read())
            piece.flush()
            rows = _rows(piece.name, "", kinds)
        if part >= size or rows and rows[0]["at"] < cutoff:
            return [r for r in rows if r["at"] >= cutoff]
        part *= 2


def room_report(minutes: int = 60) -> dict:
    """room_minutes from what the machines recorded: the clock's readings here (`full`: machine_allocator.full_reason), and each machine's own
    list of its line."""
    from concurrent.futures import ThreadPoolExecutor
    import machine_allocator as alloc
    until = time.time()
    machines = alloc.read_registry()["machines"]
    order = [m["name"] for m in sorted(machines, key=alloc.capacity_of, reverse=True) if not alloc.is_orchestrator(m, machines)]
    cutoff = dt.datetime.fromtimestamp(until - 60 * minutes - ROOM_FRESH_S, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log = _newest(log_path(), cutoff, ("observation-sample", "observation-event", "placement"))
    reads = {m["name"]: [] for m in machines}
    for row in log:
        part, values = str(row.get("part") or ""), row.get("values") or {}
        if part.startswith("balancer/") and part[9:] in reads and row.get("epoch"):
            state = "asleep" if values.get("admission") == "quiet" else None if "full" not in values else "full" if values["full"] else "room"
            reads[part[9:]].append((row["epoch"], state, values.get("eligible_ids") or []))

    def line(machine):
        ask = f"cd ~/.agents && python3 bin/local-capacity.py waited --minutes {int(minutes)}"
        try:
            argv = ["bash", "-c", ask] if machine.get("local") else [*alloc.ssh_argv(machine), ask]
            return json.loads(subprocess.run(argv, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL).stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    with ThreadPoolExecutor(8) as pool:
        steps = dict(zip([m["name"] for m in machines], pool.map(line, machines)))
    every = room_minutes({m: sorted(r, key=lambda one: one[0]) for m, r in reads.items()}, steps, order, until, minutes)
    here = [r["epoch"] for r in log if r.get("t") == "placement" and r.get("phase") == "started" and r.get("machine") not in order
            and (r.get("placement_needs") or "any") == "any"]
    beside = sum(any(0 <= at - minute["at"] < 60 and "room" in [minute["state"].get(m) for m in order] for minute in every) for at in here)
    run = longest = 0
    for minute in every:
        run = run + 1 if missed(minute) else 0
        longest = max(longest, run)
    return {"minutes": len(every), "missed": sum(map(missed, every)), "longest": longest, "rows": sum(bool(m["row"]) for m in every),
            "steps": sum(any(k in TRAVELS for _, k, _ in m["step"]) for m in every), "steps_of_any_kind": sum(bool(m["step"]) for m in every),
            "unread": sum(bool(m["unread"]) for m in every), "started_here_beside_room": beside, "started_here": len(here),
            "line_unread": sorted(m for m, rows in steps.items() if rows is None), "order": order, "each": every}


THRESHOLDS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "state", "allocator-thresholds.json")


def set_threshold(key: str, value: float, evidence: str, path: str = THRESHOLDS) -> dict:
    """Tune one balancing threshold from measured evidence; the history keeps every change and why. None ends one nothing reads."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from machine_allocator import THRESHOLDS as DEFAULTS
    if key not in DEFAULTS and value is not None:
        raise SystemExit(f"unknown threshold {key}; known: {', '.join(sorted(DEFAULTS))}")
    if len(evidence.split()) < 4:
        raise SystemExit("a threshold change needs its evidence: the measured finding that moves it")
    data = {}
    if os.path.exists(path):
        with open(path) as fh:
            data = json.load(fh)
    old = data.get("values", {}).get(key, DEFAULTS.get(key))
    data.setdefault("values", {})[key] = value
    if value is None:
        del data["values"][key]
    data.setdefault("history", []).append({"at": _now(), "key": key, "from": old, "to": value, "evidence": evidence})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import atomic_file
    atomic_file.write_text(path, json.dumps(data, indent=1))
    return data["history"][-1]


# A queue pick that found no machine, as machine_allocator.log_queued_placement writes it: four tenths of the file. The
# match is anchored through the top-level keys, so no label or nested value can look like one; any other shape is parsed.
EMPTY_PICK = re.compile(r'\{"t": "rebalance-decision", "at": "[^"]*", "decision_id": "[^"]*", "state": "queued", '
                        r'"event": "queue-pick", "label": "(?:[^"\\]|\\.)*", "to": null[,}]')


def _rows(path: str, cutoff: str = "", kinds: tuple = (), empty_picks: bool = True) -> list:
    """The log's rows from `cutoff` on. With `kinds`, only those `t` values: a line that holds none of the names is never
    parsed (a row's own `t` is always in its line). empty_picks=False leaves out the picks that found no machine."""
    names = [json.dumps(k) for k in kinds]
    rows = []
    if os.path.exists(path):
        with open(path) as fh:
            for line in fh:
                if names and not any(n in line for n in names) or not empty_picks and EMPTY_PICK.match(line):
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(r, dict) or kinds and r.get("t") not in kinds:
                    continue
                r["at"] = _iso_at(r.get("at", ""))
                if r["at"] >= cutoff:
                    rows.append(r)
    return rows


def handoff_median(path: str = LOG, minimum: int = 3):
    """The measured median handoff cost once `minimum` moves exist, else None (the allocator keeps its seed)."""
    costs = [float(r["handoff_s"]) for r in _rows(path, kinds=("move",))]
    return statistics.median(costs) if len(costs) >= minimum else None


def move_outcomes(rows: list) -> list:
    """(space, won) per finished move: won when handoff + actual beat the stay estimate it was moved on."""
    done = {r["space"]: r for r in rows if r.get("t") == "moved"}
    return [(r["space"], r["handoff_s"] + done[r["space"]]["actual_s"] < r["stay_s"])
            for r in rows if r.get("t") == "move" and r["space"] in done]


def summary(hours: float, path: str = LOG) -> dict:
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    per, rows = {}, _rows(path, cutoff)
    for r in rows:
        m = per.setdefault(str(r.get("machine") or "?"), {"working": 0, "idle": 0, "other": 0, "waits": []})
        if r.get("t") == "snap":
            key = r.get("status") if r.get("status") in ("working", "idle") else "other"
            m[key] += 1
        elif r.get("t") == "wait":
            m["waits"].append(float(r.get("seconds", 0)))
    out = {}
    for machine, m in sorted(per.items()):
        seen = m["working"] + m["idle"] + m["other"]
        out[machine] = {"samples": seen, "working_share": round(m["working"] / seen, 2) if seen else None,
                        "idle_share": round(m["idle"] / seen, 2) if seen else None, "waits": len(m["waits"]),
                        "median_wait_s": statistics.median(m["waits"]) if m["waits"] else None}
    outcomes = move_outcomes(rows)
    out["moves"] = {"finished": len(outcomes), "won": sum(1 for _, won in outcomes if won)}
    asked_for = [r for r in rows if r.get("t") == "permission-asked"]
    out["asked"] = {"dialogs": len(asked_for), "workers": sum(bool(r.get("worker")) for r in asked_for), "chats": len({r.get("sid") for r in asked_for})}
    out["belt"] = belt_metrics(rows)
    out["loadBalancing"] = lb_metrics(rows, cutoff, _now())
    return out


def main(argv: list) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot")
    w = sub.add_parser("wait")
    w.add_argument("--machine", required=True)
    w.add_argument("--space", required=True)
    w.add_argument("--seconds", type=float, required=True)
    w.add_argument("--reason", required=True)
    mv = sub.add_parser("move")
    mv.add_argument("--from", dest="source", required=True)
    mv.add_argument("--to", required=True)
    mv.add_argument("--space", required=True)
    mv.add_argument("--handoff-s", type=float, required=True)
    mv.add_argument("--stay-s", type=float, required=True)
    mv.add_argument("--move-s", type=float, required=True)
    done = sub.add_parser("moved")
    done.add_argument("--space", required=True)
    done.add_argument("--actual-s", type=float, required=True)
    dp = sub.add_parser("dispatch")
    for flag in ("--machine", "--space", "--kind"):
        dp.add_argument(flag, required=True)
    dp.add_argument("--queued-s", type=float, required=True)
    dp.add_argument("--moves", type=int, default=0)
    fn = sub.add_parser("finish")
    for flag in ("--machine", "--space", "--kind", "--outcome"):
        fn.add_argument(flag, required=True)
    fn.add_argument("--runtime-s", type=float, required=True)
    fn.add_argument("--moves", type=int, default=0)
    th = sub.add_parser("set-threshold")
    th.add_argument("--key", required=True)
    th.add_argument("--value", type=float, required=True)
    th.add_argument("--evidence", required=True)
    b = sub.add_parser("belt")
    b.add_argument("--item", required=True)
    b.add_argument("--event", required=True)
    b.add_argument("--priority", type=int, required=True)
    sub.add_parser("asked")
    r = sub.add_parser("room")
    r.add_argument("--minutes", type=int, default=60)
    r.add_argument("--json", action="store_true")
    s = sub.add_parser("summary")
    s.add_argument("--hours", type=float, default=24)
    a = ap.parse_args(argv)
    if a.cmd == "asked":
        try:
            asked(json.load(sys.stdin))
        except ValueError:
            pass  # a hook never fails its caller
    elif a.cmd == "snapshot":
        rows = snapshot()
        print(f"recorded {len(rows)} agent terminals")
    elif a.cmd == "move":
        print(json.dumps(move(a.source, a.to, a.space, a.handoff_s, a.stay_s, a.move_s)))
    elif a.cmd == "moved":
        print(json.dumps(moved(a.space, a.actual_s)))
    elif a.cmd == "dispatch":
        print(json.dumps(dispatch(a.machine, a.space, a.kind, a.queued_s, a.moves)))
    elif a.cmd == "finish":
        print(json.dumps(finish(a.machine, a.space, a.kind, a.runtime_s, a.outcome, a.moves)))
    elif a.cmd == "set-threshold":
        print(json.dumps(set_threshold(a.key, a.value, a.evidence)))
    elif a.cmd == "belt":
        print(json.dumps(belt(a.item, a.event, a.priority)))
    elif a.cmd == "wait":
        print(json.dumps(wait(a.machine, a.space, a.seconds, a.reason)))
    elif a.cmd == "room":
        got = room_report(a.minutes)
        each = got["each"] if a.json else got.pop("each")
        for minute in () if a.json else each:
            why = [*("no reading of " + m for m in minute["unread"]), *([f"{len(minute['row'])} queued"] if minute["row"] else []),
                   *(f"{kind} in the line of {m} beside {other}" for m, kind, other in minute["step"])]
            print(time.strftime("%H:%M", time.localtime(minute["at"])), "MISS" if missed(minute) else "    ",
                  ", ".join(f"{m} {state or 'unread'}{' +%d' % len(minute['line'][m]) if minute['line'].get(m) else ''}" for m, state in minute["state"].items()),
                  "| " + "; ".join(why) if why else "")
        print(json.dumps(got))
    else:
        result = summary(a.hours)
        moves = result.pop("moves")
        print(f"moves: {moves['finished']} finished, {moves['won']} saved time")
        dialogs = result.pop("asked")
        print(f"permission dialogs that waited for him: {dialogs['dialogs']} in {dialogs['chats']} chats, {dialogs['workers']} from workers")
        print("review belt: " + json.dumps(result.pop("belt")))
        print("load balancing: " + json.dumps(result.pop("loadBalancing")))
        for machine, m in result.items():
            print(f"{machine}: {m['samples']} samples, working {m['working_share']}, idle {m['idle_share']}, "
                  f"{m['waits']} waits, median {m['median_wait_s']} s")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
