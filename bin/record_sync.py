#!/usr/bin/env python3
"""The records of a project (its decisions and its open work) stand in one place: its profile's config database, for all machines.

A machine keeps two things, and neither is a record:
  .context/<store>.jsonl   the entries that did not reach the database yet, each here until it is there. One that holds a password or key, or
                           names the work of another profile, never goes and stays.
  a read buffer            the lines read so far, beside this module's notes, so that a read brings what is new and not the whole list each
                           time: the free plan moves 5 GB a month, and one list is up to 0.9 MB. Nothing repairs it or saves it: when it does
                           not fit it is thrown away and read again. Beside it lies a copy of the last whole reading, for the comparison: it counts
                           only as far as the database's own digest of its lines says the same.
A project without a database, or a folder that is off, has the same two files as its whole record, as a copy of this repo starts out.

A chat in a git worktree of a shared folder writes its work rows into that worktree's own file. The folder's run sends those too and leaves the
files as they are. Orders stay where they were heard; so do the rows a program made there, a branch's copy of a check writes those while it is
tried, and a line whose row a later line has ended.

Every program reads through load() (all machines, in the order written) or lines() (this machine alone), and writes through save().
load() asks for new lines at most every 20 s, in the background: a call takes about 0.3 s, too long for each message of the human, and its
line alone costs 4.5 kB of the month's 5 GB. An agent's own command asks after 5 s and waits for the answer, at most 1 s (WAIT); every
reader waits so when the last answer is over 5 minutes old. A
database that is away costs nobody a wait: old() says since when the reading is old, on stderr and in the notes of the next prompt.

  record_sync.py run <project folder>     send what waits here
  record_sync.py load <project folder>    read the new lines now
  record_sync.py check <project folder>   exit 0 when nothing waits here, else 1
  record_sync.py on <project folder>      move this folder's record into the database: it sends every line, the archived ones too, compares each
                                          open row by id, and only when all are the same empties the files
  record_sync.py clear <project folder>   after `on`: look up every line of the old files and archives in the database, then delete them
  record_sync.py off <project folder>     the way back: this machine's own lines stand in its files again, and nothing is sent or read

A row names its owner by terminal (`t17`), and that is somebody else on another machine. load() names the machine of every other line, and
bin/obligations.py placed() reads its owner as `t17@<machine>`. CONFIG_DB_MACHINE=<name> speaks for another machine; a machine keeps the
name it had at its first run (`machine` beside pg_service.conf), so a new host name loses nothing.

On for the folders named in `shared` beside pg_service.conf, one a line; without it nothing here runs. A program that adds a line calls
`poke(folder)`: one run in the background, never a wait. A line is sent and kept exactly as written, its signature included, so an
order of the human counts only on the machine that heard him. The record is closed by a new line, never by a deletion.
Guide: references/config-database.md. It prints counts, never a line.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import gzip
import functools
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import random
import re
import sqlite3
import subprocess
import sys
import time
import uuid
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import boundaries  # noqa: E402
import config_db as db  # noqa: E402
import host_platform  # noqa: E402

SPACE, BATCH, PAGE, GATHER_S = uuid.UUID("4b1c0b5e-6d0d-4a57-9d0a-0c6f3c1f7a21"), 200, 500, 1.0
WORKER_S = 600
STORES = ("decisions", "obligations")
FRESH_S, CALM_S, AWAY_S, OLD_S, WAIT_S, LATE_S = 5, 20, 60, 300, 1.0, 60
FIRST = -2 ** 62  # before every place: the lines a folder was switched on with stand below 0, in the order of its file (config.record_lay)
WAIT = False  # True in a command an agent typed: it waits for the one call. A hook, a guard and every other program does not.
# Nearly every line holds one of these: a commit id, a checksum that is called one, or a digest in one of our own fields. Anything else of that
# shape is a key.
COMMIT = re.compile(r"(?<![0-9A-Za-z_=])[0-9a-f]{40}(?![0-9A-Za-z])|(?<=\bSHA=)[0-9a-f]{40}\b|(?<=BUILD_ID=)[0-9a-f]{40}\b"
                    r"|(?i:(?<=\bsha256 is )|(?<=\bsha256[ :=])|(?<=\bsha256: ))[0-9a-f]{64}\b")
DIGEST = re.compile(r"(?:broker:)?[0-9a-f]{64}")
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


def share(root, wanted):
    """Puts the folder on the list of shared ones or takes it off. The other lines of the list stay as they are."""
    path, here = db.files() / "shared", str(Path(root).resolve())
    with open(db.files() / "shared.lock", "a") as turn:
        fcntl.flock(turn, fcntl.LOCK_EX)
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        rest = [x for x in text.splitlines() if not x.strip() or str(Path(x.strip()).expanduser().resolve()) != here]
        if wanted != (here in shared()):
            atomic_file.write_text(path, "".join(x + "\n" for x in rest + [here] * wanted), mode=0o600)


def poke(root, command="run"):
    """Start one run for this folder apart from the caller, when it is shared; for a worktree of a shared folder, that folder's run. Never raises,
    never waits. A worker's line goes with the next run of a lead; where none came for WORKER_S it starts one itself: on machines with workers
    alone 18 lines waited for up to three days (31 Dec 2026)."""
    try:
        if str(Path(root).resolve()) not in shared():
            root = main_of(root) if command == "run" else ""
            if root not in shared():
                return False
        if os.environ.get("AGENT_DELEGATED_WORKER") == "1" and command == "run":
            with contextlib.suppress(OSError):  # the note of the last run
                if time.time() - notes(*known(str(root))).stat().st_mtime < WORKER_S:
                    return False
        subprocess.Popen(host_platform.apart(["nice", "-n", "10", sys.executable, str(Path(__file__).resolve()), command, str(root), "--poked"]), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def project(root, origin=None):
    """The same name on every machine: owner/name of the git origin."""
    found = re.search(r"([^/:]+/[^/]+?)(?:\.git)?/?$", origin or boundaries.origin(str(root)))
    if not found:
        raise ValueError(f"{root} has no git origin, so no other machine can know it")
    return found[1].lower()


def is_shared(root):
    return str(Path(root).resolve()) in shared()


def goes_out_as(root):
    """The profile whose database gets this folder's record; "" while it stays on the machine as a whole."""
    return db.profile_here(root) if is_shared(root) else ""


# ------------------------------------------------------------------ the worktrees of a shared folder
def main_of(root):
    """The main folder of a git worktree, "" for every other folder. Reads one small file and starts no git."""
    try:
        said = (Path(root) / ".git").read_text(encoding="utf-8")  # a worktree has a file there, every other checkout a folder
    except (OSError, UnicodeDecodeError):
        return ""
    gitdir = (Path(root) / said.removeprefix("gitdir:").strip()).resolve()
    return str(gitdir.parents[2]) if gitdir.parent.name == "worktrees" and gitdir.parents[1].name == ".git" else ""


def trees(root):
    """The worktrees of this folder that are not shared folders themselves, as git lists them in `.git/worktrees/<name>/gitdir`. No git is
    started: with 100 worktrees on a busy machine that alone took 2.5 s."""
    own, found = {str(Path(root).resolve()), *shared()}, []
    for pointer in sorted((Path(root) / ".git" / "worktrees").glob("*/gitdir")):
        with contextlib.suppress(OSError, UnicodeDecodeError):
            tree = (pointer.parent / pointer.read_text(encoding="utf-8").strip()).resolve().parent
            if str(tree) not in own:
                found.append(str(tree))
    return found


def trees_note(root):
    return notes(*known(str(root))).with_suffix(".trees")


