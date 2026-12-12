#!/usr/bin/env python3
"""Read a Claude Code session transcript incrementally, so no hook re-parses a multi-day session on every call.

WHY: on 9 Dec 2026 an orchestrator session's transcript reached 136 MB. git-commit-guard.py typed_messages()
re-parsed all of it on every `gh pr merge` (9.1 s of the guard's 22 s budget) and `gh pr merge` was refused
"the merge check ran out of time" 4+ times that day; routing_check.py took 15.6 s at Stop (its hook budget is 15).

PRACTICE (primary sources, references/session-performance.md § Transcript index):
  - Claude Code appends every message to `~/.claude/projects/<project>/<session>.jsonl` and may set a transcript
    aside (`.superseded-<ts>`), so the file is append-only until it is replaced (code.claude.com/docs/en/claude-directory).
  - Log shippers keep a registry of the last byte offset per file and continue from it after a restart
    (Filebeat "continues each harvester at the last known position"; Fluent Bit tail `DB`).
  - Event sourcing: state is a fold over the log; a snapshot plus the events after it gives the same state
    (martinfowler.com/eaaDev/EventSourcing.html).
So: each consumer is a named FOLD (initial state + a step per entry), persisted with the byte offset it consumed.
A call reads only the bytes appended since, and only up to the last complete line (the transcript is written
asynchronously, so a partial last line waits for the next call). A different inode, a shorter file, or a changed
first block or last-read block means the file was replaced: the fold restarts from byte 0.

Sidecar: the session's own folder, <transcript dir>/<session>/index/ (Claude Code keeps subagents/ and tool-results/
there and removes it with the transcript), or $TRANSCRIPT_INDEX_HOME/<session>-<path hash>/ when that is set:
  <fold>.json        {"v", "offset", "ino", "head", "state"}  rewritten atomically under <fold>.lock (flock)
  <fold>.<stream>    append-only text a fold writes (the typed-message log, the assistant-text corpus)
The index is a cache of the transcript, except the typed-message stream: bin/state_retention.py copies it to a gzip
archive once the session idles, so Simon's typed words outlive Claude Code's cleanupPeriodDays sweep.

API: fold(path, name, version, init, step) -> (state, Streams); fold_memory(path, init, step); tail_lines(path, n); reverse_lines(path);
last_assistant_text(path, joiner); key_dir(path).  CLI: stat <transcript> | rebuild <transcript>.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sys
from pathlib import Path

HOME = os.environ.get("TRANSCRIPT_INDEX_HOME", "")
HEAD_BYTES = 4096
CHUNK = 1 << 20


def key_dir(path: str) -> Path:
    real = Path(os.path.realpath(path))
    if HOME:
        return Path(HOME) / f"{real.stem[:64]}-{hashlib.sha1(str(real).encode()).hexdigest()[:10]}"
    return real.parent / real.stem / "index"


def _head(f) -> str:
    f.seek(0)
    return hashlib.sha1(f.read(HEAD_BYTES)).hexdigest()


def _tail(f, offset: int) -> str:
    """The hash of the HEAD_BYTES before offset: the bytes already folded must still be there, unchanged."""
    f.seek(max(0, offset - HEAD_BYTES))
    return hashlib.sha1(f.read(offset - max(0, offset - HEAD_BYTES))).hexdigest()


class Streams:
    """Append-only side files of one fold. Reads see the file plus what this call appended; writes land on save."""

    def __init__(self, base, fresh: bool):
        self.base, self.fresh, self.buf, self.cache = base, fresh, {}, {}

    def path(self, stream: str) -> Path:
        return Path(f"{self.base}.{stream}")

    def append(self, stream: str, text: str) -> None:
        self.buf.setdefault(stream, []).append(text)
        if stream in self.cache:
            self.cache[stream] += text

    def read(self, stream: str) -> str:
        if stream not in self.cache:
            disk = ""
            if not self.fresh and self.base is not None:
                try:
                    disk = self.path(stream).read_text(encoding="utf-8")
                except OSError:
                    disk = ""
            self.cache[stream] = disk + "".join(self.buf.get(stream, []))
        return self.cache[stream]

    def lines(self, stream: str) -> list:
        return [x for x in self.read(stream).split("\n") if x]

    def flush(self, known: set) -> None:
        if self.base is None:
            return
        for stream in known | set(self.buf):
            p = self.path(stream)
            if self.fresh and p.exists():
                p.unlink()
            text = "".join(self.buf.get(stream, []))
            if text:
                with open(p, "a", encoding="utf-8") as f:
                    f.write(text)
                os.chmod(p, 0o600)
        self.buf, self.cache, self.fresh = {}, {}, False


def _entries(f, offset: int):
    """(entries, new offset): every complete JSON line from offset on; a partial last line is left for later."""
    f.seek(offset)
    data = f.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    out = []
    for line in data[:end].split(b"\n"):
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    return out, offset + end + 1


def fold(path: str, name: str, version, init, step, streams=()):
    """(state, Streams) of fold `name` over the transcript at `path`: init() is the empty state, step(state, entry,
    streams) consumes one entry in file order and returns the new state. Only bytes appended since the last call are
    parsed. `version` changes (a code change to step) rebuild from byte 0. Raises OSError when path is unreadable."""
    with open(path, "rb") as f:
        st = os.fstat(f.fileno())
        d = key_dir(path)
        d.mkdir(parents=True, exist_ok=True)
        base = d / name
        lock = open(f"{base}.lock", "a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                saved = json.loads(Path(f"{base}.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved = {}
            head = _head(f)
            fresh = (saved.get("v") != version or saved.get("ino") != st.st_ino or saved.get("head") != head
                     or not isinstance(saved.get("offset"), int) or saved["offset"] > st.st_size
                     or saved.get("tail") != _tail(f, saved["offset"]))
            state = init() if fresh else saved["state"]
            offset = 0 if fresh else saved["offset"]
            out = Streams(base, fresh)
            entries, new_offset = _entries(f, offset)
            for e in entries:
                state = step(state, e, out)
            if fresh or new_offset != offset:
                out.flush(set(streams))
                tmp = Path(f"{base}.json.tmp")
                tmp.write_text(json.dumps({"v": version, "offset": new_offset, "ino": st.st_ino, "head": head,
                                           "tail": _tail(f, new_offset),
                                           "path": os.path.realpath(path), "state": state}), encoding="utf-8")
                os.chmod(tmp, 0o600)
                os.replace(tmp, f"{base}.json")
            return state, out
        finally:
            lock.close()


def fold_memory(path: str, init, step):
    """fold's result with no sidecar: the whole file parsed in memory (the fallback when the index cannot be used)."""
    out, state = Streams(None, True), init()
    try:
        with open(path, "rb") as f:
            entries, _ = _entries(f, 0)
            f.seek(0, os.SEEK_END)
    except OSError:
        return state, out
    for e in entries:
        state = step(state, e, out)
    return state, out


