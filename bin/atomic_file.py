#!/usr/bin/env python3
"""Atomic replacement of a state file that several sessions write at once: the one owner of that pattern.

mainstream: tempfile.mkstemp + os.replace, Python stdlib, https://docs.python.org/3/library/tempfile.html#tempfile.mkstemp

A fixed temp name next to a shared file (path.with_suffix('.tmp')) races: two writers share one temp, the first
renames it away and the second's chmod or os.replace raises FileNotFoundError (the fix for bin/work_queue.py's Stop
hook crashing on parked.tmp six times in four sessions, 2026-12-11). Every write here gets its own temp from
mkstemp in the target's directory, so os.replace stays a same-filesystem rename(2): a reader sees the old file or
the new one, never a partial one, and the last writer wins.

API
  write_text(path, text, mode=None, encoding=None)   like Path.write_text, atomic
  write_bytes(path, data, mode=None)                 like Path.write_bytes, atomic
  replacing(path, mode=None)                         context manager yielding a temp Path to fill (gzip.open,
                                                     json.dump); committed on a clean exit, removed on an error
mode=None gives the file what a plain open() would (0o666 minus the umask); mkstemp alone would leave 0o600.
On any exception the temp is unlinked and the target keeps its old content. The target's directory must exist.
Stdlib only; runs under /usr/bin/python3 (3.9).
"""
import contextlib
import os
import tempfile
from pathlib import Path

_UMASK = os.umask(0o022)  # read once at import: os.umask has no read-only form
os.umask(_UMASK)
DEFAULT_MODE = 0o666 & ~_UMASK


@contextlib.contextmanager
def replacing(path, mode=None):
    """Yield a fresh temp Path beside `path`; on a clean exit fsync it, chmod it and os.replace it onto `path`."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    os.close(fd)
    try:
        yield Path(tmp)
        fd = os.open(tmp, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, DEFAULT_MODE if mode is None else mode)
        os.replace(tmp, str(path))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_text(path, text, mode=None, encoding=None):
    with replacing(path, mode) as tmp:
        with open(tmp, "w", encoding=encoding) as f:
            f.write(text)


def write_bytes(path, data, mode=None):
    with replacing(path, mode) as tmp:
        with open(tmp, "wb") as f:
            f.write(data)
