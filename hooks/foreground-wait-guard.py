#!/usr/bin/env python3
"""The orchestrator never blocks on a foreground wait.

Simon, 2026-12-10: "i hate when threads are slowed down and queued the whole puprose of the
orchestrator agent is to delegate to agnetss not be blocked". A foreground Bash call holds the turn, so
every message he types meanwhile sits as "Queued" until it returns: a `gh run watch` with a 600000 ms
timeout queued two of his messages for about 10 minutes. The harness already runs any Bash call with
`run_in_background: true` and re-invokes the session when it exits, so a wait never needs the foreground.

WHO: a session holding the orchestrator role (contracts/agent_roles.json; its skill is read from there).
  - UserPromptSubmit: a prompt line starting with the role's slash command marks the session.
  - PostToolUse Skill: a Skill call loading the role's skill marks the session.
  - AGENT_ROLE=orchestrator in the session's starting environment marks it too (bin/agent_roles.py start).
  The mark lives at state/agent-role/<session_id> (AGENT_ROLE_STATE_DIR overrides), pruned after 14 days,
  so it survives compaction. A delegated worker (AGENT_DELEGATED_WORKER=1) and an Agent-tool subagent
  (agent_id / agent_type in the payload) are never the orchestrator: their waits block no one.

WHAT (PreToolUse Bash, orchestrator only, run_in_background not true): DENY a call that is a long wait:
  gh run watch, gh pr checks --watch, hc wait, wait_beacon.py run, pr-ci-wait.py (not --once), a capacity-queued run
  (local-capacity.py run, native-slot.sh run), config-land-check.py, a full config suite, a test suite,
  a build, a --watch flag, a sleep over 10 s, a while/until loop that sleeps, or any call asking for a
  timeout over 60000 ms. The reason tells the agent to rerun the same call with run_in_background: true
  and end the turn, or hand it to a worker. No override: backgrounding is always available.
  In EVERY session, in the background too: DENY gh run watch, and gh pr checks --watch without an interval of 60 s or more. They
  empty the GitHub request limit that all agents of the account share; bin/pr-ci-wait.py --any asks once for everything.

Fails OPEN on anything malformed: a guard that breaks the session gets switched off.
"""
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROLES_FILE = ROOT / "contracts" / "agent_roles.json"
STATE = Path(os.environ.get("AGENT_ROLE_STATE_DIR") or ROOT / "state" / "agent-role")
KEEP_S = 14 * 86400
ROLE = "orchestrator"
MAX_TIMEOUT_MS = 60000
MAX_SLEEP_S = 10
SEG = r"[^\n;&|]*"  # the rest of one shell segment

# Where a command starts: the line start, after a shell separator, or inside `bash -c '...'`; then any
# env assignments, wrappers and interpreter, and a path. A command NAMED in data (grep "gh run watch",
# a commit message) is not at a command start, so it passes.
START = (r"(?:^|[;&|(`\n]|\b(?:bash|sh|zsh)\s+-l?c\s+['\"])\s*"
         r"(?:(?:\w+=\S*|(?:\S*/)?(?:timeout\s+\S+|env|nohup|command|exec|time|caffeinate(?:\s+-\S+)*"
         r"|taskpolicy(?:\s+-\S+\s+\S+)*|python3?|bash|sh|node|uv\s+run|deno\s+run(?:\s+-\S+)*))\s+)*(?:\S*/)?")


def _at_start(head):
    return re.compile(START + r"(?:" + head + r")")


WAITS = (
    ("gh run watch", _at_start(r"gh\s+run\s+watch\b")),
    ("gh pr checks --watch", _at_start(r"gh\s+pr\s+checks\b" + SEG + r"--watch\b")),
    ("hc wait", _at_start(r"hc\s+wait\b")),
    ("a wait_beacon.py run", _at_start(r"wait_beacon\.py\s+run\b")),
    ("pr-ci-wait.py", _at_start(r"pr-ci-wait\.py\b(?!" + SEG + r"--once\b)")),
    ("a capacity-queued run", _at_start(r"(?:local-capacity\.py|native-slot\.sh)\s+run\b")),
    ("config-land-check.py", _at_start(r"config-land-check\.py\b")),
    ("the full config suite", _at_start(r"config-contract\.test\.py\b(?!" + SEG + r"--only\b)")),
    ("a test suite", _at_start(
        r"(?:deno\s+(?:task\s+)?test|npx\s+playwright\s+test|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|e2e)"
        r"|(?:npx\s+)?vitest|pytest|cargo\s+test|flutter\s+test|go\s+test)\b")),
    ("a build", _at_start(
        r"(?:(?:npm|pnpm|yarn|bun)\s+run\s+build|(?:npx\s+)?next\s+build|xcodebuild(?!\s+-(?:version|showsdks|help|usage)\b)|flutter\s+build|cargo\s+build"
        r"|docker\s+(?:compose\s+)?build|gradlew?\s+" + SEG + r"(?:build|assemble))\b")),
    ("a --watch flag", _at_start(r"\S+" + SEG + r"\s--watch\b|watch\s+-n\b")),
    ("a loop that sleeps", _at_start(r"(?:while|until)\b[\s\S]*?\bdo\b[\s\S]*?\bsleep\b")),
)
# 25 Dec 2026: nine `gh run watch` emptied the 5,000 requests an hour that every agent of the account shares, twice. One round asks
# for every job again (171 requests on one deploy run), every 3 seconds by default; `gh pr checks --watch` makes 4, every 10.
RUN_WATCH, CHECKS_WATCH = WAITS[0][1], WAITS[1][1]
SLOW_ENOUGH = re.compile(r"(?:\s-i[= ]?|\s--interval[= ])(?:[6-9]\d|\d{3,})\b")
SLEEP = _at_start(r"sleep\s+(\d+(?:\.\d+)?)([smhd]?)\b")
UNIT_S = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def role_skill(path=ROLES_FILE):
    rows = json.loads(Path(path).read_text())["roles"]
    return next(r["skill"] for r in rows if r["role"] == ROLE)


