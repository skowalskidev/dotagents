#!/usr/bin/env python3
"""Both directions for hooks/foreground-wait-guard.py: an orchestrator's foreground long wait is denied,
the same call in the background passes, and a worker, a subagent or an unmarked session is unaffected."""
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


def check(cond, msg):
    if not cond:
        FAILS.append(msg)


with tempfile.TemporaryDirectory() as state:
    # Before any mark, nothing is an orchestrator.
    check(run(bash("hc wait t1"), state) == "allow", "unmarked session must pass")

    # The role's slash command marks the session; a mention mid-sentence does not.
    run({"hook_event_name": "UserPromptSubmit", "session_id": "other",
         "prompt": f"what does {SKILL} do?"}, state)
    check(run(bash("hc wait t1", session="other"), state) == "allow", "a mention must not mark a session")
    run({"hook_event_name": "UserPromptSubmit", "session_id": "orch", "prompt": f"/sk:{SKILL} take over"}, state)

    denied = [
        "gh pr checks 42 --watch --interval 90",
        "hc wait --children any",
        "cd /repo && hc wait t3",
        "python3 ~/.agents/bin/wait_beacon.py run --what 'CI on #12' -- gh pr checks 12",
        "python3 ~/.agents/bin/pr-ci-wait.py --pr 42",
        "python3 ~/.agents/bin/local-capacity.py run --owner s -- make test",
        "python3 ~/.agents/bin/config-land-check.py",
        "/usr/bin/python3 hooks/config-contract.test.py",
        "deno task test",
        "npm run build",
        "pnpm test",
        "npx playwright test e2e/a.spec.ts",
        "xcodebuild -scheme App build",
        "xcodebuild",
        "xcodebuild -version && xcodebuild -scheme App build",
        "xcodebuild -versionless build",
        "sleep 30",
        "sleep 2m && gh pr view 1",
        "until gh pr view 1 --json state | grep MERGED; do sleep 5; done",
        "bash -c 'hc wait t9'",
        "npx tsc --watch",
    ]
    for cmd in denied:
        check(run(bash(cmd), state) == "deny", f"foreground orchestrator call must deny: {cmd}")
        check(run(bash(cmd, background=True), state) == "allow", f"background call must pass: {cmd}")
    check(run(bash("git status", timeout=600000), state) == "deny", "a foreground timeout over 60000 must deny")
    check(run(bash("git status", timeout=600000, background=True), state) == "allow",
          "a background call with a long timeout must pass")

    allowed = [
        "git status",
        "gh pr view 42 --json state",
        "gh run view 123 --log | grep error",
        "python3 ~/.agents/bin/pr-ci-wait.py --pr 42 --once",
        "/usr/bin/python3 hooks/config-contract.test.py --only some-criterion",
        "sleep 5",
        'grep -n "gh run watch" skills/x/SKILL.md',
        "git commit -F msg.txt",
        "hc read t3",
        "xcodebuild -version",
        "xcodebuild -showsdks | grep iphoneos; xcodebuild -help",
    ]
    for cmd in allowed:
        check(run(bash(cmd, timeout=30000), state) == "allow", f"short orchestrator call must pass: {cmd}")

    # A wait named in a text that is only written is no wait; the same text on its way into a shell is one.
    for cmd in ("cat >> notes.md <<'E'\n- then\nhc wait t9\nE", "cat > /x/build.sh <<'E'\nnpm run build\nE\nwc -l /x/build.sh",
                "python3 - <<'E'\ntext = \"\"\"\nsleep 300\n\"\"\"\nE", "tee notes.md <<'E'\ngh run watch 1\nE"):
        check(run(bash(cmd, timeout=30000), state) == "allow", f"a wait only named in a written text must pass: {cmd!r}")
    for cmd in ("cat > /x/build.sh <<'E'\nnpm run build\nE\nbash /x/build.sh", "bash <<'E'\nsleep 300\nE", "ssh box <<'E'\nsleep 300\nE",
                "cat <<'E' | sh\nsleep 300\nE", "cat > notes.md <<E\n$(sleep 300)\nE", "cat > n.md <<'E'\nx\nE\nsleep 300",
                "hc exec -i --on box -- sh -s <<'E'\nsleep 300\nE", "cat > r.sh <<'E'\nsleep 300\nE\nchmod +x r.sh; ./r.sh",
                "cat > r.sh <<'E'\nsleep 300\nE\ncat r.sh | sh"):
        check(run(bash(cmd, timeout=30000), state) == "deny", f"a wait that runs must still be refused: {cmd!r}")

    # Workers and subagents are unaffected, even on the orchestrator's session id.
    check(run(bash("hc wait t1"), state, AGENT_DELEGATED_WORKER="1") == "allow", "delegated worker must pass")
    check(run(bash("hc wait t1", agent_id="a1", agent_type="general-purpose"), state) == "allow",
          "an Agent-tool subagent must pass")
    check(run(bash("hc wait t1", session="worker-session"), state) == "allow", "a worker session must pass")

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
    check(run(bash("hc wait t1", session="via-skill"), state) == "deny", "a Skill load must mark the session")
    check(run(bash("hc wait t1", session="fresh"), state, AGENT_ROLE="orchestrator") == "deny",
          "AGENT_ROLE=orchestrator must mark the session")
    check(run(bash("hc wait t1"), state, AGENT_ROLE="worker") == "allow", "AGENT_ROLE=worker must pass")
    run({"hook_event_name": "PostToolUse", "tool_name": "Skill", "session_id": "sub",
         "agent_id": "a2", "tool_input": {"skill": f"sk:{SKILL}"}}, state)
    check(run(bash("hc wait t1", session="sub"), state) == "allow", "a subagent loading the skill must not mark")

    # Fails open on malformed input.
    p = subprocess.run([sys.executable, str(HOOK)], input="not json", text=True, capture_output=True)
    check(p.returncode == 0 and not p.stdout.strip(), "malformed input must fail open")

if FAILS:
    print("\n".join(FAILS))
    sys.exit(1)
print("foreground-wait-guard: all cases pass")
