#!/usr/bin/env python3
"""
Check Slack/Gmail content and main's raw-text headless send provenance; note excess length or shape.

rules/communication.md § Answer first: a message for anyone but Simon, or a draft he sends as
himself, is line 1 the ask or verdict, then one fact per bullet, at most 5 lines. That rule existed
and drafts to teammates still ran long and dense until Simon asked again, so this is the backstop on
the send path. The measure lives in ONE owner, bin/outbound_message.py, which every route the hook
cannot see (a codex-app run, `gh pr comment`, `gh api .../replies`) runs as
`python3 ~/.agents/bin/outbound_message.py check <file|->`.

WHAT IT CHECKS: a PreToolUse call to a Slack or Gmail MCP tool that sends, replies, posts,
schedules, forwards or saves a draft. Content failures retain main's refusal; length/shape alone
produces one quiet note. It adds no CLI, curl, script or comment-send judgement. Every line inside
a closed fenced code block (a paste-ready prompt for the reader's AI
agent) is skipped, so the caps count the human-read part only. Reads, searches, canvases, labels
and deletes pass.

SIMON'S TYPED ASK ALLOWS THE LENGTH, with nothing for the agent to write. The guard reads the
prompts Simon typed from the session transcript through bin/typed_messages.py typed_messages
(the shared bin/decision_ledger.py reader: human-origin turns only, never
assistant text, tool results, task notifications, peer relays, pasted blocks or echoed replies).
When one of his last ASK_WINDOW typed prompts asks for content the cap cannot hold
(bin/outbound_message.py asks_for_length: a plan, a prompt, a script, all/full/detailed, a
paste-ready block, plus a message word), the guard allows ONE over-cap message for that prompt: the
first such send is recorded under its prompt in STATE, and later sends pass only with the same text
(a retry, or a draft then its send). His short "send" / "ok send it" after a draft the session showed
him allows that exact text. A file or flag the agent writes unlocks nothing (2026-12-10: the old
`.context/long-message-ok` escape was the agent writing his words, the auto-mode classifier denied
it, and Simon had to act again on a DM he had asked for in full).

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

import hashlib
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

ASK_WINDOW = 3  # his latest typed prompt and the two before it
STATE = Path(os.environ.get("OUTBOUND_GUARD_STATE")
             or Path(__file__).resolve().parent.parent / "state" / "outbound-long-sends.json")
STATE_KEEP = 200
_TYPED = None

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


def _typed():
    """bin/typed_messages.py, loaded once: the one home of the typed-prompt reader."""
    global _TYPED
    if _TYPED is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_outbound_typed", Path(__file__).resolve().parent.parent / "bin" / "typed_messages.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _TYPED = mod
    return _TYPED


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:24]


def _shown(text: str, transcript: str) -> bool:
    """Every counted line of the message appears in a reply the session showed Simon: matched flattened against
    the transcript index's assistant corpus (said_corpus; references/session-performance.md § Transcript index)."""
    g = _typed()
    lines = [g._flat(outbound_message.BULLET.sub("", ln)) for ln in outbound_message.counted_lines(text)]
    corpus = g.said_corpus(transcript)
    return bool(lines) and all(ln in corpus for ln in lines if ln)


def recent_typed(transcript: str) -> list:
    """[(text, when)] for Simon's last ASK_WINDOW typed prompts, oldest first, from typed_messages (which strips
    pasted replies once per assistant message, so a long transcript reads inside this hook's timeout)."""
    msgs, _ = _typed().typed_messages(transcript)
    start = max(0, len(msgs) - ASK_WINDOW)
    return [(msgs[k][0], msgs.times[k]) for k in range(start, len(msgs))]


def typed_allowance(transcript: str, text: str) -> str:
    """The cause when Simon's own typed prompt allows this over-cap message, else ""."""
    if not transcript:
        return ""
    recent = recent_typed(transcript)
    message = _digest(_norm(text))
    try:
        state = json.loads(STATE.read_text()) if STATE.is_file() else {}
    except (OSError, ValueError):
        state = {}
    for typed, when in reversed(recent):
        if outbound_message.send_approval(typed) and _shown(text, transcript):
            return f'Simon typed "{typed.strip()}" after this draft was shown to him'
        words = outbound_message.asks_for_length(typed)
        if not words:
            continue
        ask = _digest(transcript, when, typed)
        if state.get(ask, message) != message:
            continue  # this prompt's one longer message went out already
        state[ask] = message
        try:
            STATE.parent.mkdir(parents=True, exist_ok=True)
            STATE.write_text(json.dumps(dict(list(state.items())[-STATE_KEEP:])))
        except OSError:
            pass
        return f'Simon typed "{typed.strip()[:120]}" ({words})'
    return ""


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

    if not outbound_message.action_needed_problems(text):
        try:
            if typed_allowance(str(payload.get("transcript_path") or ""), text):
                return 0
        except Exception:
            return 0  # fail open: a broken reader must not block a send Simon asked for

    hard = (outbound_message.action_needed_problems(text) + outbound_message.markdown_table_problems(text)
            + outbound_message.voice_problems(text))
    answer = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"Blocked: a message to someone else with " + "; ".join(hard) + ".\n"
                f"Rule: rules/communication.md § Answer first; shape: {outbound_message.RULE}."
            ),
        }
    }
    if not hard:
        answer = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                  "additionalContext": "Human message length/shape note: " + "; ".join(found) + ". It passes whole."}}
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
