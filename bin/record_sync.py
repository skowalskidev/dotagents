#!/usr/bin/env python3
"""Every line of a project's record files, from every machine, stands in its profile's config database, and a lost file comes back from
there. The files stay as this machine's fast copy, so reading them costs no network and works while the database is away.

  record_sync.py run <project folder>     send new lines; a lost file, or lines cut out of it, come back in the order they were written
  record_sync.py check <project folder>   exit 0 when every line here is in the database and none of this machine's is missing here, else 1
  record_sync.py restore <project folder> <empty folder>   write both files as the database has them into another folder

A machine gets back only its own lines: a row names its owner by terminal (`t17`), and that is somebody else on another machine. The
record of all machines is read in the database. CONFIG_DB_MACHINE=<name> restores the files of another machine. This machine keeps the
name it had at its first run (`machine` beside pg_service.conf), so a new host name loses nothing.

On for the folders named in `shared` beside pg_service.conf, one a line; without it nothing here runs. A program that adds a line calls
`poke(folder)`: one run in the background, never a wait. A line is sent and kept exactly as written, its signature included, so an
order of the human counts only on the machine that heard him, as before. A line that holds a password or key stays here, and one that is cut out of the file for that reason does not come back. Any other line that is
deleted here by hand comes back; the record is closed by a new line, never by a deletion.
Guide: references/config-database.md. It prints counts, never a line.
"""
# mainstream: transactional outbox with a gapless position per stream, https://event-driven.io/en/ordering_in_postgres_outbox/
import argparse
import contextlib
import datetime as dt
import fcntl
import gzip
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
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import boundaries  # noqa: E402
import config_db as db  # noqa: E402

SPACE, BATCH, PAGE, GATHER_S = uuid.UUID("4b1c0b5e-6d0d-4a57-9d0a-0c6f3c1f7a21"), 200, 500, 1.0
STORES = ("decisions", "obligations")
# Nearly every line holds one of these: a commit id, a checksum that is called one, or a digest in one of our own fields. Anything else of that
# shape is a key.
COMMIT = re.compile(r"(?<![0-9A-Za-z_=])[0-9a-f]{40}(?![0-9A-Za-z])|(?<=\bSHA=)[0-9a-f]{40}\b|(?<=BUILD_ID=)[0-9a-f]{40}\b"
                    r"|(?i:(?<=\bsha256 is )|(?<=\bsha256[ :=])|(?<=\bsha256: ))[0-9a-f]{64}\b")
DIGEST = re.compile(r"[0-9a-f]{64}")
OURS = {"report_key", "sha256", "sig"}  # and each value under `versions` and `waiting`, and the `key` of a `source_message`
TOLD = re.compile(r"(?:bearer|token|password|passwort|passwd|secret|\bkey)\W{0,4}(?:\w{1,7}\W{1,3}){0,2}[0-9a-f]{40}(?![0-9A-Za-z])"  # said to be one
                  r"|\b(?:password|passwort|secret|token|api key) (?:is|ist|lautet|was|war) [\"'`\\]*(?=[^\s\"']*\d)(?=[^\s\"']*[A-Za-z])[^\s\"'`\\]{6,}"
                  r"|\b(?:npm_|glpat-|hf_|gh[ur]_|ASIA)[A-Za-z0-9_-]{12,}|hooks\.slack\.com/services/\w|\bcurl\b[^\n]{0,200}\s-u\s*[^\s:]+:[^\s$]"
                  r"|\b(?:bearer|basic)\s+(?=[^\s\"']*\d)[\w.~+/=-]{16,}|\b(?:\w+_)?(?:pwd|pass|pw)\s*[:=]\s*(?!https?:)(?=[^\s\"']*\d)(?=[^\s\"']*[A-Za-z])[^\s\"'$(<]{6,}"
                  r"|\b(?:postgres(?:ql)?|mysql|rediss?|mongodb(?:\+srv)?|amqps?)://[^\s:@\"']*:[^\s@\"']+@"
                  r"|(?<![\w.-])[\w.-]+:\d{4,5}:[\w*-]+:[\w.*-]+:[^\s:\"']{6,}", re.I)  # a line of a .pgpass file
WORD = re.compile(r"(?<![\w-])(?:sk|pk|rk)[a-z_-]+(?![\w-])")  # a real key of these kinds holds digits or capitals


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


