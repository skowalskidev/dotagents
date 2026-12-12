#!/usr/bin/env python3
"""Offline tests for bin/atomic_file.py: atomic replacement of a state file several sessions write at once.

Covers: 20 processes x 50 writes to one path never raise and leave valid JSON from one writer and no temp
behind; the control (the old fixed-name `path.with_suffix('.tmp')` writer, copied below) raises under the same
load, which is the 2026-12-11 parked.tmp Stop-hook crash; a failed write leaves the old content and no temp;
replacing() commits on a clean exit and removes its temp on an error; mode=None gives the umask default and
mode=0o600 gives 0600; text comes back byte for byte.
"""
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import atomic_file  # noqa: E402

FAILS = []
WRITERS, WRITES = 20, 50


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


# One child: wait for a shared start time, then write WRITES payloads with the chosen writer. Exit 1 on any raise.
CHILD = r'''
import json, os, sys, time, traceback
from pathlib import Path
sys.path.insert(0, sys.argv[1])
path, kind, me, start, writes = Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), float(sys.argv[5]), int(sys.argv[6])

def old_write(path, text):  # the pre-fix pattern in bin/machine_allocator.py _write_rows
    tmp = path.with_suffix('.tmp')
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    tmp.replace(path)

if kind == "new":
    import atomic_file
    write = lambda p, t: atomic_file.write_text(p, t, mode=0o600)
else:
    write = old_write
while time.time() < start:
    pass
try:
    for i in range(writes):
        write(path, json.dumps({"writer": me, "i": i, "pad": "x" * 2000}))
except Exception:
    traceback.print_exc()
    sys.exit(1)
'''


def race(kind):
    """Run WRITERS processes of WRITES writes each at one path; return (stderr of each failed child, final text,
    dir listing)."""
    d = Path(tempfile.mkdtemp(prefix="atomic-file-test."))
    path = d / "parked.json"
    path.write_text("{}")
    start = time.time() + 1.0
    procs = [subprocess.Popen([sys.executable, "-c", CHILD, str(HERE), str(path), kind, str(n), str(start),
                               str(WRITES)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
             for n in range(WRITERS)]
    errors = [p.communicate()[1] for p in procs]
    failed = [e for p, e in zip(procs, errors) if p.returncode != 0]
    listing = sorted(x.name for x in d.iterdir())
    text = path.read_text()
    shutil.rmtree(d)
    return failed, text, listing


# 1. Concurrent writers with the helper: no raise, valid final JSON from one writer, no temp left.
failed, text, listing = race("new")
check(not failed, f"atomic_file: {len(failed)} of {WRITERS} writers raised: {failed[:1]}")
try:
    final = json.loads(text)
    check(final.get("i") == WRITES - 1 and 0 <= final.get("writer", -1) < WRITERS,
          f"final file is the last write of one writer: {text[:80]!r}")
except ValueError:
    check(False, f"final file is not valid JSON: {text[:80]!r}")
check(listing == ["parked.json"], f"no temp file left beside the target: {listing}")

# 2. Control: the old fixed-name writer raises under the same load (up to 3 rounds, so a quiet run cannot pass it).
control_failed = 0
control_error = ""
for _ in range(3):
    failed, _text, _listing = race("old")
    if failed:
        control_failed, control_error = len(failed), failed[0]
        break
check(control_failed > 0, "control: the old fixed-name .tmp writer raised under 20 x 50 concurrent writes")
check(not control_failed or "FileNotFoundError" in control_error,
      f"control failure is the FileNotFoundError from the crash report: {control_error[-200:]!r}")
print(f"control (old fixed-name writer): {control_failed} of {WRITERS} writers raised"
      + (f", last line: {control_error.strip().splitlines()[-1]}" if control_error.strip() else ""))

# 3. A failed write leaves the old content and no temp.
d = Path(tempfile.mkdtemp(prefix="atomic-file-test."))
target = d / "state.json"
target.write_text('{"old": true}\n')
try:
    atomic_file.write_text(target, "caf\u00e9", encoding="ascii")
    check(False, "a write that cannot encode raises")
except UnicodeEncodeError:
    pass
check(target.read_text() == '{"old": true}\n', f"failed write keeps the old content: {target.read_text()!r}")
check(sorted(x.name for x in d.iterdir()) == ["state.json"], f"failed write leaves no temp: {list(d.iterdir())}")

# 4. replacing(): an error in the body removes the temp and keeps the target; a clean exit commits.
try:
    with atomic_file.replacing(target) as tmp:
        tmp.write_text("half")
        raise RuntimeError("boom")
except RuntimeError:
    pass
check(target.read_text() == '{"old": true}\n', "replacing() error keeps the old content")
check(sorted(x.name for x in d.iterdir()) == ["state.json"], "replacing() error leaves no temp")
with atomic_file.replacing(target, mode=0o600) as tmp:
    check(tmp.parent == d and tmp.name.startswith("state.json.") and tmp.name.endswith(".tmp"),
          f"temp sits beside the target with its name as prefix: {tmp}")
    tmp.write_bytes(b"new")
check(target.read_bytes() == b"new", "replacing() clean exit commits")

# 5. Modes and exact text.
atomic_file.write_text(target, "a\nb\n")
check(stat.S_IMODE(target.stat().st_mode) == atomic_file.DEFAULT_MODE,
      f"mode=None gives the umask default {oct(atomic_file.DEFAULT_MODE)}: {oct(stat.S_IMODE(target.stat().st_mode))}")
check(target.read_text() == "a\nb\n", "text and trailing newline are kept exactly")
atomic_file.write_text(target, "x", mode=0o600)
check(stat.S_IMODE(target.stat().st_mode) == 0o600, "mode=0o600 gives 0600")
atomic_file.write_bytes(target, b"\x00\x01")
check(target.read_bytes() == b"\x00\x01", "write_bytes writes the bytes")

shutil.rmtree(d)

for f in FAILS:
    print("FAIL:", f)
print("ok" if not FAILS else f"{len(FAILS)} failure(s)")
sys.exit(1 if FAILS else 0)
