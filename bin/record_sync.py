#!/usr/bin/env python3
"""Every line of a project's record files, from every machine, stands in its profile's config database: that is the record. What lies on a
machine is its cache: the two files in `.context` with its own lines, and beside this module's notes one file for each with the lines of
the other machines. So reading works while the database is away, and a lost file comes back from there.

Every program reads through load() (all machines, in the order written) or lines() (this machine alone), and writes through save().
load() asks the database for the others' new lines at most every 5 s, in the background: a call takes about 0.3 s, too long for each
message of the human. An agent's own command waits for the answer, at most 1 s (WAIT), and so does every reader when the last answer is
over 5 minutes old. So a hook reads lines that are at most 5 minutes old, mostly seconds. A database that is away costs nobody a wait:
the cache answers, and old() says since when it is old, on stderr and in the notes of the next prompt.

  record_sync.py run <project folder>     send new lines; a lost file, or lines cut out of it, come back in the order they were written
  record_sync.py load <project folder>    fetch the new lines of the other machines now
  record_sync.py check <project folder>   exit 0 when every line here is in the database and none of this machine's is missing here, else 1
  record_sync.py compare <project folder>  every open row, by kind and id, as programs here see it and as it follows from the database alone;
                                          ten at random by name; exit 0 when all are the same
  record_sync.py on <project folder>      share this folder: it sends, fetches and compares, and stays on only when all open rows are the same
  record_sync.py off <project folder>     this machine works from its own files again: they hold every line it wrote, not what others closed
  record_sync.py restore <project folder> <empty folder>   write both files as the database has them into another folder

Into its two files a machine gets back only its own lines: a row names its owner by terminal (`t17`), and that is somebody else on another
machine. load() names the machine of every other line, and bin/obligations.py placed() reads its owner as `t17@<machine>`. CONFIG_DB_MACHINE=<name> restores the files of another machine. This machine keeps the
name it had at its first run (`machine` beside pg_service.conf), so a new host name loses nothing.

On for the folders named in `shared` beside pg_service.conf, one a line; without it nothing here runs. A program that adds a line calls
`poke(folder)`: one run in the background, never a wait. A line is sent and kept exactly as written, its signature included, so an
order of the human counts only on the machine that heard him, as before. A line that holds a password or key, or names the work of another
profile (boundaries.names_other), stays here, and one that is cut out of the file for that reason does not come back. Any other line that is
deleted here by hand comes back; the record is closed by a new line, never by a deletion.
Guide: references/config-database.md. It prints counts, never a line.
"""
# mainstream: transactional outbox with a gapless position per stream, https://event-driven.io/en/ordering_in_postgres_outbox/
import argparse
import contextlib
import datetime as dt
import fcntl
import gzip
import functools
import hashlib
import io
import json
import os
from pathlib import Path
import random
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
FRESH_S, AWAY_S, OLD_S, WAIT_S, LATE_S = 5, 60, 300, 1.0, 60
WAIT = False  # True in a command an agent typed: it waits for the one call. A hook, a guard and every other program does not.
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
    """Start one run for this folder apart from the caller, when it is shared. Never raises, never waits."""
    try:
        if os.environ.get("AGENT_DELEGATED_WORKER") == "1" and command == "run" or str(Path(root).resolve()) not in shared():
            return False
        subprocess.Popen(["nice", "-n", "10", sys.executable, str(Path(__file__).resolve()), command, str(root), "--poked"], stdin=subprocess.DEVNULL,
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


def without_ours(value, field="", above=""):
    """A row without the digests that our own programs put into known fields."""
    if isinstance(value, dict):
        return {k: without_ours(v, k, field) for k, v in value.items()}
    if isinstance(value, list):
        return [without_ours(v, field, above) for v in value]
    known = field in OURS or above in ("versions", "waiting") or (above, field) == ("source_message", "key")
    return "digest" if known and isinstance(value, str) and DIGEST.fullmatch(value) else value


def private(line, profile=None):
    """True for a line that stays on this machine: it holds a password or key, or names another profile's work."""
    import decision_ledger
    if profile and boundaries.names_other(line, profile):
        return True
    if DIGEST.search(line):
        with contextlib.suppress(ValueError):
            line = json.dumps(without_ours(json.loads(line)), ensure_ascii=False)
    return bool(TOLD.search(line)) or decision_ledger.sensitive(WORD.sub("word", COMMIT.sub("commit", line)))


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


def missing(root, store, places):
    """The ids of this machine's lines that are neither in the file nor in the archive the compaction moves old lines to."""
    gone = places.keys() - {made(line) for line in whole_lines(path_of(root, store))}
    for pack in packs(root, store) if gone else ():
        gone -= set(map(made, packed(pack)))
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


def lines(root, store, offset=0, errors="replace"):
    """The lines of this machine alone, as written; a letter that was cut in half spoils its own line only. Raises OSError when there is no file."""
    with path_of(root, store).open("rb") as stream:
        stream.seek(offset)
        return [x for x in stream.read().decode("utf-8", errors).split("\n") if x.strip()]


def load(root, store, others=None, strict=True):
    """[(machine, row)] of every machine in the order they were written; the machine is "" for a line of this one. A line in this machine's
    file that cannot be read raises ValueError, or is skipped without `strict`; one of another machine is always skipped. A project without any
    line raises FileNotFoundError. `others` replaces the cache of the others."""
    others = from_others(root, store) if others is None else others
    try:
        mine = lines(root, store)
    except FileNotFoundError:
        if not others:
            raise
        mine = []
    if not strict:
        mine = [line for line in mine if row_of(line)]
    if not others:
        return [("", json.loads(line)) for line in mine]
    here, out = set(mine), []
    high = {}
    theirs = [(placed_at(high, m, stamp(row)), m, row) for m, _, line in others if line not in here and (row := row_of(line))][::-1]
    for row in map(json.loads, mine):  # each side keeps its own order, and both count a line as in_order() does
        at = placed_at(high, "", stamp(row)) if theirs else 0
        while theirs and theirs[-1][0] < at:
            out.append(theirs.pop()[1:])
        out.append(("", row))
    return out + [x[1:] for x in theirs[::-1]]


def from_others(root, store):
    """[(machine, place in the database, line)] of the other machines, from the cache; [] for a folder that is not shared."""
    if str(Path(root).resolve()) not in shared():
        return []
    fresh(root)
    rows = held(root, store)
    if (why := old(root)) and str(root) not in _said:
        _said.add(str(root))
        print("record-sync: " + why, file=sys.stderr)
    return rows


def held(root, store):
    """The cache, when it holds as many lines as were put into it. Else it is forgotten: old() says so, and the next call loads all of it."""
    try:
        profile, name = known(str(root))
        path = others_file(profile, name, store)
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


def others_file(profile, name, store):
    return notes(profile, name).with_suffix(f".others-{store}")


def cached(path):
    return [(m, int(n), line) for m, n, line in (x.split("\t", 2) for x in whole_lines(path))]


def placed_at(high, machine, at):
    """The time a line counts with: seconds older than the one before it from the same machine, it counts with that one's time."""
    last = high.get(machine, float("-inf"))
    at = last if 0 < last - at < LATE_S else at
    high[machine] = max(last, at)
    return at


def in_order(rows):
    """[(machine, place, line)] in the order written. A program that takes its time once, at its start, writes a line seconds older than the
    one before it: there the place counts, as a later line of an item wins. A line that went out much later goes back to its time."""
    out, high = [], {}
    for row in sorted(rows, key=lambda row: row[1]):
        out.append((placed_at(high, row[0], written(row[2])), row))
    return [row for _, row in sorted(out, key=lambda pair: pair[0])]


def told(profile, name):
    """What the last call left: `ok` when it was answered, `why` when the last one was not, and for each file the last line it saw."""
    try:
        return json.loads(notes(profile, name).with_suffix(".load").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def fresh(root):
    """Sees to it that the others' lines are here: nothing when somebody asked within 5 s (60 s while it is away), else one call. Never raises, never waits over 1 s."""
    try:
        if str(Path(root).resolve()) not in shared():
            return
        profile, name = known(str(root))
        asked, seen = notes(profile, name).with_suffix(".asked"), told(profile, name)
        with contextlib.suppress(FileNotFoundError):
            if abs(time.time() - asked.stat().st_mtime) < (AWAY_S if seen.get("why") else FRESH_S):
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
    return (stuck and stuck + "; ") + f"the lines of the other machines {since}: " + (f"the config database gave no answer ({' '.join(why.split())[:160]})" if why else "they are being fetched")


def fetch(root, limit_s=None):
    """Brings the others' new lines into the cache. "" when all are here, "more" when the one call that `limit_s` allows was not enough, else
    why the database gave no answer; the cache then stays as it is."""
    profile, name = known(str(root))
    notes(profile, name).with_suffix(".asked").touch()
    try:
        login = db.login_for(profile, "hook")
        while _next(root, profile, login, name, limit_s):
            if limit_s:
                return "more"
        return ""
    except (db.Away, db.Refused, db.Wrong, ValueError, KeyError, TypeError) as why:
        with _cache_lock(profile, name) as seen:
            seen["why"] = f"{type(why).__name__}: {str(why)[:300]}"
        return seen["why"]


@contextlib.contextmanager
def _cache_lock(profile, name):
    """The notes of the cache, to change; they are written when the block ends. No network in here."""
    place = notes(profile, name)
    with open(place.with_suffix(".load-lock"), "a") as turn:
        fcntl.flock(turn, fcntl.LOCK_EX)
        seen = told(profile, name)
        yield seen
        atomic_file.write_text(place.with_suffix(".load"), json.dumps(seen), mode=0o600)


def _next(root, profile, login, name, limit_s):
    """One call for both files. True while more waits."""
    was, here, part = told(profile, name), db.literal(me()), []
    for store in STORES:
        mine, n = f"r.project = {db.literal(name)} and r.store = {db.literal(store)}", int((was.get(store) or {}).get("n", 0))
        part.append(f"""{db.literal(store)}, json_build_object(
          'last', (select r.id from config.record r where {mine} and r.n = {n}),
          'top', (select json_build_object('n', r.n, 'id', r.id) from config.record r where {mine} order by r.n desc limit 1),
          'rows', (select coalesce(json_agg(x), '[]') from (select r.n, r.id, r.machine, r.line from config.record r
                   where {mine} and r.n > {n} and r.machine <> {here} order by r.n limit {PAGE}) x))""")
    got, more = db.query(profile, login, f"select json_build_object({', '.join(part)});", limit_s or db.ANSWER_S), False
    whole = {}
    for store in STORES:
        # Never loaded, or the database went back to a backup: what is here is not a part of what is there.
        if store not in was or "held" not in was[store] or got[store]["last"] != was[store]["id"]:
            if limit_s:
                with _cache_lock(profile, name) as seen:
                    seen.pop(store, None)
                return True
            whole[store] = list(after(profile, login, name, store, 0))
    with _cache_lock(profile, name) as seen:
        for store in STORES:
            path, rows, top = others_file(profile, name, store), got[store]["rows"], got[store]["top"] or dict(n=0, id=None)
            if store in whole:
                lines_, top = _first(root, store, whole[store]), whole[store][-1] if whole[store] else dict(n=0, id=None)
            elif seen.get(store) != was[store]:
                continue  # another call was faster, and has these lines
            else:
                full = len(rows) == PAGE
                more, top, lines_ = more or full, rows[-1] if full else top, cached(path) + [(r["machine"], r["n"], r["line"]) for r in rows] if rows else None
            count = (was.get(store) or {}).get("held", 0) if lines_ is None else write_cache(path, lines_)
            seen[store] = dict(n=top["n"], id=top["id"], held=count)
        seen.update(ok=time.time(), why="")
    return more


def _first(root, store, rows):
    """The others' lines of a whole record, without what the retention of this machine would have archived by now. What is about a row that
    still stands in this machine's own file stays: a close of it that was left out would open that row again."""
    rows = seen_from_here(rows)
    if store == "obligations" and any(row[0] for row in rows):
        import state_retention
        stays = {id(row) for row in state_retention.obligations_kept(rows)}
        mine = [row for row in map(row_of, whole_lines(path_of(root, store))) if row]
        here = {str(row["id"]) for row in mine if row.get("id")} | {f"#{row['pr']}" for row in mine if row.get("pr")}  # a close may name the PR
        rows = [row for row in rows if id(row) in stays or str(row_of(row[2]).get("id")) in here]
    return [row for row in rows if row[0]]


def seen_from_here(rows):
    """Every line that can be read, as this machine sees it."""
    here = me()
    return in_order([("" if row["machine"] == here else row["machine"], row["n"], row["line"]) for row in rows if row_of(row["line"])])


@contextlib.contextmanager
def others_held(root, store="obligations"):
    """The others' lines, as cached() has them, while nobody else changes them; what the caller leaves in the list stays. [] for a folder that is not shared."""
    if str(Path(root).resolve()) not in shared():
        yield []
        return
    profile, name = known(str(root))
    with _cache_lock(profile, name) as seen:
        path = others_file(profile, name, store)
        rows = cached(path)
        was = list(rows)
        yield rows
        if rows != was:
            count = write_cache(path, rows)
            if (seen.get(store) or {}).get("held") == len(was):
                seen[store]["held"] = count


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


def run(root, profile=None, started=lambda: None):
    """{store: (sent, fetched)}. One run at a time for each project; a second caller waits for its turn, so its own line goes too.
    It compares every line of the file with this machine's list of what the database holds, so nothing depends on how the file was changed.
    A damaged list, or a database that was set back to an older backup, has the list made again from there. A fault of one record file never
    stops the other; it is raised at the end, and old() tells it until a run goes through."""
    marks = []
    try:
        out = _run(root, profile, started, marks)
    except (db.Away, db.Refused, db.Wrong, ValueError, KeyError, OSError) as why:
        for mark in marks:
            with contextlib.suppress(OSError, ValueError):
                since = json.loads(mark.read_text(encoding="utf-8"))["since"] if mark.exists() else time.time()
                atomic_file.write_text(mark, json.dumps(dict(since=since, why=f"{type(why).__name__}: {why}"[:400])), mode=0o600)
        raise
    for mark in marks:
        mark.unlink(missing_ok=True)
    return out


def _run(root, profile, started, marks):
    profile, name, out, faults = profile or db.profile_here(root), project(root), {}, []
    place = notes(profile, name)
    marks.append(place.with_suffix(".fault"))
    hook, here = db.login_for(profile, "hook"), str(Path(root).resolve())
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
            except (ValueError, db.Refused) as why:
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
        seen[store] = dict(told, n=n, last=last, held=len(places))
    if places is not None and n:  # the last row this machine saw must still stand there
        same = ask(profile, hook, f"config.record_after({db.literal(name)}, {db.literal(store)}, {n - 1}, 1)")
        places = places if same and (same[0]["n"], same[0]["id"]) == (n, last) else None
    if places is None:  # the list is new here, was lost with the disk or damaged, or the database went back to a backup
        places, n, last = {}, 0, None
        told.pop("packs", None)
        listed.unlink(missing_ok=True)
        learn()
    with lock_of(root, store):
        lines = whole_lines(path_of(root, store))
        marks = {pack: [pack.stat().st_size, pack.stat().st_mtime_ns] for pack in packs(root, store)}
    # The compaction does not ask whether a line went out, so an archive that is new here or has grown is looked through as well.
    # Its lines go first: they are the older ones, and in_order() reads the order of sending. One with a held-back line is looked at each
    # time, as the rule of private() may change.
    read, fault, older = {}, "", []
    for pack, mark in marks.items():
        if (told.get("packs") or {}).get(f"{pack.parent.name}/{pack.name}") != mark:
            try:
                old_lines = packed(pack)
            except ValueError as why:
                fault = str(why)
                continue
            older += old_lines
            if any(private(line, profile) for line in old_lines):
                continue
        read[f"{pack.parent.name}/{pack.name}"] = mark
    lines = [line for line in dict.fromkeys(older + lines) if made(line) not in places and row_of(line) and not private(line, profile)]

    def add(some):
        rows = json.dumps([dict(id=made(line), line=line) for line in some], ensure_ascii=False)
        return db.query(profile, hook, f"select to_json(config.record_add({db.literal(name)}, {db.literal(store)}, {db.literal(machine)}, {db.literal(rows)}::jsonb));")
    for at in range(0, len(lines), BATCH):
        try:
            sent += add(lines[at:at + BATCH])
        except db.Refused as why:  # one line the database does not take never holds the others back
            no, row = 0, 0
            for line in lines[at:at + BATCH]:
                try:
                    sent += add([line])
                    row = 0
                except db.Refused:
                    no, row = no + 1, row + 1
                    if row == 20:  # not these lines but the login or the database itself
                        raise
            fault = f"{no} lines of {store} were refused: {why}"
    if not fault:
        told["packs"] = read
    learn()
    with lock_of(root, store):
        lost = missing(root, store, places)
    if lost - got.keys():
        got = {row["id"]: row["line"] for row in after(profile, hook, name, store, min(places[k] for k in lost) - 1) if row["id"] in lost}
    if lost:
        with lock_of(root, store):  # looked at once more: a writer or the compaction may have been here meanwhile
            back = {k: got[k] for k in missing(root, store, places) & lost if k in got and not private(got[k], profile)}
            if back:
                bring_back(root, store, back, places)
        if back:  # the cache was made without these lines, and may lack what closed them
            with _cache_lock(profile, name) as cache:
                cache.pop(store, None)
                cache.pop("ok", None)
    if fault:
        raise ValueError(fault)
    return sent, len(back)


def check(root, profile=None):
    """{store: (lines on both sides, only here, this machine's only there)}. A line that the compaction archived counts as here: one that never
    went out is `only here`; one that was torn while it was written is in neither count (torn())."""
    profile, name, out = profile or db.profile_here(root), project(root), {}
    login = db.login_for(profile, "hook")
    for store in STORES:
        here = {made(line) for line in whole_lines(path_of(root, store)) if row_of(line) and not private(line, profile)}
        there = {row["id"]: row for row in after(profile, login, name, store, 0)}
        late = missing(root, store, {k: row["n"] for k, row in there.items() if row["machine"] == me() and not private(row["line"], profile)})
        away = {made(line) for pack in packs(root, store) for line in packed(pack) if row_of(line) and not private(line, profile)} - there.keys() - here
        out[store] = (len(here & there.keys()), len(here - there.keys()) + len(away), len(late))
    return out


def torn(root):
    """How many lines of this machine no program can read, in the files and in their archives."""
    return sum(row_of(line) is None for store in STORES for line in [*whole_lines(path_of(root, store)), *(x for pack in packs(root, store) for x in packed(pack))])


def compare(root, profile=None):
    """({kind: [same, differ, only here, only in the database, kept here because of a key]}, {id: "same" or "differs"}) of the open rows, as a
    program here sees them and as they follow from the database alone. The record moves while it is read, so what is not the same is looked at
    again, twice."""
    import decision_ledger as dl
    import obligations
    import tempfile
    profile, name = profile or db.profile_here(root), project(root)
    login, raw = db.login_for(profile, "hook"), {store: [] for store in STORES}

    def orders(folder):
        return {d["id"]: (d.get("kind") or "order", d) for d in dl.replay(Path(folder), source_root=Path(root)).values() if d["status"] in ("pending", "queued", "active")}

    def work(items):
        return {i: (r.get("source") or "handoff", r) for i, r in items.items() if r["state"] in ("open", "blocked")}
    for again in range(3):
        if again:
            time.sleep(GATHER_S * 3)
        table, each = {}, {}
        for store in STORES:
            raw[store] += after(profile, login, name, store, raw[store][-1]["n"] if raw[store] else 0)
        fetch(root)
        there = {store: seen_from_here(raw[store]) for store in STORES}
        with tempfile.TemporaryDirectory() as folder:
            path_of(folder, "decisions").parent.mkdir()
            path_of(folder, "decisions").write_text("".join(line + "\n" for machine, _, line in there["decisions"] if not machine), encoding="utf-8")
            sides = [(orders(root), orders(folder)),
                     (work(obligations.store_state(root)[0]), work(obligations.state_of(obligations.placed([(m, json.loads(line)) for m, _, line in there["obligations"]]))[0]))]
        stays = {row.get("id") for store in STORES for line in whole_lines(path_of(root, store)) if private(line, profile) and (row := row_of(line))}
        for here, far in sides:
            for ident in here.keys() | far.keys():
                kind = (here.get(ident) or far[ident])[0]
                same = json.dumps(here.get(ident), sort_keys=True, default=str) == json.dumps(far.get(ident), sort_keys=True, default=str)
                at = 0 if same else 4 if ident in stays else 1 if ident in here and ident in far else 2 if ident in here else 3
                table.setdefault(kind if re.fullmatch(r"[a-z]+(?:-[a-z]+)*", kind) else "other", [0] * 5)[at] += 1  # some labels are free text
                each[ident] = "same" if same else "differs"
        if not any(sum(row[1:4]) for row in table.values()):
            break
    return table, each


def restore(root, folder, profile=None):
    profile, name = profile or db.profile_here(root), project(root)
    login, out = db.login_for(profile, "hook"), {}
    for store in STORES:
        path = path_of(folder, store)
        if path.exists():
            raise ValueError(f"{path} is there already: name an empty folder")
        lines = [line for machine, _, line in seen_from_here(after(profile, login, name, store, 0)) if not machine]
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
            code = main(["run", root]) or main(["check", root]) or main(["compare", root])
        said.append(f"{Path(root).name} " + ("the same as the database" if not code else "DIFFERS: " + " ".join(out.getvalue().split())[-200:]))
    return "; ".join(said) or "no folder is shared"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "load", "check", "compare", "restore", "on", "off"))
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
        if args.command == "off":
            share(args.root, False)
            print("off: this folder works from its own files. They hold every line this machine wrote; what other machines added or closed is not in them")
            return 0
        if args.command == "on":
            with _cache_lock(*known(args.root)) as seen:  # what was here before the folder was off is not trusted
                for store in STORES:
                    seen.pop(store, None)
                    others_file(*known(args.root), store).unlink(missing_ok=True)
            share(args.root, True)
            code = 1
            try:
                code = main(["run", args.root]) or main(["load", args.root]) or main(["compare", args.root]) or main(["check", args.root])
            finally:
                if code:
                    share(args.root, False)
                    print("off again: this folder works from its own files, as before", file=sys.stderr)
            return code
        if args.command == "load":
            why = fetch(args.root)
            if why:
                raise db.Away(why)
            print("; ".join(f"{store}: {len(cached(others_file(*known(args.root), store)))} lines of other machines here" for store in STORES))
            return 0
        if args.poked:
            with one_waits(args.root) as mine:
                if mine:
                    run(args.root, started=mine)
                    fetch(args.root)
            return 0
        if args.command == "run":
            print("; ".join(f"{store}: {a} sent, {b} fetched" for store, (a, b) in run(args.root).items()))
            return 0
        if args.command == "compare":
            table, each = compare(args.root)
            for kind, (same, differ, here, there, stay) in sorted(table.items()):
                print(f"{kind}: {same} the same, {differ} differ, {here} only here, {there} only in the database" + (f", {stay} kept here because of a key" if stay else ""))
            for ident in random.sample(sorted(each), min(10, len(each))):
                print(f"  {ident}: {each[ident]}")
            off = sum(sum(row[1:4]) for row in table.values())
            print(f"{len(each)} open rows compared by id: " + (f"{off} are not the same" if off else "the same on both sides"))
            return 1 if off else 0
        got = check(args.root)
        print("; ".join(f"{store}: {a} on both sides, {b} only here, {c} only there" for store, (a, b, c) in got.items()))
        off, stay = sum(b + c for _, b, c in got.values()), kept(args.root)
        whole = sum(a + b for a, b, _ in got.values()) + sum(stay.values())
        if broken := torn(args.root):
            print(f"{broken} lines were cut off while they were written: no program can read them, and they stay here")
        if named := of_others(args.root):
            print(f"kept here, they name the work of another profile: {named}")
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
