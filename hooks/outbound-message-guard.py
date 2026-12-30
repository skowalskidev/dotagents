#!/usr/bin/env python3
"""
Hold a relayed Slack or delegated send that names no ask of Simon's; a long or odd-looking message gets one quiet note.
Harm it stops: a message goes out in his name on another agent's guess. A sent message can't be taken back.

How a message to a person reads is a rule with its reason (rules/communication.md § A message to someone else), measured by
bin/outbound_message.py, which every route the hook cannot see (a codex-app run, `gh pr comment`, `gh api .../replies`) runs as
`python3 ~/.agents/bin/outbound_message.py check <file|->`. Since 30 Dec 2026 its findings only stand beside the send, whole:
a list of problems never refused a wrong recipient or a wrong fact. Reads, searches, canvases, labels and deletes pass.

A RELAYED SEND IS BOUND TO SIMON'S OWN ASK FIRST (2026-12-21: a relayed "reply to <teammate> where i told you"
carried the relayer's guess of the subject, and the orchestrator posted the wrong summary). When a relayed send
instruction (an <hc> block forwarding his typed words, with a send verb) arrived after Simon's last typed prompt (bin/ask_binding.py pending), a
Slack send needs a citation from `bin/ask_binding.py cite` recorded after that relay, for this exact message text;
a delegated `codex exec` send (a Bash command, not read-only, naming Slack or a send) needs one recorded after the
relay. The raw test stays unchanged except that a native agent transport's single quoted message
argument is removed before it; unsplittable lines remain raw. The deny names the bind command,
which prints the asks to answer. Gmail and sessions with no pending relay
pass this check unchanged.

Fails OPEN on anything malformed: a guard that breaks the session gets switched off.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "bin"))
try:
    import outbound_message  # noqa: E402  the one owner of the measure
except Exception:  # fail open: a broken import must not block every send
    outbound_message = None

SERVICE = re.compile(r"slack|gmail", re.I)
SENDS = re.compile(r"send|reply|post|schedule|draft|forward", re.I)
NOT_A_SEND = re.compile(r"canvas|(^|_)(read|search|list|get|label|unlabel|trash|untrash|spam|delete)(_|$)", re.I)
TEXT_KEYS = ("text", "message", "body", "forwardText", "content", "markdown", "plain_text", "draft")
HTML_KEYS = ("htmlBody", "html")
HTML_BREAK = re.compile(r"<\s*(br|/p|/li|/div|/h\d)\b[^>]*>", re.I)
HTML_ITEM = re.compile(r"<\s*li\b[^>]*>", re.I)  # a list item keeps its bullet
HTML_TAG = re.compile(r"<[^>]+>")
DELEGATED_EXEC = re.compile(r"\bcodex(?:-launch\.py)?\b[^\n|;&]*?\sexec\b")
READ_ONLY = re.compile(r"(?:\s-s|--sandbox)[\s=]+read-only\b")
SENDISH = re.compile(r"slack|\bsend|\bpost|\brepl(?:y|ies)\b", re.I)


def without_agent_text(command):
    """Remove only literal quoted reports of native transports at a command part's start.

    Preserve every other byte for main's raw headless test. Unsupported shell constructs or an
    incomplete split remove nothing. Any dollar or backtick in double quotes, escaped or not,
    and an unquoted comment opener keep the entire command raw.
    """
    token = re.compile(r'''[ \t\r]+|[;&|()\n]+|(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^ \t\r\n;&|()'"\\])+''', re.S)
    chunks = list(token.finditer(command))
    if ''.join(m[0] for m in chunks) != command:
        return command
    try:
        shlex.split(command)
    except ValueError:
        return command
    parts, part = [], []
    for match in chunks:
        raw = match[0]
        if raw.isspace() and '\n' not in raw:
            continue
        if not raw.strip(';&|()\n'):
            parts.append(part)
            part = []
            continue
        if raw.startswith('#'):
            return command
        if any(c in raw for c in ('<', '>', '`', '$')) and raw[:1] not in ("'", '"'):
            return command
        decoded = shlex.split(raw)
        if len(decoded) != 1:
            return command
        part.append((decoded[0], match))
    parts.append(part)
    spans = []
    quoted = re.compile(r'''(?:'[^']*'|"(?:\\.|[^"\\])*")+''', re.S)
    for part in parts:
        if not part:
            continue
        words = [w for w, _ in part]
        offset = int(Path(words[0]).name in ('python', 'python3') and len(words) > 1)
        name = Path(words[offset]).name
        args = part[offset + 1:]
        if name in ('hc', 'worker_liveness.py'):
            candidates = args[2:] if len(args) == 3 and args[0][0] == 'send' else []
        elif name == 'agent_roles.py' and len(args) >= 3 and args[0][0] in ('send', 'report-to-origin'):
            candidates, rest = [], iter(args[2:])
            for word, match in rest:
                if word in ('--cwd', '--argv', '--scope', '--area'):
                    next(rest, None)
                elif word != '--handover':
                    candidates.append((word, match))
        elif name == 'report-to-origin' and len(args) >= 2:
            candidates = args[1:]
        else:
            continue
        if len(candidates) != 1:
            continue
        raw = candidates[0][1][0]
        if not quoted.fullmatch(raw):
            continue
        literals = re.findall(r'''"((?:\\.|[^"\\])*)"|'[^']*' ''', raw, re.S | re.X)
        if any('$' in value or '`' in value for value in literals):
            continue
        spans.append(candidates[0][1].span())
    for start, end in reversed(spans):
        command = command[:start] + ' ' * (end - start) + command[end:]
    return command


def message_text(tool_input: dict) -> str | None:
    for key in TEXT_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value
    for key in HTML_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return HTML_TAG.sub("", HTML_ITEM.sub("\n- ", HTML_BREAK.sub("\n", value)))
    return None


def is_send(tool_name: str) -> bool:
    action = tool_name.split("__")[-1]
    return bool(SERVICE.search(tool_name) and SENDS.search(action) and not NOT_A_SEND.search(action))


def unbound_relay(payload: dict, text: str | None) -> str:
    """The deny reason when a relayed send instruction is pending and no citation covers this send, else ""."""
    try:
        import ask_binding  # the one owner of relayed-ask binding; loaded only for a send
        transcript = str(payload.get("transcript_path") or "")
        relay = ask_binding.pending(transcript) if transcript else None
        if not relay or ask_binding.citation(str(payload.get("session_id") or ""), relay, text):
            return ""
    except Exception:
        return ""  # fail open: a broken reader must not block a send
    return ("Blocked: a relayed send instruction arrived after Simon's last typed prompt, and this send cites no ask "
            "of his. A relay's words point at an ask; the relayer's guess of its subject is not one.\n"
            "1. python3 ~/.agents/bin/ask_binding.py bind --text \"<the relayed words>\" prints the newest open ask "
            "Simon typed for that recipient (and older ones).\n"
            "2. Draft the message from those asks only, then: python3 ~/.agents/bin/ask_binding.py cite --ask <id> "
            "--draft <message file> --to <recipient or channel>.\n"
            "3. Send that exact text. Two candidates: answer the newest and say so; none: ask Simon.\n"
            "Rule: references/parallelization.md § Agent roles (relayed asks).")


def deny(reason: str) -> int:
    if reason:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
    return 0


def main() -> int:
    if len(sys.argv) > 1:
        print("This is a PreToolUse hook; measure a draft with "
              "python3 ~/.agents/bin/outbound_message.py check <file|->", file=sys.stderr)
        return 2
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(payload, dict):
        return 0
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
        return 0
    if tool_name == "Bash":
        command = without_agent_text(str(tool_input.get("command") or ""))
        if DELEGATED_EXEC.search(command) and SENDISH.search(command) and not READ_ONLY.search(command):
            return deny(unbound_relay(payload, None))
        return 0
    if not is_send(tool_name):
        return 0
    text = message_text(tool_input)
    if text is None or outbound_message is None:
        return 0
    if re.search(r"slack", tool_name, re.I):
        reason = unbound_relay(payload, text)
        if reason:
            return deny(reason)
    found = outbound_message.problems(text)
    if not found:
        return 0

    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                      "additionalContext": "Human message length/shape note: " + "; ".join(found) + ". It passes whole."}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
