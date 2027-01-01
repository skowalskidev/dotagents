#!/usr/bin/env python3
"""Tests for bin/config_db.py. Words runs anywhere. Real talks to a throwaway local Postgres (bin/config_schema.py) through
the image's own psql: two profiles with a database each, passwords checked, and a server that is away.
Without Docker or the image Real is skipped with the reason, or fails when CONFIG_DB_REQUIRED=1."""
import contextlib
import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cs, db = load("config_schema"), load("config_db")
SHA = "a" * 40


def call(*words):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = db.main(list(words))
    return code, json.loads(out.getvalue()), err.getvalue()


def check_passwords(box):
    """The image trusts its own address; a password that is never checked would prove nothing."""
    done = cs.docker("exec", "-u", "root", box, "bash", "-c",
                     "f=$(psql -X -At -h 127.0.0.1 -U postgres -c 'show hba_file') && sed -i 's/trust$/scram-sha-256/' $f && "
                     "psql -X -At -h 127.0.0.1 -U postgres -c 'select 1' >/dev/null; kill -HUP $(pgrep -o postgres)")
    assert done.returncode == 0, done.stderr


def image_client(folder, box):
    """psql and pg_dump on PATH that run the image's own. They see the connection files at the same place inside it."""
    folder.mkdir()
    client = folder / "psql"
    client.write_text(f"""#!/bin/bash
for f in pg_service.conf pgpass; do
  [ ! -f "$CONFIG_DB_HOME/$f" ] || docker exec -i {box} bash -c "umask 077; mkdir -p $CONFIG_DB_HOME; cat > $CONFIG_DB_HOME/$f.$$ && mv $CONFIG_DB_HOME/$f.$$ $CONFIG_DB_HOME/$f" < "$CONFIG_DB_HOME/$f"
done
[ -z "$PGHOST" ] && [ "$PGPASSWORD" != leaked ] || {{ echo "a foreign PG setting got through" >&2; exit 9; }}
exec docker exec -i -e PGSERVICEFILE -e PGPASSFILE -e PGCONNECT_TIMEOUT -e PGAPPNAME -e PGPASSWORD {box} "$(basename "$0")" "$@"
""")
    client.chmod(0o755)
    (folder / "pg_dump").symlink_to(client)


