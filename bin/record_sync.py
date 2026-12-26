#!/usr/bin/env python3
"""Every line of a project's record files, from every machine, stands in its profile's config database, and a lost file comes back from
there. The files stay as this machine's fast copy, so reading them costs no network and works while the database is away.

  record_sync.py run <project folder>     send new lines; a lost file is fetched whole
  record_sync.py check <project folder>   exit 0 when every line here is in the database and none of this machine's is missing here, else 1
  record_sync.py restore <project folder> <empty folder>   write both files as the database has them into another folder

A machine gets back only its own lines: a row names its owner by terminal (`t17`), and that is somebody else on another machine. The
record of all machines is read in the database. CONFIG_DB_MACHINE=<name> restores the files of another machine.

On for the folders named in `shared` beside pg_service.conf, one a line; without it nothing here runs. A program that adds a line calls
`poke(folder)`: one run in the background, never a wait. A line is sent and kept exactly as written, its signature included, so an
order of the human counts only on the machine that heard him, as before. A line that holds a password or key stays here.
Guide: references/config-database.md. It prints counts, never a line.
"""
# mainstream: transactional outbox with a gapless position per stream, https://event-driven.io/en/ordering_in_postgres_outbox/
import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import boundaries  # noqa: E402
import config_db as db  # noqa: E402

SPACE, BATCH, PAGE, GATHER_S = uuid.UUID("4b1c0b5e-6d0d-4a57-9d0a-0c6f3c1f7a21"), 200, 500, 1.0
STORES = ("decisions", "obligations")
# Commit ids and signatures: nearly every line holds one. Behind a name such as token or password it still counts as a key.
HASH = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{40}(?:[0-9a-f]{24})?(?![0-9A-Za-z])")
WORD = re.compile(r"(?<![\w-])(?:sk|pk|rk)[a-z_-]+(?![\w-])")  # a real key of these kinds holds digits or capitals
RULES = 2  # raise it when private() lets more through: every file is then read once from its start


def shared():
    try:
        text = (db.files() / "shared").read_text(encoding="utf-8")
    except OSError:
        return []
    return [str(Path(line.strip()).expanduser().resolve()) for line in text.splitlines() if line.strip()]


