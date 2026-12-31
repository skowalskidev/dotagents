#!/usr/bin/env python3
"""Copy files or folders to or from another machine of ours, beside Herdr's line to it: a film, pictures, a bundle, a chat file.

  machine_copy.py <machine>:<path>... <place here>      bring them
  machine_copy.py <path here>... <machine>:<place>      send them

As with scp and rsync: a relative path there starts in the home folder, a folder without a slash at its end arrives as a folder, a file of the same name is
replaced, and nothing is deleted. The machine is a name of the register. A copy that broke off goes on where it stood when the same command runs again;
exit 0 only when everything is there.
"""
# mainstream: rsync over ssh, https://download.samba.org/pub/rsync/rsync.1 ; --partial keeps what arrived
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import machine_allocator  # noqa: E402

STALLED_S = 60


def ours(machine):
    """The register's row of a machine named by its name, Herdr's name or its ssh address, or {}."""
    return next((m for m in machine_allocator.read_registry().get("machines", []) if machine in (m.get("name"), m.get("herdr"), m.get("ssh"))), {})


def command(sources, target, machine=None, options=(), route=None):
    """The one rsync command of this config. MACHINE is the side that is not here, None for two places here. It is reached over its registered
    line, ROUTE when the caller has asked for that already. The limit is that machine's own `copy_kb_s`, kB a second. 31 Dec 2026: from the
    farthest machine 50 MB at full speed (1,450 kB/s) let small hc commands beside it wait up to 5 s, at 800 kB/s 1.7 s; a nearer server
    gave 4,700 kB/s and its commands stayed under a second."""
    far = []
    if machine:
        limit = ours(machine).get("copy_kb_s")
        far = ["-z", *([f"--bwlimit={limit}"] if limit else []), "-e", shlex.join((route or machine_allocator.ssh_argv(machine))[:-1])]
    return ["rsync", "-a", "--partial", f"--timeout={STALLED_S}", *far, *options, "--", *sources, target]


def place(words):
    """(machine, path) of `machine:path`, or (None, path) for one here. A path here that holds a colon is written ./a:b, as for scp."""
    found = re.fullmatch(r"([A-Za-z0-9_][A-Za-z0-9_.@-]*):(.*)", words, re.S)
    return (found[1], found[2] or ".") if found else (None, words)


def main(argv):
    if len(argv) < 2 or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv[:1] in (["-h"], ["--help"]) else 2
    *sources, target = map(place, argv)
    machines = {m for m, _ in [*sources, target] if m}
    if len(machines) != 1 or len({m for m, _ in sources}) != 1:
        print("machine-copy: one side is here and the other on one machine, <machine>:<path>", file=sys.stderr)
        return 2
    machine = machines.pop()
    try:
        if not ours(machine):  # a typo never sends a file to a stranger
            raise ValueError(f"no machine of ours is called {machine}")
        route = machine_allocator.ssh_argv(machine, timeout=10)
    except (OSError, ValueError) as why:  # RuledOut is a ValueError
        print(f"machine-copy: nothing copied: {why}", file=sys.stderr)
        return 75
    there = lambda m, path: f"{route[-1]}:{path}" if m else os.path.expanduser(path)  # noqa: E731
    return subprocess.run(command([there(*s) for s in sources], there(*target), machine, route=route)).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
