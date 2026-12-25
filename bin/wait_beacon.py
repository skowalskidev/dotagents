#!/usr/bin/env python3
"""Wait beacons: a long wait says why it waits, so a task list can show "queued" instead of "stale".

The format has one description, in the layout that reads it:
https://github.com/skowalskidev/dark-night-herdr/blob/main/docs/wait-beacon.md (bin/wait_beacon.test.py holds its sample).

A waiting process writes one single-line JSON file, <dir>/<pid>.json, and rewrites it every `every` seconds:

  {"v": 1, "pid": 123, "what": "config suite", "state": "queued", "reason": "heavy slot 1 held by ab12",
   "since": 1765400000, "beat": 1765400180, "every": 180, "until": 1765400900}

Herdr's Agents list (dark-night-herdr mods/background.js) reads the directory: a background shell whose process
tree holds a live beacon (pid alive, beat newer than 2 x every + 60 s) shows "queued" with the reason; a beacon
with a dead pid or an old beat is ignored. This mirrors systemd's sd_notify WATCHDOG=1 / EXTEND_TIMEOUT_USEC
(a keep-alive that says the wait is intended) and Sidekiq's 5 s heartbeat with a 60 s expiry.

`what` and `reason` are short labels (at most 120 characters, one line); never put a command line, an argument,
a path or a secret in them: they are shown on screen.

Directory: $HERDR_WAITS_DIR, else ~/.local/state/herdr/waits. Python 3.9+, standard library only.

  wait_beacon.py run --what "CI on #123" [--reason "..."] [--every 60] -- <command...>
      runs the command, publishes a beacon while it runs, removes it at exit and exits with its code.
"""
import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

MAX_LABEL = 120
DEFAULT_EVERY = 60


def waits_dir():
    return Path(os.environ.get("HERDR_WAITS_DIR") or Path.home() / ".local/state/herdr/waits")


def _label(text):
    one = " ".join(str(text or "").split())
    return one[:MAX_LABEL]


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def prune(directory=None):
    """Remove beacons whose process is gone, so the directory never grows."""
    d = directory or waits_dir()
    with contextlib.suppress(OSError):
        for path in d.glob("*.json"):
            stem = path.stem
            if stem.isdigit() and not _alive(int(stem)):
                with contextlib.suppress(OSError):
                    path.unlink()


def publish(what, reason, every=DEFAULT_EVERY, since=None, until=None, state="queued", pid=None, directory=None):
    """Write (or refresh) this process's beacon atomically. Never raises: a beacon is a hint, not a gate."""
    pid = pid or os.getpid()
    d = directory or waits_dir()
    now = time.time()
    record = {"v": 1, "pid": pid, "what": _label(what), "state": state if state in ("queued", "waiting") else "queued",
              "reason": _label(reason), "since": int(since or now), "beat": int(now), "every": int(every)}
    if until:
        record["until"] = int(until)
    try:
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{pid}.tmp"
        tmp.write_text(json.dumps(record, separators=(",", ":")) + "\n", encoding="utf-8")
        os.replace(tmp, d / f"{pid}.json")
    except OSError:
        return None
    return record


def clear(pid=None, directory=None):
    with contextlib.suppress(OSError):
        ((directory or waits_dir()) / f"{pid or os.getpid()}.json").unlink()


class Beacon:
    """with Beacon("config suite", every=180) as b: b.beat(reason) on each re-check; removed on exit."""

    def __init__(self, what, every=DEFAULT_EVERY, until=None, directory=None):
        self.what, self.every, self.until, self.directory = what, every, until, directory
        self.since = None

    def beat(self, reason, state="queued"):
        self.since = self.since or time.time()
        return publish(self.what, reason, self.every, self.since, self.until, state, directory=self.directory)

    def __enter__(self):
        prune(self.directory)
        return self

    def __exit__(self, *exc):
        clear(directory=self.directory)
        return False


def run(what, reason, every, cmd):
    child = subprocess.Popen(cmd)
    forward = lambda signum, _frame: child.send_signal(signum)  # noqa: E731
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, forward)
    with Beacon(what, every) as beacon:
        while True:
            beacon.beat(reason or f"waiting: {_label(what)}", state="waiting")
            try:
                code = child.wait(timeout=every)
                return 128 - code if code < 0 else code
            except subprocess.TimeoutExpired:
                continue


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    r = sub.add_parser("run", help="run a command and publish a wait beacon while it runs")
    r.add_argument("--what", required=True, help="short label: what the wait is for (shown on screen)")
    r.add_argument("--reason", default="", help="short label: why it waits (shown on screen)")
    r.add_argument("--every", type=int, default=DEFAULT_EVERY, help="heartbeat seconds (default 60)")
    r.add_argument("cmd", nargs=argparse.REMAINDER)
    sub.add_parser("prune", help="remove beacons whose process is gone")
    args = parser.parse_args(argv)
    if args.action == "prune":
        prune()
        return 0
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        parser.error("run needs a command after --")
    if args.every < 5:
        parser.error("--every must be at least 5 seconds")
    return run(args.what, args.reason, args.every, cmd)


if __name__ == "__main__":
    sys.exit(main())