def poke(root):
    """Start one run for this folder apart from the caller, when it is shared. Never raises, never waits."""
    try:
        if os.environ.get("AGENT_DELEGATED_WORKER") == "1" or str(Path(root).resolve()) not in shared():
            return False
        subprocess.Popen(["nice", "-n", "10", sys.executable, str(Path(__file__).resolve()), "run", str(root), "--poked"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def project(root):
    """The same name on every machine: owner/name of the git origin."""
    found = re.search(r"([^/:]+/[^/]+?)(?:\.git)?/?$", boundaries.origin(str(root)))
    if not found:
        raise ValueError(f"{root} has no git origin, so no other machine can know it")
    return found[1].lower()


def path_of(root, store):
    return Path(root) / ".context" / f"{store}.jsonl"


def lock_of(root, store):
    """The lock each writer and the compaction of that file take."""
    path = path_of(root, store)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path.with_name(path.name + ".lock"), "a")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def made(line):
    return str(uuid.uuid5(SPACE, line))


def private(line):
    import decision_ledger
    return decision_ledger.sensitive(WORD.sub("word", HASH.sub("hash", line)))


def kept(root):
    """{store: how many lines stay on this machine because they look like a password or key}."""
    return {store: sum(map(private, whole_lines(path_of(root, store))[0])) for store in STORES}


def whole_lines(path, start=0):
    """(lines from this byte on, the byte behind the last whole one)."""
    try:
        with path.open("rb") as stream:
            stream.seek(start)
            data = stream.read()
    except FileNotFoundError:
        return [], 0
    data = data[:data.rfind(b"\n") + 1]
    return [x for x in data.decode("utf-8", "replace").split("\n") if x.strip()], start + len(data)


def mark_of(path):
    """Changes when the file was written anew (the compaction), so its lines are read again; a repeat is passed over there."""
    try:
        with path.open("rb") as stream:
            return [RULES, path.stat().st_ino, hashlib.sha256(stream.readline()).hexdigest()]
    except FileNotFoundError:
        return []


def notes(profile, name):
    return db.private(db.waiting_room(profile), "records") / (hashlib.sha256(name.encode()).hexdigest()[:16] + ".json")


def me():
    return os.environ.get("CONFIG_DB_MACHINE") or os.uname().nodename.split(".")[0]


def ask(profile, login, call):
    return db.query(profile, login, f"select coalesce(json_agg(x), '[]') from {call} x;")


def after(profile, login, name, store, n):
    while True:
        rows = ask(profile, login, f"config.record_after({db.literal(name)}, {db.literal(store)}, {int(n)}, {PAGE})")
        yield from rows
        if len(rows) < PAGE:
            return
        n = rows[-1]["n"]


@contextlib.contextmanager
def one_waits(root):
    """True for the one poked run that waits for its turn. The others leave: it reads the files after they wrote."""
    place = notes(db.profile_here(root), project(root))
    with open(place.with_suffix(".waits"), "a") as waits:
        try:
            fcntl.flock(waits, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        time.sleep(GATHER_S)
        yield lambda: fcntl.flock(waits, fcntl.LOCK_UN)


def run(root, profile=None, started=lambda: None):
    """{store: (sent, fetched)}. One run at a time for each project; a second caller waits for its turn, so its own line goes too."""
    profile, name, out = profile or db.profile_here(root), project(root), {}
    place, hook = notes(profile, name), db.login_for(profile, "hook")
    machine = me()
    with open(place.with_suffix(".lock"), "a") as turn:
        fcntl.flock(turn, fcntl.LOCK_EX)
        started()
        try:
            seen = json.loads(place.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            seen = {}
        for store in STORES:
            path, was, sent, fetched = path_of(root, store), seen.get(store) or {}, 0, 0
            with lock_of(root, store):
                mark = mark_of(path)
                lines, end = whole_lines(path, was.get("end", 0) if was.get("mark") == mark and path.stat().st_size >= was.get("end", 0) else 0) if mark else ([], 0)
            lines = [line for line in lines if not private(line)]
            for at in range(0, len(lines), BATCH):
                rows = json.dumps([dict(id=made(line), line=line) for line in lines[at:at + BATCH]], ensure_ascii=False)
                sent += db.query(profile, hook, f"select to_json(config.record_add({db.literal(name)}, {db.literal(store)}, {db.literal(machine)}, {db.literal(rows)}::jsonb));")
            n, lost = was.get("n", 0) if mark else 0, []  # a lost file is fetched whole
            for row in after(profile, hook, name, store, n):
                n = row["n"]
                if row["machine"] == machine and not mark:
                    lost.append(row["line"])
            if lost:
                with lock_of(root, store):
                    if path.exists() and path.stat().st_size and not path.read_bytes().endswith(b"\n"):
                        raise ValueError(f"{path} ends in half a line: nothing is added behind it")
                    here = set(whole_lines(path)[0])
                    new = [line for line in lost if line not in here]
                    with path.open("a", encoding="utf-8") as stream:
                        stream.write("".join(line + "\n" for line in new))
                    fetched, mark = len(new), mark_of(path)
            seen[store] = dict(end=end, mark=mark, n=n)
            # Written after each file: a stop between the two repeats work, it never loses a line.
            atomic_file.write_text(place, json.dumps(seen), mode=0o600)
            out[store] = (sent, fetched)
    return out


def check(root, profile=None):
    """{store: (lines on both sides, only here, this machine's only there)}. The compaction takes old closed lines out of a file; those stay in the
    database, so `only there` counts just lines newer than this machine's last run."""
    profile, name, out = profile or db.profile_here(root), project(root), {}
    login = db.login_for(profile, "hook")
    try:
        seen = json.loads(notes(profile, name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seen = {}
    for store in STORES:
        here = {made(line) for line in whole_lines(path_of(root, store))[0] if not private(line)}
        rows = list(after(profile, login, name, store, 0))
        there = {row["id"]: row["n"] for row in rows}
        late = [r for r in rows if r["machine"] == me() and r["id"] not in here and r["n"] > (seen.get(store) or {}).get("n", 0)]
        out[store] = (len(here & there.keys()), len(here - there.keys()), len(late))
    return out


def restore(root, folder, profile=None):
    profile, name = profile or db.profile_here(root), project(root)
    login, out = db.login_for(profile, "hook"), {}
    for store in STORES:
        path = path_of(folder, store)
        if path.exists():
            raise ValueError(f"{path} is there already: name an empty folder")
        lines = [row["line"] for row in after(profile, login, name, store, 0) if row["machine"] == me()]
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_file.write_text(path, "".join(line + "\n" for line in lines), mode=0o600)
        out[store] = len(lines)
    return out


def nightly():
    """One run and one check of each shared folder for the nightly log."""
    said = []
    for root in shared():
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["run", root]) or main(["check", root])
        said.append(f"{Path(root).name} " + ("the same as the database" if not code else "DIFFERS: " + " ".join(out.getvalue().split())[-200:]))
    return "; ".join(said) or "no folder is shared"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "check", "restore"))
    parser.add_argument("root")
    parser.add_argument("folder", nargs="?")
    parser.add_argument("--poked", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    import orchestrator_log
    try:
        if args.command == "restore":
            if not args.folder:
                parser.error("restore needs an empty folder")
            print("restored: " + ", ".join(f"{n} {store}" for store, n in restore(args.root, args.folder).items()))
            return 0
        if args.poked:
            with one_waits(args.root) as mine:
                if mine:
                    run(args.root, started=mine)
            return 0
        if args.command == "run":
            print("; ".join(f"{store}: {a} sent, {b} fetched" for store, (a, b) in run(args.root).items()))
            return 0
        got = check(args.root)
        print("; ".join(f"{store}: {a} on both sides, {b} only here, {c} only there" for store, (a, b, c) in got.items()))
        off, stay = sum(b + c for _, b, c in got.values()), kept(args.root)
        whole = sum(a + b for a, b, _ in got.values()) + sum(stay.values())
        if any(stay.values()):
            print("kept here, they look like a password or key: " + ", ".join(f"{n} {store}" for store, n in stay.items() if n))
        if sum(stay.values()) > max(20, whole / 100):  # 26 Dec 2026: 3,945 of 10,090 stayed and this said "the same"
            print("too many to be keys: the rule in private() takes ordinary lines for keys")
            off += sum(stay.values())
        orchestrator_log.signal("record-sync-check", off=off)
        return 1 if off else 0
    except (db.Away, db.Refused, db.Wrong, ValueError, KeyError, OSError) as why:
        print(f"record-sync: {type(why).__name__}: {str(why)[:300]}", file=sys.stderr)
        return db.AWAY if isinstance(why, db.Away) else 1


if __name__ == "__main__":
    sys.exit(main())