def delegated(payload):
    return (os.environ.get("AGENT_DELEGATED_WORKER") == "1" or bool(payload.get("agent_id"))
            or bool(payload.get("agent_type"))
            or "/subagents/" in str(payload.get("transcript_path") or "").replace(os.sep, "/"))


def _marker(session_id):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(session_id))
    return STATE / safe if safe else None


def mark(session_id):
    path = _marker(session_id)
    if not path:
        return
    STATE.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in STATE.iterdir():
        try:
            if now - old.stat().st_mtime > KEEP_S:
                old.unlink()
        except OSError:
            pass
    path.write_text(ROLE + "\n")


def is_orchestrator(payload):
    if delegated(payload):
        return False
    env_role = os.environ.get("AGENT_ROLE", "")
    if env_role:
        return env_role == ROLE
    path = _marker(payload.get("session_id") or "")
    return bool(path) and path.is_file() and path.read_text().strip() == ROLE


def run_code(cmd):
    """The command without what is only text in it."""
    if "<<" in cmd:  # a wait named in a note or a brief being written is text (39 of 91 refusals held a heredoc)
        spec = importlib.util.spec_from_file_location("_kpi", ROOT / "bin" / "kpi.py")
        kpi = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(kpi)
        cmd = kpi.executed(cmd)
    return cmd


def costly_watch(cmd):
    """The GitHub watcher that would empty the account's shared request limit, or ''. In the background it costs the same."""
    cmd = run_code(cmd)
    if RUN_WATCH.search(cmd):
        return "gh run watch"
    if any(not SLOW_ENOUGH.search(m.group(0) + re.match(SEG, cmd[m.end():]).group(0)) for m in CHECKS_WATCH.finditer(cmd)):
        return "gh pr checks --watch"
    return ""


def long_wait(tool_input):
    """The first reason this Bash call is a long wait, or ''."""
    timeout = tool_input.get("timeout")
    if isinstance(timeout, (int, float)) and timeout > MAX_TIMEOUT_MS:
        return f"a timeout of {int(timeout)} ms (over {MAX_TIMEOUT_MS})"
    cmd = run_code(str(tool_input.get("command") or ""))
    for name, pattern in WAITS:
        if pattern.search(cmd):
            return name
    for value, unit in SLEEP.findall(cmd):
        if float(value) * UNIT_S[unit] > MAX_SLEEP_S:
            return f"sleep {value}{unit}"
    return ""


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    event = payload.get("hook_event_name")
    skill = role_skill()
    if event == "UserPromptSubmit":
        prompt = str(payload.get("prompt") or "")
        if not delegated(payload) and re.search(r"(?m)^\s*/(?:sk:)?" + re.escape(skill) + r"\b", prompt):
            mark(payload.get("session_id") or "")
        return 0
    if event == "PostToolUse" and payload.get("tool_name") == "Skill":
        name = str((payload.get("tool_input") or {}).get("skill") or "").split(":")[-1]
        if name == skill and not delegated(payload):
            mark(payload.get("session_id") or "")
        return 0
    if event != "PreToolUse" or payload.get("tool_name") != "Bash":
        return 0
    tool_input = payload.get("tool_input") or {}
    watcher = costly_watch(str(tool_input.get("command") or ""))
    if watcher:
        deny(f"{watcher} empties the 5,000 GitHub requests an hour that all agents of this account share. Wait with one question for "
             "everything instead, in the background: `python3 ~/.agents/bin/pr-ci-wait.py --repo <owner/name> --any run:<run id> "
             "merge:<pr>` (it ends when the first is over and names what is left), or `--pr <n> --sha <head>` for a pull request's checks.")
        return 0
    if tool_input.get("run_in_background") is True or not is_orchestrator(payload):
        return 0
    what = long_wait(tool_input)
    if what:
        deny(f"Orchestrator session: {what} is a long wait in the FOREGROUND, and every message Simon types "
             "meanwhile sits queued (rules/process.md § Never go silent on a long wait). Rerun the same call "
             "with run_in_background: true and end the turn; the harness notifies you when it exits. Or hand "
             "the wait to a worker. Keep foreground calls here under 30 s (timeout at most 30000).")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001  fail open
        sys.exit(0)
