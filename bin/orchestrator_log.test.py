#!/usr/bin/env python3
"""Tests for bin/orchestrator_log.py: agent terminals are read per machine, waits are recorded, and the summary
shows idle and waiting machines side by side."""
import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

spec = importlib.util.spec_from_file_location(
    "olog", os.path.join(os.path.dirname(os.path.abspath(__file__)), "orchestrator_log.py"))
olog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(olog)
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)


LS = {"spaces": [
    {"name": "Finish 12 + 34 (server)", "machine": "box", "tabs": [{"terminals": [
        {"terminal": "box/t6", "status": "working", "app": "claude-code"},
        {"terminal": "box/t7", "status": "idle", "app": "zsh"}]}]},
    {"name": "Config learning", "tabs": [{"terminals": [
        {"terminal": "t1", "status": "idle", "app": "claude-code"},
        {"terminal": "t2", "status": "working", "app": "codex"}]}]},
]}

got = olog.terminals(LS)
check(got == [("box", "Finish 12 + 34 (server)", "working"), ("local", "Config learning", "idle"),
              ("local", "Config learning", "working")], f"terminals read {got}")

with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "log.jsonl")
    check(len(olog.snapshot(path, LS)) == 3, "snapshot wrote the wrong number of rows")
    olog.wait("box", "Finish 12 + 34 (server)", 40, "every eligible machine busy", path)
    olog.wait("box", "Other", 80, "heavy slot busy", path)
    for bad in ((-1, "x"), (5, " ")):
        try:
            olog.wait("box", "s", bad[0], bad[1], path)
            failures.append(f"wait accepted {bad}")
        except SystemExit:
            pass
    s = olog.summary(24, path)
    check(s["box"]["working_share"] == 1.0 and s["box"]["waits"] == 2 and s["box"]["median_wait_s"] == 60,
          f"box summary {s.get('box')}")
    check(s["local"]["idle_share"] == 0.5 and s["local"]["waits"] == 0, f"local summary {s.get('local')}")

with tempfile.TemporaryDirectory() as d:
    # one metrics row per dispatch and per finish; a threshold moves only with its evidence, and keeps it
    log = os.path.join(d, "o.jsonl")
    olog.dispatch("box", "fix timer", "android", 42, path=log)
    olog.finish("box", "fix timer", "android", 1800, "done", moves=1, path=log)
    rows = [json.loads(x) for x in open(log)]
    check([r["t"] for r in rows] == ["dispatch", "finish"] and rows[1]["moves"] == 1 and rows[0]["queued_s"] == 42,
          f"metrics rows {rows}")
    th = os.path.join(d, "th.json")
    try:
        olog.set_threshold("split_min_slice_s", 600, "short", path=th)
        check(False, "a threshold changed without evidence")
    except SystemExit:
        pass
    rec = olog.set_threshold("split_min_slice_s", 600, "12 split runs of 10-15 min slices finished 30% faster", path=th)
    data = json.load(open(th))
    check(data["values"]["split_min_slice_s"] == 600 and data["history"][-1]["evidence"].startswith("12 split")
          and rec["from"] == 900, f"threshold record {data}")

