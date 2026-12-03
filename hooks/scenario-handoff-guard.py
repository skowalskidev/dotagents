#!/usr/bin/env python3
"""Stop a walk-step handoff whose exact draft has no fresh scenario proof.

The scenario engine owns detection and evidence validation. This adapter reuses
the existing transcript reader when the host omits last_assistant_message.
A Stop continuation still checks the proof; withdrawing the walk step releases
the guard. No marker or agent-written approval string can skip validation.
"""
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
    if not isinstance(payload, dict):
        return 0
    if not isinstance(payload.get("last_assistant_message"), str):
        spec = importlib.util.spec_from_file_location("handoff_transcript_reader", ROOT / "hooks/bare-reference-guard.py")
        reader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reader)
        payload["last_assistant_message"] = reader.last_message(payload)
    errors = handoff_errors(payload)
    if errors:
        print(json.dumps({"decision": "block", "reason":
              "Do not hand this walk step to Simon. " + "; ".join(errors) +
              ". Prepare the exact backend state and entry, then run scenario_preconditions.py "
              "with --handoff-message on this exact draft. Withdraw the step while setup is incomplete."}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