def grown(root, only=""):
    """({file: [inode, where it was read to, ids that stay]} as it is once these went, [(line, row)] written since) of the work rows in the
    worktrees, of one with `only`. One stat a file; only a file that grew is read, from where it ended. One written anew is read from its start."""
    import obligations
    try:
        seen = json.loads(trees_note(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seen = {}
    now, new = {}, []
    for tree in trees(root):
        if only and Path(tree).resolve() != Path(only).resolve():
            continue
        path = path_of(tree, "obligations")
        was = seen.get(str(path)) or [0, 0, []]
        try:
            found = path.stat()
            if [found.st_ino, found.st_size] == was[:2]:
                now[str(path)] = was
                continue
            with path.open("rb") as stream:
                start = was[1] if found.st_ino == was[0] and 0 < was[1] <= found.st_size else 0
                if start and (stream.seek(start - 1), stream.read(1))[1] != b"\n":
                    start = stream.seek(0)
                data = stream.read()
        except OSError:
            continue  # no record there, or the worktree went this moment
        end = data.rfind(b"\n") + 1
        rows = [(line, row) for line in data[:end].decode("utf-8", "replace").split("\n") if line.strip() and (row := row_of(line))]
        stays = set(was[2] if start else ()) | {row.get("id") for _, row in rows if row.get("t") == "open" and row.get("source") in obligations.PROGRAM_SOURCES}
        now[str(path)] = [found.st_ino, start + end, sorted(map(str, stays))]
        new += [(line, row) for line, row in rows if str(row.get("id")) not in stays]
    return now, new


def still_new(root, profile, hook, name, new):
    """The lines among these whose row no later line has ended, here or in the database, and whose row, kind and time are not here already. Sent
    late such a line changes nothing, and where the end was trimmed from a read buffer it would open the row again."""
    def about(row):
        return {str(row.get("id"))} | ({"#" + str(row["pr"])} if row.get("pr") else set())

    def one(row):
        return str(row.get("id")), str(row.get("t")), stamp(row)
    named = [form for ident in sorted(set().union(*(about(row) for _, row in new)))
             for form in (f'"id": {json.dumps(ident, ensure_ascii=False)}', f'"id":{json.dumps(ident, ensure_ascii=False)}')]
    there = db.query(profile, hook, f"""select to_json(coalesce(array_agg(r.line), '{{}}')) from config.record r
        where r.project = {db.literal(name)} and r.store = 'obligations' and (strpos(r.line, '"close"') > 0 or strpos(r.line, '"cancel"') > 0)
        and exists (select from jsonb_array_elements_text({db.literal(json.dumps(named, ensure_ascii=False))}::jsonb) x where strpos(r.line, x) > 0);""")
    try:
        mine, others = _both(root, "obligations")
    except FileNotFoundError:
        mine, others = [], []
    here = [row for line in itertools.chain(mine, (row[2] for row in others)) if any(x in line for x in named) and (row := row_of(line))]
    ends = {}
    for row in itertools.chain(here, filter(None, map(row_of, there))):
        if row.get("t") in ("close", "cancel"):
            ends[str(row.get("id"))] = max(stamp(row), ends.get(str(row.get("id")), float("-inf")))
    said, out = {one(row) for row in here}, []
    for line, row in new:
        if one(row) not in said and not any(i in ends and ends[i] >= stamp(row) for i in about(row)):
            said.add(one(row))
            out.append(line)
    return out


def from_trees(root, profile, hook, name):
    """(the note to keep once they are there, the lines of the worktrees that go now)."""
    note, new = grown(root)
    clean = []
    for line, row in new:
        if row.get("t") in ENDS and private(line, profile):  # as let_go() does with the folder's own file
            said = json.dumps(ending(root, row), ensure_ascii=False)
            line = line if private(said, profile) else said
        clean.append((line, row))
    return note, goes(still_new(root, profile, hook, name, clean), profile) if clean else []


def left_in(tree):
    """How many lines of this worktree are not in the database after its folder's run, which this starts and waits for. A clean-up asks before it
    removes the worktree. 0 for every folder that is no worktree of a shared one."""
    root = main_of(tree)
    if root not in shared() or not path_of(tree, "obligations").is_file():
        return 0
    with contextlib.suppress(db.Away, db.Refused, db.Wrong, ValueError, KeyError, OSError):
        run(root)
    return len(grown(root, tree)[1])


def kept_reports(root):
    """The ids of reports on a pull request that never leave this machine. Only the few lines that wait or stay here are looked at."""
    profile = goes_out_as(root)
    if not profile:
        return set()
    rows = [(line, row) for line in whole_lines(path_of(root, "obligations")) if '"handoff"' in line and (row := row_of(line))]
    return {row["id"] for line, row in rows if row.get("t") == "open" and row.get("pr") and private(line, profile)}


def trying(root):
    """There while `on` compares: the files still hold every line of this machine, and nothing is taken out of them."""
    return notes(*known(str(root))).with_suffix(".trying")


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
        return stamp(json.loads(line))
    except ValueError:
        return float("-inf")


def stamp(row):
    try:
        ts = row["ts"]
        return dt.datetime.fromisoformat(ts).timestamp() if isinstance(ts, str) else float(ts)
    except (ValueError, KeyError, TypeError):
        return float("-inf")


def without_ours(value, field="", above="", receipt=False):
    """A row without the digests that our own programs put into known fields."""
    if isinstance(value, dict):
        receipt = receipt or str(value.get("t")).startswith("product-") or value.get("source") == "product"  # a program alone writes these
        return {k: without_ours(v, k, field, receipt) for k, v in value.items()}
    if isinstance(value, list):
        return [without_ours(v, field, above, receipt) for v in value]
    known = receipt or field in OURS or above in ("versions", "waiting") or (above, field) == ("source_message", "key")
    return "digest" if known and isinstance(value, str) and DIGEST.fullmatch(value) else value


OWN_ID = re.compile(r'"id": ?"#\d+"')  # a row about a pull request of this project carries its number as its id


def private(line, profile=None):
    """True for a line that stays on this machine: it holds a password or key, or names another profile's work."""
    import decision_ledger
    if profile and boundaries.names_other(OWN_ID.sub('"id": ""', line), profile):
        return True
    if DIGEST.search(line):
        with contextlib.suppress(ValueError):
            line = json.dumps(without_ours(json.loads(line)), ensure_ascii=False)
    line = boundaries.with_plain(line)
    return bool(TOLD.search(line)) or decision_ledger.sensitive(WORD.sub("word", COMMIT.sub("commit", line)))


def opens(row):
    """True for a row that starts something: open work, or an order to merge or approve."""
    return row.get("t") == "open" or row.get("t") == "decision" and row.get("action") in ("merge", "approve")


ENDS, SAID = {"close", "block", "cancel", "observe", "product-smoke", "product-watch", "answer"}, {"evidence", "reason", "quote"}


def ending(root, row):
    """A row that settles work, or puts it on hold, without the words that would hold it back here: the work would stay open, or free to take,
    wherever only that work arrived (28 Dec 2026: 23 open rows of one project were not the same on two machines).
    Only its free text changes. A link, a step or a receipt is compared and clicked, so a row that needs one of those cleaned stays here whole."""
    from config_events import scrub
    profile = goes_out_as(root)  # names count only where the row goes out
    if row.get("t") not in ENDS or not private(json.dumps(row, ensure_ascii=False), profile):
        return row

    def clean(text):
        if not private(json.dumps({"t": row["t"], "text": text}, ensure_ascii=False), profile):
            return text
        return scrub(boundaries.without_other(text, profile) if profile else text, limit=len(text) + 1000)
    return {k: clean(v) if k in SAID and isinstance(v, str) else v for k, v in row.items()}


def let_go(root, store, profile):
    """Lines written before `ending` knew their kind go through it now, in their own place; each keeps its first words aside on this machine.
    The caller holds the lock of the store."""
    path, new, was = path_of(root, store), [], []
    try:
        data = path.read_text(encoding="utf-8")
    except (FileNotFoundError, UnicodeDecodeError):
        return 0
    for line in data.split("\n"):
        row = row_of(line) if line.strip() else None
        if row and row.get("t") in ENDS and private(line, profile):
            said = json.dumps(ending(root, row), ensure_ascii=False)
            if not private(said, profile):
                was.append(line)
                line = said
        new.append(line)
    if was:
        put_aside(root, store, was)
        atomic_file.write_text(path, "\n".join(new), mode=path.stat().st_mode & 0o777)
    return len(was)


def staying(some, profile):
    """The lines that never leave this machine: what private() names, and with a held-back end the rows that this very end closed."""
    import obligations
    held_, rows = {line for line in some if private(line, profile)}, [(line, row) for line in some if (row := row_of(line))]
    ended = {row.get("id") for line, row in rows if line in held_ and row.get("t") == "cancel"}
    if any(line in held_ and row.get("t") not in ("open", "decision", "cancel") for line, row in rows):
        whole, sent = (obligations.state_of([dict(row) for line, row in rows if every or line not in held_])[0] for every in (True, False))
        ended |= {i for i, item in sent.items() if item["state"] in ("open", "blocked") and whole.get(i, item)["state"] not in ("open", "blocked")}
    return held_ | {line for line, row in rows if opens(row) and row.get("id") in ended}


def of_others(root):
    """How many lines stay on this machine because they name another profile's work."""
    profile = db.profile_here(root)
    return sum(boundaries.names_other(line, profile) and not private(line) for store in STORES for line in whole_lines(path_of(root, store)))


def row_of(line):
    """The row a line holds, None for one that was torn while it was written: that one is skipped, counted and never sent."""
    try:
        row = json.loads(line)
    except ValueError:
        return None
    return row if isinstance(row, dict) else None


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


def packs(root, store):
    """The files the compaction of this machine moved old lines of that store to."""
    import state_retention
    here, name = state_retention.ARCHIVE / state_retention.slug(root), ""
    with contextlib.suppress(ValueError, OSError):
        name = known(str(root))[1]
    if name and here.is_dir() and not (here / "project").exists():
        with contextlib.suppress(OSError):
            (here / "project").write_text(name + "\n", encoding="utf-8")
    folders = {here} | {mark.parent for mark in state_retention.ARCHIVE.glob("*/project") if name and mark.read_text(encoding="utf-8").strip() == name}
    return sorted((pack for folder in folders for pack in folder.glob(f"{store}-*.gz")), key=lambda pack: (pack.name, str(pack)))  # a folder that was moved keeps its old archive


def packed(pack):
    try:
        with gzip.open(pack, "rt", encoding="utf-8", newline="\n") as stream:
            return [line.rstrip("\n") for line in stream if line.strip()]
    except (OSError, EOFError, zlib.error, ValueError) as why:
        raise ValueError(f"the archive {pack.name} cannot be read ({type(why).__name__}): its lines can neither be sent nor told from lost ones until it is repaired") from why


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


def whole(profile, login, name, store):
    """Every line of that file in the database, in its order. The copy of the last whole reading is used as far as the database says, by the count
    and a digest of the lines it holds now, that it holds the same: then only what is behind it comes. Else all of it is read."""
    place = notes(profile, name).with_suffix(f".whole-{store}")
    try:
        have = [dict(n=int(n), id=ident, machine=machine, line=line) for n, ident, machine, line in (x.split("\t", 3) for x in packed(place))]
    except (OSError, EOFError, ValueError, zlib.error):
        have = []
    rows, last = [], have[-1]["n"] if have else FIRST
    if have:
        mine = f"r.project = {db.literal(name)} and r.store = {db.literal(store)}"
        said = db.query(profile, login, f"""select json_build_object('there', (select json_build_array(count(*),
          md5(coalesce(string_agg(md5(concat_ws(e'\\t', r.n, r.id, r.machine, r.line)), '' order by r.n), ''))) from config.record r where {mine} and r.n <= {last}),
          'rows', (select coalesce(json_agg(x), '[]') from config.record_after({db.literal(name)}, {db.literal(store)}, {last}, {PAGE}) x));""")
        each = "".join(hashlib.md5(whole_row(row).encode(), usedforsecurity=False).hexdigest() for row in have)
        if said["there"] != [len(have), hashlib.md5(each.encode(), usedforsecurity=False).hexdigest()]:
            have, last = [], FIRST
        else:
            rows = said["rows"]
            last = rows[-1]["n"] if len(rows) == PAGE else None
    if last is not None:
        rows += after(profile, login, name, store, last)
    if rows or not have:
        with contextlib.suppress(OSError):  # without a copy the next reading is a long one, no wrong one
            atomic_file.write_bytes(place, gzip.compress("".join(whole_row(row) + "\n" for row in have + rows).encode(), 6), mode=0o600)
    return have + rows


def whole_row(row):
    return f"{row['n']}\t{row['id']}\t{row['machine']}\t{row['line']}"


# ------------------------------------------------------------------ the one way to read and to write
def save(root, store, lines):
    """Adds lines to this machine's file, each once and exactly as given, and sends them on. The caller holds the lock of that store."""
    path = path_of(root, store)
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError), path.open("rb") as stream:  # a line that was cut off never takes the next one with it
        if stream.seek(0, os.SEEK_END) and stream.seek(-1, os.SEEK_END) is not None and stream.read(1) != b"\n":
            lines = ["", *lines]
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644), "a", encoding="utf-8") as stream:
        stream.write("".join(line + "\n" for line in lines))
    poke(root)