def written(line):
    """When a line was written, as seconds; a line without its time counts as the oldest."""
    try:
        ts = json.loads(line)["ts"]
        return dt.datetime.fromisoformat(ts).timestamp() if isinstance(ts, str) else float(ts)
    except (ValueError, KeyError, TypeError):
        return float("-inf")


def without_ours(value, field="", above=""):
    """A row without the digests that our own programs put into known fields."""
    if isinstance(value, dict):
        return {k: without_ours(v, k, field) for k, v in value.items()}
    if isinstance(value, list):
        return [without_ours(v, field, above) for v in value]
    known = field in OURS or above in ("versions", "waiting") or (above, field) == ("source_message", "key")
    return "digest" if known and isinstance(value, str) and DIGEST.fullmatch(value) else value


def private(line):
    import decision_ledger
    if DIGEST.search(line):
        with contextlib.suppress(ValueError):
            line = json.dumps(without_ours(json.loads(line)), ensure_ascii=False)
    return bool(TOLD.search(line)) or decision_ledger.sensitive(WORD.sub("word", COMMIT.sub("commit", line)))


def kept(root):
    """{store: how many lines stay on this machine because they look like a password or key}."""
    return {store: sum(map(private, whole_lines(path_of(root, store)))) for store in STORES}


def whole_lines(path):
    """Every line that is written to its end."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    return [x for x in data[:data.rfind(b"\n") + 1].decode("utf-8", "replace").split("\n") if x.strip()]


def notes(profile, name):
    return db.private(db.waiting_room(profile), "records") / (hashlib.sha256(name.encode()).hexdigest()[:16] + ".json")


def ids_file(profile, name, store):
    """Every line of this machine that the database holds, as `<place> <id>`: what must stand in the file or in its archive."""
    return notes(profile, name).with_suffix(f".{store}")


def own(path, held=None):
    """{id: its place in the database}, or None when that list was never made here or does not hold what the last run left in it."""
    try:
        got = {k: int(n) for n, _, k in (line.partition(" ") for line in path.read_text(encoding="ascii").splitlines())}
    except (OSError, ValueError):
        return None
    return got if held in (None, len(got)) else None


def missing(root, store, places):
    """The ids of this machine's lines that are neither in the file nor in the archive the compaction moves old lines to."""
    import state_retention
    gone = places.keys() - {made(line) for line in whole_lines(path_of(root, store))}
    for pack in sorted((state_retention.ARCHIVE / state_retention.slug(root)).glob(f"{store}-*.gz")) if gone else ():
        try:
            with gzip.open(pack, "rt", encoding="utf-8", newline="\n") as stream:
                gone -= {made(line.rstrip("\n")) for line in stream}
        except (OSError, EOFError, zlib.error, ValueError) as why:
            raise ValueError(f"the archive {pack.name} cannot be read ({type(why).__name__}): no lost line of {store} can come back until it is repaired") from why
    return gone


def bring_back(root, store, lost, places):
    """Puts lost lines back in the order they were written: a record is read from top to bottom, and the later line of an item wins. The
    place in the database is only the order of sending, and an older line may go out later. The lines that stand here keep their order."""
    path = path_of(root, store)
    if path.exists() and path.stat().st_size and not path.read_bytes().endswith(b"\n"):
        raise ValueError(f"{path} ends in half a line: nothing is put back into it")
    left, out, high = sorted(((written(line), places[k]), line) for k, line in lost.items()), [], (float("-inf"), 0)
    for line in whole_lines(path):
        high = max(high, (written(line), places.get(made(line), float("inf"))))
        while left and left[0][0] < high:
            out.append(left.pop(0)[1])
        out.append(line)
    out += [line for _, line in left]
    atomic_file.write_text(path, "".join(line + "\n" for line in out), mode=path.stat().st_mode & 0o777 if path.exists() else 0o600)


