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
CODE_SPAN = re.compile(r"(?P<ticks>`+)(?!`).+?(?<!`)(?P=ticks)(?!`)", re.S)
MD_LINK = re.compile(r"!?\[(?:[^\[\]]|\[[^\[\]]*\])*\]\(\s*<?[a-z][a-z0-9+.-]*://[^)\s]*>?(?:\s+\"[^\"]*\")?\s*\)", re.I)
# A link label may contain code, and a code example may contain a link. The outer opener wins.
INLINE = re.compile(r'(?P<link>' + MD_LINK.pattern + ')|' + CODE_SPAN.pattern, re.I | re.S)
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


LITERAL_HASH = re.compile(r"\b(?:color\s*[:=]|step|line|rank|position|build number)\s*#\d+\b", re.I)
RUN_PREFIX = re.compile(r'\b(?:CI|workflow)\s+run\s+', re.I)
UNAVAILABLE = ' (link unavailable)'


def reference_matches(text, starts_with_run=False):
    for pattern in (CODE_SPAN, LITERAL_HASH):
        text = pattern.sub(lambda m: ' ' * len(m.group()), text)
    matches = list(PR_REF.finditer(text))
    matches.extend(m for m in TICKET.finditer(text) if m[1] not in NOT_TICKETS)
    run_offsets = {m.end() for m in RUN_PREFIX.finditer(text)}
    if starts_with_run:
        run_offsets.add(0)
    return [(m, m.start() in run_offsets and m.group().startswith('#'))
            for m in sorted(matches, key=lambda m: m.start())]


def destination_path(url):
    from urllib.parse import urlsplit, unquote
    try:
        return unquote(urlsplit(url).path)
    except ValueError:
        return ''


def covers(url, ref, is_run):
    path = destination_path(url)
    if is_run:
        target = re.fullmatch(r'/[^/]+/[^/]+/actions/runs/(\d+)(?:/.*)?', path, re.I)
        return bool(target and target[1] == ref[1:])
    if '#' in ref:
        repo, number = ref.split('#')
        target = re.fullmatch(r'/([^/]+/[^/]+)/(?:pull|issues)/(\d+)/?',path,re.I)
        return bool(target and target[2]==number and (not repo or repo.casefold()==target[1].casefold()))
    return bool(re.search(r'(?<![\w-])'+re.escape(ref)+r'(?![\w-])',path,re.I))


def transform_references(text, urls=None):
    """Render or diagnose the same token stream. Source Markdown establishes only its own target."""
    missing = []
    def plain(value, destination=None, starts_with_run=False):
        refs = reference_matches(value, starts_with_run)
        pieces = []
        end = 0
        for m, is_run in refs:
            token = m.group()
            pieces.append(value[end:m.start()])
            end = m.end()
            if value.startswith(UNAVAILABLE,end):
                pieces.append(token)
                continue
            url = destination if destination and covers(destination,token,is_run) else None
            if urls is not None and not url and not is_run:
                candidate = urls.get(token.split('#')[-1] if '#' in token else token)
                if candidate and covers(candidate,token,is_run):
                    url = candidate
            if url:
                pieces.append('['+token+']('+url+')')
            else:
                missing.append(token)
                pieces.append(token+(UNAVAILABLE if urls is not None else ''))
        return ''.join(pieces)+value[end:]

    def link(value, starts_with_run):
        label, _, tail = value.partition('](')
        start = 2 if label.startswith('![') else 1
        label = label[start:]
        dest = tail[:-1].strip().split()[0].strip('<>')
        refs = reference_matches(label, starts_with_run)
        covered = [covers(dest, m.group(), is_run) for m, is_run in refs]
        if all(covered):
            return value
        # A single opaque source link already identifies its own label. A label with
        # several distinct IDs cannot use that opaque destination as proof for all of them.
        if len(refs)==1 and not TICKET.search(destination_path(dest).replace('/',' ')) and not re.search(r'/(pull|issues)/\d+',dest):
            return value
        normalized = plain(label, dest, starts_with_run)
        if urls is not None and not any(covered):
            normalized += ' [Source]('+dest+')'
        return normalized

    spans = [(text or '',False)]
    for pattern in (QUOTED_TOOL,FENCE,OPEN_FENCE,BLOCKQUOTE,INLINE,AUTOLINK,BARE_URL):
        result = []
        for value, done in spans:
            if done:
                result.append((value,done))
                continue
            end=0
            for m in pattern.finditer(value):
                result.append((value[end:m.start()],False))
                kind = MD_LINK if pattern is INLINE and m['link'] is not None else pattern
                result.append((m.group(), kind))
                end=m.end()
            result.append((value[end:],False))
        spans=result
    output = []
    run_offsets = {m.end() for m in RUN_PREFIX.finditer(text or '')}
    offset = 0
    for value, kind in spans:
        start = offset
        offset += len(value)
        if kind is MD_LINK:
            value = link(value, start in run_offsets)
        elif not kind:
            value = plain(value)
        output.append(value)
    return ''.join(output), missing


