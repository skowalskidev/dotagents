#!/usr/bin/env python3
"""Read a Claude Code session transcript incrementally, so no hook re-parses a multi-day session on every call.

WHY: on 9 Dec 2026 an orchestrator session's transcript reached 136 MB. bin/typed_messages.py typed_messages()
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

API: fold(path, name, version, init, step) -> (state, Streams); fold_memory(path, init, step); mark(f, offset) and
read_before(f, mark) for a caller that keeps its own offset; tail_lines(path, n); reverse_lines(path);
lines_since(path, when); last_assistant_text(path, joiner); key_dir(path).  CLI: stat <transcript> | rebuild <transcript>.
"""
from __future__ import annotations

import datetime
import contextlib
import fcntl
import hashlib
import json
import os
import re
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402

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


def mark(f, offset: int) -> list:
    """What read_before() compares later: the file's identity, its first block and the block that ends at offset."""
    return [os.fstat(f.fileno()).st_ino, _head(f), _tail(f, offset), offset]


def read_before(f, saved) -> int:
    """How far the file was read when `saved` (a mark()) was taken, if that part is still there unchanged: 0 for a new
    inode, a shorter file, or a changed first or last-read block. The same rule a fold restarts by."""
    try:
        ino, head, tail, offset = saved
        st = os.fstat(f.fileno())
        if ino == st.st_ino and offset <= st.st_size and head == _head(f) and tail == _tail(f, offset):
            return offset
    except (ValueError, TypeError):
        pass
    return 0


class Deferred(RuntimeError):
    """An advisory reader needs more time or bytes; leave the existing index intact."""


class Busy(Deferred):
    """Another process holds the index lock right now."""


def read_index_text(path, limit):
    if limit is None:
        return path.read_text(encoding="utf-8")
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise Deferred("index exceeds advisory read budget")
    return data.decode("utf-8")


class Streams:
    """Append-only side files of one fold. Reads see the file plus what this call appended; writes land on save."""

    def __init__(self, base, fresh: bool, max_bytes=None):
        self.max_bytes = max_bytes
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
                    disk = read_index_text(self.path(stream), self.max_bytes)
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


def _entries(f, offset: int, max_bytes=None, chunk=None):
    """(entries, new offset): every complete JSON line from offset on; a partial last line is left for later."""
    f.seek(offset)
    if chunk:
        data = f.read(chunk)
        if len(data) == chunk and b"\n" not in data:
            data += f.readline()  # Preserve one oversized native record rather than publish a partial one.
    else:
        data = f.read() if max_bytes is None else f.read(max_bytes + 1)
    if max_bytes is not None and len(data) > max_bytes:
        raise Deferred("transcript exceeds advisory read budget")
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


def fold(path: str, name: str, version, init, step, streams=(), *, max_bytes=None, checkpoint_bytes=None,
         budget_s=None):
    """Advance a complete fold. Background maintenance commits progress a chunk at a time. With budget_s it saves each
    chunk and raises Deferred once the time is spent, so a caller under a hook timeout resumes there next call
    instead of being killed and starting over from byte 0."""
    stop = None if budget_s is None else time.monotonic() + budget_s
    if stop is not None and checkpoint_bytes is None:
        checkpoint_bytes = 4 * CHUNK
    if checkpoint_bytes is None and os.environ.get("AGENT_PROMPT_BACKGROUND") == "1":
        checkpoint_bytes = 4 * CHUNK
    while True:
        try:
            state, out, more = _fold_chunk(path, name, version, init, step, streams, max_bytes, checkpoint_bytes)
        except Busy:
            # Another process holds this index. A caller with a budget waits for it, so its check still runs.
            if stop is None or time.monotonic() >= stop:
                raise
            time.sleep(0.05)
            continue
        if not more:
            return state, out
        if stop is not None and time.monotonic() >= stop:
            raise Deferred("transcript index is catching up")