def me():
    """The name this machine had at its first run, so that a new host name does not make its own lines somebody else's."""
    if os.environ.get("CONFIG_DB_MACHINE"):
        return os.environ["CONFIG_DB_MACHINE"]
    path = db.files() / "machine"
    try:
        with contextlib.suppress(FileExistsError), path.open("x", encoding="utf-8") as stream:
            stream.write(os.uname().nodename.split(".")[0] + "\n")
        name = path.read_text(encoding="utf-8").strip()
    except OSError:
        name = ""
    return name or os.uname().nodename.split(".")[0]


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
    """{store: (sent, fetched)}. One run at a time for each project; a second caller waits for its turn, so its own line goes too.
    It compares every line of the file with this machine's list of what the database holds, so nothing depends on how the file was changed.
    A damaged list, or a database that was set back to an older backup, has the list made again from there. A fault of one record file never
    stops the other; it is raised at the end."""
    profile, name, out, faults = profile or db.profile_here(root), project(root), {}, []
    place, hook, here = notes(profile, name), db.login_for(profile, "hook"), str(Path(root).resolve())
    machine = me()
    with open(place.with_suffix(".lock"), "a") as turn:
        fcntl.flock(turn, fcntl.LOCK_EX)
        started()
        try:
            seen = json.loads(place.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            seen = {}
        if seen.get("root", here) != here and Path(seen["root"]).is_dir():
            raise ValueError(f"{seen['root']} is the shared folder of this project on this machine: a second one would mix two records")
        seen["root"] = here
        for store in STORES:
            try:
                out[store] = _one(root, store, profile, name, hook, machine, seen)
            except ValueError as why:
                faults.append(str(why))
            # Written after each file: a stop between the two repeats work, it never loses a line.
            atomic_file.write_text(place, json.dumps(seen), mode=0o600)
    if faults:
        raise ValueError("; ".join(faults))
    return out


def _one(root, store, profile, name, hook, machine, seen):
    listed, told, sent, back, got = ids_file(profile, name, store), seen.get(store) or {}, 0, {}, {}
    n, last, places = told.get("n", 0), told.get("last"), own(listed, told.get("held"))

    def learn():
        nonlocal n, last
        with listed.open("a", encoding="ascii") as stream:
            os.chmod(listed, 0o600)
            for row in after(profile, hook, name, store, n):
                n, last = row["n"], row["id"]
                if row["machine"] == machine:
                    places[row["id"]], got[row["id"]] = n, row["line"]
                    stream.write(f"{n} {row['id']}\n")
        seen[store] = dict(n=n, last=last, held=len(places))
    if places is not None and n:  # the last row this machine saw must still stand there
        same = ask(profile, hook, f"config.record_after({db.literal(name)}, {db.literal(store)}, {n - 1}, 1)")
        places = places if same and (same[0]["n"], same[0]["id"]) == (n, last) else None
    if places is None:  # the list is new here, was lost with the disk or damaged, or the database went back to a backup
        places, n, last = {}, 0, None
        listed.unlink(missing_ok=True)
        learn()
    with lock_of(root, store):
        lines = whole_lines(path_of(root, store))
    lines = [line for line in lines if made(line) not in places and not private(line)]
    for at in range(0, len(lines), BATCH):
        rows = json.dumps([dict(id=made(line), line=line) for line in lines[at:at + BATCH]], ensure_ascii=False)
        sent += db.query(profile, hook, f"select to_json(config.record_add({db.literal(name)}, {db.literal(store)}, {db.literal(machine)}, {db.literal(rows)}::jsonb));")
    learn()
    with lock_of(root, store):
        lost = missing(root, store, places)
    if lost - got.keys():
        got = {row["id"]: row["line"] for row in after(profile, hook, name, store, min(places[k] for k in lost) - 1) if row["id"] in lost}
    if lost:
        with lock_of(root, store):  # looked at once more: a writer or the compaction may have been here meanwhile
            back = {k: got[k] for k in missing(root, store, places) & lost if k in got and not private(got[k])}
            if back:
                bring_back(root, store, back, places)
    return sent, len(back)


def check(root, profile=None):
    """{store: (lines on both sides, only here, this machine's only there)}. Old closed lines that the compaction archived count as here."""
    profile, name, out = profile or db.profile_here(root), project(root), {}
    login = db.login_for(profile, "hook")
    for store in STORES:
        here = {made(line) for line in whole_lines(path_of(root, store)) if not private(line)}
        there = {row["id"]: row for row in after(profile, login, name, store, 0)}
        late = missing(root, store, {k: row["n"] for k, row in there.items() if row["machine"] == me() and not private(row["line"])})
        out[store] = (len(here & there.keys()), len(here - there.keys()), len(late))
    return out


def restore(root, folder, profile=None):
    profile, name = profile or db.profile_here(root), project(root)
    login, out = db.login_for(profile, "hook"), {}
    for store in STORES:
        path = path_of(folder, store)
        if path.exists():
            raise ValueError(f"{path} is there already: name an empty folder")
        rows = [row for row in after(profile, login, name, store, 0) if row["machine"] == me()]
        lines = [row["line"] for row in sorted(rows, key=lambda row: (written(row["line"]), row["n"]))]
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
