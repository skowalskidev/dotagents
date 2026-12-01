#!/usr/bin/env python3
"""Tests for bin/orchestrator_log.py: agent terminals are read per machine, waits are recorded, and the summary
shows idle and waiting machines side by side."""
import importlib.util
import json
import os
import sys
import tempfile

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
    moves = olog.summary(24, path)["moves"]
    check(moves == {"finished": 3, "won": 2}, f"moves {moves}")  # 300 + 2000 lost against a 1500 s stay

for f in failures:
    print("FAIL", f)
print(f"orchestrator_log: {'FAIL (%d)' % len(failures) if failures else 'PASS'}")
sys.exit(1 if failures else 0)
