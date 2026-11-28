#!/usr/bin/env python3
"""
Deny starting a headless claude or codex session that would be counted as one of Simon's sessions.

A `claude -p` or `codex exec` child runs every hook. Started through bin/claude-launch.py or
bin/codex-launch.py (the `claude` and `codex` shell functions) it carries AGENT_DELEGATED_WORKER=1,
so the hooks record it as a worker. Started any other way it is indistinguishable from a session
Simon typed in: it writes ledger records and a plan, counts as unlearned, and the reaper keeps
everything it touched forever. On 2026-11-28 a regression-matrix script spawned 70 such probes.

WHAT IT BLOCKS, unless AGENT_DELEGATED_WORKER appears in the command or the script:
  - a typed command that reaches the binary, not the shell function: `timeout 60 claude -p`,
    `env X=1 claude -p`, `command claude -p`, `/path/to/claude -p`, `xargs claude -p`, and the same
    forms of `codex exec`;
  - a script the command runs (python3 x.py, bash x.sh, node x.mjs, ./x) whose text spawns
    `claude -p` / `--print` or `codex exec`, in shell or in an argv list.
A plain `claude -p ...` at the start of a command passes: it is the launcher function.
Scripts under this config's own bin/ pass: each sets the marker or runs with hooks off.
Fails OPEN on anything malformed: a guard that breaks the session gets switched off.
"""

import json
import os
import re
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OWN_BIN = (HERE.parent / "bin").resolve()
MARKER = "AGENT_DELEGATED_WORKER"
MAX_SCRIPT = 1_000_000

# A typed command that reaches the binary rather than the shell function.
WRAPPERS = r"(?:timeout\s+\S+|env(?:\s+-\S+|\s+\w+=\S*)*|command|exec|xargs(?:\s+-\S+)*|nohup|nice(?:\s+-n\s*\S+)?|caffeinate(?:\s+-\S+)*)"
TYPED_SPAWN = re.compile(
    r"(?:(?:^|[;&|(`]\s*|\s)" + WRAPPERS + r"\s+(?:\w+=\S*\s+)*(?:\S*/)?|(?:^|[\s;&|(`])\S*/)"
    r"(?:claude\s+(?:\S+\s+)*?(?:-p|--print)\b|codex\s+exec\b)")
# A headless spawn written in a script: an argv list (`['claude', '-p']`), a shell string handed to
# os.system or a subprocess, or a shell command line. Text that only mentions the words passes.
_CMD = r"(?:claude\s+[^\n#'\"]*?(?:-p|--print)\b|codex\s+exec\b)"
SCRIPT_SPAWN = re.compile(
    r"""['"](?:\S*/)?claude['"]\s*,\s*(?:['"][^'"\n]*['"]\s*,\s*)*?['"](?:-p|--print)['"]"""
    r"""|['"](?:\S*/)?codex['"]\s*,\s*['"]exec['"]"""
    r"""|\(\s*f?['"](?:\S*/)?""" + _CMD +
    r"""|(?:^[ \t]*|[;&|]\s*|\$\(\s*|`\s*|\b(?:do|then|else)\s+)(?:\w+=\S*\s+)*(?:""" + WRAPPERS + r"""\s+)*(?:\S*/)?""" + _CMD,
    re.M)
RUNNERS = {"python", "python3", "bash", "sh", "zsh", "node", "deno", "bun", "ruby", "perl"}


def unquoted(command):
    """The command with quoted text and heredoc bodies blanked: words inside '...', inside a "..." with
    no $( or backtick, or after a << marker are data (a message, a note), not a command position."""
    command = re.sub(r"<<-?\s*['\"]?(\w+)['\"]?.*?^\s*\1\s*$", "<<", command, flags=re.S | re.M)
    command = re.sub(r"'[^']*'", "''", command)
    return re.sub(r'"(?:[^"\\$`]|\\.)*"', '""', command)


def scripts(command):
    """Local files the command runs: the argument of an interpreter, or a ./path or /path executable."""
    out = []
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    for i, tok in enumerate(tokens):
        base = os.path.basename(tok)
        if re.fullmatch(r"python3(\.\d+)?|" + "|".join(RUNNERS), base):
            for nxt in tokens[i + 1:i + 4]:
                if nxt.startswith("-"):
                    continue
                out.append(nxt)
                break
        elif (tok.startswith(("./", "/", "~/")) and os.path.splitext(tok)[1] in (".py", ".sh", ".mjs", ".js", ".ts", "")):
            out.append(tok)
    return out


def spawning_script(command, cwd):
    for s in scripts(command):
        p = Path(os.path.expanduser(s))
        if not p.is_absolute():
            p = Path(cwd) / p
        try:
            p = p.resolve()
            if OWN_BIN in p.parents or not p.is_file() or p.stat().st_size > MAX_SCRIPT:
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if SCRIPT_SPAWN.search(text) and MARKER not in text:
            return str(p)
    return ""


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if payload.get("tool_name") != "Bash":
            return 0
        command = payload.get("tool_input", {}).get("command", "")
        if not isinstance(command, str) or not command.strip() or MARKER in command:
            return 0
        cwd = payload.get("cwd") or os.getcwd()
        where = ""
        if TYPED_SPAWN.search(unquoted(command)):
            where = "this command starts the binary directly (a wrapper or path skips the launcher function)"
        else:
            script = spawning_script(command, cwd)
            if script:
                where = f"{script} spawns it without the marker"
        if not where:
            return 0
    except Exception:
        return 0
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"Blocked: a headless claude/codex session outside the launcher: {where}. It would count as "
                "one of Simon's sessions: ledger records, a plan, and an unlearned transcript the reaper "
                "keeps forever.\nInstead: set AGENT_DELEGATED_WORKER=1 in the child's environment (prefix the "
                "command, or pass env={**os.environ, 'AGENT_DELEGATED_WORKER': '1'} in the script), or run "
                "`~/.agents/bin/claude-launch.py -p ...` / `codex-launch.py exec ...`."
            ),
        }
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
