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


def run(command, tool="Bash"):
    payload = json.dumps({"tool_name": tool, "tool_input": {"command": command}})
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
    if run("sleep 5 &", tool="Read"):
        failures.append("a non-Bash tool was judged")
    bad = subprocess.run([sys.executable, str(GUARD)], input="not json", capture_output=True, text=True)
    if bad.returncode != 0 or bad.stdout.strip():
        failures.append("malformed payload must fail open")
    for line in failures:
        print(line)
    total = len(MUST_FIRE) + len(MUST_PASS) + 2
    print(f"detached-job-guard: {total - len(failures)} passed, {len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
