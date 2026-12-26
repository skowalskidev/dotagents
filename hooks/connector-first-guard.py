#!/usr/bin/env python3
"""Shared connector catalog, failure-ladder guidance and narrow blocked-claim checks."""
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
import connector_fallback


def main():
    try:
        payload = json.load(sys.stdin)
        event = payload.get('hook_event_name', 'PreToolUse')
        cwd = payload.get('cwd') or str(Path.cwd())
        if event in {'SessionStart', 'SubagentStart'}:
            advice = connector_fallback.registry.catalog_context(cwd)
            if advice:
                print(json.dumps({'hookSpecificOutput': {'hookEventName': event, 'additionalContext': advice}}))
            return 0
        if event == 'Stop':
            problems = connector_fallback.blocked_problems(payload)
            if problems:
                from prompt_hook import stop_feedback
                print(stop_feedback('\n'.join(problems), payload))
            return 0
        if event in {'PostToolUse', 'PostToolUseFailure', 'PermissionDenied'}:
            connector_fallback.registry.refresh_changed_catalogs(cwd)
            if payload.get('tool_name') in {'Edit', 'Write', 'apply_patch'}:
                return 0
            advice = connector_fallback.observe_outcome(payload)
            if advice:
                print(json.dumps({'hookSpecificOutput': {'hookEventName': event, 'additionalContext': advice}}))
            return 0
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
                  # A note, no refusal: the call goes out, and Stop still holds a blocked claim with a route untried.
                  'additionalContext': connector_fallback.fix(problem)}}))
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
