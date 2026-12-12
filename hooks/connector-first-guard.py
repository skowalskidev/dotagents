#!/usr/bin/env python3
"""PreToolUse advisory-deny for connector bypasses in dispatch and known dashboard navigation."""
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
import connector_fallback


def main():
    try:
        payload = json.load(sys.stdin)
        tool = payload.get('tool_name', '')
        data = payload.get('tool_input', {})
        cwd = payload.get('cwd') or str(Path.cwd())
        if tool in {'Bash', 'exec_command'}:
            problem = connector_fallback.shell_problem(data.get('command', data.get('cmd', '')), cwd)
        elif tool in {'Agent', 'Task', 'spawn_agent'}:
            problem = connector_fallback.brief_problem(data.get('prompt', data.get('message', '')), cwd)
        elif re.search(r'(?:navigate|new_page|browser.*(?:launch|open))', tool, re.I):
            problem = connector_fallback.navigation_problem(json.dumps(data), cwd)
        else:
            problem = None
        if problem:
            print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                  'permissionDecision': 'deny', 'permissionDecisionReason': connector_fallback.fix(problem)}}))
        else:
            advice = connector_fallback.browser_advice(tool, data, cwd, payload.get('transcript_path'))
            if advice:
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                                                        'additionalContext': advice}}))
    except (ValueError, TypeError, AttributeError, OSError):
        # Workflow backstop, not a security boundary. Broken/unrelated input stays usable.
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