def reverse_lines(path: str):
    """The transcript's lines (bytes), newest first, read backwards in 1 MB chunks: the cost is what the caller reads."""
    try:
        f = open(path, "rb")
    except OSError:
        return
    with f:
        pos = f.seek(0, os.SEEK_END)
        rest = b""
        while pos > 0:
            step = min(CHUNK, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + rest
            parts = buf.split(b"\n")
            rest = parts[0]
            for line in reversed(parts[1:]):
                if line.strip():
                    yield line
        if rest.strip():
            yield rest


def tail_lines(path: str, n: int) -> list:
    """The last n non-empty lines as text, oldest first (what read_text().splitlines()[-n:] gave, minus blanks)."""
    out = []
    for line in reverse_lines(path):
        out.append(line.decode("utf-8", errors="replace"))
        if len(out) >= n:
            break
    return out[::-1]


def content_text(content) -> str:
    """The typed text of a message's content: a string as is, or the text blocks of a block list joined by newlines.
    Image and other blocks are dropped: a queued message with a screenshot holds base64 data, and str() of the list
    fed 200 KB of it to every prompt regex (2026-12-12: `kpi.py session` ran past 15 min on such prompts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def last_assistant_text(path: str, joiner: str = "\n") -> str:
    """The newest non-empty main-chain assistant text, found by reading the file from its end."""
    for line in reverse_lines(path):
        if b'"assistant"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get("type") != "assistant" or e.get("isSidechain"):
            continue
        parts = (e.get("message") or {}).get("content")
        text = (joiner.join(str(c.get("text", "")) for c in parts if isinstance(c, dict) and c.get("type", "text") == "text")
                if isinstance(parts, list) else str(parts or ""))
        if text.strip():
            return text
    return ""


def main(argv: list) -> int:
    if len(argv) >= 2 and argv[0] in ("stat", "rebuild"):
        d = key_dir(argv[1])
        if argv[0] == "rebuild":
            for p in d.glob("*.json"):
                p.unlink()
        rows = {p.name: p.stat().st_size for p in sorted(d.glob("*"))} if d.is_dir() else {}
        print(json.dumps({"dir": str(d), "files": rows}, indent=1))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
