#!/usr/bin/env python3
"""The one way an agent reads and writes the config database. The folder you stand in picks the profile, the profile
picks the database; there is no switch to reach another one.

  config_db.py read task_open|ask_open|decision_now|<any table or view> [column=value ...] [--limit 50]
  config_db.py do   <function> [name=value ...]        e.g. do task_claim area=reviews
                                                            do task_finish id=<id> attempt=1 outcome="built in 1a2b3c4"
  config_db.py add  ask|evidence|decision|trial|kpi_reading|fact column=value ...
  config_db.py waiting                                 writes kept back and writes refused, for this profile
  config_db.py send                                    send both lists now, 50 writes of each
  config_db.py drain                                   empty the lists of every profile set up here (the hourly check does it)

Tables, columns, functions and who may use them: supabase/SCHEMA.md. Function names there start with p_; leave it out here.
Prints one line of JSON. Exit 0 done or kept back ("queued": true), 1 refused by the database, 2 wrong use,
75 not reachable: go on with other work; a claim, a merge or a read cannot wait in line.

While the database is away, writes that stand on their own wait in a private folder and go out in order, each once:
the id is made here, so a repeat changes nothing. A write the database then refuses is kept under refused/, never lost;
so is a file of a list that cannot be read.
Messages between agents wait in a list of their own, so hundreds of them never stand before a task, a decision or a record:
a call that is no message leaves them to `drain`.
Connection: Postgres' own files in ~/.config/agents/config-db (or CONFIG_DB_HOME): pg_service.conf with one [profile]
section, pgpass with the password. This program never reads the password.
CONFIG_DB_LOGIN picks another login of the same database; its default is `user` in the section.
"""
import argparse
import calendar
import collections
import configparser
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import boundaries  # noqa: E402
import host_platform  # noqa: E402

NAME = re.compile(r"[a-z][a-z0-9_]{0,60}")
AWAY, REFUSED, WRONG = 75, 1, 2
CONNECT_S, ANSWER_S = 5, 15
SEND_AT_ONCE = 50
IN_ONE_CALL = 10  # kept writes that share a connection: opening one costs more of the month than what comes back through it
DRAIN_S = 10 * 60
MESSAGES = {"message_send", "message_read"}
LISTS = ("waiting", "messages")  # the folders of what has not gone out, in the order a drain takes them
HUMAN_ONLY = {"hook", "cleanup"}  # the program that reads his typed words, and the nightly clean-up; no variable picks them
# What a question costs on top of its answer, measured at the pooler on 31 Dec 2026: 4.3 kB in a connection of its own, 3.5 kB of them the server's
# certificates, and 90 bytes in one that is open already.
CONNECT_BYTES, ASK_BYTES = 4320, 90
QUIET_S = 120  # an open connection that was quiet for longer is not trusted with the next question
RATE_OVER_S = 6 * 3600  # the least time a rate rests on, so that one busy hour after a quiet night does not speak for a month
STORE_NAMED = re.compile(r"(?:config\.\w+\((?:'[^']*', )?|store = )'(queue|promise|asklist|note|decisions|obligations|receipts)'")
PASSES_ON = {"query", "if_changed", "asker", "ask", "after", "put", "add", "lacking"}  # functions that only carry a question for their caller
# What a project over the free plan answers: a 402 name from the API's list, or Postgres refusing a write in read-only mode (25006).
RESTRICTED = re.compile(r"exceed_\w*quota|payment required|project (?:is |has been )?restricted|fair use polic", re.I)
KEGS = ("/opt/homebrew/opt/libpq/bin/psql", "/usr/local/opt/libpq/bin/psql")  # Homebrew leaves libpq off PATH
# What a bare read shows: open rows, only the columns a turn needs.
READS = {
    "task_open": ("task", "id, title, area, priority, status, owner, attempt, needs_level, question",
                  "status not in ('done', 'dropped')", "priority, created_at"),
    "ask_open": ("ask_open", "id, said_at, words", "", "said_at"),
    "task_known": ("task", "id, title, status, created_at, finished_at, left(body, 200) as body", "", ""),
    "decision_now": ("decision_now", "id, kind, choice, why, level, author, created_at", "", "created_at desc"),
}
# These need no answer from the database, so they may wait. Everything else says "not reachable".
WAIT_ADD = {"ask", "evidence", "decision", "kpi_reading", "fact"}
WAIT_DO = {"task_add", "task_finish", "message_send", "message_read"}
OWN_ID = {"task_add", "message_send"}


