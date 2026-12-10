#!/usr/bin/env python3
"""
Both directions for hooks/detached-job-guard.py: it denies a Bash call that detaches a job the harness
cannot track (`&`, nohup, disown, setsid, a backgrounded subshell, at any nesting), and stays silent on
`&&`, redirects, quoted or heredoc text, `a & b & wait` and the sanctioned detached launcher.

Drives the hook the way the harness does (a tool_use JSON payload on stdin). Nothing is run.
"""

import json
import subprocess
import sys
from pathlib import Path

GUARD = Path(__file__).parent / "detached-job-guard.py"

MUST_FIRE = [
    ("the incident: a backgrounded subshell", "( ~/.agents/bin/native-slot.sh run --for ui -- make install &)"),
    ("a trailing &", "flutter test > /tmp/t.log 2>&1 &"),
    ("a mid-chain &", "cd /w && npm run dev & sleep 2; curl localhost:3000"),
    ("nohup", "nohup ./server > log 2>&1"),
    ("nohup behind sudo", "sudo nohup ./server"),
    ("disown", "./job.sh & disown"),
    ("setsid", "setsid ./job.sh"),
    ("inside bash -c", "bash -c 'sleep 60 &'"),
    ("inside a command substitution", "pid=$(./job.sh > log 2>&1 & echo $!)"),
]
MUST_PASS = [
    ("&& chain", "git fetch && git status"),
    ("redirects", "npm test 2>&1 | tee /tmp/t.log; ls &>/dev/null; echo hi >&2"),
    ("quoted &", "echo 'a & b' \"c & d\""),
    ("heredoc body", "cat > /tmp/x.sh <<'EOF'\n./server &\nEOF"),
    ("parallel then wait", "./a.sh & ./b.sh & wait"),
    ("the detached launcher", "python3 -c 'import subprocess,sys; print(subprocess.Popen(sys.argv[2:], "
     "start_new_session=True).pid)' /tmp/log ./long.sh"),
    ("text naming nohup", "grep -n nohup bin/test-browser.sh"),
    ("plain command", "flutter test --timeout 60s 2>&1 | tee /tmp/t.log"),
]
# run_in_background: true calls. The incidents first (2026-12-10, still sleeping 48 h after their agents ended).
LOOP_FIRE = [
    ("the incident: a self-matching pgrep -f wait",
     'until ! pgrep -f "local-capacity.py run --owner poi-2379" >/dev/null; do sleep 3; done; tail -5 /tmp/v.txt'),
    ("the incident: a done-file that never came", 'S=/tmp/s; until [ -f $S/run.out ] && grep -q finished $S/run.out; '
     'do sleep 5; done; tail -3 $S/run.out'),
    ("a while loop on a log", "while ! grep -q passed /tmp/t.log; do sleep 10; done"),
    ("a loop inside bash -c", "bash -c 'until curl -sf localhost:3000; do sleep 2; done'"),
    ("pgrep -f even under timeout", 'timeout 600 bash -c \'while pgrep -f "vitest run" >/dev/null; do sleep 5; done\''),
]
LOOP_PASS = [
    ("wrapped in timeout", "timeout 30m bash -c 'until grep -q passed /tmp/t.log; do sleep 10; done' || echo TIMEOUT"),
    ("a SECONDS deadline", "until grep -q passed /tmp/t.log || [ $SECONDS -gt 1800 ]; do sleep 10; done"),
    ("a counter", "i=0; until curl -sf localhost:3000 || [ $i -ge 60 ]; do i=$((i+1)); sleep 2; done"),
    ("a kill -0 wait on an owned pid, bounded", "end=$(( $(date +%s) + 900 )); while kill -0 4242 && "
     "[ $(date +%s) -lt $end ]; do sleep 5; done"),
    ("no loop", "npx vitest run 2>&1 | tee /tmp/t.log"),
    ("a loop in a heredoc python reads", "python3 - <<'EOF'\nwhile True:\n    time.sleep(1)\nEOF"),
]


def run(command, tool="Bash", background=False):
    tool_input = {"command": command}
    if background:
        tool_input["run_in_background"] = True
    payload = json.dumps({"tool_name": tool, "tool_input": tool_input})
    out = subprocess.run([sys.executable, str(GUARD)], input=payload, capture_output=True, text=True).stdout
    return json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"] if out.strip() else None


def main() -> int:
    failures = []
    for label, command in MUST_FIRE:
        why = run(command)
        if not why or "run_in_background: true" not in why:
            failures.append(f"MUST FIRE: {label}: {command!r} -> {why!r}")
    for label, command in MUST_PASS:
        why = run(command)
        if why:
            failures.append(f"MUST PASS: {label}: {command!r} -> {why}")
    for label, command in LOOP_FIRE:
        why = run(command, background=True)
        if not why or "Waiting on a background job" not in why:
            failures.append(f"LOOP MUST FIRE: {label}: {command!r} -> {why!r}")
    for label, command in LOOP_PASS:
        why = run(command, background=True)
        if why:
            failures.append(f"LOOP MUST PASS: {label}: {command!r} -> {why}")
    if run(LOOP_FIRE[0][1]):
        failures.append("a foreground loop (the harness timeout bounds it) was judged")
    if run("sleep 5 &", tool="Read"):
        failures.append("a non-Bash tool was judged")
    bad = subprocess.run([sys.executable, str(GUARD)], input="not json", capture_output=True, text=True)
    if bad.returncode != 0 or bad.stdout.strip():
        failures.append("malformed payload must fail open")
    for line in failures:
        print(line)
    total = len(MUST_FIRE) + len(MUST_PASS) + len(LOOP_FIRE) + len(LOOP_PASS) + 3
    print(f"detached-job-guard: {total - len(failures)} passed, {len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