def unsent(root, store, errors="replace"):
    """What stands in this machine's file; a letter that was cut in half spoils its own line only. Raises OSError when there is no file."""
    with path_of(root, store).open("rb") as stream:
        return [x for x in stream.read().decode("utf-8", errors).split("\n") if x.strip()]


def lines(root, store, errors="replace"):
    """The lines of this machine alone, as written: what the database has of it, then what waits here. Raises FileNotFoundError when there are
    none, and another OSError while the buffer is empty because nothing could be read yet: no order here is not the same as none read."""
    if not is_shared(root) or trying(root).exists():
        return unsent(root, store, errors)
    mine, sent = _both(root, store, errors)
    if not sent and store not in told(*known(str(root))):
        raise OSError(old(root) or "the config database was not read yet")
    return [line for _, line in merged(root, mine, [row for row in sent if not row[0]])]


def merged(root, mine, sent):
    """[(machine, line)] of both sides in the order written. What waits in the file came after what was sent, so it counts as in_order() counts
    it; what never leaves this machine goes to its own time, or an old order would be read after the hold that stopped it."""
    here, order, profile = set(mine), Order(), known(str(root))[0] if sent else ""
    out, own, ends = [], [], []
    here_at = -1 if sent and trying(root).exists() else 1  # while a folder is switched on its file is the record, in its own order
    for machine, place, line in sent:
        if line not in here:
            at = order.at(machine, place, line)
            out.append((at, 0, machine, line))
            own += [(written(line), at)] if not machine else []
    for line in mine:
        at = written(line)
        if not (sent and at and private(line, profile)):
            out.append((order.at("", here_at, line), 0, "", line))
            own.append((at, out[-1][0]))
        elif opens(row_of(line) or {}):
            out.append((at, -1, "", line))
        else:
            ends.append((at, line))
    for at, line in ends:  # a hold or an end comes after every line that was written before it, wherever that one was placed
        out.append((max([at] + [placed for wrote, placed in own if wrote <= at]), 1, "", line))
    return [row[2:] for row in (sorted(out, key=lambda row: row[:2]) if sent else out)]


def tip(root, store):
    """[how many lines this machine wrote, the id of the last one]: it stays the same while they go to the database. [0, ""] for none."""
    try:
        own = lines(root, store)
    except FileNotFoundError:
        own = []
    return [len(own), made(own[-1]) if own else ""]


def mark(root, store):
    """Changes whenever the lines of that store may have changed; cheap. Raises OSError when there are none."""
    places = [path_of(root, store)] + ([buffer_file(*known(str(root)), store)] if is_shared(root) else [])
    out = [(st.st_ino, st.st_size, st.st_mtime_ns) for place in places if place.exists() for st in (place.stat(),)]
    if not out:
        raise FileNotFoundError(str(places[0]))
    return tuple(out)


def _both(root, store, errors="replace"):
    """(this machine's file, the buffer). The file first: a line leaves it only after it stands in the buffer, so it is in one of the two."""
    try:
        mine = unsent(root, store, errors)
    except FileNotFoundError:
        mine = None
    rows = buffered(root, store)
    if mine is None and not rows:
        raise FileNotFoundError(str(path_of(root, store)))
    return mine or [], rows


def load(root, store, strict=True, having=()):
    """[(machine, row)] of every machine in the order they were written; the machine is "" for a line of this one. A line in this machine's
    file that cannot be read raises ValueError, or is skipped without `strict`; one of the buffer is always skipped. A project without any
    line raises FileNotFoundError. `having`: only the lines that hold one of these words; no other line is parsed, and parsing is the cost."""
    mine, others = _both(root, store)
    if having:
        mine = [x for x in mine if any(w in x for w in having)]
        others = [row for row in others if any(w in row[2] for w in having)]
    for line in mine if strict else ():
        json.loads(line)
    return [(machine, row) for machine, line in merged(root, mine, others) if (row := row_of(line))]