with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "log.jsonl")
    check(olog.handoff_median(path) is None, "a median came from no moves")
    for i, (cost, actual) in enumerate(((200, 600), (300, 2000), (400, 700))):
        olog.move("mac", "box", f"task{i}", cost, 1500, cost + 500, path)
        olog.moved(f"task{i}", actual, path)
    check(olog.handoff_median(path) == 300, f"handoff median {olog.handoff_median(path)}")
    kinds = lambda **kw: [r.get("t") for r in olog._rows(path, **kw)]
    empty = {"t": "rebalance-decision", "at": "x", "decision_id": "a1", "state": "queued", "event": "queue-pick",
             "label": 'he said \\ "to": null, "x', "to": None}
    olog._append([{"values": {"t": "move"}, "t": "observation-event", "at": "x"}, {"t": "queue-check-head", "at": "x"},
                  {"t": "queue-report", "at": "x"}, empty, dict(empty, to="box", task={"to": None}),
                  dict(empty, to="box", label='"to": null')], path)
    want = ("queue-report", "rebalance-decision")
    check(len(kinds()) == 12, f"a plain read leaves rows out: {kinds()}")
    check(kinds(kinds=want) == [k for k in kinds() if k in want], f"a read by kind: {kinds(kinds=want)}")
    check([r.get("to") for r in olog._rows(path, kinds=want, empty_picks=False)] == [None, "box", "box"],
          "only a pick that found no machine is left out, whatever its label says")
    check(olog.handoff_median(path) == 300, "the median read a row that only names a move")
    reads = []
    with mock.patch.object(olog, "open", side_effect=lambda *a, **k: reads.append(a) or open(*a, **k), create=True):
        moves = olog.summary(24, path)["moves"]
    check(len(reads) == 1, f"one summary read the log {len(reads)} times")
    check(moves == {"finished": 3, "won": 2}, f"moves {moves}")  # 300 + 2000 lost against a 1500 s stay

with tempfile.TemporaryDirectory() as d:
    rows = [{"t": "belt", "at": at, "item": i, "event": e, "priority": p} for at, i, e, p in [
        ("2026-12-03T10:00:00Z", "a", "ready", 1), ("2026-12-03T10:00:00Z", "b", "ready", 2),
        ("2026-12-03T10:00:00Z", "c", "ready", 3), ("2026-12-03T10:01:00Z", "a", "served", 1),
        ("2026-12-03T10:10:00Z", "a", "finished", 1), ("2026-12-03T10:10:00Z", "b", "served", 2),
        ("2026-12-03T10:20:00Z", "b", "finished", 2), ("2026-12-03T10:15:00Z", "a", "ready", 1),
        ("2026-12-03T10:20:30Z", "a", "served", 1), ("2026-12-03T10:25:00Z", "a", "finished", 1),
        ("2026-12-03T11:00:00Z", "a", "merged", 1), ("2026-12-03T10:25:00Z", "c", "served", 3),
        ("2026-12-03T10:30:00Z", "c", "finished", 3), ("2026-12-03T13:00:00Z", "c", "merged", 3)]]
    m = olog.belt_metrics(rows)
    # the fixed top item 'a' re-entered at priority 1 and was served before 'c' (priority 3): no inversion
    check(m["priorityInversions"] == 0 and m["idleWaitSMedian"] == 0.0 and m["idleWaitSMax"] == 30.0,
          f"belt order and idle wait {m}")
    check(m["leadHoursTopMedian"] == 1.0 and m["leadHoursRestMedian"] == 3.0, f"belt lead times {m}")
    swapped = rows[:3] + [{"t": "belt", "at": "2026-12-03T10:01:00Z", "item": "c", "event": "served", "priority": 3}]
    check(olog.belt_metrics(swapped)["priorityInversions"] == 1, "a lower item served ahead of a ready higher one was not counted")

# Load-balancing SLIs (KPIS.md § Units), replaying 2026-12-09: the box idle while five tasks sat parked for hours,
# the Mac overloaded with no idle CPU, and a live fix acknowledged after 68 minutes.
cap = lambda at, m, free, over, parked: {"t": "cap", "at": at, "machine": m, "free": free, "over": over, "parked": parked}  # noqa: E731
rows = [cap("2026-12-09T09:00:00Z", "box", True, False, 5), cap("2026-12-09T12:00:00Z", "box", True, False, 5),
        cap("2026-12-09T12:10:00Z", "box", False, False, 4),
        cap("2026-12-09T09:00:00Z", "mac", False, True, 5), cap("2026-12-09T09:30:00Z", "mac", False, True, 5),
        cap("2026-12-09T09:40:00Z", "mac", False, False, 5),
        {"t": "live", "at": "2026-12-09T14:00:00Z", "label": "fix", "to": "box/t62", "queued_s": 4080, "outcome": "acked"},
        {"t": "live", "at": "2026-12-09T15:00:00Z", "label": "fix2", "to": "orchestrator", "queued_s": 0, "outcome": "self"}]
