#!/usr/bin/env python3
"""State that changes in place stands in the config database, one row for each item: the work queue, promised results, the lists of the
human's asks, and notes (plans, return points, reports). An item belongs to one machine, which works on it in its file; this
program writes each change through to the database and takes over what another machine changed there.

  item_sync.py sort                          how many items belong to which profile and how many are not clear; writes and sends nothing
  item_sync.py on <profile>                  count, send, fetch and check; it stays on only when both sides are the same
  item_sync.py check <profile>               exit 0 when every item of this machine is the same in the database, else 1; counts only
  item_sync.py off <profile>                 this machine works from its files alone again; they hold every item, so nothing is brought back
  item_sync.py run <profile>                 one pass both ways
  item_sync.py show <profile> <store>        the items of every machine: id, machine, key, state
  item_sync.py change <profile> <id> field=value ...   change an item of any machine; its machine takes the change at its next pass

Which profile: boundaries.side() reads the folder and the names in an item. One that names the work of two profiles, or has no clear side, stays
in its file and is counted; so does one with a password or key. Every other profile's items are only counted, never printed.
Two changes of one item: a write names the revision it read. One that is late gets the newer row back and is merged field by field. Where
both sides changed the same field, the machine that works on the item wins; the other version stays in `item_was` for 30 days, a promise's not.
An item that left its file is marked as gone, never deleted. A file that is missing, empty or cannot be read says nothing about its items,
and a file that lost over half of more than 20 items at once stops the pass: both change nothing in the database.
On for the profiles named in `items` beside pg_service.conf, one a line; without it nothing here runs.
Guide: references/config-database.md.
"""
import argparse
import contextlib
import fcntl
import functools
import hashlib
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
import host_platform  # noqa: E402
import orchestrator_log  # noqa: E402
import record_sync as records  # noqa: E402

SPACE = uuid.UUID("0b0f1f1e-2c5e-4f0c-9a55-3f0a5d1c7e90")
STORES = ("queue", "promise", "asklist", "note")
BATCH, BATCH_BYTES, PAGE, NOTE_BYTES, TRIES = 200, 1_000_000, 500, 2_000_000, 4
FOLDERS = ("cwd", "project_root", "root")
# Digests the queue makes itself, no keys: left out of the key test only in their own field and only in their own form, the rest is tested.
DIGEST = re.compile(r'("(?:source_generation|project_key|event_project|source_id)": ")[0-9a-f]{64}(?=["/])')


class Stop(ValueError):
    pass


# ------------------------------------------------------------------ the files of this machine: read(), and change() under the lock their writers take
def _json(path, empty):
    """What the file holds. None when there is no file: nothing is known then, which is not the same as empty."""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(value, type(empty)):
        raise Stop(f"{path} does not hold what it should")
    return value


class Queue:
    def path(self):
        import machine_allocator
        return machine_allocator.parked_path()

    def sources(self):
        return [self.path()]

    def read(self):
        rows = _json(self.path(), [])
        return None if rows is None else {str(row["label"]): row for row in rows if row.get("label")}

    @contextlib.contextmanager
    def change(self):
        import work_queue
        with work_queue.queue_lock():
            rows = self.read()
            was = json.dumps(rows, sort_keys=True)
            yield rows
            if rows is not None and json.dumps(rows, sort_keys=True) != was:
                nameless = [row for row in _json(self.path(), []) if not row.get("label")]
                atomic_file.write_text(self.path(), json.dumps(nameless + list(rows.values())), mode=0o600)

    def folder(self, key, body):
        return next((body[f] for f in FOLDERS if body.get(f)), "")


class Promise:
    def path(self):
        import outcome_verification
        return outcome_verification.state_path()

    def sources(self):
        return [self.path()]

    def read(self):
        return _json(self.path(), {})

    @contextlib.contextmanager
    def change(self):
        path = self.path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:  # the lock of outcome_verification.transaction()
            fcntl.flock(lock, fcntl.LOCK_EX)
            rows = self.read()
            was = json.dumps(rows, sort_keys=True)
            yield rows
            if rows is not None and json.dumps(rows, sort_keys=True) != was:
                atomic_file.write_text(path, json.dumps(rows, indent=1), mode=0o600)

    def folder(self, key, body):
        """Its folder; a result that was promised without one belongs to the folder its chat stood in."""
        root = body.get("root") or "."
        return root if root != "." else chat_folder(str(body.get("session") or ""))