class OneLine(unittest.TestCase):
    """The open psql, against one that is made up: it says each number back, fails, hangs or says a lot."""
    FAKE = """#!/usr/bin/env python3
import sys, time
for line in iter(sys.stdin.readline, ""):
    word, _, rest = line.strip().rstrip(";").partition(" ")
    if not word:
        continue
    if word == "fail":
        print("ERROR:  22012: division by zero\\nLOCATION:  int4div, int.c:1", file=sys.stderr)
        sys.exit(3)
    if word == "hang":
        time.sleep(60)
    print(rest if word == "\\\\echo" else len(rest) if word == "count" else '"' + "x" * int(rest) + '"' if word == "long" else rest, flush=True)
"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        client = Path(folder.name) / "psql"
        client.write_text(self.FAKE)
        client.chmod(0o755)
        for one in (mock.patch.dict(os.environ, CONFIG_DB_HOME=folder.name, CONFIG_DB_STATE=folder.name), mock.patch.object(db, "psql_path", return_value=str(client))):
            one.start()
            self.addCleanup(one.stop)

    def ask(self, sql, limit_s=10):
        return db.query("personal", "ann", sql, limit_s)

    def test_questions_share_it_until_an_error_a_hang_or_a_long_quiet_ends_it(self):
        opened = lambda: [not who.startswith("~") for _, _, who in db.reads("personal", 0)]  # noqa: E731
        with db.one_line():
            self.assertEqual([self.ask("say 1;"), self.ask("say 2"), self.ask(["say 3;", "say [4]"])], [1, 2, [3, [4]]])
            self.assertEqual(opened(), [True, False, False])
            first = db.LINES["personal", "ann"].psql
            with self.assertRaises(db.Refused) as why:
                self.ask(["say 5;", "fail;", "say 6;"])
            self.assertEqual((str(why.exception), why.exception.done), ("22012: division by zero", 1))
            self.assertEqual((self.ask("say 7;"), opened()[-1]), (7, True), "the next question has one of its own")
            began = db.time.time()
            with self.assertRaises(db.Slow):
                self.ask("hang;", 1)
            self.assertLess(db.time.time() - began, 5)
            self.assertEqual((self.ask("say 8;"), opened()[-1]), (8, True))
            hangs = threading.Thread(target=lambda: self.assertRaises(db.Slow, self.ask, "hang;", 3))
            hangs.start()
            time.sleep(0.3)
            began = db.time.time()
            with self.assertRaises(db.Slow):
                self.ask("say 8;", 1)  # waits its own time for the line, not the other thread's
            self.assertLess(db.time.time() - began, 2)
            hangs.join(5)
            with mock.patch.object(db.time, "time", return_value=db.time.time() + db.QUIET_S + 1):  # a Mac that slept
                self.assertEqual((self.ask("say 9;"), opened()[-1]), (9, True))
            self.assertEqual(self.ask("count " + "y" * 3_000_000 + ";"), 3_000_000, "more than a pipe holds goes up")
            self.assertEqual(len(self.ask("long 3000000;")), 3_000_000)
            last = db.LINES["personal", "ann"].psql
        self.assertIsNone(db.LINES)
        self.assertEqual([p.poll() is not None for p in (first, last)], [True, True], "none stays behind")

    def test_only_one_program_asks_for_all_and_the_next_goes_on_when_it_ends(self):
        import config_db_line as line
        asked, on, threads = [], {"one": True, "two": True}, []
        def turn(away, now, say):
            asked.append(threading.current_thread().name)
            raise ValueError("a folder that is gone")
        with mock.patch.object(line, "turn", turn), contextlib.redirect_stderr(io.StringIO()):
            for name in on:
                threads.append(threading.Thread(target=line.keep_asking, args=(lambda name=name: on[name], lambda s: time.sleep(0.02)), name=name))
                threads[-1].start()
                time.sleep(0.3)
            self.assertEqual(set(asked), {"one"})
            on["one"] = False
            threads[0].join(5)
            del asked[:]
            time.sleep(0.3)
            on["two"] = False
            threads[1].join(5)
        self.assertEqual((set(asked), line.db.LINES), ({"two"}, None))

    def test_a_cut_line_is_no_database_that_is_away(self):
        import config_db_line as line
        asked, answers, away = [], {"mine": ["cut", "", "", "gone", "gone", ""], "theirs": [""] * 9}, {}

        def ask(profile):
            asked.append(profile)
            said = answers[profile].pop(0)
            if said == "gone":
                raise db.Away("no line")
            return said
        with mock.patch.object(line, "questions", lambda: [(p, lambda p=p: ask(p)) for p in answers]), contextlib.redirect_stderr(io.StringIO()) as said:
            for now, want in ((0, ["mine", "mine", "theirs"]), (15, ["mine", "theirs"]), (30, ["mine", "mine", "theirs"]), (45, ["theirs"]), (91, ["mine", "theirs"])):
                line.turn(away, now)
                self.assertEqual(asked, want, now)
                del asked[:]
        self.assertEqual((away, said.getvalue().count("no line"), said.getvalue().count("answers again")), ({}, 1, 1))


class Words(unittest.TestCase):
    def test_what_a_test_writes_never_waits_for_the_real_database(self):
        """27 Dec 2026: a test of the messages between agents put 288 made-up ones beside the real ones at each run."""
        import config_db as used  # the copy that config_feed writes with; `db` here is another one
        import config_feed
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ), mock.patch.object(used, "files", return_value=Path(tmp)), \
                mock.patch.object(used, "login_for", return_value="worker"), mock.patch.object(used, "keep") as keep:
            for name in [n for n in os.environ if n.startswith(("AGENT_", "CONFIG_DB_"))]:
                del os.environ[name]
            (Path(tmp) / "pg_service.conf").touch()
            send = lambda: config_feed.later("do", "message_send", {"to": "worker", "body": "x"}, "x")  # noqa: E731
            self.assertEqual((send(), keep.call_count), (False, 0), "this file is a test")
            with mock.patch.object(sys.modules["__main__"], "__file__", "bin/agent_door.py"):
                self.assertEqual((send(), keep.call_count), (True, 1), "real use goes on")
                os.environ["AGENT_ORCHESTRATOR_LOG"] = str(Path.home() / ".agents/state/orchestrator-log.jsonl")
                self.assertEqual((send(), keep.call_count), (True, 2), "a hook names the usual place")
                os.environ["AGENT_DOOR_STATE"] = tmp
                self.assertEqual((send(), keep.call_count), (False, 2), "a program that a test started")
                os.environ["CONFIG_DB_HOME"] = tmp
                self.assertEqual((send(), keep.call_count), (True, 3), "a test with a database of its own")

    def test_a_name_that_is_no_name_never_reaches_sql(self):
        for bad in ("task; drop table config.task", "Task", "", "a b", 'x"', "p=>1"):
            with self.assertRaises(db.Wrong):
                db.sql_for("read", bad, {})
            with self.assertRaises(db.Wrong):
                db.sql_for("do", "task_add", {bad: "x"})

    def test_what_may_wait_and_what_may_not(self):
        self.assertTrue(db.may_wait("add", "decision", {"kind": "choice"}))
        for verb, what, values in (("add", "decision", {"kind": "merge"}), ("do", "task_claim", {}), ("do", "message_take", {}),
                                   ("add", "trial", {}), ("read", "ask", {}), ("do", "task_answer", {})):
            self.assertFalse(db.may_wait(verb, what, values), what)

    def test_old_lines_count_and_the_month_of_the_plan_is_forecast(self):
        at = lambda day, month=1: db.calendar.timegm((2027 if month == 1 else 2026, month, day, 12, 0, 0))  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, CONFIG_DB_STATE=tmp):
            folder = db.private(db.waiting_room("personal"), "traffic")
            self.assertEqual(db.traffic("personal"), 0)
            (folder / "2026-12").write_text(f"1000\n500000 {at(20, 12)} before:the-month\n2000 {at(28, 12)} item_sync._one:note\n")
            (folder / "2027-01").write_text(f"3000 {at(2)} record_sync._next\n4000 {at(2)} record_sync._next\n9000 {at(2)} item_sync._one:note\nhalf")
            (folder / "first-day").write_text("25")
            self.assertEqual(db.month_of(at(2), 25), (db.calendar.timegm((2026, 12, 25, 0, 0, 0)), db.calendar.timegm((2027, 1, 25, 0, 0, 0))))
            self.assertEqual(db.month_of(db.calendar.timegm((2027, 3, 1, 0, 0, 0)), 31)[0], db.calendar.timegm((2027, 2, 28, 0, 0, 0)))
            got = db.forecast("personal", at(2) + 6 * 3600)
            one = db.CONNECT_BYTES
            self.assertEqual(got["used"], 1000 + 2000 + 3000 + 4000 + 9000 + 5 * one, "a line from before the names counts, one of last month does not")
            a_day = (16000 + 3 * one) * 4  # three answers in the last six hours
            self.assertAlmostEqual(got["month"], got["used"] + a_day * (got["end"] - at(2) - 6 * 3600) / 86400, delta=1)
            self.assertEqual(got["top"], [("record_sync._next", 7000 + 2 * one), ("item_sync._one:note", 9000 + one)])
            (folder / "2027-01").write_text(f"3000 {at(2)} ~record_sync._next\n")
            self.assertEqual(db.forecast("personal", at(2) + 6 * 3600)["top"], [("~record_sync._next", 3000 + db.ASK_BYTES)], "in an open connection")

    def test_a_file_that_cannot_be_read_holds_up_nothing(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, CONFIG_DB_HOME=tmp, CONFIG_DB_STATE=tmp,
                                                                    AGENT_ORCHESTRATOR_LOG=f"{tmp}/log.jsonl"), \
                mock.patch.object(db, "login_for", return_value="ann"), mock.patch.object(db, "profile_here", return_value="personal"), \
                mock.patch.object(db, "query", return_value=[]):
            (Path(tmp) / "pg_service.conf").write_text("[personal]\nuser=ann\n[acme]\nuser=ann\n")
            for profile in ("personal", "acme"):
                for what in ("evidence", "message_send"):
                    db.keep(db.waiting_room(profile), {"verb": "add", "what": what, "values": {"id": what}, "login": "ann"})

            def break_two(tag):
                room = db.waiting_room("personal")
                (room / "waiting" / f"{0:020d}-{tag}empty.json").write_text("")
                (room / "messages" / f"{0:020d}-{tag}cut.json").write_text('{"verb": "do", "what": "mess')
            break_two("a-")
            self.assertEqual(db.drain(), {"personal": 2, "acme": 2})
            room = db.waiting_room("personal")
            self.assertEqual(sorted(p.name[21:] for p in db.kept(room, "refused")), ["a-cut.json", "a-empty.json"])
            break_two("b-")
            code, answer, _ = call("waiting")
            self.assertEqual((code, answer["waiting"], answer["messages"], len(answer["refused"])), (0, [], [], 4))
            break_two("c-")
            self.assertEqual(db.run("add", "evidence", {"check_name": "x"}, profile="personal")[0], 0)
            self.assertEqual(db.run("do", "message_send", {"to": "ann", "body": "x"}, profile="personal")[0], 0)
            self.assertEqual(len(db.kept(room, "refused")), 6)

    @contextlib.contextmanager
    def two_profiles(self):
        """Two profiles with one kept write each."""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, CONFIG_DB_HOME=tmp, CONFIG_DB_STATE=tmp,
                                                                    AGENT_ORCHESTRATOR_LOG=f"{tmp}/log.jsonl"), \
                mock.patch.object(db, "login_for", return_value="ann"):
            (Path(tmp) / "pg_service.conf").write_text("[personal]\nuser=ann\n[acme]\nuser=ann\n")
            keep = lambda profile: db.keep(db.waiting_room(profile), {"verb": "add", "what": "evidence", "values": {"id": "1"}, "login": "ann"})  # noqa: E731
            keep("personal")
            keep("acme")
            yield

    def test_a_read_error_moves_no_write(self):
        with self.two_profiles():
            room, real = db.waiting_room("personal"), Path.read_text

            def short_of_files(path, *a, **k):
                if path.parent == room / "waiting":
                    raise OSError(errno.EMFILE, "too many open files")
                return real(path, *a, **k)
            with mock.patch.object(db, "query", return_value=[]), mock.patch.object(Path, "read_text", short_of_files):
                self.assertEqual(db.drain(), {"acme": 1})
            self.assertEqual((len(db.kept(room)), db.kept(room, "refused")), (1, []))
            self.assertIsNone(db.read_row(room, room / "waiting" / "gone.json"))
            self.assertEqual(db.kept(room, "refused"), [])

    def test_kept_writes_share_a_connection_and_a_bad_or_slow_one_holds_back_no_other(self):
        """30 Dec 2026: 1,800 kept writes a day went out in a connection each, 8 MB of the month's 5 GB a day."""
        room, calls = None, []

        def query(bad=(), slow=False):
            def ask(profile, login, sql):
                names = [s.split("'")[1] for s in sql]
                calls.append(names)
                if slow and len(sql) > 1:
                    raise db.Slow("no answer in 15 s")
                for n, name in enumerate(names):
                    if name in bad:
                        why = db.Refused("22P02: no")
                        why.done = n
                        raise why
                return [[] for _ in sql]
            return mock.patch.object(db, "query", side_effect=ask)
        with self.two_profiles(), mock.patch.object(db, "sql_for", side_effect=lambda verb, what, values, *a: f"select '{values['id']}'"):
            room = db.waiting_room("personal")
            fill = lambda: [db.keep(room, {"verb": "add", "what": "evidence", "values": {"id": f"w{n:02d}"}, "login": "ann"}) for n in range(23)]  # noqa: E731
            db.kept(room)[0].unlink()
            fill()
            with query():
                self.assertEqual((db.send_waiting("personal"), [len(c) for c in calls]), ((23, []), [10, 10, 3]))
            fill()
            calls.clear()
            with query(bad=("w04", "w05")):
                sent, refused = db.send_waiting("personal")
            self.assertEqual((sent, [r["values"]["id"] for r in refused], len(db.kept(room))), (21, ["w04", "w05"], 0))
            self.assertEqual([c[0] for c in calls], ["w00", "w05", "w06", "w16"], "each goes on right behind the refused one")
            fill()
            calls.clear()
            with query(slow=True):
                self.assertEqual(db.send_waiting("personal")[0], 23)
            self.assertEqual([len(c) for c in calls], [10] + [1] * 23, "too slow together: each has the whole time")
            fill()
            with mock.patch.object(db, "query", side_effect=db.Away("no line")) as asked, self.assertRaises(db.Away):
                db.send_waiting("personal")
            self.assertEqual((asked.call_count, len(db.kept(room))), (1, 23), "away: nobody waits twice and nothing is lost")

    def test_a_full_disk_at_a_refusal_stops_one_list_only(self):
        def refuse_one(profile, *a):
            if profile == "personal":
                raise db.Refused("no")
            return []
        with self.two_profiles(), mock.patch.object(db, "query", side_effect=refuse_one), \
                mock.patch.object(db.atomic_file, "write_text", side_effect=OSError(errno.ENOSPC, "no space")):
            self.assertEqual(db.drain(), {"acme": 1, "personal": 0})  # its empty list of messages still had its turn
            room = db.waiting_room("personal")
            self.assertEqual((len(db.kept(room)), db.kept(room, "refused")), (1, []))

    def test_wrong_use_says_so(self):
        self.assertEqual(call("do")[0], 2)
        self.assertEqual(call("do", "task_add", "title")[0], 2)
        self.assertEqual(call("do", "task_add", "title=a", "title=b")[0], 2)

    def test_a_profile_without_a_database_is_told_apart(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, CONFIG_DB_HOME=tmp, CONFIG_DB_STATE=tmp):
            code, answer, _ = call("add", "evidence", f"commit_sha={SHA}", "check_name=x", "result=pass")
            self.assertEqual(code, 75)
            self.assertIn("no database set up", answer["away"])
            self.assertEqual(list(Path(tmp).iterdir()), [])