def bare_references(text: str) -> list[str]:
    return transform_references(text)[1]


REPLY_ITEM = re.compile(r"^(?:merge|close|hold|ship|deploy|review|revert|cancel|land|flag|skip|keep|reopen|approve|test)\b(?:[\s,&]|and|when|if|ready|#)*?(?=#?\d{3,6}\b)", re.I)
ITEM_NUMBER = re.compile(r"(?<![\w./:-])#?(\d{3,6})(?![\w/:-])")
POINTS_BACK = re.compile(r"\b(?:still (?:open|waiting|with you|need(?:s|ed)?)|open with you|waits? on you|waiting on you|left with you|unanswered)\b", re.I)
SAYS_NOTHING = frozenset("still open with you waiting on wait waits left unanswered need needs needed your reply replies say type answer word words or and the a "
                         "to for in of it is are part call action from before same as above earlier also both all one two three four then now".split())


def _says(line: str) -> int:
    """Words of a line that tell him something: no reply words, item numbers, URLs or pointers back."""
    line = BARE_URL.sub(" ", CODE_SPAN.sub(" ", re.sub(r"\]\([^)]*\)", "] ", line)))
    return len([w for w in re.findall(r"[A-Za-z][A-Za-z'\u2019-]+", TICKET.sub(" ", line)) if w.lower() not in SAYS_NOTHING])


def bare_reply_words(text: str) -> list[str]:
    """Reply words he cannot act on from the line they stand in (references/tldr-report-formats.md § Links). An item number in
    them needs its link and what it does in the same line; words with no number, on a line that points back to an older ask,
    need their subject. WHY: "Still open with you: `merge 12`, `merge 34` and `picks yes`" passed as code (2026-12-23)."""
    for pattern in (QUOTED_TOOL, FENCE, OPEN_FENCE, BLOCKQUOTE):
        text = pattern.sub(" ", text or "")
    found = []
    for line in text.splitlines():
        spans = [m.group().strip("` ") for m in CODE_SPAN.finditer(line)]
        urls = re.findall(r"[a-z][a-z0-9+.-]*://[^\s<>()\[\]]+", line, re.I)
        items = [x for x in spans if REPLY_ITEM.match(x)]
        plain = [x for x in spans if x not in items and re.fullmatch(r"[A-Za-z][\w' -]{1,40}", x) and " " in x] if POINTS_BACK.search(line) else []
        told = _says(line)
        for span in items:
            bare = [n for n in ITEM_NUMBER.findall(span) if not any(covers(u, "#" + n, False) for u in urls)]
            if bare:
                found.append(f"`{span}` has no link for " + ", ".join("#" + n for n in bare))
            elif told < 3:
                found.append(f"`{span}` does not say what it does")
        if plain and told < 3:
            found += [f"`{x}` does not say what it is about" for x in plain]
    return found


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


def record_observation(payload):
    """Record counts from an actual delivered reply, never its private text. A link the screen added (hooks/link-display.py) counts,
    by the rule of bin/noticed.py; the start of the chat's id finds the reply behind a miss."""
    if not isinstance(payload, dict) or payload.get('hook_event_name') != 'Stop':
        return
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'bin'))
    from agent_door import reader
    if reader(payload=payload) == 'agent':
        return
    text = final_message(payload)
    stripped=strip_quoted_code(text)
    refs=reference_matches(stripped)
    if not text or not refs:
        return  # A reply without references is not a real-use opportunity.
    import time
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'bin'))
    import noticed
    import orchestrator_log
    chat, now = str(payload.get('session_id') or ''), time.time()
    bare = bare_references(text)
    left = noticed.still_bare(bare, chat, now, noticed.shown_links(now - noticed.SHOWN_S))
    missing = sum(ref in left for ref in bare)  # each mention counts, as before
    unavailable=sum(stripped.startswith(UNAVAILABLE,m.end()) for m,_ in refs)
    orchestrator_log._append([dict(t='status-links-observed', policy_id='per-mention-v1',
        epoch=now, chat=chat[:8], unlinked=missing, unavailable=unavailable, fully_linked=missing==0 and unavailable==0)],
        orchestrator_log.log_path())


def main() -> int:
    if sys.argv[1:] == ['--record-observation']:
        record_observation(json.loads(sys.stdin.read() or '{}'))
        return 0
    if len(sys.argv) >= 3 and sys.argv[1] == "--check":
        text = sys.stdin.read() if sys.argv[2] == "-" else Path(sys.argv[2]).read_text(encoding="utf-8")
        refs = bare_references(text)
        print(advice(refs) if refs else "ok")
        return 0
    if os.environ.get("BARE_REFERENCE_ADVISORY") != "1":
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'bin'))
    from agent_door import reader
    if reader(payload=payload) == 'agent':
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
