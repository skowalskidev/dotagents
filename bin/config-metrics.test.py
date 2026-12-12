#!/usr/bin/env python3
"""Tests for config-metrics.py: the scorer derived from the local event log (bin/config_events.py).

Stdlib only, no network. collect() extracts the fixture into a throwaway event log (CONFIG_EVENTS_HOME), then
derives every count from it. A small fixture transcript holds one Skill call, one reference Read, one
bin/ script run through Bash that errors, and one hook denial worded the way
hooks/secret-echo-guard.py words it. The checks prove:
  - the Skill call counts as a use of that skill, by folder name,
  - the reference Read and the bin/ mention count as uses, and the error lands on the bin part,
  - the denial is attributed to secret-echo-guard.py from its own message text, with its reason,
  - a denial whose text no hook contains goes to the unattributed bucket, not to a part,
  - score() and the CLI print a scoreboard and the per-guard reasons from that fixture.

Run:  /usr/bin/python3 ~/.agents/bin/config-metrics.test.py
"""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "config-metrics.py")
_STATE = tempfile.TemporaryDirectory()  # the event log under test, never the real state/config-events
os.environ["CONFIG_EVENTS_HOME"] = _STATE.name
_spec = importlib.util.spec_from_file_location("config_metrics", SRC)
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)

_fails: list = []
_checks = 0


def check(cond: bool, msg: str) -> None:
    global _checks
    _checks += 1
    if not cond:
        _fails.append(msg)


SKILL = "agent-config-metrics-self-analysis"
DENY = ("PreToolUse:Bash hook error: Blocked: `ps with command arguments` can print a credential value "
        "into the transcript. rules/security.md: never surface a secret value.")
RETIRED = "PreToolUse:Bash hook error: Blocked: a message no hook in this repo has ever written."


def rec(ts, role, blocks):
    return {"type": role, "timestamp": ts, "message": {"role": role, "content": blocks}}


def fixture(root: str) -> str:
    proj = os.path.join(root, "-Users-x-proj")
    os.makedirs(proj)
    path = os.path.join(proj, "s1.jsonl")
    lines = [
        rec("2026-12-01T10:00:00Z", "user", [{"type": "text", "text": "run config metrics"}]),
        rec("2026-12-01T10:00:01Z", "assistant", [{"type": "tool_use", "id": "t1", "name": "Skill",
                                                  "input": {"skill": "sk:" + SKILL}}]),
        rec("2026-12-01T10:00:02Z", "assistant", [{"type": "tool_use", "id": "t2", "name": "Read",
                                                  "input": {"file_path": "/Users/x/.agents/references/research.md"}}]),
        rec("2026-12-01T10:00:03Z", "assistant", [{"type": "tool_use", "id": "t3", "name": "Bash",
                                                  "input": {"command": "python3 ~/.agents/bin/kpi.py --days 1"}}]),
        rec("2026-12-01T10:00:04Z", "user", [{"type": "tool_result", "tool_use_id": "t3", "is_error": True,
                                             "content": "Traceback: boom"}]),
        rec("2026-12-01T10:00:05Z", "assistant", [{"type": "tool_use", "id": "t4", "name": "Bash",
                                                  "input": {"command": "ps -eo pid,command"}}]),
        rec("2026-12-01T10:00:06Z", "user", [{"type": "tool_result", "tool_use_id": "t4", "is_error": True,
                                             "content": [{"type": "text", "text": DENY}]}]),
        rec("2026-12-01T10:00:07Z", "assistant", [{"type": "tool_use", "id": "t5", "name": "Bash",
                                                  "input": {"command": "echo hi"}}]),
        rec("2026-12-01T10:00:08Z", "user", [{"type": "tool_result", "tool_use_id": "t5", "is_error": True,
                                             "content": RETIRED}]),
    ]
    with open(path, "w", encoding="utf-8") as fh:
        for r in lines:
            fh.write(json.dumps(r) + "\n")
        fh.write("not json\n")  # a bad line is skipped, never fatal
    return proj


with tempfile.TemporaryDirectory() as td:
    fixture(td)
    counts, reasons, n = m.collect(td, 0)
    check(n == 1, "one fixture transcript is read, got %d" % n)
    check(counts.get(SKILL, {}).get("uses") == 1, "the Skill call counts once under the skill folder name: %r" % counts.get(SKILL))
    check(counts.get("references/research.md", {}).get("uses") == 1, "the reference Read counts as a use")
    kpi = counts.get("bin/kpi.py", {})
    check(kpi.get("uses") == 1 and kpi.get("errs") == 1, "the bin/ run counts a use and its error: %r" % kpi)
    guard = counts.get("hooks/secret-echo-guard.py", {})
    check(guard.get("denials") == 1, "the deny is attributed to secret-echo-guard.py from its text: %r" % guard)
    check(guard.get("last") == "2026-12-01T10:00:06Z", "last carries the deny's timestamp")
    top = dict((g, t) for g, _, t in m.top_reasons(reasons))
    check(top.get("hooks/secret-echo-guard.py", [("", 0)])[0][0].startswith("Blocked: `ps with command arguments`"),
          "the guard's top reason is its own deny text: %r" % top.get("hooks/secret-echo-guard.py"))
    check(m.UNATTRIBUTED in top and m.UNATTRIBUTED not in counts,
          "a deny no hook wrote is unattributed and never scored as a part")
    check(sum(c.get("denials", 0) for c in counts.values()) == 1, "only the attributed deny is counted on a part")

    parts = ["skills/sk/skills/%s/SKILL.md" % SKILL, "hooks/secret-echo-guard.py", "references/foo.md"]
    rows = {r["part"]: r for r in m.score(parts, counts, {p: True for p in parts}, None)}
    check(rows[parts[0]]["uses"] == 1 and rows[parts[0]]["classification"] == "underused", "1 use -> underused")
    check(rows["hooks/secret-echo-guard.py"]["denials"] == 1, "a hook's denials are counted once, not doubled")
    check(rows["references/foo.md"]["classification"] == "instrumentation-gap",
          "reachable + zero usage -> instrumentation-gap, never dead")

    buf = io.StringIO()
    with redirect_stdout(buf):
        m.print_scoreboard(list(rows.values()), reasons, n, 0)
    out = buf.getvalue()
    check("hooks/secret-echo-guard.py" in out and "Hook denials" in out, "the scoreboard lists the guard and its reasons")

    html = os.path.join(td, "out", "dash.html")
    p = subprocess.run(["/usr/bin/python3", SRC, "--projects", td, "--days", "0", "--html", html],
                       capture_output=True, text=True, timeout=120)
    check(p.returncode == 0, "the CLI exits 0 under /usr/bin/python3: %s" % p.stderr[-400:])
    check("transcripts (all transcripts)" in p.stdout and SKILL in p.stdout,
          "the CLI prints a scoreboard from the fixture: %s" % p.stdout[:300])
    check(os.path.exists(html) and "Hook denials" in open(html, encoding="utf-8").read(),
          "--html writes the dashboard with the deny table")
    bad = subprocess.run(["/usr/bin/python3", SRC, "--days", "x"], capture_output=True, text=True, timeout=60)
    check(bad.returncode == 2, "a non-numeric --days is refused with exit 2")

src = open(SRC, encoding="utf-8").read()
for banned in ("firebase", "firestore", "outbox", "aggregates", "agents-log"):
    check(banned not in src.lower(), "config-metrics.py carries no cloud path: found %r" % banned)

if _fails:
    print("FAIL config-metrics.test.py:")
    for f in _fails:
        print("  -", f)
    sys.exit(1)
print("ok config-metrics.test.py — %d checks passed" % _checks)
