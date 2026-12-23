#!/usr/bin/env python3
"""Adds the link a reply forgot, while Claude Code shows it (MessageDisplay `displayContent`, display only).

Simon, 2026-12-23: "you're still not providing links alywas". Asking the agent for a second reply costs a turn and
refusing one stalls it, so the text on screen is completed instead: `#123` becomes a link into the repository the session
works in, a ticket key one into the tracker named by `ticketUrls` in the untracked identity file, and reply words such as
`merge 123` get the link behind them. Code, quotes and existing links stay as they are. Any failure shows the original.
"""
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FENCE_LINE = re.compile(r"^[ \t]*(`{3,}|~{3,})")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def tickets():
    try:
        path = os.environ.get("AGENT_IDENTITY_FILE") or HERE.parent / "identity.local.json"
        return json.loads(Path(path).read_text()).get("ticketUrls") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def url_of(token, slug, trackers):
    """The page of one reference, or '' when nothing says where it lives."""
    if "#" in token:
        repo, number = token.split("#")
        repo = repo or slug
        # One or two digits are more often a step or a rank than a PR of a repository this old.
        return f"https://github.com/{repo}/pull/{number}" if repo.count("/") == 1 and len(number) > 2 else ""
    base = trackers.get(token.split("-")[0])
    return base.rstrip("/") + "/" + token if base else ""


def linked(text, slug, trackers, guard):
    """One stretch of text outside code fences."""
    found = {t: url_of(t, slug, trackers) for t in guard.bare_references(text)}
    urls = {t.split("#")[-1] if "#" in t else t: u for t, u in found.items() if u}
    text = guard.transform_references(text, urls)[0].replace(guard.UNAVAILABLE, "") if urls else text
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if guard.BLOCKQUOTE.match(line):
            continue
        seen = re.findall(r"[a-z][a-z0-9+.-]*://[^\s<>()\[\]]+", line, re.I)
        def behind(m):
            words = m.group().strip("` ")
            numbers = guard.ITEM_NUMBER.findall(words) if guard.REPLY_ITEM.match(words) else []
            new = [(n, url_of("#" + n, slug, trackers)) for n in dict.fromkeys(numbers)
                   if not any(guard.covers(u, "#" + n, False) for u in seen)]
            seen.extend(u for _, u in new if u)
            links = ", ".join(f"[#{n}]({u})" for n, u in new if u)
            return m.group() + (f" ({links})" if links else "")
        lines[i] = guard.CODE_SPAN.sub(behind, line)
    return "".join(lines)


def outside_code(text, fence, change):
    """(changed text, the fence still open after it); `fence` is the marker left open by an earlier batch."""
    out, plain = [], []
    def flush():
        if plain:
            out.append(change("".join(plain)))
            plain.clear()
    for line in text.splitlines(keepends=True):
        mark = FENCE_LINE.match(line)
        if fence:
            out.append(line)
            if mark and mark[1].startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif mark:
            flush()
            out.append(line)
            fence = mark[1]
        else:
            plain.append(line)
    flush()
    return "".join(out), fence


def state_file(message):
    folder = Path(tempfile.gettempdir()) / f"agents-link-display-{os.getuid()}"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder / re.sub(r"[^\w-]", "", message)[:64]


def main():
    payload = json.loads(sys.stdin.read())
    text, message = payload.get("delta") or "", str(payload.get("message_id") or "")
    state = state_file(message)
    fence = state.read_text() if payload.get("index") and state.is_file() else ""
    guard = load("bare_reference_guard", HERE / "bare-reference-guard.py")
    slug = load("monitoring_only", HERE.parent / "bin" / "monitoring_only.py").origin_slug(payload.get("cwd") or os.getcwd())
    new, fence = outside_code(text, fence, lambda part: linked(part, slug, tickets(), guard))
    if fence and not payload.get("final"):
        for old in state.parent.iterdir():  # a message cut off inside a code block never closes its own file
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink(missing_ok=True)
        state.write_text(fence)
    else:
        state.unlink(missing_ok=True)
    if new != text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "MessageDisplay", "displayContent": new}}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # the original text is shown; the reason goes to the debug output
        print(f"link-display: {type(exc).__name__}: {exc}", file=sys.stderr)