class Away(Exception):
    done = 0  # of several statements in one connection: how many had their answer before this


class Slow(Away):
    """No answer in the time given; a dead line is a plain Away."""


class Restricted(Away):
    """Supabase refuses the project because it is over the free plan, for days: handled as away, so nothing is refused for good."""


class Refused(Exception):
    done = 0


class Wrong(Exception):
    pass


def files():
    if of_a_test():  # reads too: a test of the weekly numbers fetched the real records on every run
        return Path(os.devnull) / "config-db"
    return Path(os.environ.get("CONFIG_DB_HOME") or Path.home() / ".config/agents/config-db").expanduser()


MOVED = ("AGENT_OUTCOME_STATE", "AGENT_MACHINE_REGISTRY", "AGENT_AUDITOR_STATE", "AGENT_DOOR_STATE", "AGENT_ORCHESTRATOR_LOG")


def of_a_test():
    """True in a test, or in a program one started, that brought no database of its own: what it writes never goes to the real one. 27 Dec 2026:
    ten test files started real passes, and one put hundreds of made-up messages between agents there. A test points programs at files of its own."""
    if os.environ.get("CONFIG_DB_HOME"):
        return False
    usual = str(Path.home() / ".agents")
    return ".test." in Path(getattr(sys.modules.get("__main__"), "__file__", None) or sys.argv[0]).name \
        or any((at := os.environ.get(name)) and not at.startswith(usual) for name in MOVED)


def share_items():
    """Called after a write of the work queue or the promised results: one pass of bin/item_sync.py in the background when a profile is on."""
    try:
        if (files() / "items").exists():
            import item_sync
            item_sync.poke()
    except Exception:  # noqa: BLE001, S110 - side work: the write itself is done, and the nightly pass sends it too
        pass


def waiting_room(profile):
    base = Path(os.environ.get("CONFIG_DB_STATE") or Path.home() / ".local/state/agents/config-db")
    return base / profile


def profile_here(cwd=None):
    cwd = str(cwd or Path.cwd())
    return boundaries.profile_of(boundaries.origin(cwd), cwd)


