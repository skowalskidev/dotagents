#!/usr/bin/env python3
"""Claim config branches on edits and supply landing guidance on the next prompt.

The branch store still owns unfinished work. No branch, land queue result or
archive-line bookkeeping can refuse Stop.
"""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import config_branches as cb
import obligations

WORKTREE_ADD = re.compile(r"git\b[^\n;&|]*\bworktree\s+add\b[^\n;&|]*?\s-b\s+(config-update/[A-Za-z0-9._-]+)")


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except (ValueError, OSError):
        return 0
    if not isinstance(payload, dict):
        return 0
    session = re.sub(r"[^A-Za-z0-9._-]", "", str(payload.get("session_id", ""))) or "unknown"
    root = os.environ.get("AGENT_HOME", str(Path.home() / ".agents"))
    event = payload.get("hook_event_name")
    if event == "PostToolUse" or payload.get("tool_name"):
        found = WORKTREE_ADD.search(str((payload.get("tool_input") or {}).get("command", "")))
        if found and session != "unknown":
            cb.claim(root, found.group(1), session)
        return 0
    if event not in ("UserPromptSubmit", "SessionStart") or os.environ.get("AGENT_DELEGATED_WORKER") == "1" or session == "unknown":
        return 0
    cb.heartbeat(root, session)
    findings = [("refused:"+branch, "Config landing refused for "+branch+": "+note[:400]+". Read its log and repair the branch.")
                for branch, note in cb.failed_lands(root, session)]
    paths = cb.worktrees(root)
    findings += [("open:"+branch, "Finish owned config branch "+branch+" at "+paths.get(branch, "its checkout")+
                  "; verify its result, then use config-land-check and the marshal before archiving.")
                 for branch in cb.stop_gate(root, session)]
    text = obligations.quiet_context(obligations._root(payload.get("cwd")), session, "config-branches", findings)
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError):
        sys.exit(0)
