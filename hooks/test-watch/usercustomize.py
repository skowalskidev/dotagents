"""Loaded by every Python a config test starts (hooks/config-contract.test.py run): it notes each write into the live state folders of
this machine, so a test that forgets its own folder is named with the file. It stops nothing and never fails its process.

LIVE_WRITES is the note file, LIVE_ROOTS the folders, with the real home written out: a test that sets another HOME is right to write there."""
import os
import sys

_note, _roots = os.environ.get("LIVE_WRITES"), tuple(r for r in os.environ.get("LIVE_ROOTS", "").split(os.pathsep) if r)
_WRITES = {"os.mkdir": 0, "os.rename": 1, "os.remove": 0, "os.rmdir": 0, "os.link": 1, "os.symlink": 1, "os.truncate": 0, "sqlite3.connect": 0}


def _watch(event, args, _seen=set()):  # noqa: B006
    if event == "open":
        path, mode, flags = args
        if not (isinstance(mode, str) and set(mode) & set("wax+") or isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
            return
    elif event in _WRITES:
        path = args[_WRITES[event]]
    else:
        return
    try:
        path = os.path.abspath(os.fsdecode(path))
    except (TypeError, ValueError, OSError):
        return
    if path.endswith(".lock") or event == "os.mkdir" and os.path.isdir(path):
        return  # a lock holds no content, and a folder that is there is not made again
    if path.startswith(_roots) and path not in _seen:
        _seen.add(path)
        out = os.open(_note, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.write(out, f"{os.path.basename((getattr(sys, 'orig_argv', None) or sys.argv or ['?'])[-1])[:80]}\t{(sys.argv or ['?'])[0][-90:]}\t{path}\n".encode())
        os.close(out)


if _note and _roots:
    sys.addaudithook(_watch)
