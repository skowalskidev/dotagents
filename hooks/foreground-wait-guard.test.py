#!/usr/bin/env python3
"""hooks/foreground-wait-guard.py marks who holds the Orchestrator's role, refuses the GitHub watchers that empty the
shared request limit in every session, and refuses no other command, a long wait in the foreground included."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "foreground-wait-guard.py"
SKILL = json.loads((HOOK.parent.parent / "contracts" / "agent_roles.json").read_text())["roles"][0]["skill"]
FAILS = []


def run(payload, state, **env):
    base = {k: v for k, v in os.environ.items() if k not in ("AGENT_ROLE", "AGENT_DELEGATED_WORKER")}
    p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True,
                       env={**base, "AGENT_ROLE_STATE_DIR": state, **env}, timeout=20)
    if p.returncode:
        FAILS.append(f"exit {p.returncode}: {p.stderr[-300:]}")
    if not p.stdout.strip():
        return "allow"
    return json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"]


def bash(command, session="orch", background=False, timeout=None, **extra):
    tool_input = {"command": command}
    if background:
        tool_input["run_in_background"] = True
    if timeout is not None:
        tool_input["timeout"] = timeout
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": session,
            "tool_input": tool_input, **extra}


def holds(state, session="orch", **extra):
    """Whether the guard reads this session as the Orchestrator's, asked the way bin/quota_resume.py asks."""
    spec = importlib.util.spec_from_file_location("_fwg", HOOK)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    guard.STATE = Path(state)
    return guard.is_orchestrator({"session_id": session, **extra})


def check(cond, msg):
    if not cond:
        FAILS.append(msg)


with tempfile.TemporaryDirectory() as state:
    for name in ("AGENT_ROLE", "AGENT_DELEGATED_WORKER"):
        os.environ.pop(name, None)
    # The role's slash command marks the session; a mention mid-sentence does not.
    check(not holds(state), "an unmarked session is no orchestrator")
    run({"hook_event_name": "UserPromptSubmit", "session_id": "other", "prompt": f"what does {SKILL} do?"}, state)
    check(not holds(state, "other"), "a mention must not mark a session")
    run({"hook_event_name": "UserPromptSubmit", "session_id": "orch", "prompt": f"/sk:{SKILL} take over"}, state)
    check(holds(state), "the role's command must mark the session")
    check(not holds(state, agent_id="a1", agent_type="general-purpose"), "an Agent-tool subagent is never the orchestrator")

    # No wait is refused any more, in the Orchestrator's own session either.
    for cmd in ("hc wait t1", "npm run build", "sleep 300", "python3 ~/.agents/bin/pr-ci-wait.py --pr 42",
                "until gh pr view 1 --json state | grep MERGED; do sleep 5; done"):
        check(run(bash(cmd, timeout=600000), state) == "allow", f"a wait must pass: {cmd}")

    # A watcher that empties the account's shared GitHub limit is refused for everyone, in the background too.
    for cmd in ("gh run watch 1", "gh run watch 1 --interval 90 --exit-status", "cd /repo && timeout 600 gh run watch 9", "bash -c 'gh run watch 9'",
                "gh pr checks 42 --watch", "gh pr checks 42 --watch -i 10", "gh pr checks --watch --interval=30 42",
                "gh pr checks 1 --watch -i 90; gh pr checks 2 --watch", "gh pr checks 1 --watch; gh pr checks 2 --watch -i 90",
                "bash <<'E'\ngh run watch 1\nE"):
        for call in (dict(), dict(background=True), dict(session="worker-session"), dict(agent_id="a1", background=True)):
            check(run(bash(cmd, **call), state) == "deny", f"a costly watcher must be refused: {cmd} {call}")
        check(run(bash(cmd, background=True), state, AGENT_DELEGATED_WORKER="1") == "deny", f"a worker's watcher costs the same: {cmd}")
    for cmd in ("gh pr checks 42 --watch -i 90", "gh pr checks 42 --interval=60 --watch", "gh pr checks 42", "gh run view 1", "gh run list",
                "python3 ~/.agents/bin/pr-ci-wait.py --repo o/n --any run:1 merge:2", "echo 'no gh run watch here'", "git log --grep 'gh run watch'"):
        check(run(bash(cmd, background=True), state) == "allow", f"must pass in the background: {cmd}")

    # A Skill call marks the session; the env role marks or unmarks it.
    run({"hook_event_name": "PostToolUse", "tool_name": "Skill", "session_id": "via-skill",
         "tool_input": {"skill": f"sk:{SKILL}"}}, state)
    check(holds(state, "via-skill"), "a Skill load must mark the session")
    run({"hook_event_name": "PostToolUse", "tool_name": "Skill", "session_id": "sub",
         "agent_id": "a2", "tool_input": {"skill": f"sk:{SKILL}"}}, state)
    check(not holds(state, "sub"), "a subagent loading the skill must not mark")
    os.environ["AGENT_ROLE"] = "orchestrator"
    check(holds(state, "fresh"), "AGENT_ROLE=orchestrator must mark the session")
    os.environ["AGENT_ROLE"] = "worker"
    check(not holds(state), "AGENT_ROLE=worker must unmark it")

    # Fails open on malformed input.
    p = subprocess.run([sys.executable, str(HOOK)], input="not json", text=True, capture_output=True)
    check(p.returncode == 0 and not p.stdout.strip(), "malformed input must fail open")

if FAILS:
    print("\n".join(FAILS))
    sys.exit(1)
print("foreground-wait-guard: all cases pass")
