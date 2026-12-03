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

PR_REF = re.compile(r"(?<![&#\w])#\d{2,}\b|\b[\w.-]+/[\w.-]+#\d+\b")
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
LINKED_NUM = re.compile(r"#(\d+)\b|/(?:pull|issues)/(\d+)\b")


def strip_quoted_code(text: str) -> str:
    """Remove quoted tool/hook output and Markdown code before counting links."""
    for pattern in (QUOTED_TOOL, FENCE, OPEN_FENCE, CODE_SPAN, BLOCKQUOTE):
        text = pattern.sub(" ", text)
    return text


def linked_references(text: str) -> tuple[set[str], set[str]]:
    """IDs in links anywhere in the message cover their repeated plain mentions."""
    links = [m.group(0) for pattern in (MD_LINK, AUTOLINK, BARE_URL)
             for m in pattern.finditer(text)]
    numbers = {a or b for link in links for a, b in LINKED_NUM.findall(link)}
    tickets = {m.group(0) for link in links for m in TICKET.finditer(link)
               if m.group(1) not in NOT_TICKETS}
    return numbers, tickets


def bare_references(text: str) -> list[str]:
    text = strip_quoted_code(text or "")
    numbers, tickets = linked_references(text)
    plain = text
    for pattern in (MD_LINK, AUTOLINK, BARE_URL):
        plain = pattern.sub(" ", plain)
    matches = [m for m in PR_REF.finditer(plain)
               if m.group(0).rsplit("#", 1)[-1] not in numbers]
    matches += [m for m in TICKET.finditer(plain)
                if m.group(1) not in NOT_TICKETS and m.group(0) not in tickets]
    return list(dict.fromkeys(m.group(0) for m in sorted(matches, key=lambda m: m.start())))


def final_message(payload: dict) -> str:
    """Advisory input only: never fall back to a transcript."""
    text = payload.get("last_assistant_message")
    return text if isinstance(text, str) else ""


# Shared transcript reader used by other hooks. The advisory uses final_message instead.
def last_message(payload: dict) -> str:
    text = payload.get("last_assistant_message")
    if isinstance(text, str):
        return text
    path = payload.get("transcript_path")
    if not path:
        return ""
    last = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if entry.get("type") != "assistant" or entry.get("isSidechain"):
                    continue
                content = (entry.get("message") or {}).get("content")
                parts = [content] if isinstance(content, str) else [
                    c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text"]
                joined = "\n".join(p for p in parts if p)
                if joined.strip():
                    last = joined
    except OSError:
        return ""
    return last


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
    if isinstance(payload, dict):
        refs = bare_references(final_message(payload))
        if refs:
            print(advice(refs), file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # fail open even when an explicit draft cannot be read
        sys.exit(0)
