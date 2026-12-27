#!/usr/bin/env python3
"""Tell the terminal how to bring this chat back after a restart of the machine.

Herdr keeps a tab over a restart but starts only a bare shell in it, unless the program inside reported a resume command with the Program
Resume Protocol (OSC 7577). Claude Code does not send it yet (https://github.com/anthropics/claude-code/issues/112408) and Codex leaves it out
on a second login folder (https://github.com/openai/codex/issues/69890). Remove this file when both do.

Runs as an async SessionStart hook: reads the hook's JSON on stdin and writes one frame to the agent's own terminal. The command is the one
bin/session_rotate.py restarts a chat with: the same login folder, launcher, flags and chat id, never the first prompt.
An error here never reaches the chat. Test: bin/tab_resume.test.py.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
FRAME_MAX = 8192  # herdr-core drops a longer one
ARGS_MAX = 64


def frame(argv, cwd, pid, token, now):
    """The report as bytes, or None for a command that Herdr would drop."""
    def coded(text):
        return base64.b64encode(text.encode()).decode()
    if not argv or len(argv) > ARGS_MAX or any(ord(c) < 32 or ord(c) == 127 for a in (*argv, cwd) for c in a):
        return None
    body = f"pid={pid}:time={int(now)}:argv={','.join(map(coded, argv))}:cwd={coded(cwd)}"
    made = f"\x1b]7577;{body}:mac={hashlib.sha256(f'{body}:{token}'.encode()).hexdigest()}\x07".encode()
    return made if len(made) < FRAME_MAX else None


def seen(pid):
    """[parent, terminal, program] of a process, [] when it is gone."""
    got = subprocess.run(["ps", "-o", "ppid=,tty=,ucomm=", "-p", str(pid)], capture_output=True, text=True, timeout=3).stdout.split(None, 2)
    return got if len(got) == 3 else []


def agent_of(pid, look=seen):
    """(pid, terminal) of the one Claude Code above this hook. None with a second one above it: a chat that a program of the tab's own chat
    started would report itself as the tab's, and its end would clear the report."""
    found = []
    for _ in range(24):
        got = look(pid)
        if not got or pid <= 1:
            break
        if got[2].strip().startswith("claude"):
            found.append((pid, got[1]))
        pid = int(got[0])
    return (found[0][0], "/dev/" + found[0][1]) if len(found) == 1 and found[0][1].strip("?") else None


def command(payload, address):
    import session_rotate as sr
    home = os.environ.get("CLAUDE_CONFIG_DIR") or ""
    made = sr.relaunch_argv(sr.detail(address), "claude-code", payload["session_id"], home=home)
    return [str(Path(a).expanduser()) if a.startswith("~/") else a for a in made]


def report(payload, now=None):
    token, address = os.environ.get("OSC7577_TOKEN"), os.environ.get("HC_TERMINAL_ID")
    if not (token and address and payload.get("session_id")) or os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        return ""  # not in a Herdr tab
    agent = agent_of(os.getppid())
    if not agent:
        return ""
    made = frame(command(payload, address), payload.get("cwd") or os.getcwd(), agent[0], token, now or time.time())
    if not made:
        return "the command is too long"
    out = os.open(agent[1], os.O_WRONLY | os.O_NOCTTY)
    try:
        os.write(out, made)
    finally:
        os.close(out)
    return "reported"


def main():
    try:
        said = report(json.load(sys.stdin))
    except Exception as why:  # noqa: BLE001 - a chat without this still works, it only comes back as a shell
        said = type(why).__name__
    if said:
        import orchestrator_log
        orchestrator_log.signal("tab-resume", said=said, reported=said == "reported")
    return 0


if __name__ == "__main__":
    sys.exit(main())
