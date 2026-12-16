#!/usr/bin/env python3
"""Optional final-message link advice. Never blocks or requests another assistant turn.

Stop is silent unless BARE_REFERENCE_ADVISORY=1. With that setting, print at most
one diagnostic line on stderr and exit 0. No decision, additionalContext, marker or
transcript read: last_assistant_message is the sole source of final text.

--check <file|-> explicitly measures a draft, prints ok or one advisory line,
and also exits 0. Malformed input fails open; delegated workers stay silent.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*$", re.S | re.M)
OPEN_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,}).*", re.S | re.M)  # an unclosed fence runs to the end
CODE_SPAN = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)", re.S)
MD_LINK = re.compile(r"!?\[(?:[^\[\]]|\[[^\[\]]*\])*\]\(\s*<?[a-z][a-z0-9+.-]*://[^)\s]*>?(?:\s+\"[^\"]*\")?\s*\)", re.I)
AUTOLINK = re.compile(r"<[a-z][a-z0-9+.-]*://[^>\s]+>", re.I)
BARE_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s<>()\[\]]+", re.I)
BLOCKQUOTE = re.compile(r"^[ \t]*>.*$", re.M)  # a draft for another surface (2026-12-03: 0.80 Stop blocks per request)

PR_REF = re.compile(r"(?<![&#\w])#\d+\b|\b[\w.-]+/[\w.-]+#\d+\b")
TICKET = re.compile(r"(?<![\w/.-])([A-Z][A-Z0-9]{1,5})-\d+\b")
NOT_TICKETS = {
    "UTF", "UCS", "SHA", "MD", "AES", "RSA", "DES", "ECDSA", "ED", "HMAC", "CRC", "BLAKE", "PBKDF",
    "ISO", "IEC", "IEEE", "RFC", "ECMA", "ES", "CVE", "CWE", "GHSA", "PCI", "SOC", "WCAG", "HIPAA",
    "GPT", "HTTP", "TLS", "SSL", "IPV", "UTC", "GMT", "COVID", "IE", "MP", "PG", "WPA", "USB", "DDR",
    "LTE", "IP", "TCP", "UDP", "AV", "ARM", "AMD", "OS",
}


QUOTED_TOOL = re.compile(
    r"<(tool_result|tool_output|hook_output|hook_result|system-reminder)\b[^>]*>.*?</\1\s*>",
    re.S | re.I,
)



def strip_quoted_code(text: str) -> str:
    """Remove quoted tool/hook output and Markdown code before counting links."""
    for pattern in (QUOTED_TOOL, FENCE, OPEN_FENCE, CODE_SPAN, BLOCKQUOTE):
        text = pattern.sub(" ", text)
    return text


def bare_references(text: str) -> list[str]:
    plain = strip_quoted_code(text or "")
    def uncovered(match):
        label, _, destination = match.group().rpartition('](')
        refs = list(PR_REF.finditer(label))
        target = re.search(r'/(?:pull|issues)/(\d+)\b',destination)
        if target:
            return ' '+' '.join(r.group() for r in refs if r.group().split('#')[-1]!=target[1])+' '
        return ' '+' '.join(r.group() for r in refs[1:])+' '
    plain = MD_LINK.sub(uncovered,plain)
    for pattern in (AUTOLINK, BARE_URL):
        plain = pattern.sub(" ", plain)
    # Numeric CSS colors and numbered workflow steps also use a hash.
    plain = re.sub(r"\b(?:color\s*[:=]|(?:step|line|rank|position|build number))\s*#\d+\b", " ", plain, flags=re.I)
    matches = list(PR_REF.finditer(plain))
    matches.extend(m for m in TICKET.finditer(plain) if m.group(1) not in NOT_TICKETS)
    return [m.group() for m in sorted(matches, key=lambda m: m.start())]


def final_message(payload: dict) -> str:
    """Advisory input only: never fall back to a transcript."""
    text = payload.get("last_assistant_message")
    return text if isinstance(text, str) else ""


def _transcript_index():
    """bin/transcript_index.py: reads a multi-day transcript from its end or from the last byte read."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_transcript_index", Path(__file__).resolve().parent.parent / "bin" / "transcript_index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Shared transcript reader used by other hooks. The advisory uses final_message instead.
def last_message(payload: dict) -> str:
    text = payload.get("last_assistant_message")
    if isinstance(text, str):
        return text
    path = payload.get("transcript_path")
    if not path:
        return ""
    try:  # read from the file's end: a multi-day transcript costs only its last entries
        return _transcript_index().last_assistant_text(str(path), "\n")
    except Exception:
        return ""


def advice(refs: list[str]) -> str:
    listed = ", ".join(refs[:5]) + (", …" if len(refs) > 5 else "")
    return f"Link advisory: {listed} could use a clickable link; no rewrite required."


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--check":
        text = sys.stdin.read() if sys.argv[2] == "-" else Path(sys.argv[2]).read_text(encoding="utf-8")
        refs = bare_references(text)
        print(advice(refs) if refs else "ok")
        return 0
    if os.environ.get("BARE_REFERENCE_ADVISORY") != "1" or os.environ.get("AGENT_DELEGATED_WORKER") == "1":
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    if isinstance(payload, dict) and payload.get("hook_event_name") != "Stop":
        refs = bare_references(final_message(payload))
        if refs:
            print(advice(refs), file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # fail open even when an explicit draft cannot be read
        sys.exit(0)
