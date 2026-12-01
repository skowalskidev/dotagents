#!/usr/bin/env python3
"""Tests for bin/finish_line_ledger.py: every verdict-outcome pair classifies as held, wrong or open."""
import importlib.util
import io
import os
import sys
import tempfile
from contextlib import redirect_stdout

spec = importlib.util.spec_from_file_location(
    "fll", os.path.join(os.path.dirname(os.path.abspath(__file__)), "finish_line_ledger.py"))
fll = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fll)

failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)


H = "a" * 40
CASES = [  # verdict, facts, expected held
    ("MERGE", {"state": "MERGED", "head": H}, True),
    ("MERGE", {"state": "MERGED", "head": H, "reverted": True}, False),
    ("MERGE", {"state": "OPEN", "head": H}, False),
    ("CLOSE", {"state": "CLOSED", "head": H}, True),
    ("CLOSE", {"state": "OPEN", "head": H}, False),
    ("CLOSE", {"state": "MERGED", "head": H}, False),
    ("FLAG", {"state": "MERGED", "head": H}, False),
    ("FLAG", {"state": "MERGED", "head": "b" * 40}, True),
    ("FLAG", {"state": "CLOSED", "head": H}, True),
    ("FLAG", {"state": "OPEN", "head": H}, None),
    ("MERGE", {}, None),
]
for verdict, facts, want in CASES:
    _, held = fll.classify({"verdict": verdict, "head": H}, facts)
    check(held is want, f"{verdict} with {facts}: held={held}, want {want}")

with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "v.jsonl")
    fll.record("o/r", "#12", "merge", H, "green and still valid", path=path)
    rows = fll.read(path)
    check(rows and rows[0]["pr"] == "12" and rows[0]["verdict"] == "MERGE", f"record wrote {rows}")
    for bad in (("o/r", "1", "SHIP", H, "x"), ("o/r", "1", "MERGE", H, " ")):
        try:
            fll.record(*bad, path=path)
            failures.append(f"record accepted {bad}")
        except SystemExit:
            pass
    buf = io.StringIO()
    with redirect_stdout(buf):
        fll.outcomes(30, path=path, facts_for=lambda repo, pr: {"state": "MERGED", "head": H, "reverted": True})
    check("WRONG" in buf.getvalue() and "1 of 1 verdicts wrong" in buf.getvalue(), buf.getvalue())

for f in failures:
    print("FAIL", f)
print(f"{len(CASES) + 4 - len(failures)}/{len(CASES) + 4} passed")
sys.exit(1 if failures else 0)