def reply_watch_rows(root):
    """Scoped *source* index, never a folded state or an authority verdict.

    Cache byte offsets, digests and merge-order inputs, without record/prompt text.
    Read only appended bytes on growth; replacement, truncation, boundary changes
    and an in-place edit rebuild the index. Reread selected source lines on EVERY
    lookup and run canonical Order over ALL metadata, including unrelated rows.
    A failed or racing read raises; callers must not treat it as an empty store.
    """
    root = Path(root)
    fresh(root)
    shared_here = is_shared(root)
    profile, name = known(str(root)) if shared_here else ('', '')
    sent_path = buffer_file(profile, name, 'obligations') if shared_here else None
    paths = [path_of(root, 'obligations'), sent_path]
    # Private classification is an ordering input only. Invalidate it on every
    # identity/profile change, and recompute it from source, never a saved verdict.
    identity = Path(os.environ.get('AGENT_IDENTITY_FILE') or boundaries.IDENTITY)
    def signature(path):
        try:
            st = path.stat()
            return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        except FileNotFoundError:
            return None
    boundary = json.dumps([profile, name, signature(identity), signature(db.files() / 'shared'),
                           signature(db.files() / 'machine'), signature(trying(root)) if shared_here else None,
                           [os.environ.get(k) for k in ('CONFIG_DB_HOME', 'CONFIG_DB_STATE', 'CONFIG_DB_MACHINE')]])
    index = (Path(os.environ.get('AGENT_PROMPT_STATE') or Path.home() / '.agents/state/prompt-hooks') /
             'reply-index' / (hashlib.sha256(str(root.resolve()).encode()).hexdigest() + '.sqlite'))
    index.parent.mkdir(parents=True, exist_ok=True)
    # Creation permissions apply before sqlite ever opens it.
    os.close(os.open(index, os.O_CREAT | os.O_RDWR, 0o600))
    started = time.monotonic()
    decoded = 0
    with sqlite3.connect(index, timeout=2) as conn:
        conn.execute('begin immediate')
        conn.execute('create table if not exists meta (k text primary key, v text)')
        conn.execute('create table if not exists entry (src integer, off integer, size integer, digest text, machine text, '
                     'place integer, ident text, watch integer, global_note integer, ts real, private integer, opens integer, '
                     'primary key(src, off))')
        conn.execute('create table if not exists choice (rank integer primary key, src integer, off integer)')
        previous = dict(conn.execute('select k,v from meta'))
        if previous.get('boundary') != boundary:
            conn.execute('delete from entry')
            conn.execute('delete from meta')
            previous = {}
        before = [signature(p) if p else None for p in paths]
        changed = not previous
        for src, path in enumerate(paths):
            old = json.loads(previous.get(str(src), 'null'))
            current = before[src]
            if old == current:
                continue
            changed = True
            # Appends are the only incremental mutation. ctime/mtime changes at
            # unchanged length, rotation and compaction all require a rebuild.
            append = bool(old and current and old[:2] == current[:2] and old[2] < current[2])
            start = old[2] if append else 0
            if not append:
                conn.execute('delete from entry where src=?', (src,))
            if current:
                with path.open('rb') as stream:
                    if start:
                        stream.seek(start - 1)
                        if stream.read(1) != b'\n':
                            # A partial record can be completed by an append.
                            conn.execute('delete from entry where src=?', (src,))
                            start = 0
                    stream.seek(start)
                    while True:
                        offset = stream.tell()
                        data = stream.readline()
                        if not data:
                            break
                        if not data.strip():
                            continue
                        raw = data.decode('utf-8', 'replace').rstrip('\n')
                        machine, place, line = '', 1, raw
                        if src:
                            machine, number, line = raw.split('\t', 2)
                            place = int(number)
                        try:
                            row = json.loads(line)
                            decoded += 1
                            if not isinstance(row, dict):
                                raise ValueError('non-object obligation')
                        except ValueError:
                            # A malformed line may become valid on a later append;
                            # leave no reusable generation for that partial read.
                            raise OSError('ambiguous obligation source')
                        ident = hashlib.sha256(str(row.get('id', '')).encode()).hexdigest()
                        conn.execute('insert or replace into entry values (?,?,?,?,?,?,?,?,?,?,?,?)',
                            (src, offset, len(data), hashlib.sha256(line.encode()).hexdigest(), machine, place, ident,
                             row.get('source') == 'reply-watch',
                             str(row.get('id', '')).startswith('#') or row.get('t') == 'overdue-alert',
                             stamp(row), bool(not src and stamp(row) and shared_here and private(line, profile)), opens(row)))
            conn.execute('insert or replace into meta values (?,?)', (str(src), json.dumps(current)))
        if [signature(p) if p else None for p in paths] != before:
            raise OSError('obligations changed during index read')
        conn.execute('insert or replace into meta values (?,?)', ('boundary', boundary))
        # held() rejects a buffer whose line count does not match its receipt.
        if shared_here:
            expected = (told(profile, name).get('obligations') or {}).get('held')
            if conn.execute('select count(*) from entry where src=1').fetchone()[0] != (expected or 0):
                raise OSError('obligation buffer does not match its receipt')
        if not any(before):
            raise FileNotFoundError(str(paths[0]))
        if changed:
            _reply_index_order(conn, shared_here and trying(root).exists())
        # A warm call queries only the chosen offsets. It neither reads the raw
        # buffer nor walks all of its metadata again.
        chosen = conn.execute('select e.src,e.off,e.size,e.digest,e.machine from choice c join entry e '
                              'on e.src=c.src and e.off=c.off order by c.rank')
        result = []
        with contextlib.ExitStack() as stack:
            streams = {src: stack.enter_context(path.open('rb')) for src, path in enumerate(paths) if path and before[src]}
            for src, offset, size, digest, machine, *_ in chosen:
                stream = streams[src]
                stream.seek(offset)
                raw = stream.read(size).decode('utf-8', 'replace').rstrip('\n')
                line = raw.split('\t', 2)[2] if src else raw
                if hashlib.sha256(line.encode()).hexdigest() != digest:
                    raise OSError('obligation offset changed')
                row = json.loads(line)
                decoded += 1
                result.append((machine, row))
        if [signature(p) if p else None for p in paths] != before:
            raise OSError('obligations changed during scoped read')
        # One bounded numeric sample. Never emit source paths, identities or text.
        conn.execute('insert or replace into meta values (?,?)', ('sample', json.dumps(dict(
            seconds=round(time.monotonic()-started, 4), decoded=decoded, selected=len(result),
            records=conn.execute('select count(*) from entry').fetchone()[0]))))
        return result


def _reply_index_order(conn, taking_on):
    """Recompute offsets on source changes with the exact merged()/Order rules."""
    entries = list(conn.execute('select src,off,size,digest,machine,place,ident,watch,global_note,ts,private,opens '
                                'from entry order by src,off'))
    mine = [e for e in entries if not e[0]]
    sent = [e for e in entries if e[0] and (not taking_on or e[4])]
    identities = {e[6] for e in entries if e[7]}
    here, own, ends, ordered, order = {e[3] for e in mine}, [], [], [], Order()
    here_at = -1 if sent and taking_on else 1
    for entry in sent:
        if entry[3] not in here:
            at = order.at_values(entry[4], entry[5], entry[9], entry[6])
            ordered.append((at, 0, entry))
            if not entry[4]:
                own.append((entry[9], at))
    for entry in mine:
        ts, priv, opening = entry[9:12]
        if not (sent and ts and priv):
            at = order.at_values('', here_at, ts, entry[6])
            ordered.append((at, 0, entry))
            own.append((ts, at))
        elif opening:
            ordered.append((ts, -1, entry))
        else:
            ends.append(entry)
    for entry in ends:
        ts = entry[9]
        ordered.append((max([ts] + [at for wrote, at in own if wrote <= ts]), 1, entry))
    chosen = [e for _, _, e in (sorted(ordered, key=lambda e: e[:2]) if sent else ordered)
              if e[6] in identities or e[8]]
    conn.execute('delete from choice')
    conn.executemany('insert into choice values (?,?,?)', ((n, e[0], e[1]) for n, e in enumerate(chosen)))


def holds(root, store, *words):
    """Whether a line of any machine has all these words. Nothing is parsed, so it costs a tenth of load()."""
    try:
        mine, others = _both(root, store)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True  # not known, so the caller reads all of it
    return any(all(word in line for word in words) for line in itertools.chain(mine, (row[2] for row in others)))