class Real(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server = cs.empty_database()
        try:
            cls.owner = staticmethod(server.__enter__())
        except cs.CannotRun as why:
            if os.environ.get("CONFIG_DB_REQUIRED") == "1":
                raise
            raise unittest.SkipTest(str(why))
        cls.addClassCleanup(server.__exit__, None, None, None)
        box = cls.owner.container
        cs.build(cls.owner, cs.files_in(cs.ROOT))
        cls.sql("select config.agent_add('ann', 'config_agent', 'worker'), config.agent_add('hook', 'config_hook', 'human'); "
                "alter role ann password 'right-one'; alter role hook password 'right-two'")
        cls.sql("create database other")
        dump = cs.docker("exec", "-e", "PGPASSWORD=throwaway", box, "bash", "-c",
                         "pg_dump -h 127.0.0.1 -U postgres -d postgres --schema=config | psql -X -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -U postgres -d other")
        assert dump.returncode == 0, dump.stderr
        check_passwords(box)
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.tmp = Path(tmp.name)
        image_client(cls.tmp / "bin", box)
        for repo, origin in (("mine", "git@example.com:me/thing.git"), ("theirs", "git@example.com:Acme-Inc/thing.git")):
            subprocess.run(["git", "init", "-q", str(cls.tmp / repo)], check=True)
            subprocess.run(["git", "-C", str(cls.tmp / repo), "remote", "add", "origin", origin], check=True)
        (cls.tmp / "identity.json").write_text(json.dumps({"profiles": {
            "personal": {"class": "personal", "owner": True}, "acme": {"class": "work", "match": ["Acme-Inc"]}}}))

    @classmethod
    def sql(cls, text, database="postgres"):
        done = cls.owner(f"\\c {database}\n" + text if database != "postgres" else text, "-At")
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def setUp(self):
        self.home, self.state = self.tmp / "home" / self.id(), self.tmp / "state" / self.id()
        self.home.mkdir(parents=True)
        self.connect()
        env = mock.patch.dict(os.environ, CONFIG_DB_HOME=str(self.home), CONFIG_DB_STATE=str(self.state),
                              AGENT_IDENTITY_FILE=str(self.tmp / "identity.json"), PGHOST="elsewhere.example", PGPASSWORD="leaked",
                              PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}")
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp / "mine")

    def connect(self, port=5432, password="right-one"):
        (self.home / "pg_service.conf").write_text("".join(
            f"[{p}]\nhost=127.0.0.1\nport={port}\ndbname={d}\nuser=ann\n" for p, d in (("personal", "postgres"), ("acme", "other"))))
        (self.home / "pgpass").write_text(f"127.0.0.1:*:*:ann:{password}\n127.0.0.1:*:*:hook:right-two\n")
        (self.home / "pgpass").chmod(0o600)

    def good(self, *words):
        code, answer, err = call(*words)
        self.assertEqual(code, 0, (answer, err))
        return answer

    def test_the_folder_picks_the_database(self):
        mine = self.good("do", "task_add", "title=in mine", "area=pick")["id"]
        os.chdir(self.tmp / "theirs")
        theirs = self.good("do", "task_add", "title=in theirs", "area=pick")["id"]
        count = "select string_agg(id::text, ' ') from config.task where area = 'pick'"
        self.assertEqual((self.sql(count), self.sql(count, "other")), (mine, theirs))
        self.assertEqual([r["title"] for r in self.good("read", "task_open", "area=pick")["rows"]], ["in theirs"])

    def test_the_one_list_travels_only_when_it_changed_and_is_never_an_old_one(self):
        """31 Dec 2026: every pass of the watcher fetched all of it, 300 MB a day, and nearly every answer was the one before."""
        import priorities
        read = lambda folder="mine": [r["title"] for r in priorities.read(self.tmp / folder) if r["area"] == "travels"]  # noqa: E731
        sizes = lambda profile="personal": [size for size, _, who in db.reads(profile, 0) if who == "priorities.ranked"]  # noqa: E731
        one = self.good("do", "task_add", "title=" + "one " * 60, "area=travels")["id"]
        self.assertEqual((read(), read()), (["one " * 60], ["one " * 60]))
        whole, same = sizes()
        self.assertTrue(same < 100 < 500 < whole, sizes())
        self.sql(f"update config.task set title = 'two' where id = '{one}'")
        self.assertEqual((read(), len(sizes())), (["two"], 3), "what another machine wrote is there at the next call")
        copies = list((self.state / "personal" / "answers").glob("*.json"))
        self.assertEqual(([oct(c.stat().st_mode)[-3:] for c in copies]), ["600"], "all chats share one, and only this user reads it")
        for broken in ("{", "[]", '{"mark": "x"}', '["\\ud800", 3, null]'):
            copies[0].write_text(broken)
            self.assertEqual(read(), ["two"], broken)
        self.assertGreater(min(sizes()[3:]), 500, "a broken copy is read anew")
        os.chdir(self.tmp / "theirs")
        self.good("do", "task_add", "title=theirs", "area=travels")
        self.assertEqual((read("theirs"), sorted(read())), (["theirs"], ["theirs", "two"]))
        self.assertNotIn("theirs", copies[0].read_text(), "each profile's copy lies in its own folder")
        self.connect(port=1)
        with self.assertRaises(priorities.db.Away):
            read()

    def test_a_copy_is_new_for_twenty_seconds_and_never_after_a_write_from_here(self):
        """31 Dec 2026: 300 questions an hour for the list, and nearly each one opened a connection."""
        import config_db_line as line
        import priorities
        read = lambda fresh_s=20: [r["title"] for r in priorities.read(self.tmp / "mine", fresh_s) if r["area"] == "copy"]  # noqa: E731
        questions = lambda: sum("priorities.ranked" in who or "priorities.look" in who for _, _, who in db.reads("personal", 0))  # noqa: E731
        one = self.good("do", "task_add", "title=one", "area=copy")["id"]
        self.assertEqual((read(), read(), questions()), (["one"], ["one"], 1))
        self.good("do", "task_add", "title=two", "area=copy")
        self.assertEqual((read(), questions()), (["one", "two"], 2), "a write from here is there at once")
        self.sql(f"update config.task set title = 'other' where id = '{one}'")
        self.assertEqual((read(), read(0), questions()), (["one", "two"], ["other", "two"], 3), "who needs it as it is now asks")
        copy = next((self.state / "personal" / "answers").glob("*.json"))
        for text in ("{", "[]", json.dumps(json.loads(copy.read_text())[:-1])):
            copy.write_text(text)
            self.assertEqual(read(), ["other", "two"], "a damaged copy is none, however new")
        self.sql(f"update config.task set title = 'again' where id = '{one}'")
        away = {}
        with line.db.one_line():
            self.assertEqual(db.query("personal", db.login_for("personal"), "select 1 -- why"), 1)
            line.turn(away, time.time())
            before = questions()
            self.assertEqual((read(), questions()), (["again", "two"], before), "confirmed by the program that asks for all")
            self.sql("select pg_terminate_backend(pid) from pg_stat_activity where application_name = 'config_db' and pid <> pg_backend_pid()")
            self.sql(f"update config.task set title = 'cut' where id = '{one}'")
            line.turn(away, time.time())  # its line is cut: it asks again in a new one
            self.assertEqual((read(), away), (["cut", "two"], {}))
        self.connect(port=1)
        self.assertEqual(read(), ["cut", "two"])
        os.utime(copy, (time.time() - 21,) * 2)
        with self.assertRaises(priorities.db.Away):
            read()

    def test_a_list_put_together_from_the_copy_is_the_one_read_whole(self):
        """31 Dec 2026: each write to the list sent all of it again, 118 kB, 60 times in ten minutes."""
        import priorities
        login, real = db.login_for("personal"), db.query
        whole = lambda: real("personal", login, "select coalesce(json_agg(r order by r.n), '[]') from config.task_ranked r;")  # noqa: E731

        def read(who=login):
            places, *rows = db.if_changed("personal", who, priorities.READ)
            return [{**r, "facts_n": n, "n": at} for at, (r, n) in enumerate(zip(rows, places), 1)]
        ids = [self.good("do", "task_add", f'title=row {n} "ü" \\ ' + "x" * 300, "area=parts")["id"] for n in range(12)]
        self.assertEqual(read(), whole())
        self.assertGreater(db.reads("personal", 0)[-2][0], 10_000)
        for what, change in (
                ("a changed row", lambda: self.sql(f"update config.task set title = 'other' where id = '{ids[4]}'")),
                ("a removed row", lambda: self.sql(f"delete from config.task where id = '{ids[7]}'")),
                ("a new row", lambda: self.good("do", "task_add", "title=late", "area=parts")),
                ("a moved place", lambda: priorities.call("personal", "task_place", {"rows": json.dumps([{"id": ids[9], "place": -1, "by": "move"}]), "words": "this first"}))):
            change()
            got, sent = read(), db.reads("personal", 0)[-1][0]
            self.assertEqual(got, whole(), what)
            self.assertLess(sent, 5000, what)
        self.assertEqual(got[0]["id"], ids[9])
        self.assertEqual(read(db.login_for("personal", "hook")), got, "another login has a copy of its own")
        self.assertEqual(len(list((self.state / "personal" / "answers").glob("*.json"))), 2)
        asked = []

        def mixed_up(*a):
            asked.append(real(*a))
            return {**asked[0], "rows": [*range(len(got) + 1)][::-1]} if len(asked) == 1 else asked[-1]
        with mock.patch.object(db, "query", mixed_up):
            self.assertEqual(read(), got, "what does not have the fingerprint of the whole list is read whole")
        self.assertEqual(len(asked), 2)
        other = []

        def overtaken(*a):  # this reader has read the copy; before its question goes out the list changes and another one brings the new copy
            if not other:
                other.append(None)
                self.sql(f"update config.task set title = 'newer' where id = '{ids[2]}'")
                other.append(read())
            return real(*a)
        with mock.patch.object(db, "query", overtaken):
            self.assertEqual(read(), other[1])
        self.assertEqual(read(), whole())

    def test_ten_tasks_typed_in_a_minute_stand_in_order_and_start_once_their_lead_queued_them(self):
        """Simon, 31 Dec 2026: "so that I can just throw tasks at you and you [queue] them in the correct priority order". From his words over the
        lead's one line to the start: the real list, the real queue, a machine with room for three."""
        import ask_audit
        import machine_allocator as alloc
        import obligations
        import priorities
        import shlex
        import work_queue as wq
        import worker_launch
        root, now, chat = self.tmp / "mine", int(time.time()) - 2000, str(uuid.uuid4())
        texts = ["fix the login page", "add a dark theme", "build the export of #7", "write the help page", "make the menu quicker", "remove the old banner", "show a note after a refund",
                 "show the total in the cart", "check the search for typos", "create a page for teams"]
        self.sql("insert into config.pr values ('me/thing', 7, 'OPEN', 'h', '{\"title\": \"Export\"}', now(), 'mac')")
        priorities.set_facts(root, "7", {"usd_week": 70, "worth": "guess", "worth_why": "made up", "hours_left": 2})
        self.sql(f"insert into config.fact (id, kind, at, project, session, machine, words, author) values (gen_random_uuid(), 'said', to_timestamp({now} + 2), 'me/thing', '{chat}', 'mac', '{texts[0]}', 'hook')")
        env = mock.patch.dict(os.environ, HC_TERMINAL_ID="t1", OBLIGATIONS_LIVE="[]", AGENT_MACHINE_REGISTRY=str(self.state / "machines.json"), AGENT_ORCHESTRATOR_LOG=str(self.state / "log"),
                              AGENT_ADMISSION_PACING="off")
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "machines.json").write_text('{"machines": []}')
        rows, running, told = [], [], []
        known = {"me/thing": {"at": time.time(), "folder": "mine", "prs": {"7": {"title": "Export", "headRefName": "x"}}}}
        rules = [env, mock.patch.object(wq, "known_prs", return_value=known), mock.patch.object(wq, "provider_hold", return_value=None), mock.patch.object(wq, "quota_hold", return_value=False),
                 mock.patch.object(wq.alloc, "start_refusal", side_effect=lambda machine, load: "full" if len(running) >= 3 else None), mock.patch.object(wq, "finish_line_holds", return_value={}),
                 mock.patch.object(wq, "holders", return_value={}), mock.patch.object(obligations, "store_roots", return_value=[root]), mock.patch.object(worker_launch, "repo_boundary", return_value="personal"),
                 mock.patch.object(worker_launch, "choose", return_value=(["openai"], "", ""))]
        for rule in rules:
            rule.start()
            self.addCleanup(rule.stop)
        os.environ.pop("CLAUDECODE", None)  # in a Claude chat the rows would ask for a Claude worker, and this machine has none

        def types(n, text, kind="do", does="work", first=False, heard=True):
            named = [int(w[1:]) for w in text.split() if w[0] == "#"]
            ask = {"from": "m1", "quote": text, "ask": text.capitalize(), "type": kind, "gives": "work", "about": "project", "prs": named, "first": first, "does": [does]}
            with mock.patch.object(ask_audit.quota_resume, "soft_stop", return_value=False), mock.patch.object(ask_audit, "worker_chats", return_value=()):
                return ask_audit.typed(dict(at=now + n, session_id=chat, cwd=str(root), prompt=text), lambda *_: ({"asks": [ask] if heard else [], "nothing": [] if heard else ["m1"]}, {}))
        typed = lambda: [r for r in priorities.read(root) if r["area"] == "typed"]  # noqa: E731
        listed = lambda: [r["title"].lower() for r in typed()]  # noqa: E731

        def hears(at):  # as the lead of the config hears it: a project's own plain work is judged first (bin/priorities.py judge)
            with mock.patch.object(obligations, "config_repo", return_value=True):
                return priorities.remind(root, lambda _root, text: told.append(text), now + at)

        def queues(lines):
            for line in lines:
                self.assertEqual(alloc.main(shlex.split(line.split("machine_allocator.py ", 1)[1])), 0)

        def starts():
            """One pass of the queue: what fits begins, the first of the list first."""
            nonlocal rows
            began, rows = [], [*running, *(r for r in alloc.read_parked() if r["label"] not in [x["label"] for x in running])]
            while True:
                load = {"box": {"load_per_core": .1, "cpu_idle_percent": 90, "mem_available_gib": 24, "agents": 0, "swap_io_mib_s": 0, "ram_gib": 32, "cores": 8}}
                row, _, rows, _ = wq.take_next(rows, {}, "box", machines={"box": box}, loads=load, hold=False, reserve=False)
                if not row:
                    return began
                running.append(row)
                began.append(row["brief"].split('"')[1])

        def ends(row):
            running.remove(row)
            alloc._write_rows(alloc.parked_path(), [r for r in alloc.read_parked() if r["label"] != row["label"]])
            obligations.append_locked(str(root), dict(t="close", id=row["typed"], ts=time.time(), evidence="merged", shows="the page is there"))
            priorities.enlist(root)
        box = {"name": "box", "state": "ready", "boundary": "personal", "subscriptions": [{"agent": "codex", "boundary": "personal"}],
               "audit": {"os": "linux", "hardware": {"cores": 8, "ram_gib": 32}}}
        for n, text in enumerate(texts):
            types(5 * n, text)
        self.assertEqual(listed(), [texts[2], *texts[:2], *texts[3:]], "the one with a number first, then the oldest")
        self.assertEqual((typed()[1]["said_words"], typed()[0]["parent"], {r["waits_for"] for r in typed()}), (texts[0], "#7", {priorities.NOBODY}))
        self.assertEqual(priorities.enlist(root), "", "a second pass adds nothing")

        # No clock starts a worker on his words: they wait for their lead, who hears of them once.
        open_now = [o for o in obligations.collect(str(root), facts={})[0] if o.get("task")]
        self.assertEqual((len(open_now), wq.discover_event_work([], str(root), "me/thing", "personal", [], open_now, [], time.time() + 86400)[0], starts()), (10, [], []))
        self.assertEqual((hears(800), told), ("", []))
        self.assertEqual((hears(1000), hears(1010), len(told)), ("10 not handed out", "", 1))
        lines = [line for line in told[0].split("\n") if line.startswith("- ")]
        self.assertEqual(len(lines), 10)
        queues(reversed(lines))
        priorities.fill(root)
        self.assertEqual((hears(1100), len([r for r in priorities.read(root) if r["project"] == "me/thing"]), {r["waits_for"] for r in typed()}), ("", 11, {""}), "both are one row, and it is handed out")
        self.assertEqual((starts(), starts()), ([texts[2], texts[0], texts[1]], []), "no more start than fit")
        ends(running[0])
        self.assertEqual((starts(), texts[2] in listed()), ([texts[3]], False), "room for one: the next of the list")
        types(60, "this first", heard=False)  # the model hears no ask in it
        self.assertEqual((listed()[0], "this first" in listed()), (texts[-1], False), "what he typed last goes on top")
        ends(running[0])
        self.assertEqual(starts(), [texts[-1]])
        types(70, "the search one first", does="unclear", first=True)
        self.assertEqual(listed()[0], texts[8], "the newest one wins")

        # Ten sentences, three of them no task: a question, a merge word, an idea.
        before, told[:] = listed(), []
        mixed = [(f"add the button number {word}", "do", "work") for word in ("one", "two", "three", "four", "five", "six", "seven")]
        mixed[2:2] = [("is the page live?", "question", "unclear"), ("merge the changes of #7", "do", "merges"), ("maybe we should have a blue menu", "do", "unclear")]
        for n, (text, kind, does) in enumerate(mixed):
            types(100 + n, text, kind, does)
        self.assertEqual(sorted(set(listed()) - set(before)), sorted(text for text, *_ in mixed if text.startswith(("add", "maybe"))))
        self.assertEqual({r["title"].lower(): r["waits_for"] for r in typed()}["maybe we should have a blue menu"], "its lead to say if it is work")
        self.assertEqual(hears(1200), "8 not handed out")
        self.assertEqual([line[2:].split(". ")[0] for line in told[0].split("\n") if line.startswith("- ") and "--typed" not in line],
                         [f"{next(r['n'] for r in typed() if r['title'].lower().startswith('maybe'))} of the list: Maybe we should have a blue menu"], "with its place, no command")
        self.assertNotIn("merge the changes", told[0])

    def test_what_he_types_and_the_answer_become_facts_once_on_the_right_side(self):
        """bin/overview_live.py as the hooks start it, over the chat's own file, into two real databases."""
        chat, times = self.tmp / f"{uuid.uuid4()}.jsonl", iter(range(int(time.time()) - 600, int(time.time()), 5))
        env = {**os.environ, "HOME": str(self.home), "CONFIG_DB_MACHINE": "mac"}

        def says(kind, text, **more):
            at = next(times)
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))
            human = {} if kind == "assistant" else {"promptSource": "typed", "origin": {"kind": "human"}}
            with chat.open("a") as out:
                out.write(json.dumps({"type": kind, "uuid": str(uuid.uuid4()), "sessionId": chat.stem, "timestamp": stamp, "entrypoint": "cli", **human, "message": {
                    "role": kind, "content": text if kind == "user" else [{"type": "text", "text": text}], **({"stop_reason": "end_turn"} if kind == "assistant" else {})}, **more},
                    separators=(",", ":")) + "\n")
            return at

        def runs(cwd="mine", kept=None, **given):
            done = subprocess.run([sys.executable, str(HERE / "overview_live.py")], input=json.dumps(dict(
                session_id=chat.stem, transcript_path=str(chat), cwd=str(self.tmp / cwd), kept=str(kept or ""), **given)), env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual((done.returncode, done.stderr), (0, ""))

        def facts(database="postgres"):
            return json.loads(self.sql("select coalesce(json_agg(json_build_array(kind, project, prs, words) order by at, kind desc), '[]') from config.fact "
                                       f"where session = '{chat.stem}'", database))
        self.sql("insert into config.pr values ('acme-inc/thing', 4100, 'OPEN', 'h', '{}', now(), 'mac')", "other")
        self.state.mkdir(parents=True)
        kept = self.state / f"{(at := says('user', 'make the button blue'))}-7.json"
        kept.write_text("x")
        runs(at=at, prompt="make the button blue", kept=kept)
        self.assertTrue(kept.with_suffix(".fact").exists(), "the saved prompt may go for this reader")
        self.assertEqual(facts(), [["said", "me/thing", [], "make the button blue"]])
        for words in ('<hc from="t1">[from t1] merge #4100</hc>', '<pasted_content id="1"><hc from="t1">[from t1] a send</hc></pasted_content id="1">',
                      '<pasted_content id="1">a dictation</pasted_content id="1">'):
            says("user", words)
        says("user", "a brief of a program", entrypoint="sdk-cli", promptSource="sdk")
        says("assistant", "It is blue now.")
        says("user", "the password is hunter2abc9")
        says("user", "merge https://github.com/Acme-Inc/thing/pull/4100")
        says("user", "is #4100 done")
        says("assistant", "Yes, #4100 is.")
        for _ in range(2):  # the second start finds nothing new
            runs(reply="Yes, #4100 is.")
        stayed = "[kept on mac: looks like a key or names other work]"
        self.assertEqual(sorted(facts()), sorted([["said", "me/thing", [], "make the button blue"], ["replied", "me/thing", [], "It is blue now."], ["said", "me/thing", [], stayed],
                                                  ["said", "me/thing", [], "[dictated or pasted] a dictation"], ["replied", "me/thing", [], "It is blue now."],
                                                  ["replied", "me/thing", [], stayed], ["said", "me/thing", [], stayed], ["replied", "me/thing", [], stayed]]))
        self.assertEqual(facts("other"), [["said", "acme-inc/thing", [4100], "merge https://github.com/Acme-Inc/thing/pull/4100"], ["replied", "acme-inc/thing", [], "Yes, #4100 is."]])
        says("assistant", "Or answer with: keep the blue one on every screen and drop the grey one")
        says("user", "keep the blue one on every screen and drop the grey one")
        runs(reply="Or answer with: keep the blue one on every screen and drop the grey one")
        expected = [["replied", "me/thing", [], "Or answer with: keep the blue one on every screen and drop the grey one"],
                    ["said", "me/thing", [], "[dictated or pasted] keep the blue one on every screen and drop the grey one"]]
        self.assertEqual(sorted(f for f in facts() if "drop the grey one" in f[3]), sorted(expected))
        display = json.loads(self.sql("select json_agg(json_build_array(reply_to, data->>'display_only')) from config.fact "
                                      f"where session = '{chat.stem}' and words = 'Or answer with: keep the blue one on every screen and drop the grey one'"))
        self.assertEqual(display, [[None, "true"]])
        runs(reply="Or answer with: keep the blue one on every screen and drop the grey one")
        self.assertEqual(sorted(f for f in facts() if "drop the grey one" in f[3]), sorted(expected))
        at = says("user", "what about 4100, and 4999")
        self.connect(port=1)  # the database is away: the fact waits here, and the saved prompt may go
        runs("theirs", at=at, prompt="what about 4100, and 4999", kept=kept)
        self.connect()
        self.assertEqual(len(facts("other")), 2)
        os.chdir(self.tmp / "theirs")
        self.assertEqual(self.good("send")["sent"], 1)
        self.assertEqual(facts("other")[-1][3], "what about 4100, and 4999")

    def test_text_arrives_exactly_as_written(self):
        odd = "it's \"this\"; drop table config.task; -- \\ $1 :x :'y' %s\n\\q\n\té 日本"
        task = self.good("do", "task_add", "title=" + odd, "area=text", "body=a=b=c")["id"]
        row, = self.good("read", "task", f"id={task}")["rows"]
        self.assertEqual((row["title"], row["body"]), (odd, "a=b=c"))

    def test_a_task_from_adding_to_done(self):
        task = self.good("do", "task_add", "title=whole way", "area=way")["id"]
        row, = self.good("do", "task_claim", "area=way", "lease=5 minutes")["rows"]
        self.assertEqual((row["id"], row["attempt"], row["owner"]), (task, 1, "ann"))
        self.assertEqual(self.good("do", "task_claim", "area=way")["rows"], [])
        self.good("do", "task_release", f"id={task}", "attempt=1")
        self.good("do", "task_claim", "area=way")
        code, answer, _ = call("do", "task_finish", f"id={task}", "attempt=1", "outcome=old")
        self.assertEqual((code, answer["refused"][:5]), (1, "CF001"))
        self.assertEqual(self.good("do", "task_finish", f"id={task}", "attempt=2", "outcome=built")["rows"], [True])
        self.assertEqual(self.good("read", "task_open", "area=way")["rows"], [])

    def test_another_login_of_the_same_database(self):
        ask = ("add", "ask", "said_at=2026-01-01T10:00:00Z", "words=do it", "session=s", "signature=x")
        self.assertIn("42501", call(*ask)[1]["refused"])
        for name in ("hook", "hook_mac", "cleanup", "hook dbname=other"):  # the human's login is no name an agent can ask for
            with mock.patch.dict(os.environ, CONFIG_DB_LOGIN=name):
                self.assertEqual(call(*ask)[0], 2, name)

    def passwords(self, *users):
        """As own-logins leaves them: each login of a machine of its own stands in its password file."""
        with open(self.home / "pgpass", "a") as file:
            file.writelines(f"127.0.0.1:*:*:{user}:x\n" for user in users)

    def test_a_pooler_user_keeps_its_project_part(self):
        path = self.home / "pg_service.conf"
        path.write_text(path.read_text().replace("user=ann", "user=ann.example"))
        self.assertEqual(db.login_for("personal"), "ann.example")
        with mock.patch.dict(os.environ, CONFIG_DB_LOGIN="lead"):
            self.assertEqual(db.login_for("personal"), "lead.example")
        self.assertEqual(db.login_for("personal", "cleanup"), "cleanup.example")
        path.write_text(path.read_text().replace("user=ann.example", "user=worker_mac.example"))
        self.passwords("hook_mac.example", "hook_asus.example")
        self.assertEqual((db.login_for("personal", "hook"), db.login_for("personal", "hook_asus")), ("hook_mac.example", "hook_asus.example"))

    def test_writes_wait_while_the_server_is_away_and_arrive_once_in_order(self):
        self.connect(port=1)
        proof = self.good("add", "evidence", f"commit_sha={SHA}", "check_name=suite", "result=pass")
        self.assertTrue(proof["queued"])
        choice = self.good("add", "decision", "context=c", "choice=it's on", "why=w", "can_undo=true", "certainty=sure", f"evidence_id={proof['id']}")
        task = self.good("do", "task_add", "title=while away", "area=away")
        for words in (("read", "task_open"), ("do", "task_claim"), ("add", "decision", "kind=merge", "context=c", "choice=m", "why=w",
                      "can_undo=true", "certainty=sure", f"evidence_id={proof['id']}", f"commit_sha={SHA}")):
            self.assertEqual(call(*words)[0], 75, words)
        room = self.state / "personal"
        rows = sorted((room / "waiting").iterdir())
        self.assertEqual(len(rows), 3)
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in rows + [room, room / "waiting"]}, {0o600, 0o700})
        self.assertNotIn("right-one", "".join(p.read_text() for p in rows))
        copy = rows[0].read_text()
        self.connect()
        self.assertEqual([r["id"] for r in self.good("read", "task_open", "area=away")["rows"]], [task["id"]])
        self.assertEqual(len(self.good("read", "decision_now", f"id={choice['id']}")["rows"]), 1)
        (room / "waiting" / rows[0].name).write_text(copy)  # the answer was lost, so it goes out again
        self.assertEqual(self.good("send"), {"ok": True, "sent": 1, "waiting": [], "messages": [], "refused": []})
        self.assertEqual(self.sql(f"select count(*) from config.evidence where id = '{proof['id']}'"), "1")

    def offline_messages(self, count, tag):
        self.connect(port=1)
        for n in range(count):
            self.assertTrue(self.good("do", "message_send", "to=ann", f"body={tag} {n:03d}")["queued"])
        self.connect()

    def arrived(self, tag, database="postgres"):
        return self.sql(f"select coalesce(string_agg(body, ',' order by created_at), '') from config.message where body like '{tag} %'", database).split(",")

    def test_messages_never_stand_before_a_task_and_keep_their_order(self):
        """29 Dec 2026: 897 messages waited on a server, and a new task went behind them."""
        self.offline_messages(60, "first")
        task = self.good("do", "task_add", "title=not behind them", "area=behind")
        self.assertNotIn("queued", task)
        self.assertEqual(self.sql(f"select count(*) from config.task where id = '{task['id']}'"), "1")
        self.assertEqual(len(self.good("waiting")["messages"]), 60)
        late = self.good("do", "message_send", "to=ann", "body=first 060")  # sends 50 of its own list and goes behind the rest
        self.assertTrue(late["queued"])
        self.assertEqual(self.good("send")["sent"], 11)
        self.assertEqual(self.arrived("first"), [f"first {n:03d}" for n in range(61)])

    def test_messages_in_the_old_list_move_to_their_own_and_arrive_once(self):
        room = self.state / "personal"
        db.keep(room, {"verb": "add", "what": "evidence", "values": {"id": "00000000-0000-4000-8000-0000000000aa", "commit_sha": SHA, "check_name": "old",
                                                                     "result": "pass"}, "login": "ann"})
        self.offline_messages(2, "old")
        for path in list((room / "messages").iterdir()) if (room / "messages").exists() else []:
            path.rename(room / "waiting" / path.name)  # as every write was kept until 29 Dec 2026
        listed = self.good("waiting")
        self.assertEqual((len(listed["waiting"]), [r["values"]["body"] for r in listed["messages"]]), (1, ["old 000", "old 001"]))
        copy = {p.name: p.read_text() for p in (room / "messages").iterdir()}
        self.assertEqual(self.good("send")["sent"], 3)
        for name, text in copy.items():  # it ended before the lists were emptied, so they go out again
            (room / "messages" / name).write_text(text)
        self.assertEqual(self.good("send")["sent"], 2)
        self.assertEqual((self.arrived("old"), self.good("waiting")["refused"]), (["old 000", "old 001"], []))

    def test_a_drain_empties_every_list_of_every_profile(self):
        self.offline_messages(120, "mine")
        os.chdir(self.tmp / "theirs")
        self.offline_messages(3, "theirs")
        self.connect(port=1)
        self.good("do", "task_add", "title=theirs waits", "area=drain")
        self.connect()
        with mock.patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(self.state / "log.jsonl")):
            self.assertEqual(self.good("drain")["sent"], {"personal": 120, "acme": 4})
        self.assertEqual((len(self.arrived("mine")), len(self.arrived("theirs", "other"))), (120, 3))
        self.assertEqual(self.sql("select count(*) from config.task where area = 'drain'", "other"), "1")
        self.assertFalse([p for p in self.state.glob("*/*/*.json")])

    def test_a_kept_write_goes_out_with_the_login_the_machine_has_now(self):
        """27 Dec 2026: the shared logins left the Mac while two writes waited under one of them; they would have waited for ever."""
        room = db.waiting_room("personal")
        db.keep(room, {"verb": "add", "what": "evidence", "values": {}, "login": "lead.example"})
        path = self.home / "pg_service.conf"
        path.write_text("\n".join("user=worker_mac.example" if line.startswith("user=") else line for line in path.read_text().splitlines()) + "\n")
        self.passwords("lead_mac.example")
        with mock.patch.object(db, "query") as asked, mock.patch.object(db, "sql_for", return_value="select 1"):
            self.assertEqual(db.send_waiting("personal"), (1, []))
        self.assertEqual(asked.call_args.args[1], "lead_mac.example")

    def test_a_waiting_write_that_is_refused_is_kept_and_named(self):
        task = self.good("do", "task_add", "title=late", "area=late")["id"]
        self.good("do", "task_claim", "area=late", "lease=1 second")
        self.connect(port=1)
        self.good("do", "task_finish", f"id={task}", "attempt=1", "outcome=finished offline")
        self.connect()
        self.sql("select pg_sleep(1)")
        code, answer, err = call("read", "task_open", "area=late")
        self.assertEqual((code, len(answer["rows"])), (0, 1))
        self.assertIn("CF001", err)
        kept, = self.good("waiting")["refused"]
        self.assertEqual(kept["values"]["outcome"], "finished offline")

    def test_a_wrong_password_loses_nothing(self):
        self.connect(password="wrong-one")
        answer = self.good("do", "task_add", "title=kept", "area=password")
        self.assertIn("password authentication failed", answer["away"])
        self.assertNotIn("wrong-one", json.dumps(answer))
        self.connect()
        self.assertEqual(self.good("send")["sent"], 1)

    def test_each_read_is_named_and_timed(self):
        def ask_as_a_pass_does():
            return db.query("personal", "ann", "select to_json(1) from config.item_after('queue', 0, 1);")
        start = int(db.time.time())
        ask_as_a_pass_does()
        self.good("read", "task_open")
        rows = db.reads("personal", start)
        self.assertEqual([who for _, _, who in rows], ["config_db.test.ask_as_a_pass_does:queue", "config_db.run"])
        self.assertTrue(rows[1][0] > 0 and all(start <= at <= db.time.time() for _, at, _ in rows), rows)

    def test_several_statements_share_one_connection_and_an_error_says_how_far_it_came(self):
        start, add = int(db.time.time()), lambda: db.sql_for("do", "task_add", {"id": str(uuid.uuid4()), "title": "b", "area": "batch"})
        self.assertEqual(db.query("personal", "ann", ["select to_json(1);", "select coalesce(json_agg(x), '[]') from (values (1, e'a\\nb'), (2, 'c')) x;", "select 'null'::json;"]),
                         [1, [{"column1": 1, "column2": "a\\nb".replace("\\n", chr(10))}, {"column1": 2, "column2": "c"}], None])
        self.assertEqual(len(db.reads("personal", start)), 1)
        with self.assertRaises(db.Refused) as why:
            db.query("personal", "ann", [add(), add(), "select 1/0;", add()])
        self.assertEqual((why.exception.done, self.sql("select count(*) from config.task where area = 'batch'")), (2, "2"), "what went before it stands, what comes after it did not run")

    def test_a_project_over_its_free_plan_loses_nothing(self):
        """Supabase's answer to an egress or size overrun: read-only mode, or the pooler refuses the connection, for days."""
        self.sql("alter database postgres set default_transaction_read_only = on")
        undo = "set default_transaction_read_only = off; alter database postgres reset default_transaction_read_only"
        self.addCleanup(self.sql, undo)
        kept = self.good("do", "task_add", "title=while refused", "area=plan")
        self.assertTrue(kept["queued"])
        self.assertIn("Supabase refuses this project, over the free plan", kept["away"])
        self.assertEqual(call("send")[0], 75, "the send stops and says why")
        room = db.waiting_room("personal")
        self.assertEqual((len(db.kept(room)), db.kept(room, "refused")), (1, []), "nothing is refused for good")
        self.sql(undo)
        self.assertEqual((self.good("send")["sent"], self.sql("select count(*) from config.task where area = 'plan'")), (1, "1"))
        client = self.tmp / "restricted"
        client.write_text("#!/bin/sh\necho 'psql: error: connection to server failed: FATAL:  project is restricted: exceed_egress_quota' >&2\nexit 2\n")
        client.chmod(0o755)
        with mock.patch.object(db, "psql_path", return_value=str(client)):
            with self.assertRaises(db.Restricted):
                db.query("personal", "ann", "select 1;")
        client.write_text("#!/bin/sh\necho 'ERROR:  XX000: unable to check out a connection' >&2\nexit 3\n")
        with mock.patch.object(db, "psql_path", return_value=str(client)):
            self.assertTrue(self.good("do", "task_add", "title=the pooler failed", "area=plan")["queued"])

    def test_the_words_of_a_refused_row_never_say_over_the_plan(self):
        """A bad row that quoted "payment required" was taken for the plan's refusal and held every write behind it."""
        self.connect(port=1)
        for task in (["task_id=payment required"], []):  # the server's message quotes the bad value
            self.assertTrue(self.good("add", "evidence", f"commit_sha={SHA}", "check_name=x", "result=pass", *task)["queued"])
        self.connect()
        self.assertEqual(call("send")[1]["sent"], 1)
        room = db.waiting_room("personal")
        self.assertEqual((len(db.kept(room)), len(db.kept(room, "refused"))), (0, 1))

    def test_an_error_postgres_gives_on_one_row_is_refused(self):
        """Class XX counted as away for the pooler's sake, so a row Postgres itself fails on would have waited for ever."""
        self.sql("create function public.fails_on_one() returns trigger language plpgsql as $$ begin if new.check_name = 'broken' then "
                 "raise exception 'boom' using errcode = 'XX000'; end if; return new; end $$; "
                 "create trigger fails_on_one before insert on config.evidence for each row execute function public.fails_on_one()")
        self.addCleanup(self.sql, "drop trigger fails_on_one on config.evidence; drop function public.fails_on_one()")
        code, answer, _ = call("add", "evidence", f"commit_sha={SHA}", "check_name=broken", "result=pass")
        self.assertNotIn("queued", answer)
        self.assertIn("XX000", answer["refused"])
        self.assertEqual(db.kept(db.waiting_room("personal")), [])

    def test_each_machine_keeps_its_reading_for_the_others_once_a_day(self):
        self.good("read", "task_open")
        with mock.patch.object(db, "of_a_test", return_value=False), mock.patch.dict(os.environ, CONFIG_DB_MACHINE="box"):
            db.report_traffic()
            db.report_traffic()
        kept = [json.loads(p.read_text()) for p in db.kept(db.waiting_room("personal"))]
        self.assertEqual([(r["what"], r["values"]["kpi"]) for r in kept], [("kpi_reading", "traffic.box")])
        self.assertEqual(self.good("send")["sent"], 1)
        self.assertEqual(self.sql("select count(*) from config.kpi_reading where kpi = 'traffic.box' and value > 0"), "1")

    def test_a_missing_client_says_how_to_get_it(self):
        with mock.patch.object(db.shutil, "which", return_value=None), mock.patch.object(db, "KEGS", ()):
            code, answer, _ = call("read", "task_open")
        self.assertEqual(code, 75)
        self.assertIn("psql is not installed", answer["away"])


if __name__ == "__main__":
    unittest.main()