@functools.lru_cache(maxsize=None)
def _chats():
    return {path.stem: path for path in Path.home().glob(".claude*/projects/*/*.jsonl")}


@functools.lru_cache(maxsize=None)
def chat_folder(session):
    """The folder a chat of this machine was started in, or "". Only that one field is read."""
    path = _chats().get(session)
    with contextlib.suppress(OSError, ValueError):
        with path.open(encoding="utf-8", errors="replace") if path else contextlib.nullcontext(()) as lines:
            for _, line in zip(range(60), lines):
                if '"cwd"' in line and (cwd := json.loads(line).get("cwd")):
                    return cwd
    return ""


class AskList:
    """clauses.json, one item for each ask with its proof. asks.json beside it is what the reader of asks remembers of its own answers: two
    levels, sent as `<part>/<key>`, and written back only while no reader is at work, as that one replaces the file whole."""
    def paths(self):
        import ask_audit
        return ask_audit.clause_path(), ask_audit.auditor.STATE / "asks.json", ask_audit.RUNS

    def sources(self):
        return self.paths()[:2]

    def read(self):
        clauses, asks, _ = self.paths()
        rows, memory = _json(clauses, {}), _json(asks, {})
        if rows is None and memory is None:
            return None
        out = {f"clause/{k}": v for k, v in (rows or {}).items()}
        return {**out, **{f"{part}/{k}": {"value": v} for part, some in (memory or {}).items() for k, v in some.items()}}

    @contextlib.contextmanager
    def change(self):
        clauses, asks, runs = self.paths()
        for place in (clauses.parent, runs.parent):
            place.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(clauses.with_suffix(".lock"), "a") as one, open(runs.with_suffix(".lock"), "a") as two:
            fcntl.flock(one, fcntl.LOCK_EX)
            free = True
            try:
                fcntl.flock(two, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                free = False
            self.held = () if free else ("",)
            rows = self.read()
            was = json.dumps(rows, sort_keys=True)
            yield rows
            if rows is None or json.dumps(rows, sort_keys=True) == was:
                return
            atomic_file.write_text(clauses, json.dumps({k.partition("/")[2]: v for k, v in rows.items() if k.startswith("clause/")},
                                                       ensure_ascii=False, indent=1), mode=0o600)
            if free:
                memory = {part: {} for part in _json(asks, {}) or {}}
                for key, body in rows.items():
                    part, _, k = key.partition("/")
                    if part != "clause":
                        memory.setdefault(part, {})[k] = body["value"]
                atomic_file.write_text(asks, json.dumps(memory, ensure_ascii=False), mode=0o600)

    def folder(self, key, body):
        """The table of his wishes is about the config itself; what the reader remembers names the folder of the message it read."""
        value = body.get("value")
        return str(body.get("root") or isinstance(value, dict) and value.get("root") or (ROOT if key.startswith("clause/") else ""))


REPORTS = ("worker-reports", "resume-notes", "briefs")  # under ~/.local/state/agents: what a worker was told, left behind and answered


class Note:
    """Each `.context/*.md` of the shared folders, and each page of REPORTS. A folder's profile says whose database a note goes to
    (`why_not`), so a work note goes to the work database and to no other; a page without a folder goes by what it names, and one that
    names nobody's work stays here. A worker's answer on a server could be read only on that server until 28 Dec 2026."""
    def folders(self):
        return [r for r in records.shared() if boundaries.folder_profile(r) in boundaries.profiles()]

    def sources(self):
        """The folders too: a page that comes or goes changes the time of its folder."""
        places = [*(Path(root) / ".context" for root in records.shared()), *map(self.pages, REPORTS)]
        return [db.files() / "shared", *places, *(path for place in places for path in place.glob("*.md"))]

    def read(self):
        out = {}
        for root in self.folders():
            name = records.project(root)
            for path in sorted((Path(root) / ".context").glob("*.md")):
                if path.is_file() and not path.is_symlink() and path.stat().st_size <= NOTE_BYTES:
                    out[f"{name}/{path.name}"] = {"root": root, "text": path.read_text(encoding="utf-8", errors="replace")}
        for part in REPORTS if out or records.shared() else ():
            for path in sorted(self.pages(part).glob("*.md")):
                if path.is_file() and not path.is_symlink() and path.stat().st_size <= NOTE_BYTES:
                    text = path.read_text(encoding="utf-8", errors="replace")
                    out[f"{part}/{path.name}"] = {"part": part, "text": text, **self.of_a_lead(text)}
        return out or None

    @staticmethod
    def of_a_lead(text):
        """The page of a lead (tab_resume.py) names its folder. That one counts when it belongs to the login the lead runs on; the config lead
        works for the profile that started it, so its page goes by what it names, as each other page does."""
        import tab_resume
        head = tab_resume.head_of(text) if text.startswith("role: ") or text.startswith("moved: ") else {}
        return {"root": head["folder"]} if head.get("folder") and boundaries.folder_profile(head["folder"]) == head.get("profile") else {}

    @staticmethod
    def pages(part):
        return Path.home() / ".local/state/agents" / part

    @contextlib.contextmanager
    def change(self):
        rows = self.read()
        was = {k: v["text"] for k, v in (rows or {}).items()}
        yield rows
        for key, body in (rows or {}).items():
            if was.get(key) != body["text"]:
                path = (self.pages(body["part"]) if body.get("part") in REPORTS else Path(body["root"]) / ".context") / Path(key).name
                atomic_file.write_text(path, body["text"], mode=path.stat().st_mode & 0o777 if path.exists() else 0o600)

    def folder(self, key, body):
        return body.get("root") or ""


ROOT = Path(__file__).resolve().parent.parent
FILES = {"queue": Queue(), "promise": Promise(), "asklist": AskList(), "note": Note()}


# ------------------------------------------------------------------ whose item it is
def placed(body):
    """What a row of the queue was placed with: its git origin and its work|personal side."""
    return str(body.get("project_origin") or ""), str(body.get("boundary") or "")


@functools.lru_cache(maxsize=200_000)
def _side(text, folder, origin="", side_class=""):
    return boundaries.side(text, folder, origin, side_class)


def keyed(body):
    """True for an item with a password or key in it."""
    return records.private(DIGEST.sub(r"\1digest", json.dumps(body, ensure_ascii=False)))


def why_not(store, key, body, profile):
    """"" for an item that goes to this profile's database, else why it stays in its file: `other`, `unclear` or `key`."""
    return _why(json.dumps([key, body], ensure_ascii=False), json.dumps(body), FILES[store].folder(key, body), profile)


@functools.lru_cache(maxsize=200_000)
def _why(text, body, folder, profile):
    row = json.loads(body)
    side = _side(text, folder, *placed(row))
    if side != profile:
        return "other" if side else "unclear"
    return "key" if keyed(row) or "\\u0000" in body else ""


def sort():
    """{store: {profile or `unclear` or `key`: how many}} of this machine's files."""
    out = {}
    for store, file in FILES.items():
        table = out.setdefault(store, {})
        for key, body in (file.read() or {}).items():
            side = _side(json.dumps([key, body], ensure_ascii=False), file.folder(key, body), *placed(body))
            what = "unclear" if not side else "key" if why_not(store, key, body, side) == "key" else side
            table[what] = table.get(what, 0) + 1
    return out


# ------------------------------------------------------------------ on and off, and what the last pass left
def on_for():
    try:
        return [x.strip() for x in (db.files() / "items").read_text(encoding="utf-8").splitlines() if x.strip()]
    except OSError:
        return []


def switch(profile, wanted):
    with open(db.files() / "shared.lock", "a") as turn:
        fcntl.flock(turn, fcntl.LOCK_EX)
        rest = [p for p in on_for() if p != profile] + [profile] * wanted
        atomic_file.write_text(db.files() / "items", "".join(p + "\n" for p in rest), mode=0o600)


def poke(hourly=False):
    """One pass in the background over the profiles that are on. Never raises, never waits. A worker's own writes start none, so the hourly
    check of each machine does: a server had no other start, and what a worker wrote there never left it (28 Dec 2026)."""
    try:
        if os.environ.get("AGENT_DELEGATED_WORKER") == "1" and not hourly:
            return False
        if db.of_a_test():
            return False
        if on := on_for():
            subprocess.Popen(host_platform.apart(["nice", "-n", "10", sys.executable, str(Path(__file__).resolve()), "run", *on, "--poked"]), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return bool(on)
    except (OSError, ValueError):
        return False


def notes(profile, store):
    return db.private(db.waiting_room(profile), "items") / f"{store}.json"


def remembered(profile, store):
    """{n: the last change seen, rows: {id: the row as the database had it}}: what the next change here is compared with, and the copy for an outage."""
    try:
        got = json.loads(notes(profile, store).read_text(encoding="utf-8"))
        return got if isinstance(got.get("rows"), dict) else dict(n=0, rows={})
    except (OSError, ValueError, AttributeError):
        return dict(n=0, rows={})


# ------------------------------------------------------------------ what the last pass left clean
WHOLE_S = 3600  # after an hour a list is read and judged whole again: a row's folder can get another owner without any of these files changing
RULES = [ROOT / "bin" / f"{name}.py" for name in ("item_sync", "record_sync", "boundaries", "decision_ledger", "config_events")]


def stamp(paths):
    """{path: its time, size and place on the disk, null when it is not there}: the same again means nobody wrote it."""
    out = {}
    for path in map(str, paths):
        try:
            at = os.stat(path)
            out[path] = [at.st_mtime_ns, at.st_size, at.st_ino]
        except OSError:
            out[path] = None
    return out


def rules():
    return stamp([*RULES, os.environ.get("AGENT_IDENTITY_FILE") or boundaries.IDENTITY])


def clean(profile, store):
    """What the last pass that had nothing left to do wrote down of this list: {n: how far the database went, files: their stamp, stays: the
    fingerprints of the rows that stay on this machine, whole: when all was judged, rules: the stamp of what judged}. {} when it counts no more.
    31 Dec 2026: 262 passes an hour judged the same 12,000 rows anew, 7 s of processor time each, and most had nothing to do."""
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        got = json.loads(notes(profile, store).with_suffix(".clean").read_text(encoding="utf-8"))
        if 0 <= time.time() - got["whole"] < WHOLE_S and got["rules"] == rules():
            return got
    return {}


# ------------------------------------------------------------------ one pass
def by_revision(have):
    return {f"{i}:{row['rev']}": row["body"] for i, row in (have or {}).items()}


def _page(store, n, known):
    """The question for one page behind n; the body of a row in `known` comes back empty."""
    call = f"config.item_after({db.literal(store)}, {int(n)}, {PAGE})"
    if not known:
        return call
    return (f"(select r.n, r.id, r.home, r.project, r.key, r.rev, r.gone, r.updated_at, case when {db.literal(json.dumps(dict.fromkeys(known, 1)))}::jsonb "
            f"? (r.id || ':' || r.rev) then null else r.body end as body from {call} r order by r.n)")


def after(profile, login, store, n, have=None, first=None):
    """The rows changed behind n, in pages. The body of a row in `have` at the same revision is not sent again but taken from there: what
    this machine wrote or read before costs no second download (29 Dec 2026: one machine read 436 MB a day of its own promised results).
    `first` is the first page when look() brought it already."""
    known = by_revision(have)
    while True:
        rows, first = first if first is not None else records.ask(profile, login, _page(store, n, known)), None
        for row in rows:
            if row["body"] is None:  # never in the table: the body is an object
                row["body"] = known[f"{row['id']}:{row['rev']}"]
        yield from rows
        if len(rows) < PAGE:
            return
        n = rows[-1]["n"]


def same_there(profile, login, rows):
    """Those of `rows` whose body the database holds exactly as given, at the same revision. Postgres compares the values, so a body damaged
    at an unchanged revision is not one of them. The bodies go up in parts and only ids come down: what goes up is no traffic of the plan."""
    out = {}
    for some in parts([dict(id=i, rev=row["rev"], body=row["body"]) for i, row in rows.items()]):
        call = (f"(select i.id from config.item i join jsonb_to_recordset({db.literal(json.dumps(some, ensure_ascii=False))}::jsonb) "
                "as s(id uuid, rev bigint, body jsonb) on i.id = s.id and i.rev = s.rev and i.body = s.body)")
        out.update({row["id"]: rows[row["id"]] for row in records.ask(profile, login, call)})
    return out


def merge(base, mine, theirs):
    """The row with the changes of both sides since `base`; where both changed one field, mine."""
    out = {}
    for field in {**theirs, **mine}:
        changed = (field in mine) != (field in base) or mine.get(field) != base.get(field)
        side = mine if changed else theirs
        if field in side:
            out[field] = side[field]
    return out


def ident(store, home, key):
    return str(uuid.uuid5(SPACE, "\0".join((store, home, key))))


def look(profile, login, stores):
    """{store: (the number of its newest change, the place it was asked behind, the first page of what stands there)}: one question for all, so
    a pass costs one connection, and one more for each list it has something to send of. A row this machine sent itself since that place
    comes without its body; only those are named in the question, not the whole list."""
    asked, parts_ = {}, []
    for store in stores:
        seen = remembered(profile, store)
        n = seen["n"]
        asked[store] = n
        known = by_revision({i: row for i, row in seen["rows"].items() if row.get("n", 0) >= n})
        parts_.append(f"select {db.literal(store)} as store, (select coalesce(max(n), 0) from config.item where store = {db.literal(store)}) as n, "
                      f"(select coalesce(json_agg(x), '[]') from {_page(store, n, known)} x) as rows")
    return {row["store"]: (row["n"], asked[row["store"]], row["rows"]) for row in records.ask(profile, login, f"({' union all '.join(parts_)})")}


LOOKED_S = 20  # as long a pass may go by the last look of bin/config_db_line.py


def numbers(profile, login):
    """{store: how far that list goes in the database}: one small question."""
    named = " union all ".join(f"select {db.literal(s)} as store, (select coalesce(max(n), 0) from config.item where store = {db.literal(s)}) as n" for s in STORES)
    return {row["store"]: row["n"] for row in records.ask(profile, login, f"({named})")}


def look_ahead(profile):
    """The look for all programs here, in few bytes and little memory. A pass that has nothing but its own changes to send need not ask then, and
    one is started when a list went on that this machine did not follow."""
    asked = time.time()
    there, before = numbers(profile, db.login_for(profile, "hook")), last_look(profile).get("n") or {}
    atomic_file.write_text(notes(profile, "looked"), json.dumps({"at": asked, "n": there}), mode=0o600)
    if not all(there[store] == before.get(store) or clean(profile, store).get("n") == there[store] for store in STORES):
        poke(hourly=True)


def last_look(profile):
    with contextlib.suppress(OSError, ValueError):
        return json.loads(notes(profile, "looked").read_text(encoding="utf-8"))
    return {}


@db.one_line()
def run(profile, stores=STORES, as_it_is=False):
    """{store: (sent, taken from others, conflicts)}. One pass at a time; a second caller waits, so its own change goes too. A list that nobody
    wrote since the last pass left it clean, here or in the database, is not read."""
    login, here, faults = db.login_for(profile, "hook"), records.me(), []
    last = last_look(profile)
    there = last["n"] if 0 <= time.time() - last.get("at", 0) < LOOKED_S else numbers(profile, login)
    left = {store: {} if as_it_is else clean(profile, store) for store in stores}
    news = [store for store in stores if left[store].get("n") != there[store]]
    found = {**{store: (there[store], there[store], []) for store in stores}, **(look(profile, login, news) if news else {})}
    out = {store: (0, 0, 0) for store in stores}
    for store in stores:
        if store not in news and stamp(left[store]["files"]) == left[store]["files"]:
            continue
        with open(notes(profile, store).with_suffix(".lock"), "a") as turn:
            fcntl.flock(turn, fcntl.LOCK_EX)
            seen = remembered(profile, store)
            try:
                out[store] = _one(profile, login, here, store, seen, found[store], as_it_is, left[store])
            except (Stop, db.Refused, OSError, ValueError, KeyError) as why:
                faults.append(f"{store}: {type(why).__name__}: {str(why)[:200]}")
    if faults:
        raise Stop("; ".join(faults))
    return out


def _one(profile, login, here, store, seen, found, as_it_is=False, left_clean=None):
    """`seen["sent"]` holds the ids that were on their way: one that is not in the file any more after a lost answer was taken out here."""
    newest, behind, page = found
    rows, sent, taken, clashes = seen["rows"], 0, 0, 0
    clean_now = dict(whole=time.time(), rules=rules(), stays=[]) | (left_clean or {})
    clean_now["files"] = stamp(FILES[store].sources())  # before the first reading: what is written from now on is new to the next pass
    judged, stay = set(clean_now["stays"]), set()

    def stays(key, body):
        """True for a row that stays on this machine. Only that is remembered: a row that may go to the database is judged each time."""
        mark = hashlib.blake2b(json.dumps([key, body]).encode(), digest_size=8).hexdigest()
        if mark in judged or mark in stay or why_not(store, key, body, profile):
            stay.add(mark)
            return True
        return False

    def done(n=None):
        if not held and not unsent:
            atomic_file.write_text(notes(profile, store).with_suffix(".clean"), json.dumps(dict(clean_now, n=n or seen["n"], stays=sorted(stay))), mode=0o600)
        return sent, taken, clashes
    held, unsent, start = set(), set(), seen["n"]

    def keep():  # a row that waits for its file is read again at the next pass
        atomic_file.write_text(notes(profile, store), json.dumps(dict(seen, n=start) if held else seen, ensure_ascii=False), mode=0o600)
    if newest < seen["n"]:  # a database that went back to a backup has no row at that place, or another one: all of it is read again
        newest = records.ask(profile, login, f"(select coalesce(max(n), 0) as n from config.item where store = {db.literal(store)})")[0]["n"]  # asked anew: another pass may have gone on
        if newest < seen["n"]:
            seen.update(n=0, rows={})
            rows, start = seen["rows"], 0
    fresh = {}
    # The page fits when no other pass went on since, and every body it left out is still held here; else it is asked for again.
    known = by_revision(rows)
    first = page if behind == seen["n"] and all(row["body"] is not None or f"{row['id']}:{row['rev']}" in known for row in page) else None
    for row in after(profile, login, store, seen["n"], rows, first) if newest != seen["n"] else ():
        fresh[row["id"]], seen["n"] = row, row["n"]
    def as_sent(row, body):
        return row is not None and not row["gone"] and row["body"] == body
    for turn in range(TRIES):
        wanted = []
        known = {row["key"]: row for row in rows.values() if row["home"] == here}
        now = FILES[store].read()  # judged before the lock: 6.6 s for 305 promises, and a landing waits for that file
        to_send = [key for key, body in (now or {}).items() if not as_sent(known.get(key), body) and not stays(key, body)]
        if now is not None and not fresh and not to_send and all(key in now or row["gone"] for key, row in known.items()):
            return done()  # nobody waits for the lock of a list that has nothing to do
        with FILES[store].change() as mine:
            if mine is None:  # no file: this machine's items don't count as seen, so a new file gets every one back
                ours = any(row["home"] == here and not row["gone"] for row in (*rows.values(), *fresh.values()))
                seen.update(dict(n=0, rows={}, sent=[]) if ours else dict(rows={**rows, **fresh}))
                keep()
                return done(newest)  # a new file changes the stamp, and then all is read
            waits = getattr(FILES[store], "held", ())
            for i, row in fresh.items():
                if waits and row["home"] == here and not row["key"].startswith("clause/") and (rows.get(i) or {}).get("rev") != row["rev"]:
                    # From the first that waits: a row that changed between two pages stands early in `fresh` with a late number.
                    start = min(start, row["n"] - 1) if held else row["n"] - 1
                    held.add(row["key"])
                    continue
                old, rows[i] = rows.get(i), row
                if row["home"] != here:
                    continue
                local = mine.get(row["key"])
                if old is not None and old["rev"] == row["rev"]:
                    continue  # what this machine wrote or read before, now read back: the file is newer (a row put back after it went as gone)
                if old is None and local is None:
                    if not row["gone"] and i not in seen.get("sent", ()):  # lost with the disk, or its notes were
                        mine[row["key"]], taken = row["body"], taken + 1
                elif old is not None and local is None:
                    continue  # it left the file here: the loop below says so
                elif row["gone"] and old is not None and local == old["body"]:
                    del mine[row["key"]]
                    taken += 1
                elif not row["gone"] and local != row["body"]:
                    base = old["body"] if old else {}
                    clashes += any(local.get(f) != base.get(f) != row["body"].get(f) != local.get(f) for f in {**local, **row["body"]})
                    both = merge(base, local, row["body"])
                    if both != local:
                        mine[row["key"]], taken = both, taken + 1
            known = {row["key"]: (i, row) for i, row in rows.items() if row["home"] == here}
            for key, body in mine.items():
                i, row = known.get(key, (ident(store, here, key), None))
                if key in held or as_sent(row, body) or stays(key, body):
                    continue
                if waits and not key.startswith("clause/"):
                    unsent.add(key)
                    continue
                wanted.append(dict(id=i, home=here, project=str(FILES[store].folder(key, body)), key=key, rev=row["rev"] if row else 0, body=body, gone=False))
            left = [(i, row) for key, (i, row) in known.items() if key not in mine and key not in held and not row["gone"]]
            if not as_it_is and len(left) > 20 and len(left) * 2 > sum(not row["gone"] for _, row in known.values()):
                raise Stop(f"{len(left)} items left the file at once: nothing was marked as gone. Look at the file; `off` and `on` again takes it as it is")
            wanted += [dict(id=i, home=here, project=row["project"], key=row["key"], rev=row["rev"], body=row["body"], gone=True) for i, row in left]
        if fresh and not wanted:
            keep()  # with nothing to send no place was kept, and each pass read the same 2,300 rows again: 440 MB an hour (29 Dec 2026)
        fresh = {}
        for some in parts(wanted):
            seen["sent"] = [item["id"] for item in some]
            keep()
            for item, said in put(profile, login, store, some):
                if said["saved"]:
                    sent += 1
                    rows[item["id"]] = dict(item, rev=said["rev"], n=seen["n"])
                else:
                    fresh[item["id"]] = dict(item, rev=said["rev"], home=said["home"], body=said["body"], gone=said["gone"], n=seen["n"])
            seen["sent"] = []
            keep()
        if not fresh:
            if sent and not held:  # its own changes, read back while the connection is open: else the next pass opens one for them
                back = list(after(profile, login, store, seen["n"], rows))
                if back and all(row["home"] == here and (rows.get(row["id"]) or {}).get("rev") == row["rev"] for row in back):
                    rows.update({row["id"]: row for row in back})
                    seen["n"] = back[-1]["n"]
                    keep()
            return done()
    raise Stop(f"{len(fresh)} items changed again and again while they were sent: the next pass goes on")


def parts(items):
    some, size = [], 0
    for item in items:
        length = len(json.dumps(item, ensure_ascii=False).encode())
        if some and (len(some) == BATCH or size + length > BATCH_BYTES):
            yield some
            some, size = [], 0
        some, size = some + [item], size + length
    if some:
        yield some


def put(profile, login, store, items):
    said = db.query(profile, login, f"select config.item_put({db.literal(store)}, {db.literal(json.dumps(items, ensure_ascii=False))}::jsonb);")
    return list(zip(items, said))


# ------------------------------------------------------------------ the commands
def check(profile):
    """{store: (the same, differ, only here, only there, stay here)} of this machine's items. What is not the same is read once more: a
    row that changed between the two readings was counted as a difference (28 Dec 2026)."""
    login, here, out = db.login_for(profile, "hook"), records.me(), {}
    for store in STORES:
        mine, there, stay = _sides(profile, login, here, store)
        odd = {k for k in mine.keys() | there.keys() if mine.get(k) != there.get(k)}
        if odd:
            mine, there, stay = _sides(profile, login, here, store)
            odd &= {k for k in mine.keys() | there.keys() if mine.get(k) != there.get(k)}
        both = mine.keys() & there.keys()
        out[store] = len(both - odd), len(both & odd), len(odd - there.keys()), len(odd - mine.keys()), stay
    return out


def _sides(profile, login, here, store):
    """(what this machine's file holds for the profile, what the database holds of this machine, how many stay in the file)."""
    have = same_there(profile, login, remembered(profile, store)["rows"])  # asked of the database: a nightly proof never compares a copy with a copy
    there = {row["key"]: row["body"] for row in after(profile, login, store, 0, have) if row["home"] == here and not row["gone"]}
    mine, stay = {}, 0
    for key, body in (FILES[store].read() or {}).items():
        if why_not(store, key, body, profile):
            stay += 1
            there.pop(key, None)  # its older version went out before it named somebody else's work
        else:
            mine[key] = body
    return mine, there, stay


def left_behind():
    """{profile: how many rows stand only in files of this machine} where a folder's record of that profile is in the database and its queue,
    promises, lists and notes were never switched on. Two servers stood like that for a day and nothing said so (28 Dec 2026)."""
    names = {boundaries.folder_profile(folder) for folder in records.shared()} - {None, "", *on_for()}
    rows = [(store, key, body) for store in STORES for key, body in (FILES[store].read() or {}).items()] if names else []
    return {name: n for name in sorted(names) if (n := sum(not why_not(store, key, body, name) for store, key, body in rows))}


def change(profile, item, fields):
    login = db.login_for(profile, "hook")
    for _ in range(TRIES):
        found = records.ask(profile, login, f"(select id, store, home, project, key, rev, body, gone from config.item where id = {db.literal(item)}::uuid)")
        if not found:
            raise Stop(f"no item {item}")
        row = found[0]
        body = {**row["body"], **fields}
        if why := why_not(row["store"], row["key"], body, profile) if row["home"] == records.me() else boundaries.names_other(json.dumps(body, ensure_ascii=False), profile) or keyed(body):
            raise Stop(f"this change does not belong in the database of {profile} ({why})")
        if put(profile, login, row["store"], [dict(row, body=body)])[0][1]["saved"]:
            return row["home"]
    raise Stop("the item changed again and again meanwhile")


def nightly():
    said = []
    for profile in on_for():
        try:
            run(profile)
            off = sum(sum(row[1:4]) for row in check(profile).values())
            orchestrator_log.signal("item-sync-check", off=off)
            said.append(f"{profile} items " + (f"DIFFER: {off}" if off else "the same as the database"))
        except FAULTS as why:
            said.append(f"{profile} items DIFFER: {type(why).__name__}: {str(why)[:200]}")
    return "; ".join(said) or "no profile shares its items"


def told(table):
    return "; ".join(f"{store}: " + (", ".join(f"{n} {what}" for what, n in sorted(row.items())) or "none") for store, row in table.items())


FAULTS = (db.Away, db.Refused, db.Wrong, ValueError, KeyError, OSError)


def failed(why):
    print(f"item-sync: {type(why).__name__}: {str(why)[:300]}", file=sys.stderr)
    return db.AWAY if isinstance(why, db.Away) else 1


@db.one_line()
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sort")
    for name in ("on", "off", "check", "run", "show", "change"):
        one = sub.add_parser(name)
        one.add_argument("profile", choices=sorted(boundaries.profiles()), nargs="+" if name == "run" else None)
        if name == "run":
            one.add_argument("--poked", action="store_true")
            one.add_argument("--as-it-is", action="store_true", help="many items that left the file at once are gone: `on` says so")
        if name == "show":
            one.add_argument("store", choices=STORES)
        if name == "change":
            one.add_argument("id")
            one.add_argument("fields", nargs="+")
    args = parser.parse_args(argv)
    try:
        if args.command == "sort":
            print(told(sort()))
            return 0
        if args.command == "off":
            switch(args.profile, False)
            print(f"off for {args.profile}: the files of this machine hold every item")
            return 0
        if args.command == "on":
            print("before: " + told(sort()))
            was, code = args.profile in on_for(), 1
            switch(args.profile, True)
            try:
                code = main(["run", args.profile, "--as-it-is"]) or main(["check", args.profile])
            finally:
                if code and not was:
                    switch(args.profile, False)
                    print("off again: this machine works from its own files, as before", file=sys.stderr)
            return code
        if args.command == "run":
            if args.poked:
                with open(notes("_all", "poke").with_suffix(".waits"), "a") as waits:  # one waits for a burst of writes
                    try:
                        fcntl.flock(waits, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        return 0
                    time.sleep(records.GATHER_S * 3)
                    turn = open(notes("_all", "poke").with_suffix(".turn"), "a")  # noqa: SIM115 - held until this program ends
                    fcntl.flock(turn, fcntl.LOCK_EX)  # still the one that waits: 35 of them stood in a row behind a slow pass (28 Dec 2026)
            began, codes = time.monotonic(), [0]
            for profile in on_for() if args.poked else args.profile:  # one that was switched off meanwhile is not among them
                try:
                    print("; ".join(f"{store}: {a} sent, {b} taken over, {c} changed on both sides" for store, (a, b, c) in run(profile, as_it_is=args.as_it_is).items()))
                except FAULTS as why:
                    codes.append(failed(why))
            if args.poked:
                orchestrator_log.signal("item-pass", seconds=round(time.monotonic() - began), cpu=round(time.process_time(), 2))
            return max(codes)
        if args.command == "check":
            off, table = 0, check(args.profile)
            for store, (same, differ, here, there, stay) in table.items():
                print(f"{store}: {same} the same, {differ} differ, {here} only here, {there} only in the database, {stay} stay in the file")
                off += differ + here + there
            return 1 if off else 0
        if args.command == "show":
            if args.profile != db.profile_here():
                raise Stop(f"stand in a folder of {args.profile} to read its items")
            for row in after(args.profile, db.login_for(args.profile, "hook"), args.store, 0):
                if not row["gone"]:
                    print(row["id"], row["home"], row["key"][:80], row["body"].get("state", ""))
            return 0
        fields = {}
        for pair in args.fields:
            name, _, value = pair.partition("=")
            try:
                fields[name] = json.loads(value)
            except ValueError:
                fields[name] = value
        print(f"changed; {change(args.profile, args.id, fields)} takes it at its next pass")
        return 0
    except FAULTS as why:
        return failed(why)


if __name__ == "__main__":
    sys.exit(main())
