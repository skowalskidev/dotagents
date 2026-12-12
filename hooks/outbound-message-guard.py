#!/usr/bin/env python3
"""
Deny a Slack or Gmail send/draft whose message breaks the TLDR shape for a message to someone else.

rules/communication.md § Answer first: a message for anyone but Simon, or a draft he sends as
himself, is line 1 the ask or verdict, then one fact per bullet, at most 5 lines. That rule existed
and drafts to teammates still ran long and dense until Simon asked again, so this is the backstop on
the send path. The measure lives in ONE owner, bin/outbound_message.py, which every route the hook
cannot see (a codex-app run, `gh pr comment`, `gh api .../replies`) runs as
`python3 ~/.agents/bin/outbound_message.py check <file|->`.

WHAT IT BLOCKS: a PreToolUse call to a Slack or Gmail MCP tool that sends, replies, posts,
schedules, forwards or saves a draft, whose message text fails bin/outbound_message.py problems():
over 5 lines or 100 words, a line over 25 words (a URL-only line exempt), or 3+ lines with no
bullets. Every line inside a closed fenced code block (a paste-ready prompt for the reader's AI
agent) is skipped, so the caps count the human-read part only. Reads, searches, canvases, labels
and deletes pass.

SIMON'S TYPED ASK ALLOWS THE LENGTH, with nothing for the agent to write. The guard reads the
prompts Simon typed from the session transcript through hooks/git-commit-guard.py typed_messages
(the same reader the merge guard and bin/decision_ledger.py use: human-origin turns only, never
assistant text, tool results, task notifications, peer relays, pasted blocks or echoed replies).
When one of his last ASK_WINDOW typed prompts asks for content the cap cannot hold
(bin/outbound_message.py asks_for_length: a plan, a prompt, a script, all/full/detailed, a
paste-ready block, plus a message word), the guard allows ONE over-cap message for that prompt: the
first such send is recorded under its prompt in STATE, and later sends pass only with the same text
(a retry, or a draft then its send). His short "send" / "ok send it" after a draft the session showed
him allows that exact text. A file or flag the agent writes unlocks nothing (2026-12-10: the old
`.context/long-message-ok` escape was the agent writing his words, the auto-mode classifier denied
it, and Simon had to act again on a DM he had asked for in full).

Fails OPEN on anything malformed: a guard that breaks the session gets switched off.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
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
_GUARD = None

SERVICE = re.compile(r"slack|gmail", re.I)
SENDS = re.compile(r"send|reply|post|schedule|draft|forward", re.I)
NOT_A_SEND = re.compile(r"canvas|(^|_)(read|search|list|get|label|unlabel|trash|untrash|spam|delete)(_|$)", re.I)
TEXT_KEYS = ("text", "message", "body", "forwardText", "content", "markdown", "plain_text", "draft")
HTML_KEYS = ("htmlBody", "html")
HTML_BREAK = re.compile(r"<\s*(br|/p|/li|/div|/h\d)\b[^>]*>", re.I)
HTML_ITEM = re.compile(r"<\s*li\b[^>]*>", re.I)  # a list item keeps its bullet
HTML_TAG = re.compile(r"<[^>]+>")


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


def _guard():
    """hooks/git-commit-guard.py, loaded once: the one home of the typed-prompt reader."""
    global _GUARD
    if _GUARD is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_outbound_typed", Path(__file__).resolve().parent / "git-commit-guard.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _GUARD = mod
    return _GUARD


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:24]


def _shown(text: str, transcript: str) -> bool:
    """Every counted line of the message appears in a reply the session showed Simon: matched flattened against
    the transcript index's assistant corpus (said_corpus; references/session-performance.md § Transcript index)."""
    g = _guard()
    lines = [g._flat(outbound_message.BULLET.sub("", ln)) for ln in outbound_message.counted_lines(text)]
    corpus = g.said_corpus(transcript)
    return bool(lines) and all(ln in corpus for ln in lines if ln)


def recent_typed(transcript: str) -> list:
    """[(text, when)] for Simon's last ASK_WINDOW typed prompts, oldest first, from typed_messages (which strips
    pasted replies once per assistant message, so a long transcript reads inside this hook's timeout)."""
    msgs, _ = _guard().typed_messages(transcript)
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


def _ts_key(tool_input: dict):
    channel = tool_input.get("channel_id") or tool_input.get("channel")
    thread = tool_input.get("thread_ts")
    return (str(channel), str(thread)) if channel and thread else None


def thread_was_read(transcript: str, channel: str, ts: str) -> bool:
    """A slack_read_thread of this channel and thread ts in the transcript after Simon's latest typed prompt
    (any time when he typed none). Read newest first, stopping at that prompt's timestamp."""
    since = ""
    typed = recent_typed(transcript)
    if typed:
        since = typed[-1][1]
    ti = _guard()._transcript_index()
    for line in ti.reverse_lines(transcript):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        stamp = str(e.get("timestamp") or "")
        if since and stamp and stamp < since:
            return False
        content = (e.get("message") or {}).get("content")
        if e.get("type") != "assistant" or not isinstance(content, list):
            continue
        for part in content:
            if (isinstance(part, dict) and part.get("type") == "tool_use"
                    and str(part.get("name", "")).endswith("slack_read_thread")):
                args = part.get("input") or {}
                if str(args.get("channel_id")) == channel and str(args.get("message_ts")) == ts:
                    return True
    return False


def thread_deny(tool_name: str, tool_input: dict, transcript: str) -> str:
    """The deny reason when a Slack thread send or draft has no read of that thread this turn, else ""."""
    key = _ts_key(tool_input)
    if not key or "slack" not in tool_name.lower() or not transcript:
        return ""
    try:
        if thread_was_read(transcript, *key):
            return ""
    except Exception:
        return ""  # fail open
    return (f"Blocked: this goes into thread {key[1]} in {key[0]} and the session has not read it since Simon's "
            f"latest prompt. Drafts that skipped the follow-ups and attachments promised done work or addressed "
            f"the wrong person.\nRun first: slack_read_thread with channel_id={key[0]}, message_ts={key[1]}; "
            f"quote each ask in it, then draft.")


def emit(**fields) -> None:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **fields}}))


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
    if not isinstance(tool_name, str) or not isinstance(tool_input, dict) or not is_send(tool_name):
        return 0
    text = message_text(tool_input)
    if text is None or outbound_message is None:
        return 0
    try:
        reason = thread_deny(tool_name, tool_input, str(payload.get("transcript_path") or ""))
    except Exception:
        reason = ""
    if reason:
        emit(permissionDecision="deny", permissionDecisionReason=reason)
        return 0
    found = outbound_message.problems(text)
    if not found:
        advice = outbound_message.promise_advice(text)
        if advice:
            emit(additionalContext=advice)  # advisory: the narrow verb regex never denies a send
        return 0

    try:
        if typed_allowance(str(payload.get("transcript_path") or ""), text):
            return 0
    except Exception:
        return 0  # fail open: a broken reader must not block a send Simon asked for

    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"Blocked: a message to someone else with " + "; ".join(found) + ".\n"
                f"{outbound_message.FIX}\n"
                f"Simon's own typed prompt allows one longer message when it asks for a plan, prompt, "
                f"script or the full text to send; none of his last {ASK_WINDOW} prompts did "
                f"(or that message went out already). Cut it, or show him the draft and send on his \"send\".\n"
                f"Rule: rules/communication.md § Answer first; shape: {outbound_message.RULE}."
            ),
        }
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