def buffered(root, store):
    """[(machine, place in the database, line)] of what was read, "" for this machine; [] for a folder that is not shared."""
    if not is_shared(root):
        return []
    fresh(root)
    rows = held(root, store)
    if (why := old(root)) and str(root) not in _said:
        _said.add(str(root))
        print("record-sync: " + why, file=sys.stderr)
    return [row for row in rows if row[0]] if trying(root).exists() else rows


def held(root, store):
    """The buffer, when it holds as many lines as were put into it. Else it is forgotten: old() says so, and the next call reads all of it."""
    try:
        profile, name = known(str(root))
        path = buffer_file(profile, name, store)
        rows = cached(path)
        if len(rows) == (told(profile, name).get(store) or {}).get("held"):
            return rows
        with _cache_lock(profile, name) as seen:  # a writer may stand between the two files
            rows = cached(path)
            if store in seen and len(rows) != seen[store].get("held"):
                seen.pop(store)
                seen.pop("ok", None)
        return rows
    except (OSError, ValueError):
        with contextlib.suppress(OSError, ValueError, KeyError), _cache_lock(*known(str(root))) as seen:
            seen.pop(store, None)
            seen.pop("ok", None)
        return []


_said = set()


@functools.lru_cache(maxsize=None)
def known(root):
    origin = boundaries.origin(root)  # once in each process: git takes 40 ms
    return boundaries.profile_of(origin, root), project(root, origin)


def buffer_file(profile, name, store):
    return notes(profile, name).with_suffix(f".read-{store}")


def cached(path):
    return [(m, int(n), line) for m, n, line in (x.split("\t", 2) for x in whole_lines(path))]


def placed_at(high, machine, at):
    """The time a line counts with: seconds older than the one before it from the same machine, it counts with that one's time."""
    last = high.get(machine, float("-inf"))
    at = last if 0 < last - at < LATE_S else at
    high[machine] = max(last, at)
    return at


class Order:
    """The time each line counts with, asked in the order of the places. The lines a folder was switched on with (a place below 0) keep the order
    of their file for each item: a later line of an item never counts before an earlier one, however old its time says it is."""
    def __init__(self):
        self.high, self.item = {}, {}

    def at(self, machine, place, line):
        return self.at_values(machine, place, written(line), (row_of(line) or {}).get('id') if place < 0 else None)

    def at_values(self, machine, place, timestamp, ident):
        """The same ordering for raw records and the text-free offset index."""
        at = placed_at(self.high, machine, timestamp)
        if place < 0:
            item = machine, ident
            at = self.item[item] = max(at, self.item.get(item, at))
        return at


def in_order(rows):
    """[(machine, place, line)] in the order written. A program that takes its time once, at its start, writes a line seconds older than the
    one before it: there the place counts, as a later line of an item wins. A line that went out much later goes back to its time."""
    out, order = [], Order()
    for row in sorted(rows, key=lambda row: row[1]):
        out.append((order.at(*row), row))
    return [row for _, row in sorted(out, key=lambda pair: pair[0])]


