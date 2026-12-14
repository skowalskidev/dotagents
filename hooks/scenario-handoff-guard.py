#!/usr/bin/env python3
"""Supply missing walk-step evidence as quiet context on the next prompt."""
import importlib.util
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
from scenario_preconditions import handoff_errors  # noqa: E402


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    if not isinstance(payload, dict) or payload.get("hook_event_name") not in ("UserPromptSubmit", "SessionStart"):
        return 0
    if not isinstance(payload.get("last_assistant_message"), str):
        spec = importlib.util.spec_from_file_location("handoff_transcript_reader", ROOT / "hooks/bare-reference-guard.py")
        reader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reader)
        payload["last_assistant_message"] = reader.last_message(payload)
    errors = handoff_errors(payload)
    import obligations
    text = obligations.quiet_context(obligations._root(payload.get("cwd")),
        str(payload.get("session_id") or ""), "scenario-handoff", errors)
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": payload["hook_event_name"],
                                               "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError):
        sys.exit(0)