def _fold_chunk(path, name, version, init, step, streams, max_bytes, chunk):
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
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if max_bytes is not None or chunk else 0))
            except BlockingIOError as exc:
                raise Busy("transcript index is busy") from exc
            try:
                saved = json.loads(read_index_text(Path(f"{base}.json"), max_bytes))
            except (OSError, ValueError):
                saved = {}
            head = _head(f)
            fresh = (saved.get("v") != version or saved.get("ino") != st.st_ino or saved.get("head") != head
                     or not isinstance(saved.get("offset"), int) or saved["offset"] > st.st_size
                     or saved.get("tail") != _tail(f, saved["offset"]))
            out = Streams(base, fresh, max_bytes)
            if not fresh:
                # A terminated worker may have appended streams just before its JSON checkpoint.
                for stream, end in saved.get("stream_ends", {}).items():
                    p = out.path(stream)
                    size = p.stat().st_size if p.exists() else 0
                    if size < end:
                        fresh = True
                        out = Streams(base, True, max_bytes)
                        break
                    if size > end:
                        with p.open("r+b") as dst:
                            dst.truncate(end)
            state = init() if fresh else saved["state"]
            offset = 0 if fresh else saved["offset"]
            if max_bytes is not None and st.st_size - offset > max_bytes:
                raise Deferred("transcript index needs backfill")
            entries, new_offset = _entries(f, offset, max_bytes, chunk)
            for e in entries:
                state = step(state, e, out)
            if fresh or new_offset != offset:
                known = set(streams) | set(out.buf)
                def ends():
                    return {key: out.path(key).stat().st_size if out.path(key).exists() else 0 for key in known}
                if chunk and not fresh and known and "stream_ends" not in saved:
                    atomic_file.write_text(f"{base}.json", json.dumps(dict(saved, stream_ends=ends())), mode=0o600)
                out.flush(known)
                atomic_file.write_text(f"{base}.json", json.dumps(
                    {"v": version, "offset": new_offset, "ino": st.st_ino, "head": head, "tail": _tail(f, new_offset),
                     "path": os.path.realpath(path), "state": state, "stream_ends": ends()}), mode=0o600, encoding="utf-8")
            return state, out, bool(chunk and new_offset > offset and offset + chunk < st.st_size and new_offset < st.st_size)
        finally:
            lock.close()


def fold_memory(path: str, init, step):
    """fold's result with no sidecar: the whole file parsed in memory (the fallback when the index cannot be used)."""
    if os.environ.get("AGENT_PROMPT_BACKGROUND") == "1":
        raise Deferred("deferred index cannot backfill without its persistent checkpoint")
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


