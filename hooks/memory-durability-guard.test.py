#!/usr/bin/env python3
"""hooks/memory-durability-guard.py: denies a SITUATIONAL or ONE-OFF memory write, passes a PERMANENT one,
the index file, non-memory paths and a malformed payload."""
import json
import os
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "memory-durability-guard.py"
MEM = str(Path.home() / ".claude/projects/-Users-x-repo/memory")
FAILS = []


def run(payload):
    env = {**os.environ, "CLAUDE_HAIKU_JUDGE": "off"}
    p = subprocess.run([sys.executable, str(HOOK)], input=payload if isinstance(payload, str) else json.dumps(payload),
                       capture_output=True, text=True, env=env, timeout=30)
    return p.returncode, (json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else None)


def write(path, body):
    return {"tool_name": "Write", "tool_input": {"file_path": path, "content":
            f"---\nname: x\ndescription: {body}\nmetadata:\n  type: feedback\n---\n\n{body}\n"}}


quota = "use OpenAI credits for new tasks because Claude limits are closing in"
code, out = run(write(f"{MEM}/new-tasks-provider.md", quota))
if not (code == 0 and out and out["permissionDecision"] == "deny" and "SITUATIONAL" in out["permissionDecisionReason"]):
    FAILS.append(f"situational memory not denied: {out}")
code, out = run(write(f"{MEM}/link-prs.md", "always link every PR with its full URL"))
if out is not None:
    FAILS.append(f"permanent memory denied: {out}")
code, out = run({"tool_name": "Edit", "tool_input": {"file_path": f"{MEM}/x.md", "old_string": "a",
                                                     "new_string": "for this task, skip the screenshots"}})
if not (out and "ONE-OFF" in out["permissionDecisionReason"]):
    FAILS.append(f"one-off edit not denied: {out}")
for payload in (write(f"{MEM}/MEMORY.md", quota), write("/tmp/notes.md", quota), "not json",
                {"tool_name": "Read", "tool_input": {"file_path": f"{MEM}/x.md"}}):
    code, out = run(payload)
    if code != 0 or out is not None:
        FAILS.append(f"should pass: {str(payload)[:60]} -> {out}")

if FAILS:
    print("FAIL\n" + "\n".join(FAILS))
    sys.exit(1)
print("PASS memory-durability-guard")