lb = olog.lb_metrics(rows)
check(lb["idleWhileParkedMin"] == 180.0, f"idle while parked {lb}")
check(lb["overloadMin"] == 30.0, f"overload minutes {lb}")
held = olog.lb_metrics([dict(r, waiting=0) for r in rows if r["t"] == "cap"])
check(held["idleWhileParkedMin"] == 0.0, f"rows held for another reason than room are no idle capacity {held}")
for first, second in ((0, 2), (2, 0)):   # both reads must say that work waited
    half = olog.lb_metrics([dict(cap("2026-12-09T09:00:00Z", "box", True, False, 5), waiting=first),
                            dict(cap("2026-12-09T09:30:00Z", "box", True, False, 5), waiting=second)])
    check(half["idleWhileParkedMin"] == 0.0, f"one read alone proves no wait {first} {second} {half}")
check(lb["liveQueuedSMax"] == 4080 and lb["liveOverAck"] == 1 and lb["liveItems"] == 2, f"live queued {lb}")
check(not lb["slo"]["liveQueuedSMax"]["met"] and not lb["slo"]["idleWhileParkedMin"]["met"]
      and not lb["slo"]["overloadMin"]["met"], f"every miss fails its SLO {lb['slo']}")
window = olog.lb_metrics(rows, "2026-12-09T14:30:00Z", "2026-12-09T23:00:00Z")
check(window["liveQueuedSMax"] == 0 and window["idleWhileParkedMin"] == 0.0 and window["slo"]["liveQueuedSMax"]["met"],
      f"a session window counts only its own rows {window}")
check(window["capReads"] == 0 and window["slo"]["idleWhileParkedMin"]["met"] is None
      and window["slo"]["overloadMin"]["met"] is None,
      f"a window with no capacity reads reports no data, never a met SLO {window['slo']}")
empty = olog.lb_metrics([])
check(all(empty["slo"][k]["met"] is None for k in ("idleWhileParkedMin", "overloadMin")),
      f"an absent log is no data (2026-12-10: 80 launches, no log, every SLO read met) {empty['slo']}")

# A row whose `at` is an epoch float (a writer that logged time.time(), 2026-12-17 docker-firewall) never crashes a
# cutoff read: work_queue.py check --apply died with "'>=' not supported between 'float' and 'str'".
def test_a_row_without_a_machine_never_crashes_the_report():
    # 22 Dec 2026: 73 queue rows carried "machine": null, and sorting None beside names ended every --hours 24 report.
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "log.jsonl")
        with open(path, "w") as fh:
            for machine in (None, "box"):
                fh.write(json.dumps({"t": "wait", "at": olog._now(), "machine": machine, "seconds": 3}) + "\n")
        s = olog.summary(24, path)
        assert s["box"]["waits"] == 1 and s["?"]["waits"] == 1, s


def test_float_at_rows_never_crash_readers():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "log.jsonl")
        with open(path, "w") as fh:
            fh.write(json.dumps({"t": "docker-firewall", "at": 1797539747.240331}) + "\n")
            fh.write(json.dumps({"t": "status-links-observed", "epoch": 1.0}) + "\n")
            fh.write(json.dumps({"t": "odd", "at": None}) + "\n")
            fh.write(json.dumps(["not", "a", "row"]) + "\n")
            fh.write(json.dumps({"t": "snap", "at": "2026-12-20T10:00:00Z", "machine": "m", "status": "idle"}) + "\n")
        try:
            got = olog._rows(path, "2026-01-01T00:00:00Z")
            check([r["t"] for r in got] == ["docker-firewall", "snap"], f"float-at row kept, others dropped {got}")
            check(got[0]["at"] == "2026-12-17T20:35:47Z", f"float at normalised to ISO-Z {got[0]['at']}")
            olog.summary(24 * 365 * 10, path)
            cap = {"t": "cap", "machine": "m", "free": True, "over": False, "parked": 1}
            lb = olog.lb_metrics([dict(cap, at=1797539747.0), dict(cap, at="2026-12-17T21:35:47Z")], "2026-01-01T00:00:00Z")
            check(lb["capReads"] == 2 and lb["idleWhileParkedMin"] == 60.0, f"float and text cap rows read together {lb}")
        except TypeError as e:
            check(False, f"a float-at row crashed a reader: {e}")