def offset_rows(path, name, version, select):
    """Selected native rows, decoded once. Persist only byte ranges, source marks and boolean scan state.

    select(row, state) must depend only on native event shape, never a privacy verdict. Recovered
    rows still need every consumer guard. A broken/unwritable sidecar falls back to a streaming scan.
    A valid unterminated JSON tail is visible now but is never checkpointed before its newline.
    """
    pair = struct.Struct("<QQ")
    emitted = False
    with open(path, "rb") as source:
        try:
            directory = key_dir(path)
            if any(p.is_symlink() for p in (directory, *directory.parents)):
                raise OSError("symlink index directory")
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            base = directory / name
            if any(Path(f"{base}.{suffix}").is_symlink() for suffix in ("lock", "json", "offsets")):
                raise OSError("symlink index file")
            lock = os.fdopen(os.open(f"{base}.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "a")
            os.fchmod(lock.fileno(), 0o600)
            with lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    saved = json.loads(read_index_text(Path(f"{base}.json"), 64 * 1024))
                except (OSError, ValueError, Deferred):
                    saved = {}
                if not isinstance(saved, dict):
                    saved = {}
                saved_mark = saved.get("mark")
                if not (isinstance(saved_mark, list) and len(saved_mark) == 4 and type(saved_mark[0]) is int
                        and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) for value in saved_mark[1:3])
                        and type(saved_mark[3]) is int and saved_mark[3] >= 0):
                    saved = {}
                offset = read_before(source, saved.get("mark"))
                ranges = Path(f"{base}.offsets")
                count = saved.get("count", 0)
                valid = (saved.get("v") == version and offset > 0 and type(count) is int and count >= 0
                         and ranges.exists() and ranges.stat().st_size >= count * pair.size
                         and isinstance(saved.get("state"), dict)
                         and all(type(v) is bool for v in saved["state"].values()))
                state = dict(saved["state"]) if valid else {}
                if not valid:
                    offset, count = 0, 0
                with os.fdopen(os.open(ranges, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b") as index:
                    os.fchmod(index.fileno(), 0o600)
                    digest, previous = hashlib.sha256(), 0
                    # Validate every saved range before returning any cached row. No transcript-size allocation.
                    if valid:
                        for _ in range(count):
                            block = index.read(pair.size)
                            start, length = pair.unpack(block)
                            if start < previous or length == 0 or start + length > offset:
                                valid = False
                                break
                            previous = start + length
                            digest.update(block)
                        valid = valid and digest.hexdigest() == saved.get("ranges_digest")
                    if not valid:
                        offset, count, state = 0, 0, {}
                    digest = hashlib.sha256()
                    index.truncate(count * pair.size)
                    index.seek(0)
                    for _ in range(count):
                        block = index.read(pair.size)
                        digest.update(block)
                        start, length = pair.unpack(block)
                        if start + length > offset:
                            raise ValueError("invalid native offset")
                        source.seek(start)
                        row = json.loads(source.read(length))
                        if isinstance(row, dict):
                            emitted = True
                            yield row
                    index.seek(0, os.SEEK_END)
                    source.seek(offset)
                    while True:
                        start = source.tell()
                        line = source.readline()
                        if not line or not line.endswith(b"\n"):
                            break
                        offset = source.tell()
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and select(row, state):
                            block = pair.pack(start, len(line))
                            index.write(block)
                            digest.update(block)
                            count += 1
                            emitted = True
                            yield row
                    index.flush()
                    with contextlib.suppress(OSError):
                        atomic_file.write_text(f"{base}.json", json.dumps({"v": version, "mark": mark(source, offset),
                                               "count": count, "state": state, "ranges_digest": digest.hexdigest()}), mode=0o600)
                    source.seek(offset)
                    tail = source.readline()
                    if tail and not tail.endswith(b"\n"):
                        with contextlib.suppress(ValueError):
                            row = json.loads(tail)
                            if isinstance(row, dict) and select(row, state):
                                yield row
                return
        except (OSError, ValueError, TypeError, struct.error):
            if emitted:
                raise  # A partial read must never be followed by duplicate fallback output.
            # No output has been yielded for ordinary cache creation/validation failures.
            # Selection and privacy are repeated from the exact same supplied source.
            source.seek(0)
            state = {}
            for line in source:
                with contextlib.suppress(ValueError):
                    row = json.loads(line)
                    if isinstance(row, dict) and select(row, state):
                        yield row


def reverse_lines(path: str, *, max_bytes=None):
    """The transcript's lines (bytes), newest first, read backwards in 1 MB chunks: the cost is what the caller reads."""
    try:
        f = open(path, "rb")
    except OSError:
        return
    with f:
        pos = f.seek(0, os.SEEK_END)
        floor = 0 if max_bytes is None else max(0, pos - max_bytes)
        rest = b""
        while pos > floor:
            step = min(CHUNK, pos - floor)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + rest
            parts = buf.split(b"\n")
            rest = parts[0]
            for line in reversed(parts[1:]):
                if line.strip():
                    yield line
        if floor == 0 and rest.strip():
            yield rest


_STAMP = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')
OLDER_BYTES = 8 << 20  # so much older text in a row ends the look back: a few lines can stand out of order


def lines_since(path: str, since: float, older_bytes=OLDER_BYTES):
    """The transcript's lines (bytes) from `since` (epoch seconds) on, newest first, those without a time included. It reads from the end back
    and stops at older text, so a transcript of months costs its last day."""
    older = 0
    for line in reverse_lines(path):
        stamp = _STAMP.search(line)
        try:
            at = datetime.datetime.fromisoformat(stamp[1].decode("ascii", "replace").replace("Z", "+00:00")) if stamp else None
        except ValueError:
            at = None
        if at and (at if at.tzinfo else at.replace(tzinfo=datetime.timezone.utc)).timestamp() < since:
            older += len(line)
            if older > older_bytes:
                return
            continue
        older = 0 if stamp else older
        yield line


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