def login_for(profile, wanted=None):
    """The user name to connect with. A pooler wants <login>.<project>, so WANTED or CONFIG_DB_LOGIN replaces the part before the dot. On a
    machine with logins of its own (`worker_mac` in the section) each name gets that machine's ending: `lead` is `lead_mac`."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string((files() / "pg_service.conf").read_text(encoding="utf-8"))
        user = parser[profile]["user"]
    except (OSError, KeyError, configparser.Error):
        raise Away(f"profile {profile} has no database set up in {files() / 'pg_service.conf'}")
    if not wanted:
        wanted = os.environ.get("CONFIG_DB_LOGIN")
        if wanted and wanted.partition("_")[0] in HUMAN_ONLY:
            raise Wrong("CONFIG_DB_LOGIN names a login that only its own program uses")
    if not wanted:
        return user
    if not NAME.fullmatch(wanted):
        raise Wrong("CONFIG_DB_LOGIN is no login name")
    base, dot, ref = user.partition(".")
    ending = base.partition("_")[2]
    login = wanted + (f"_{ending}" if ending and "_" not in wanted else "") + dot + ref
    if ending and not held(login):  # a write kept for it would hold up every later one
        raise Away(f"this machine has no login {login.partition('.')[0]}: the home machine does that work")
    return login


def held(login):
    """A machine set up with `own-logins --only worker` has the password of that login alone."""
    with contextlib.suppress(OSError):
        return any(line.split(":", 4)[3:4] == [login] for line in (files() / "pgpass").read_text(encoding="utf-8").splitlines())
    return False


def holds(profile, wanted):
    with contextlib.suppress(Away):
        return bool(login_for(profile, wanted))
    return False


# ------------------------------------------------------------------ what this machine reads: the free plan moves 5 GB a month
def asker(sql):
    """Who wants the answer, for the traffic file: `program.function`, and `:store` when the question names one."""
    frame = sys._getframe(2)
    while frame.f_back and (frame.f_code.co_name in PASSES_ON or frame.f_code.co_name.startswith("<")):
        frame = frame.f_back
    named = set(STORE_NAMED.findall(sql))
    return f"{Path(frame.f_code.co_filename).stem}.{frame.f_code.co_name}" + (f":{named.pop()}" if len(named) == 1 else "")


def month_of(at, day):
    """(start, end) of the month of the plan around `at`, which begins on that day of each month, 00:00 UTC."""
    def start(year, month):
        return dt.datetime(year, month, min(day, calendar.monthrange(year, month)[1]), tzinfo=dt.timezone.utc).timestamp()
    now = dt.datetime.fromtimestamp(at, dt.timezone.utc)
    year, month = now.year, now.month
    if at < start(year, month):
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return start(year, month), start(*((year + 1, 1) if month == 12 else (year, month + 1)))


def first_day(profile):
    """The day of the month on which the plan's month starts, as the check read it from the database; 1 until then."""
    try:
        day = int((waiting_room(profile) / "traffic" / "first-day").read_text())
    except (OSError, ValueError):
        return 1
    return day if 1 <= day <= 31 else 1


def reads(profile, since):
    """[(bytes, when, who)] of this machine since `since`, `~who` for a question in an open connection. A line from before 29 Dec 2026 is a number
    alone: its file's month places it."""
    out = []
    for path in sorted((waiting_room(profile) / "traffic").glob("????-??")):
        if path.name < time.strftime("%Y-%m", time.gmtime(since)):
            continue
        with contextlib.suppress(OSError):
            for line in path.read_text(errors="replace").splitlines():
                words = line.split()
                try:
                    size, at, who = int(words[0]), int(words[1]) if words[1:] else 0, words[2] if words[2:] else ""
                except (ValueError, IndexError):
                    continue  # a line that was cut off
                if not at or at >= since:
                    out.append((size, at, who))
    return out


def cost(row):
    return row[0] + (ASK_BYTES if row[2].startswith("~") else CONNECT_BYTES)


def forecast(profile, now=None):
    """What this machine has read since the plan's month started, what it reaches by its end at the rate of the last day, and the three
    askers that read the most in that day. Bytes, each call with what its connection cost."""
    now = now or time.time()
    start, end = month_of(now, first_day(profile))
    rows = reads(profile, start)
    used = sum(map(cost, rows))
    day = [row for row in rows if row[1] >= now - 86400]
    if day:
        rate = sum(map(cost, day)) / max(now - min(at for _, at, _ in day), RATE_OVER_S)
    else:
        rate = used / max(now - start, 86400)
    by = collections.Counter()
    for row in day or rows:
        by[row[2] or "unnamed"] += cost(row)
    return {"start": start, "end": end, "used": used, "month": used + rate * (end - now), "top": by.most_common(3)}


def report_traffic():
    """Keeps this machine's forecast for the sender, once a day, so that the check on one machine can add up all of them. Never raises."""
    with contextlib.suppress(Exception):
        if of_a_test():
            return
        import record_sync
        day = time.strftime("%Y-%m-%d", time.gmtime())
        for profile in services().sections():
            room = waiting_room(profile)
            mark = private(room, "traffic") / "reported"
            if mark.exists() and mark.read_text() == day:
                continue
            machine = record_sync.me()
            keep(room, {"verb": "add", "what": "kpi_reading", "login": login_for(profile), "values": {
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"traffic {machine} {day}")), "kpi": f"traffic.{machine}",
                "value": str(int(forecast(profile)["month"])), "cases": "1", "measured_at": dt.datetime.now(dt.timezone.utc).isoformat()}})
            atomic_file.write_text(mark, day)