def test_a_permission_dialog_leaves_one_row_without_the_command():
    with tempfile.TemporaryDirectory() as d:
        log = os.path.join(d, "log.jsonl")
        env = {**os.environ, "AGENT_ORCHESTRATOR_LOG": log, "AGENT_DELEGATED_WORKER": "1"}
        tell = lambda text: subprocess.run([sys.executable, olog.__file__, "asked"], input=text, text=True, capture_output=True, env=env)  # noqa: E731
        dialog = {"hook_event_name": "Notification", "notification_type": "permission_prompt", "session_id": "s1",
                  "message": "Claude needs your permission to use Bash", "title": "rm -rf secret-place"}
        for text in (json.dumps(dialog), json.dumps({**dialog, "notification_type": "idle_prompt"}), "[]", "not json", ""):
            got = tell(text)
            check((got.returncode, got.stdout, got.stderr) == (0, "", ""), f"the hook stays silent on {text[:30]!r}: {got.stderr[-200:]}")
        kept = open(log).read()
        rows = [json.loads(line) for line in kept.splitlines()]
        check([(r["t"], r["sid"], r["tool"], r["worker"]) for r in rows] == [("permission-asked", "s1", "Bash", True)], f"one row {rows}")
        check("secret-place" not in kept, "the command is not kept")
        check(olog.summary(1, log)["asked"] == {"dialogs": 1, "workers": 1, "chats": 1}, "the summary counts it")


def test_an_append_never_runs_into_a_half_written_line():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "log.jsonl")
        olog._append([{"t": "a"}, {"t": "b"}], path)
        with open(path, "a") as fh:
            fh.write('{"t": "to')
        olog._append([{"t": "c"}], path)
        olog._append([{"t": "d"}], path)
        with open(path) as fh:
            got = fh.read()
        check(got == '{"t": "a"}\n{"t": "b"}\n{"t": "to\n{"t": "c"}\n{"t": "d"}\n', f"torn line closed before the next row {got!r}")


def test_a_row_another_writer_is_still_writing_gets_no_empty_line_and_is_not_cut_in_two():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "log.jsonl")
        olog._append([{"t": "a"}], path)
        with open(path, "ab", buffering=0) as slow:  # half through its row, as Linux shows a write in progress
            fcntl.flock(slow, fcntl.LOCK_SH)
            slow.write(b'{"t": "sl')
            other = threading.Thread(target=olog._append, args=([{"t": "c"}], path))
            other.start()
            time.sleep(0.5)
            slow.write(b'ow"}\n')
        other.join(10)
        with open(path) as fh:
            got = fh.read()
        check(got == '{"t": "a"}\n{"t": "slow"}\n{"t": "c"}\n', f"a row written while another is on its way {got!r}")


def test_a_signal_that_cannot_be_written_never_reaches_its_caller():
    old = os.environ.get("AGENT_ORCHESTRATOR_LOG")
    with tempfile.TemporaryDirectory() as d:
        try:
            os.environ["AGENT_ORCHESTRATOR_LOG"] = os.path.join(d, "log.jsonl")
            olog.signal("probe", lost=0)
            with open(os.environ["AGENT_ORCHESTRATOR_LOG"]) as fh:
                row = json.loads(fh.read())
            check((row["t"], row["lost"]) == ("probe", 0) and row["epoch"] > 0, f"the row a check reads {row!r}")
            os.environ["AGENT_ORCHESTRATOR_LOG"] = os.path.join(d, "log.jsonl", "below-a-file")
            check(olog.signal("probe", lost=0) is None, "an unwritable log is swallowed")
            check(olog.signal("probe", lost={1}) is None, "a value JSON cannot hold is swallowed")
        finally:
            os.environ.pop("AGENT_ORCHESTRATOR_LOG")
            if old is not None:
                os.environ["AGENT_ORCHESTRATOR_LOG"] = old