def told(profile, name):
    """What the last call left: `ok` when it was answered, `why` when the last one was not, and for each file the last line it saw."""
    try:
        return json.loads(notes(profile, name).with_suffix(".load").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def fresh(root):
    """Sees to it that the lines are here: nothing when somebody asked within 20 s (5 s for a typed command, 60 s while it is away), else one call. Never raises, never waits over 1 s."""
    try:
        if str(Path(root).resolve()) not in shared():
            return
        profile, name = known(str(root))
        asked, seen = notes(profile, name).with_suffix(".asked"), told(profile, name)
        with contextlib.suppress(FileNotFoundError):
            if abs(time.time() - asked.stat().st_mtime) < (AWAY_S if seen.get("why") else FRESH_S if WAIT else CALM_S):
                return
        asked.touch()
        # The first load is long, and a database that gave no answer a moment ago is asked again without anybody waiting for it.
        if (WAIT or time.time() - seen.get("ok", 0) > OLD_S) and set(STORES) <= seen.keys() and not seen.get("why"):
            if fetch(root, WAIT_S) != "more":
                return
        poke(root, "load")
    except (db.Away, db.Wrong, OSError, ValueError, KeyError):
        pass  # old() says it


def old(root):
    """One sentence when the others' lines here are not of now, or this machine's lines do not go out, else ""."""
    stuck = ""
    try:
        if str(Path(root).resolve()) not in shared():
            return ""
        seen = told(*known(str(root)))
        with contextlib.suppress(OSError, ValueError):
            fault = json.loads(notes(*known(str(root))).with_suffix(".fault").read_text(encoding="utf-8"))
            stuck = (f"lines of this machine do not reach the config database since {time.strftime('%d %b %H:%M', time.localtime(fault['since']))}: "
                     f"{' '.join(fault['why'].split())[:200]}")
    except (OSError, ValueError, KeyError) as why:
        seen = dict(why=str(why))
    ok, why = seen.get("ok"), seen.get("why")
    if ok and not why and time.time() - ok <= OLD_S:
        return stuck
    since = f"are as of {time.strftime('%d %b %H:%M', time.localtime(ok))}" if ok else "are not here yet"
    return (stuck and stuck + "; ") + f"the lines in the config database {since}: " + (f"the config database gave no answer ({' '.join(why.split())[:160]})" if why else "they are being fetched")


def look_ahead(root):
    """The question of fresh() for all programs here (bin/config_db_line.py). Lines that are new are taken over by a program of their own, which
    needs much memory for a moment. `.asked` gets the time of a question that was answered: with none, the readers soon ask for themselves."""
    asked, (profile, name) = time.time(), known(str(root))
    was = told(profile, name)
    got = db.query(profile, db.login_for(profile, "hook"), _behind(name, was))
    if any(store not in was or got[store]["rows"] or got[store]["low"] != was[store].get("low") or got[store]["last"] != was[store]["id"] for store in STORES):
        return poke(root, "load") and ""
    place = notes(profile, name).with_suffix(".asked")
    why = fetch(root, None, (was, got))
    if not why:
        os.utime(place, (asked, asked))
    return why


def fetch(root, limit_s=None, got=None):
    """Brings the new lines into the buffer. "" when all are here, "more" when the one call that `limit_s` allows was not enough, else
    why the database gave no answer; the buffer then stays as it is. `got` is an answer that is here already: (told() before it was asked, the answer)."""
    profile, name = known(str(root))
    notes(profile, name).with_suffix(".asked").touch()
    try:
        login = db.login_for(profile, "hook")
        while _next(root, profile, login, name, limit_s, got):
            got = None
            if limit_s:
                return "more"
        return ""
    except (db.Away, db.Refused, db.Wrong, ValueError, KeyError, TypeError) as why:
        with _cache_lock(profile, name) as seen:
            seen["why"] = f"{type(why).__name__}: {str(why)[:300]}"
        return seen["why"]


@contextlib.contextmanager
def _cache_lock(profile, name):
    """The notes of the buffer, to change; they are written when the block ends. No network in here."""
    place = notes(profile, name)
    with open(place.with_suffix(".load-lock"), "a") as turn:
        fcntl.flock(turn, fcntl.LOCK_EX)
        seen = told(profile, name)
        yield seen
        atomic_file.write_text(place.with_suffix(".load"), json.dumps(seen), mode=0o600)


def _behind(name, was):
    """The question for what stands behind the last place seen, one for both files."""
    part = []
    for store in STORES:
        mine, n = f"r.project = {db.literal(name)} and r.store = {db.literal(store)}", int((was.get(store) or {}).get("n", 0))
        part.append(f"""{db.literal(store)}, json_build_object(
          'low', (select min(r.n) from config.record r where {mine}),
          'last', (select r.id from config.record r where {mine} and r.n = {n}),
          'top', (select json_build_object('n', r.n, 'id', r.id) from config.record r where {mine} order by r.n desc limit 1),
          'rows', (select coalesce(json_agg(x), '[]') from (select r.n, r.id, r.machine, r.line from config.record r
                   where {mine} and r.n > {n} order by r.n limit {PAGE}) x))""")
    return f"select json_build_object({', '.join(part)});"


def _next(root, profile, login, name, limit_s, got=None):
    """One call for both files, or none for an answer that is here already. True while more waits."""
    was, got = got or ((seen := told(profile, name)), db.query(profile, login, _behind(name, seen), limit_s or db.ANSWER_S))
    here, more, all_of = me(), False, {}
    for store in STORES:
        # Never loaded, a folder was switched on elsewhere (its lines stand before all others), or lines went: what is here is no part of what is there.
        if store not in was or "held" not in was[store] or got[store]["low"] != was[store].get("low") or got[store]["last"] != was[store]["id"]:
            if limit_s:
                with _cache_lock(profile, name) as seen:
                    seen.pop(store, None)
                return True
            all_of[store] = whole(profile, login, name, store)
    with _cache_lock(profile, name) as seen:
        for store in STORES:
            path, rows, top = buffer_file(profile, name, store), got[store]["rows"], got[store]["top"] or dict(n=0, id=None)
            if seen.get(store) != was.get(store):
                # Another call was here meanwhile. When it saw as far as this answer all is here; else what it wrote may be older: ask again.
                now = seen.get(store) or {}
                more = more or store in all_of or "held" not in now or now.get("low") != got[store]["low"] or now["n"] < top["n"] or now["n"] == top["n"] and now["id"] != top["id"]
                continue
            if store in all_of:
                lines_, top = needed(root, store, seen_from_here(all_of[store])), all_of[store][-1] if all_of[store] else dict(n=0, id=None)
            else:
                full = len(rows) == PAGE
                more, top, lines_ = more or full, rows[-1] if full else top, cached(path) + [("" if r["machine"] == here else r["machine"], r["n"], r["line"]) for r in rows] if rows else None
            count = (was.get(store) or {}).get("held", 0) if lines_ is None else write_cache(path, lines_)
            seen[store] = dict(n=top["n"], id=top["id"], held=count, low=all_of[store][0]["n"] if all_of.get(store) else got[store]["low"])
        seen.update(ok=time.time(), why="")
    return more


def needed(root, store, rows):
    """The lines a reader still needs, by the rule of the compaction (bin/state_retention.py), read together with this machine's file. All that
    is younger than a line in that file stays: a close or a hold that was left out would open that line again."""
    mine = [line for line in whole_lines(path_of(root, store)) if row_of(line)]
    stays = _still(root, store, mine, rows)
    since = min(map(written, mine), default=float("inf")) - 86400
    return [row for row in rows if row[2] in stays or written(row[2]) >= since]


def _still(root, store, mine, rows):
    import state_retention
    kept_ = state_retention.decisions_kept if store == "decisions" else state_retention.obligations_kept
    return {line for _, line in kept_(root, merged(root, mine, rows))}


def aside(root, store):
    """Lines that never leave this machine and that no reader needs any more. No program reads them."""
    return notes(*known(str(root))).with_suffix(f".aside-{store}")


def put_aside(root, store, some):
    if some:
        with os.fdopen(os.open(aside(root, store), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a", encoding="utf-8") as stream:
            stream.write("".join(line + "\n" for line in some))


def seen_from_here(rows):
    """Every line that can be read, as this machine sees it."""
    here = me()
    return in_order([("" if row["machine"] == here else row["machine"], row["n"], row["line"]) for row in rows if row_of(row["line"])])


def trim(root, store):
    """Takes the lines nobody needs any more out of the buffer; the database keeps them. How many went."""
    profile, name = known(str(root))
    with lock_of(root, store), _cache_lock(profile, name) as seen:
        path = buffer_file(profile, name, store)
        rows = cached(path)
        if (seen.get(store) or {}).get("held") != len(rows) or trying(root).exists():
            return 0  # it does not fit: the next read brings all of it anyway
        mine = [line for line in whole_lines(path_of(root, store)) if row_of(line)]
        stays = _still(root, store, mine, rows)
        # An end that is held back stays: the row it ends may stand in the database, and would open again.
        starts = {row_of(line).get("id") for line in mine if line not in stays and private(line, profile) and opens(row_of(line))} - {None}
        old_ones = [line for line in mine if line not in stays and row_of(line).get("id") in starts]
        put_aside(root, store, old_ones)
        _without(path_of(root, store), set(old_ones))
        stay = needed(root, store, rows)
        if len(stay) < len(rows):
            seen[store]["held"] = write_cache(path, stay)
        return len(rows) - len(stay)


def write_cache(path, rows):
    """How many lines it holds now."""
    atomic_file.write_text(path, "".join(f"{m}\t{n}\t{line}\n" for m, n, line in in_order(rows)), mode=0o600)
    return len(rows)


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


def run(root, profile=None, started=lambda: None, archives=False):
    """{store: how many lines were new in the database}. One run at a time for each project; a second caller waits for its turn, so its own line
    goes too. A line leaves the file when the database has it and the buffer shows it; until then it is sent again, and passed over there. A
    fault of one record never stops the other; it is raised at the end, and old() tells it until a run goes through."""
    marks = []
    try:
        out = _run(root, profile, started, marks, archives)
    except (db.Away, db.Refused, db.Wrong, ValueError, KeyError, OSError) as why:
        for mark in marks:
            with contextlib.suppress(OSError, ValueError):
                since = json.loads(mark.read_text(encoding="utf-8"))["since"] if mark.exists() else time.time()
                atomic_file.write_text(mark, json.dumps(dict(since=since, why=f"{type(why).__name__}: {why}"[:400])), mode=0o600)
        raise
    for mark in marks:
        mark.unlink(missing_ok=True)
    return out


@contextlib.contextmanager
def _turn(place):
    """One at a time for a project: a run that empties the files, and the switches that make them the record again."""
    with open(place.with_suffix(".lock"), "a") as turn:
        fcntl.flock(turn, fcntl.LOCK_EX)
        yield


def one_folder(place, here):
    try:
        first = json.loads(place.read_text(encoding="utf-8")).get("root", here)
    except (OSError, ValueError):
        first = here
    if first != here and Path(first).is_dir():
        raise ValueError(f"{first} is the shared folder of this project on this machine: a second one would mix two records")


def _run(root, profile, started, marks, archives):
    profile, name, out, gone, faults = profile or db.profile_here(root), project(root), {}, {}, []
    place = notes(profile, name)
    marks.append(place.with_suffix(".fault"))
    hook, here = db.login_for(profile, "hook"), str(Path(root).resolve())
    with _turn(place):
        started()
        if not is_shared(root):  # switched off while this run waited: the files are the only record again
            return out
        one_folder(place, here)
        atomic_file.write_text(place, json.dumps(dict(root=here)), mode=0o600)
        going, got = {}, None
        for store in STORES:
            try:
                with lock_of(root, store):
                    let_go(root, store, profile)
                    waits = whole_lines(path_of(root, store))
                older = [line for pack in packs(root, store) for line in packed(pack)] if archives else []
                going[store] = goes(older + waits, profile)
            except ValueError as why:
                faults.append(str(why))
        some = {store: lines_ for store, lines_ in going.items() if lines_}
        note, late = None, []
        if not trying(root).exists():  # while a folder is switched on, its own file is what the database is compared with
            try:
                note, late = from_trees(root, profile, hook, name)
            except (ValueError, db.Away, db.Refused, db.Wrong) as why:  # the folder's own lines still go
                faults.append(f"the lines of the worktrees: {why}")
            if late:
                going["obligations"] = list(dict.fromkeys(going.get("obligations", []) + late))
                some["obligations"] = going["obligations"]
        if some and all(len(lines_) <= BATCH for lines_ in some.values()) and not trying(root).exists():
            # The lines and the question that shows them to be there go through one connection: two or three of them were half this program's traffic.
            place.with_suffix(".asked").touch()
            was = told(profile, name)
            with contextlib.suppress(db.Refused):  # a line the database does not take: each file for itself, below; what went is passed over there
                *new, last = db.query(profile, hook, [_adding(name, store, lines_) for store, lines_ in some.items()] + [_behind(name, was)])
                out, gone, got = {**dict.fromkeys(going, 0), **dict(zip(some, new))}, {store: set(lines_) for store, lines_ in going.items()}, (was, last)
        if not got:
            for store, lines_ in going.items():
                try:
                    out[store], gone[store], fault = _send(lines_, store, profile, name, hook)
                    faults += [fault] * bool(fault)
                except (ValueError, db.Refused) as why:
                    faults.append(str(why))
        if note is not None and set(late) <= gone.get("obligations", set()):
            atomic_file.write_text(trees_note(root), json.dumps(note), mode=0o600)
        if any(gone.values()) and not trying(root).exists() and not fetch(root, None, got):
            for store, sent in gone.items():
                take_out(root, store, sent)
    if faults:
        raise ValueError("; ".join(faults))
    return out


def goes(waits, profile):
    """The lines among these that go to the database, each once."""
    here = staying(waits, profile)
    return [line for line in dict.fromkeys(waits) if row_of(line) and line not in here]


def _adding(name, store, some):
    rows = json.dumps([dict(id=made(line), line=line) for line in some], ensure_ascii=False)
    return f"select to_json(config.record_add({db.literal(name)}, {db.literal(store)}, {db.literal(me())}, {db.literal(rows)}::jsonb));"


def _send(going, store, profile, name, hook):
    """(how many were new, the lines the database has now, "" or why some were refused)."""
    new, sent, fault = 0, set(), ""

    def add(some):
        return db.query(profile, hook, _adding(name, store, some))
    for at in range(0, len(going), BATCH):
        some = going[at:at + BATCH]
        try:
            new += add(some)
            sent.update(some)
        except db.Refused as why:  # one line the database does not take never holds the others back
            no, row = 0, 0
            for line in some:
                try:
                    new += add([line])
                    sent.add(line)
                    row = 0
                except db.Refused:
                    no, row = no + 1, row + 1
                    if row == 20:  # not these lines but the login or the database itself
                        raise
            fault = f"{no} lines of {store} were refused: {why}"
    return new, sent, fault


def take_out(root, store, sent):
    """The file without these lines; what was written meanwhile, held back or cut off stays as it is."""
    with lock_of(root, store):
        _without(path_of(root, store), sent)


def _without(path, gone):
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return
    end = data.rfind(b"\n") + 1
    stay = b"".join(line + b"\n" for line in data[:end].split(b"\n")[:-1] if line.decode("utf-8", "replace") not in gone and line.strip()) + data[end:]
    if stay != data:
        atomic_file.write_bytes(path, stay, mode=path.stat().st_mode & 0o777)


def waiting(root, profile=None):
    """{store: how many lines still have to go}."""
    profile = profile or known(str(root))[0]
    out = {}
    for store in STORES:
        some = whole_lines(path_of(root, store))
        here = staying(some, profile)
        out[store] = sum(bool(row_of(line)) and line not in here for line in some)
    return out


def lay(root):
    """Gives the lines of this machine their places in the order of its files, also those an earlier trial had sent in another one."""
    profile, name = known(str(root))
    for store in STORES:
        with lock_of(root, store):
            waits = whole_lines(path_of(root, store))
        some = json.dumps([made(line) for pack in packs(root, store) for line in packed(pack)] + [made(line) for line in waits])
        db.query(profile, db.login_for(profile, "hook"),
                 f"select to_json(config.record_lay({db.literal(name)}, {db.literal(store)}, {db.literal(me())}, {db.literal(some)}::jsonb));")


def switch_on(root):
    """0 when the record stands in the database and the files are emptied, else 1 and everything is as before. The receipts of a merge are copied there
    after that; one that is missing is said and switches nothing back, so it is no 1: merge_record.py send --dry-run answers for them."""
    import merge_record
    profile, name = known(str(root))
    if is_shared(root) and not trying(root).exists():  # it is on: its files are empty, so there is nothing to compare them with
        code = main(["run", root]) or main(["check", root])
        merge_record.send_folder(root)
        return code
    one_folder(notes(profile, name), str(Path(root).resolve()))
    for store in STORES:
        path_of(root, store).parent.mkdir(parents=True, exist_ok=True)
        path_of(root, store).touch()  # other programs find the folders with a record by it
    trying(root).touch()  # from here on the files are read, whatever the buffer holds
    with _cache_lock(profile, name) as seen:  # what was here before the folder was off is not trusted
        for store in STORES:
            seen.pop(store, None)
            buffer_file(profile, name, store).unlink(missing_ok=True)
    share(root, True)
    good = False
    try:
        run(root, archives=True)
        lay(root)
        if why := fetch(root):
            raise db.Away(why)
        good = not main(["compare", root]) and not too_many_stay(root)
        if good:
            for store in STORES:
                with lock_of(root, store):
                    before = [line for line in whole_lines(path_of(root, store)) if row_of(line) and not private(line, profile)]
                    if before:
                        atomic_file.write_text(old_file(root, store), "".join(line + "\n" for line in before), mode=0o600)
    finally:
        with _turn(notes(profile, name)):  # no run that waited may empty the files behind this
            if not good:
                share(root, False)
                print("off again: this folder works from its own files, as before", file=sys.stderr)
            trying(root).unlink(missing_ok=True)
    if not good:
        return 1
    code = main(["run", root]) or main(["check", root])
    merge_record.send_folder(root)
    return code


def old_file(root, store):
    """What the file held when the folder was switched on, until clear() has found each line of it in the database."""
    return db.private(notes(*known(str(root))).parent, "before-the-database") / f"{notes(*known(str(root))).stem}-{store}-{time.strftime('%Y%m%dT%H%M%S')}.jsonl"


def clear(root):
    """Deletes the old files and archives of this record, each after every line of it was looked up in the database. One line that is not
    there, or an archive that cannot be read, stops it before anything goes. A line that never leaves this machine is put aside."""
    profile, name = known(str(root))
    if not is_shared(root):
        raise ValueError(f"{root} is off: its files are its only record")
    login, going = db.login_for(profile, "hook"), {}
    for store in STORES:
        olds = sorted(old_file(root, store).parent.glob(f"{notes(profile, name).stem}-{store}-*.jsonl"))
        for path, rows in [(p, packed(p)) for p in packs(root, store)] + [(p, whole_lines(p)) for p in olds]:
            going[path] = store, rows
    sent = stays = 0
    never = {store: staying(list(dict.fromkeys([*(line for of, rows in going.values() if of == store for line in rows), *whole_lines(path_of(root, store)), *whole_lines(aside(root, store))])), profile) for store in STORES}
    for path, (store, rows) in going.items():
        ids = [made(line) for line in rows if row_of(line) and line not in never[store]]
        for at in range(0, len(ids), BATCH):
            away = db.query(profile, login, f"select to_json(count(*)) from json_array_elements_text({db.literal(json.dumps(ids[at:at + BATCH]))}::json) x "
                                            f"where not exists (select from config.record r where r.project = {db.literal(name)} and r.store = {db.literal(store)} and r.id = x::uuid);")
            if away:
                raise ValueError(f"{away} lines of {path.name} are not in the database: nothing was deleted")
        sent += len(ids)
    for path, (store, rows) in going.items():
        here = {*whole_lines(path_of(root, store)), *whole_lines(aside(root, store))}
        stay = [line for line in dict.fromkeys(rows) if line not in here and (not row_of(line) or line in never[store])]
        put_aside(root, store, stay)  # not into the file: it may be the start of something whose end was archived elsewhere
        stays += len(stay)
        path.unlink()
    return len(going), sent, stays


def switch_off(root):
    """This machine's own lines back into its files. While the database is away they come from the buffer. Why that is not of now, or ""."""
    why = fetch(root)
    with _turn(notes(*known(str(root)))):
        for store in STORES:
            with lock_of(root, store):
                path = path_of(root, store)
                with contextlib.suppress(FileNotFoundError):
                    atomic_file.write_text(path, "".join(line + "\n" for line in lines(root, store)), mode=path.stat().st_mode & 0o777 if path.exists() else 0o600)
        share(root, False)
    return why


def too_many_stay(root):
    """Prints what never leaves this machine. True when it is too much to be keys: 26 Dec 2026, 3,945 of 10,090 stayed and this said "the same"."""
    stay = kept(root)
    if broken := torn(root):
        print(f"{broken} lines were cut off while they were written: no program can read them, and they stay here")
    if named := of_others(root):
        print(f"kept here, they name the work of another profile: {named}")
    if any(stay.values()):
        print("kept here, they look like a password or key: " + ", ".join(f"{n} {store}" for store, n in stay.items() if n))
    wrote = 0
    for store in STORES:
        with contextlib.suppress(OSError):  # not read yet: then 20 is the measure
            wrote += tip(root, store)[0]
    if sum(stay.values()) <= max(20, wrote / 100):
        return False
    print("too many to be keys: the rule in private() takes ordinary lines for keys")
    return True


def torn(root):
    """How many lines of this machine's files no program can read."""
    return sum(row_of(line) is None for store in STORES for line in whole_lines(path_of(root, store)))


def compare(root, profile=None):
    """({kind: [same, differ, only here, only in the database, kept here because of a key]}, {id: "same" or "differs"}) of the open rows, as a
    program here sees them and as they follow from the database alone. This machine's archived lines count here too: they are in the database, and
    one that names a whole pull request (`#12`) also ends or hands over the row of another machine. The record moves while it is read: a line of
    the work rows that was written since the start and is not sent yet is left out, and what is not the same is looked at again, twice. While a
    folder is switched on the start is that of the switch: its last step sends what came since, and says so when a line
    stays. A line of this machine that neither its files nor its archives hold is a difference then."""
    import decision_ledger as dl
    import obligations
    import tempfile
    profile, name = profile or db.profile_here(root), project(root)
    login, raw = db.login_for(profile, "hook"), {store: [] for store in STORES}
    trial = trying(root).exists()
    since = trying(root).stat().st_mtime - LATE_S if trial else float("inf")
    archived = {line for pack in packs(root, "obligations") for line in packed(pack)} if trial else set()
    old_ones = {line for line in _both(root, "obligations")[0] if written(line) < since}

    def seen():
        got = raw["obligations"]
        sent, last = {row["line"] for row in got}, got[-1]["n"] if got else FIRST
        mine = [line for line in _both(root, "obligations")[0] if line in sent or line in old_ones or private(line, profile)]
        rows = [row for row in held(root, "obligations") if row[1] <= last and (row[0] or not trial or row[2] in archived)]
        return obligations.state_of(obligations.placed([(m, row) for m, line in merged(root, mine, rows) if (row := row_of(line))]), kept_reports(root))[0]

    def orders(folder):
        return {d["id"]: (d.get("kind") or "order", d) for d in dl.replay(Path(folder), source_root=Path(root)).values() if d["status"] in ("pending", "queued", "active")}

    def work(items):
        return {i: (r.get("source") or "handoff", r) for i, r in items.items() if r["state"] in ("open", "blocked")}
    for again in range(3):
        if again:
            time.sleep(GATHER_S * 3)
        table, each = {}, {}
        for store in STORES:
            raw[store] += after(profile, login, name, store, raw[store][-1]["n"]) if raw[store] else whole(profile, login, name, store)
        fetch(root)
        there = {store: seen_from_here(raw[store]) for store in STORES}
        with tempfile.TemporaryDirectory() as folder:
            path_of(folder, "decisions").parent.mkdir()
            path_of(folder, "decisions").write_text("".join(line + "\n" for machine, _, line in there["decisions"] if not machine), encoding="utf-8")
            sides = [(orders(root), orders(folder)),
                     (work(seen()), work(obligations.state_of(obligations.placed([(m, json.loads(line)) for m, _, line in there["obligations"]]))[0]))]
        stays = {row.get("id") for store in STORES for line in whole_lines(path_of(root, store)) if private(line, profile) and (row := row_of(line))}
        for here, far in sides:
            for ident in here.keys() | far.keys():
                kind = (here.get(ident) or far[ident])[0]
                same = json.dumps(here.get(ident), sort_keys=True, default=str) == json.dumps(far.get(ident), sort_keys=True, default=str)
                at = 0 if same else 4 if ident in stays else 1 if ident in here and ident in far else 2 if ident in here else 3
                table.setdefault(kind if re.fullmatch(r"[a-z]+(?:-[a-z]+)*", kind) else "other", [0] * 5)[at] += 1  # some labels are free text
                each[ident] = ("same", "differs", "only here", "only in the database", "kept here")[at]
        if not any(sum(row[1:4]) for row in table.values()):
            break
    return table, each


def same(root):
    """What `compare` finds tonight, as counts: which rows differ stands in the folder's own terminal, never in this log."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = main(["compare", root])
    if held_back := re.search(r"held back: (\d+)", out.getvalue()):
        return ("the same on both sides" if not code else "DIFFERS: record_sync.py compare") + f", {held_back[1]} rows held back"
    return "the same on both sides" if not code else "DIFFERS: record_sync.py compare" if "rows compared by id" in out.getvalue() else "NOT COMPARED"


def nightly():
    """Each shared folder sends what waits and is compared with the database, for the nightly log."""
    import merge_record
    said = []
    for root in shared():
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["run", root]) or main(["check", root])
        waits = "nothing waits here" if not code else "NOT SENT: " + " ".join(out.getvalue().split())[-200:]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as late:
            merge_record.send_folder(root)
        said.append(f"{Path(root).name} {waits}" + ("" if code else ", " + same(root)) + (", " + " ".join(late.getvalue().split())[:300] if late.getvalue() else ""))
    return "; ".join(said) or "no folder is shared"


@db.one_line()
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "load", "check", "compare", "on", "off", "clear"))
    parser.add_argument("root")
    parser.add_argument("--poked", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    import orchestrator_log
    try:
        if args.command == "off":
            why = switch_off(args.root) if is_shared(args.root) else ""
            print("off: this folder works from its own files. They hold what this machine wrote; what other machines added or closed is not in them"
                  + (f". The database gave no answer, so they are as of the last reading: {why}" if why else ""))
            return 0
        if args.command == "on":
            return switch_on(args.root)
        if args.command == "clear":
            print("cleared: {} old files, {} lines found in the database, {} lines that never leave this machine put aside".format(*clear(args.root)))
            return 0
        if args.command == "load":
            why = fetch(args.root)
            if why:
                raise db.Away(why)
            print("; ".join(f"{store}: {len(cached(buffer_file(*known(args.root), store)))} lines read" for store in STORES))
            return 0
        if args.poked:
            with one_waits(args.root) as mine:
                if mine:
                    run(args.root, started=mine)
            return 0
        if args.command == "run" and main_of(args.root) and not is_shared(args.root):  # a worktree: its folder's run, and what is left of it
            left = left_in(args.root)
            print(f"worktree: {left} lines wait to be sent")
            return 1 if left else 0
        if args.command == "run":
            print("; ".join(f"{store}: {n} sent" for store, n in run(args.root).items()) or "off: nothing was sent")
            return 0
        if args.command == "compare":
            table, each = compare(args.root)
            wrong = sorted(ident for ident, said in each.items() if said not in ("same", "kept here"))  # first, or nobody sees which they are
            if wrong:
                print("not the same: " + ", ".join(wrong[:40]))
            for kind, (same, differ, here, there, stay) in sorted(table.items()):
                print(f"{kind}: {same} the same, {differ} differ, {here} only here, {there} only in the database" + (f", {stay} not the same because a line of theirs stays here" if stay else ""))
            for ident in wrong[:40] + random.sample(sorted(each.keys() - set(wrong)), min(10, len(each) - len(wrong))):
                print(f"  {ident}: {each[ident]}")
            off, back = sum(sum(row[1:4]) for row in table.values()), sorted(i for i, said in each.items() if said == "kept here")
            if back:  # said aloud: until 28 Dec 2026 they stood under "the same", and another machine read 8 rows on hold as free
                print(f"held back: {len(back)} open rows look different on other machines, a line of theirs looks like a key or names another profile's work: " + ", ".join(back[:40]))
            if is_shared(args.root) and not trying(args.root).exists():  # off, or on trial: a difference there switches nothing on
                orchestrator_log.signal("config-db-compare", profile=known(args.root)[0], off=off, held=len(back))
            print(f"{len(each)} open rows compared by id: " + (f"{off} are not the same" if off else "the same on both sides" if not back else f"the same on both sides but for {len(back)} held back"))
            return 1 if off else 0
        left, much = waiting(args.root), too_many_stay(args.root)
        if is_shared(args.root) and (late := len(grown(args.root)[1])):
            left["worktrees"] = late
        print("; ".join(f"{store}: {n} wait to be sent" for store, n in left.items()))
        if is_shared(args.root):  # a folder that is off has nothing to send, and its lines counted as a fault of the switch
            orchestrator_log.signal("record-sync-check", off=sum(left.values()))
        return 1 if much or any(left.values()) else 0
    except (db.Away, db.Refused, db.Wrong, ValueError, KeyError, OSError) as why:
        print(f"record-sync: {type(why).__name__}: {str(why)[:300]}", file=sys.stderr)
        return db.AWAY if isinstance(why, db.Away) else 1


if __name__ == "__main__":
    sys.exit(main())