def psql_path():
    found = shutil.which("psql") or next((k for k in KEGS if os.access(k, os.X_OK)), None)
    if not found:
        raise Away("psql is not installed (Mac: brew install libpq, Linux: apt install postgresql-client)")
    return found


def answers(text):
    """What several statements said, one JSON value each."""
    out, at, read = [], 0, json.JSONDecoder()
    while text[at:].strip():
        at += len(text[at:]) - len(text[at:].lstrip())
        value, at = read.raw_decode(text, at)
        out.append(value)
    return out


class Line:
    """One psql that stays open for the next question. An error ends it, as it ends a call of its own, and the next question opens another."""
    def __init__(self):
        self.turn, self.psql, self.used, self.mark = threading.Lock(), None, 0, f"{uuid.uuid4().hex}\n"

    def ask(self, command, env, sql, limit_s):
        """(what subprocess.run would say, whether the connection was open already)."""
        end = time.monotonic() + limit_s
        if not self.turn.acquire(timeout=limit_s):  # another thread's question hangs in it
            raise subprocess.TimeoutExpired(command, limit_s)
        try:
            if self.psql and (self.psql.poll() is not None or abs(time.time() - self.used) > QUIET_S):
                self.close()
            was_open = bool(self.psql)
            if not was_open:
                self.errors = tempfile.TemporaryFile()
                self.psql = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors, bufsize=0)
                os.set_blocking(self.psql.stdin.fileno(), False)
            # The closing `;` has a line of its own: behind a `--` it would end nothing, and the mark would come with no answer before it.
            left, out, mark = memoryview(f"{sql.rstrip().rstrip(chr(59))}\n;\n\\echo {self.mark}".encode()), bytearray(), self.mark.encode()
            while not out.endswith(mark):
                reads_, writes, _ = select.select([self.psql.stdout], [self.psql.stdin] if left else [], [], max(0, end - time.monotonic()))
                if not reads_ and not writes:
                    self.close()
                    raise subprocess.TimeoutExpired(command, limit_s)
                if writes:
                    try:
                        left = left[os.write(self.psql.stdin.fileno(), left[:1 << 16]):]
                    except BrokenPipeError:  # it ended: what it said is still to be read
                        left = left[:0]
                if reads_:
                    some = os.read(self.psql.stdout.fileno(), 1 << 16)
                    if not some:
                        code = self.psql.wait()
                        self.errors.seek(0)
                        said = self.errors.read().decode("utf-8", "replace")
                        self.close()
                        return subprocess.CompletedProcess(command, code or 1, out.decode("utf-8", "replace"), said), was_open
                    out += some
            self.used = time.time()  # the other clock stands still while a Mac sleeps
            return subprocess.CompletedProcess(command, 0, out[:-len(mark)].decode(), ""), was_open
        finally:
            self.turn.release()

    def close(self):
        if self.psql:
            self.psql.kill()
            self.psql.wait()
            for stream in (self.psql.stdin, self.psql.stdout, self.errors):
                with contextlib.suppress(OSError):
                    stream.close()
            self.psql = None


LINES = None  # {(profile, login): Line} inside one_line()


@contextlib.contextmanager
def one_line():
    """In here the questions of this program share one connection for each login: opening one costs more than most answers. For a program that asks
    more than once and for a loop that goes on; the pages of Supabase and libpq say the same, one client for a program and not for a request."""
    global LINES
    if LINES is not None:  # a caller above holds them
        yield
        return
    LINES = {}
    try:
        yield
    finally:
        lines, LINES = LINES, None
        for line in lines.values():
            line.close()


