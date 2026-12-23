#!/usr/bin/env python3
"""The Orchestrator sends every walk, preview or test ask for Simon to the Reviewer and spawns no setup agent.

Simon, 2026-12-10, after "i wqant to test it quickly to verify the happy path" about an open PR made the
Orchestrator spawn its own setup agent: "Wait, so I just asked you to test something and you did not hand it
off to the reviewer? To guide me through it." Same failure as 2026-12-08. The written rule
(references/parallelization.md § Agent roles) fired only when the model remembered it, and the routes_down
phrase list missed the wording, so this hook enforces it.

WHO: a session holding the orchestrator role, as hooks/foreground-wait-guard.py marks it (its is_orchestrator
is reused, so the mark has one owner). Workers and Agent-tool subagents pass.

WHAT:
  - UserPromptSubmit: when bin/agent_roles.py route orchestrator <prompt> answers "down reviewer", adds context
    telling the turn to forward his words verbatim with agent_roles.py send reviewer and spawn nothing.
  - PreToolUse Agent|Task (the prompt) and Bash (an `hc run`, worker_launch.py or claude-launch.py brief):
    DENY a spawn whose brief sets up a walk, preview or copilot test for Simon (agent_roles.walk_setup).
    Exempt: a brief stating the Reviewer asked for it ("the Reviewer asked ...").

Fails OPEN on anything malformed: a guard that breaks the session gets switched off.
"""
import importlib.util
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


roles_mod = _load("agent_roles", ROOT / "bin" / "agent_roles.py")
typed_messages = _load("typed_messages", ROOT / "bin" / "typed_messages.py")
fwg = _load("foreground_wait_guard", ROOT / "hooks" / "foreground-wait-guard.py")
SPAWN = re.compile(r"\b(?:hc\s+run|worker_launch\.py|claude-launch\.py)\b")
SEND = "python3 ~/.agents/bin/agent_roles.py send reviewer --cwd <repo root> \"<his words verbatim>\""


def emit(event, **fields):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, **fields}}))


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    event = payload.get("hook_event_name")
    if not fwg.is_orchestrator(payload):
        return 0
    if event == "UserPromptSubmit":
        # Only words Simon typed: a worker's report, a job notice, a wake, a skill's text or a paste asks for no walk
        # (2026-12-22: most of the notes in one Orchestrator session answered such messages).
        prompt = typed_messages.own_text(str(payload.get("prompt") or ""))
        if prompt.startswith(("SESSION WAKE [", "Base directory for this skill:")):
            return 0
        if roles_mod.route(roles_mod.load(), "orchestrator", prompt) == "down reviewer":
            emit(event, additionalContext=(
                "Orchestrator routing (contracts/agent_roles.json): this message is a test, walk, preview or review "
                f"ask, so it belongs to the Reviewer. Forward his words verbatim with `{SEND}`, reply one line "
                "(\"Over to the Reviewer: <item>\"), and spawn no setup agent or worker for the walk."))
        return 0
    if event != "PreToolUse":
        return 0
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input") or {}
    if tool in ("Agent", "Task"):
        brief = " ".join(str(tool_input.get(k) or "") for k in ("description", "prompt"))
    elif tool == "Bash" and SPAWN.search(str(tool_input.get("command") or "")):
        brief = str(tool_input.get("command") or "")
    else:
        return 0
    hit = roles_mod.walk_setup(brief)
    if hit:
        emit("PreToolUse", permissionDecision="deny", permissionDecisionReason=(
            f"Orchestrator session: this spawn sets up a walk for Simon (\"{hit}\"). send it to the Reviewer: "
            f"agent_roles.py send reviewer (`{SEND}`); it owns setup, the window, pacing and teardown "
            "(references/parallelization.md § Agent roles). Spawn it only when the Reviewer asked for it, "
            "and say so in the brief (\"the Reviewer asked ...\")."))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001  fail open
        sys.exit(0)
