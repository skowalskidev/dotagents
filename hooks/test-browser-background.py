#!/usr/bin/env python3
"""
Open every test-browser tab in the background unless the call says otherwise: a tab in front covers what Simon is working on.

WHY: Simon works in his own apps while agents drive the test browser (Chrome for Testing); a new tab
opened in front covered whatever he was looking at, again and again (2026-12-14: "it keeps overlaying the
window on top of whatever I'm working on ... it should take screenshots in the background"). The
chrome-devtools MCP's new_page defaults to the foreground. bin/test-browser.sh runs headless unless
--front; this hook covers the visible case, where a foreground tab would pull the window forward.

WHAT IT CHANGES: mcp__chrome-devtools__new_page with no `background` field gets `background: true`, via
updatedInput with NO permissionDecision, so the normal permission flow still decides
(https://code.claude.com/docs/en/hooks, PreToolUse decision control; updatedInput replaces the whole input,
so every field is copied). An explicit `background: false` passes unchanged: that is the one way to put a
tab in front, for a preview Simon is about to try himself (or `select_page` with `bringToFront: true`).
A malformed payload passes (fail open).
"""

import json
import sys

TOOL = "mcp__chrome-devtools__new_page"


def decide(payload):
    """The hook's output object, or None to leave the call alone."""
    if not isinstance(payload, dict) or payload.get("tool_name") != TOOL:
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict) or "background" in tool_input:
        return None
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "updatedInput": dict(tool_input, background=True),
        "additionalContext": "Test-browser tab opened in the background so it does not cover Simon's screen. "
                             "Pass background: false only for a tab he is about to use himself.",
    }}


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    out = decide(payload)
    if out:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