def query(profile, login, sql, limit_s=ANSWER_S):
    """The rows as a list. One short connection, or the open one inside one_line(), and no prepared statement: what the shared pooler allows. `sql`
    may be a list of statements that each answer one JSON value: they run in this order, each committed for itself, and the answers come as a
    list. The first that fails ends it, and the error's `done` says how many went through before."""
    several = isinstance(sql, list)
    sql = "\n".join(sql) if several else sql
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}  # a project's own PGHOST never applies
    env.update(PGSERVICEFILE=str(files() / "pg_service.conf"), PGPASSFILE=str(files() / "pgpass"),
               PGCONNECT_TIMEOUT=str(CONNECT_S), PGAPPNAME="config_db")
    command = [psql_path(), "-X", "-q", "-A", "-t", "-w", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose", "-f", "-", f"service={profile} user={login}"]
    lines, was_open = LINES, False
    try:
        if lines is None:
            done = subprocess.run(command, input=sql, env=env, capture_output=True, text=True, timeout=limit_s)
        else:
            done, was_open = lines.setdefault((profile, login), Line()).ask(command, env, sql, limit_s)
    except subprocess.TimeoutExpired:
        raise Slow(f"no answer in {limit_s} s")
    if not done.returncode:
        with contextlib.suppress(OSError), open(private(waiting_room(profile), "traffic") / time.strftime("%Y-%m", time.gmtime()), "a") as count:
            count.write(f"{len(done.stdout.encode())} {int(time.time())} {'~' * was_open}{asker(sql)}\n")
        return answers(done.stdout) if several else json.loads(done.stdout or "[]")
    fault = _fault(done)
    if several:
        with contextlib.suppress(ValueError):
            fault.done = len(answers(done.stdout))
    raise fault


def _fault(done):
    """The error that psql's end stands for."""
    error = re.search(r"ERROR:\s+(\w{5}): (.*)", done.stderr)
    said = " ".join(done.stderr.split())[-300:]
    # Only the server's own error decides: an error with a code quotes the row in its DETAIL, and a row may hold any words.
    if error.group(1) == "25006" if error else RESTRICTED.search(done.stderr):
        return Restricted(f"Supabase refuses this project, over the free plan: read-only or blocked until its month starts anew ({said[-160:]})")
    # Class 57, 08 and 53: the server is stopping, the line broke, it is full. XX without a LOCATION line comes from the pooler. None of
    # these answers this statement. With that line Postgres itself failed on it: kept as away, its row would be sent again for ever.
    poolers = error and error.group(1)[:2] == "XX" and not re.search(r"^LOCATION:  ", done.stderr, re.M)
    if error and error.group(1)[:2] not in ("57", "08", "53") and not poolers:
        return Refused(f"{error.group(1)}: {error.group(2)}")
    return Away(said or f"psql ended with {done.returncode}")


def wrote(profile):
    """Called after a write of this machine that may change such a list: the next reader asks, however new the copy is."""
    with contextlib.suppress(OSError):
        (private(waiting_room(profile), "answers") / "written").touch()


def if_changed(profile, login, sql, fresh_s=0):
    """The list that answers a question which is asked often and seldom has a new answer, as a conditional read (ETag and If-None-Match in HTTP) of each
    of its rows: the database makes the whole list at each call, but sends only the rows that are not in the copy here, and for the others their
    place in it. All chats of a machine share the copy. The fingerprints of its rows are made from the copy itself, so what is missing or broken in
    it comes anew; and each answer carries the one of the whole list: when what stands here in the end has another, all of it is read.
    A copy that the database confirmed less than `fresh_s` ago, and after the last write from here, is the answer without a question."""
    room, asked, whole, held = private(waiting_room(profile), "answers"), time.time(), "", []
    place = room / f"{hashlib.md5(f'{login} {sql}'.encode()).hexdigest()}.json"
    mark = lambda text: hashlib.md5(text.encode(errors="surrogatepass")).hexdigest()  # noqa: E731
    with contextlib.suppress(OSError, ValueError, TypeError):
        whole, *held = [row for row in json.loads(place.read_text(encoding="utf-8")) if isinstance(row, str)]
        since = max(asked - fresh_s, (room / "written").stat().st_mtime if (room / "written").exists() else 0)
        if fresh_s and since < place.stat().st_mtime <= asked and mark("\n".join(held)) == whole:
            return [json.loads(row) for row in held]
    for known in (held, []):
        got = query(profile, login, f"""with answer as materialized (select a::text as line, md5(a::text) as mark, n
              from json_array_elements(({sql.rstrip(';')})::json) with ordinality as x(a, n)), held as (select string_to_array('{",".join(map(mark, known))}', ',') as marks)
            select json_build_object('mark', (select md5(coalesce(string_agg(line, e'\\n' order by n), '')) from answer),
              'rows', case when marks is distinct from (select array_agg(mark order by n) from answer) then
                (select coalesce(json_agg(coalesce(to_json(array_position(marks, mark) - 1), to_json(line)) order by n), '[]') from answer) end) from held;""")
        rows = known if got["rows"] is None else [known[row] if isinstance(row, int) else row for row in got["rows"]]
        if mark("\n".join(rows)) == got["mark"]:
            break
    with contextlib.suppress(OSError):
        if rows != held or whole != got["mark"]:
            atomic_file.write_text(place, json.dumps([got["mark"], *rows], ensure_ascii=False), mode=0o600)
        os.utime(place, (asked, asked))  # the time of the question: a write that came while it was answered is newer
    return [json.loads(row) for row in rows]


def name(text):
    if not NAME.fullmatch(text):
        raise Wrong(f"{text!r} is no name from supabase/SCHEMA.md")
    return text


def literal(value):
    """A quoted SQL text; Postgres turns it into the column's type. Backslashes are plain (standard_conforming_strings)."""
    if value is None:
        return "null"
    if "\0" in value:
        raise Wrong("a value holds a NUL byte")
    return "'" + value.replace("'", "''") + "'"


def sql_for(verb, what, values, limit=50):
    what = name(what)
    if verb == "read":  # a list asks for the rows with any of its values
        table, columns, where, order = READS.get(what, (what, "*", "", ""))
        tests = [f"{name(k)} in ({', '.join(map(literal, v))})" if isinstance(v, list) else f"{name(k)} = {literal(v)}" for k, v in values.items()] + ([where] if where else [])
        inner = (f"select {columns} from config.{table}" + (" where " + " and ".join(tests) if tests else "")
                 + (f" order by {order}" if order else "") + f" limit {int(limit)}")
        return f"select coalesce(json_agg(x), '[]') from ({inner}) x;"
    pairs = [(name(k), literal(v)) for k, v in values.items()]
    if verb == "do":
        call = ", ".join(f"p_{k} => {v}" for k, v in pairs)
        return f"select coalesce(json_agg(x), '[]') from config.{what}({call}) x;"
    # Only a row with this same id is passed over: any other clash (a second running trial) must show.
    again = "" if what == "trial" else " on conflict (id) do nothing"
    return (f"with x as (insert into config.{what} ({', '.join(k for k, _ in pairs)}) values ({', '.join(v for _, v in pairs)})"
            f"{again} returning *) select coalesce(json_agg(x), '[]') from x;")


def may_wait(verb, what, values):
    if verb == "do":
        return what in WAIT_DO
    return verb == "add" and what in WAIT_ADD and values.get("kind") != "merge"


def private(room, place):
    """Both folders for this user only: they hold the human's words. mkdir's mode skips the parents it makes."""
    room.mkdir(parents=True, exist_ok=True, mode=0o700)
    room.chmod(0o700)
    (room / place).mkdir(exist_ok=True, mode=0o700)
    return room / place


@contextlib.contextmanager
def one_sender(room, place="waiting"):
    """Yields True for the one session that may send this list; the others go on."""
    with open(room / ("lock" if place == "waiting" else f"{place}.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def list_of(what):
    return "messages" if what in MESSAGES else "waiting"


def keep(room, row):
    atomic_file.write_text(private(room, list_of(row["what"])) / f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}.json", json.dumps(row), mode=0o600)


def read_row(room, path):
    """The kept write in this file. None for a file that is gone, or whose content is broken (empty, cut off): a broken one goes to
    refused/ and holds up nothing. A file that only cannot be read now raises Away and stays where it is."""
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        if all(isinstance(row[k], str) for k in ("verb", "what", "login")) and all(v is None or isinstance(v, str) for v in row["values"].values()):
            return row
    except FileNotFoundError:
        return None
    except OSError as why:  # no file handle left, a disk fault: the write itself may be good
        raise Away(f"a kept write cannot be read now: {why}") from why
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    with contextlib.suppress(FileNotFoundError):
        os.replace(path, private(room, "refused") / path.name)
    return None


def listed(path):
    """A file of a list as `waiting` shows it: an unreadable one by its name."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"unreadable": path.name}


def age_s(path):
    """How long a kept write has waited: its name starts with the time it was kept."""
    return time.time() - int(path.name[:20]) / 1e9


def traffic(profile):
    """The bytes this machine has read from the database since the plan's month started."""
    return forecast(profile)["used"]


def kept(room, place="waiting"):
    return sorted((room / place).glob("*.json"))


def part_messages(room):
    """Messages that wait among the other writes, where all of them stood until 29 Dec 2026, move to their own list. The name stays, so their order does."""
    if not kept(room):
        return
    with one_sender(room) as mine:
        for path in kept(room) if mine else []:
            row = read_row(room, path)
            if row and list_of(row["what"]) == "messages":
                os.replace(path, private(room, "messages") / path.name)


def send_waiting(profile, place="waiting", until=None):
    """Sends one list oldest first; stops at the first that finds the database away, or at the time `until`. Returns (sent, refused rows)."""
    room, sent, refused = waiting_room(profile), 0, []
    part_messages(room)
    if not kept(room, place):
        return sent, refused

    def refuse(path, row, why):
        row["refused"] = str(why)
        atomic_file.write_text(private(room, "refused") / path.name, json.dumps(row), mode=0o600)
        path.unlink()
        refused.append(row)
    with one_sender(room, place) as mine:
        left, at_once = kept(room, place)[:SEND_AT_ONCE] if mine else [], IN_ONE_CALL
        while left and (until is None or time.time() < until):
            some, login = [], None  # [(path, row, its statement)] of one login
            while left and len(some) < at_once:
                path = left[0]
                row = read_row(room, path)
                if row is None:
                    if (room / "refused" / path.name).exists():
                        refused.append({"verb": "read", "what": path.name, "refused": "the file cannot be read"})
                    left.pop(0)
                    continue
                try:
                    # A machine that got logins of its own since then no longer holds the shared one: the same name with its ending sends it.
                    its = login_for(profile, row["login"].partition(".")[0])
                    if some and its != login:
                        break
                    some.append((path, row, sql_for(row["verb"], row["what"], row["values"])))
                    login = its
                except (Refused, Wrong) as why:
                    if some:
                        break  # those before it go first
                    refuse(path, row, why)
                left.pop(0)
            if not some:
                continue
            went, fault = len(some), None
            try:
                query(profile, login, [sql for _, _, sql in some])
            except (Refused, Away) as why:
                went, fault = why.done, why
            for path, _, _ in some[:went]:
                path.unlink()
                sent += 1
            if isinstance(fault, Refused):
                refuse(*some[went][:2], fault)
                left = [path for path, _, _ in some[went + 1:]] + left
            elif isinstance(fault, Slow) and len(some) > 1:  # each for itself has the whole time, as it always had
                left, at_once = [path for path, _, _ in some[went:]] + left, 1
            elif fault:
                raise fault
    return sent, refused


def tell_refused(rows):
    for row in rows:
        print(f"config-db: a write kept back earlier was refused: {row['verb']} {row['what']}: {row['refused']} "
              f"(kept: config_db.py waiting)", file=sys.stderr)


def services():
    """The connection files of this machine: one section for each profile that is set up here."""
    parser = configparser.ConfigParser(interpolation=None)
    with contextlib.suppress(OSError):
        parser.read_string((files() / "pg_service.conf").read_text(encoding="utf-8"))
    return parser


def drain(limit_s=DRAIN_S):
    """Empties every list of every profile set up on this machine, for limit_s at most. {profile: writes sent}."""
    until = time.time() + limit_s
    turns, sent = [(profile, place) for place in LISTS for profile in services().sections()], {}
    while turns and time.time() < until:
        profile, place = turns.pop(0)
        try:
            went, refused = send_waiting(profile, place, until)
        except (Away, Wrong, OSError) as why:  # one list that cannot go, a full disk included, costs the others nothing
            print(f"config-db: {profile}: {place} stay: {why}", file=sys.stderr)
            continue
        tell_refused(refused)
        sent[profile] = sent.get(profile, 0) + went
        if went + len(refused) == SEND_AT_ONCE:  # more may wait: after the others had their turn
            turns.append((profile, place))
    import orchestrator_log
    left = sum(len(kept(waiting_room(profile), place)) for profile in services().sections() for place in LISTS)
    orchestrator_log.signal("config-db-drain", sent=sum(sent.values()), left=left)
    return sent


def poke():
    """One drain in the background, for the hourly check. Never raises, never waits."""
    try:
        if of_a_test() or not services().sections():
            return False
        subprocess.Popen(host_platform.apart(["nice", "-n", "10", sys.executable, str(Path(__file__).resolve()), "drain"]), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except (OSError, configparser.Error):
        return False


def run(verb, what, values, limit=50, cwd=None, profile=None):
    """(exit code, answer) of one call, for the profile of the folder unless one is named."""
    profile = profile or profile_here(cwd)
    values = dict(values)
    if verb == "do" and what in OWN_ID or verb == "add" and what != "trial":
        values.setdefault("id", str(uuid.uuid4()))
    sql = sql_for(verb, what, values, limit)
    login = None
    try:
        login = login_for(profile)
        tell_refused(send_waiting(profile, list_of(what))[1])
        # Something of the same list still waits: a later write goes behind it, never past it.
        if may_wait(verb, what, values) and kept(waiting_room(profile), list_of(what)):
            raise Away("earlier writes are still waiting")
        rows = query(profile, login, sql)
        if verb != "read":
            wrote(profile)
    except Refused as why:
        return REFUSED, {"ok": False, "refused": str(why)}
    except Away as why:
        if login is None or not may_wait(verb, what, values):
            return AWAY, {"ok": False, "away": str(why)}
        keep(waiting_room(profile), {"verb": verb, "what": what, "values": values, "login": login})
        return 0, {"ok": True, "queued": True, "id": values.get("id"), "away": str(why)}
    answer = {"ok": True, "rows": rows}
    if "id" in values and verb != "read":
        answer["id"] = values["id"]
    return 0, answer


def pairs(words):
    out = {}
    for word in words:
        key, eq, value = word.partition("=")
        if not eq or key in out:
            raise Wrong(f"{word!r}: write name=value, each name once")
        out[key] = value
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("verb", choices=["read", "do", "add", "waiting", "send", "drain"])
    parser.add_argument("what", nargs="?")
    parser.add_argument("values", nargs="*", metavar="name=value")
    parser.add_argument("--limit", type=int, default=50, choices=range(1, 501), metavar="1-500")
    args = parser.parse_args(argv)
    try:
        if args.verb == "drain":
            code, answer = 0, {"ok": True, "sent": drain()}
        elif args.verb in ("waiting", "send"):
            profile = profile_here()
            code, answer = 0, {"ok": True}
            if args.verb == "send":
                login_for(profile)
                answer["sent"] = 0
                for place in LISTS:
                    sent, refused = send_waiting(profile, place)
                    tell_refused(refused)
                    answer["sent"] += sent
            room = waiting_room(profile)
            part_messages(room)
            for place in LISTS:
                answer[place] = [row for p in kept(room, place) if (row := read_row(room, p))]
            answer["refused"] = [listed(p) for p in kept(room, "refused")]
        elif not args.what:
            raise Wrong(f"{args.verb} needs a name from supabase/SCHEMA.md")
        else:
            code, answer = run(args.verb, args.what, pairs(args.values), args.limit)
    except Wrong as why:
        code, answer = WRONG, {"ok": False, "wrong": str(why)}
    except Away as why:
        code, answer = AWAY, {"ok": False, "away": str(why)}
    print(json.dumps(answer, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