def test_a_minute_is_missed_when_work_that_fits_stood_beside_room_or_nobody_looked():
    """Simon, 31 Dec 2026: the strongest first, each filled, and nobody can see whether it is so. `strong` and `next` are the first two."""
    until, reads = 6000.0, lambda *rows: [(until - 60 * back, state, ids) for back, state, ids in rows]  # noqa: E731
    machines = {"strong": reads((10.5, "room", ["a", "b"]), (8.5, "room", ["b"]), (6.5, "full", []), (4.5, "full", []), (2.5, "full", [])),
                "next": reads((10.5, "full", []), (8.5, "full", []), (6.5, "full", []), (4.5, "room", ["c"]), (2.5, "room", [])),
                "small": reads((10.5, "full", []), (8.5, "full", []), (6.5, "room", ["b"]), (4.5, "asleep", []), (2.5, "full", []))}
    line = {"strong": [["unit-test", until - 60 * 4.2, until - 60 * 2.8], ["simulator", until - 600, until]], "next": [], "small": None}
    each = olog.room_minutes(machines, line, ["strong", "next", "small"], until, 10)
    check([m["row"] for m in each] == [["b"], ["b"]] + [[]] * 8, f"one reading alone proves no wait, and the third machine is no miss {each}")
    check([m["step"] for m in each] == [[]] * 6 + [[["strong", "unit-test", "next"]]] * 2 + [[]] * 2, f"a step beside room {each}")
    check([m["unread"] for m in each] == [[]] * 10, f"every reading is younger than three minutes {each}")
    check([olog.missed(m) for m in each] == [True, True, False, False, False, False, True, True, False, False], f"{each}")
    late = olog.room_minutes({"strong": machines["strong"][:1], "next": machines["next"]}, {}, ["strong", "next"], until, 10)
    check([m["unread"] for m in late] == [[]] * 3 + [["strong"]] * 7 and olog.missed(late[-1]), f"no reading is a miss, never a good minute {late}")
    own = olog.room_minutes(machines, dict(line, next=[["build", 0, until]]), ["strong", "next", "small"], until, 10)
    check(not any(m["step"] for m in own if m["state"]["next"] == "room" and m["state"]["small"] != "room"), f"a machine with a line of its own has no room for another's {own}")


def test_the_newest_rows_are_read_from_the_end_of_the_log():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "log.jsonl")
        with open(path, "w") as fh:
            for hour in range(24):
                fh.write(json.dumps({"t": "placement", "at": "2026-12-31T%02d:00:00Z" % hour, "text": "x" * (2 << 20)}) + "\n")
        got = olog._newest(path, "2026-12-31T05:30:00Z", ("placement",))
        check([r["at"][11:13] for r in got] == ["%02d" % h for h in range(6, 24)], f"{[r['at'] for r in got]}")
        check(len(olog._newest(path, "2026-12-30", ("placement",))) == 24, "all of it when the time lies before its first row")


test_a_minute_is_missed_when_work_that_fits_stood_beside_room_or_nobody_looked()
test_the_newest_rows_are_read_from_the_end_of_the_log()
test_a_signal_that_cannot_be_written_never_reaches_its_caller()
test_a_permission_dialog_leaves_one_row_without_the_command()
test_an_append_never_runs_into_a_half_written_line()
test_a_row_another_writer_is_still_writing_gets_no_empty_line_and_is_not_cut_in_two()
test_float_at_rows_never_crash_readers()
test_a_row_without_a_machine_never_crashes_the_report()

for f in failures:
    print("FAIL", f)
print(f"orchestrator_log: {'FAIL (%d)' % len(failures) if failures else 'PASS'}")
sys.exit(1 if failures else 0)
