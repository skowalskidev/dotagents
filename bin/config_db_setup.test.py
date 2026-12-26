#!/usr/bin/env python3
"""Tests for bin/config_db_setup.py on a throwaway local Postgres: a set-up from nothing, a second run, a second machine,
drift, backup and restore. The Supabase CLI is a stand-in here that runs the same files through psql and fails if a
password is on its command line. Skipped without Docker or the image, or failed when CONFIG_DB_REQUIRED=1."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


st, shared = load("config_db_setup", "config_db_setup.py"), load("config_db_test", "config_db.test.py")
cs, db = st.cs, st.db
OWNER = "throwaway"
SETUP = ("setup", "personal", "--host", "127.0.0.1", "--port", "5432", "--owner", "postgres")


def call(*words, typed=OWNER):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), mock.patch.object(st.sys.stdin, "isatty", return_value=True, create=True), \
            mock.patch.object(st.getpass, "getpass", return_value=typed):
        code = st.main(list(words))
    return code, out.getvalue()


class Alone(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "identity.json").write_text(json.dumps({"profiles": {"personal": {"owner": True}, "acme": {"class": "work", "match": ["Acme-Inc"]}}}))
        env = mock.patch.dict(os.environ, CONFIG_DB_HOME=str(self.tmp / "home"), CONFIG_DB_STATE=str(self.tmp / "state"),
                              AGENT_IDENTITY_FILE=str(self.tmp / "identity.json"))
        env.start()
        self.addCleanup(env.stop)

    def test_without_a_database_the_check_says_so_and_does_not_fail(self):
        with mock.patch.object(db, "psql_path", return_value="/x/psql"):
            code, said = call("check")
        self.assertEqual(code, 0, said)
        for profile in ("personal", "acme"):
            self.assertIn(f"SKIP  {profile}: no database set up here", said)

    def test_the_nightly_backup_covers_each_database_and_one_fault_costs_the_other_nothing(self):
        log = self.tmp / "orchestrator-log.jsonl"
        def backup(profile):
            if profile == "personal":
                raise st.Stop("no backup made: the server is away")
        with mock.patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(log)):
            self.assertEqual(st.nightly(), "no database on this machine")
            self.assertFalse(log.exists())
            with mock.patch.object(st, "services", return_value={"personal": {}, "acme": {}}), mock.patch.object(st, "backup", side_effect=backup), \
                    mock.patch.object(st, "tidy", return_value=4):
                said = st.nightly()
        self.assertEqual(said, "1 made, 4 old rows moved to a file; FAILED personal: no backup made: the server is away")
        row = json.loads(log.read_text())
        self.assertEqual((row["t"], row["made"], row["tidied"], row["failed"]), ("config-backup", 1, 4, 1))

    def test_a_bad_address_level_profile_or_no_terminal_stops_before_anything_runs(self):
        with mock.patch.object(st.subprocess, "run", side_effect=AssertionError("ran a program")), mock.patch.object(db, "psql_path"):
            for words, why in ((("setup", "nobody", *SETUP[2:]), "no profile"), ((*SETUP, "--login", "ann:boss"), "name:level"),
                               ((*SETUP[:3], "h user=postgres", *SETUP[4:]), "no database address"), ((*SETUP, "--ca", "/none"), "no file")):
                code, said = call(*words)
                self.assertEqual(code, 1)
                self.assertIn(why, said)
            with mock.patch.object(st.sys, "stdin", io.StringIO(OWNER)), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(st.main(list(SETUP)), 1)
            self.assertIn("hidden prompt", err.getvalue())

    def test_the_pooler_port_and_user_forms(self):
        self.assertEqual((st.session_port(6543), st.session_port(5433)), (5432, 5433))
        self.assertEqual((st.full_name("ann", "postgres.example"), st.full_name("ann", "postgres")), ("ann.example", "ann"))


class Guide(unittest.TestCase):
    def test_every_command_and_link_target_in_the_guide_exists(self):
        guide = (cs.ROOT / "references/config-database.md").read_text()
        helps = {}
        for tool, word in set(re.findall(r"(config_db(?:_setup)?\.py) ([a-z]+)", guide)):
            args = [word, "--help"] if tool == "config_db_setup.py" else ["--help"]
            done = subprocess.run([sys.executable, str(HERE / tool), *args], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, f"{tool} {word}")
            self.assertIn(word, done.stdout)
            helps[tool, word] = done.stdout
        self.assertGreaterEqual(len(helps), 6)
        for option in set(re.findall(r"`?(--(?:host|owner|ca|login|new-passwords|port)[a-z-]*)", guide)):
            self.assertIn(option, helps["config_db_setup.py", "setup"])
        schema = (cs.ROOT / cs.PAGE).read_text()
        for thing in re.findall(r"config_db\.py (?:do|read|add) (\w+)", guide):
            self.assertIn(f"`{thing}`", schema)


class Real(unittest.TestCase):
    def setUp(self):
        server = cs.empty_database()
        try:
            self.owner = server.__enter__()
        except cs.CannotRun as why:
            if os.environ.get("CONFIG_DB_REQUIRED") == "1":
                raise
            raise unittest.SkipTest(str(why))
        self.addCleanup(server.__exit__, None, None, None)
        shared.check_passwords(self.owner.container)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        shared.image_client(self.tmp / "bin", self.owner.container)
        tool = self.tmp / "bin/supabase"
        tool.write_text(f"""#!/bin/bash
echo "$@" >> {self.tmp}/argv
[ "$1 $2 $PGPASSWORD" = "db push {OWNER}" ] || {{ echo "wrong call" >&2; exit 9; }}
sql() {{ psql -X -q -At -v ON_ERROR_STOP=1 "host=127.0.0.1 user=postgres dbname=postgres" "$@"; }}
sql -c "create schema if not exists done; create table if not exists done.f (n text primary key)" || exit 1
for f in supabase/migrations/*.sql; do
  n=$(basename $f)
  [ -n "$(sql -c "select 1 from done.f where n = '$n'")" ] || {{ sql --single-transaction -f - < $f && sql -c "insert into done.f values ('$n')"; }} || exit 1
done
""")
        tool.chmod(0o755)
        (self.tmp / "identity.json").write_text(json.dumps({"profiles": {"personal": {"owner": True}}}))
        self.machine("one")
        home = mock.patch.object(st.config_home, "is_home", side_effect=lambda: (self.home, "a test"))
        self.home = True
        home.start()
        self.addCleanup(home.stop)
        env = mock.patch.dict(os.environ, PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}", PGPASSWORD="leaked", PGHOST="elsewhere.example",
                              CONFIG_DB_SUPABASE=str(tool), AGENT_IDENTITY_FILE=str(self.tmp / "identity.json"))
        env.start()
        self.addCleanup(env.stop)

    def machine(self, name):
        env = mock.patch.dict(os.environ, CONFIG_DB_HOME=str(self.tmp / name / "home"), CONFIG_DB_STATE=str(self.tmp / name / "state"))
        env.start()
        self.addCleanup(env.stop)

    def test_from_an_empty_database_to_all_pass_then_drift_is_seen(self):
        code, said = call(*SETUP)
        self.assertIn("new passwords for: cleanup, hook, lead, orchestrator, worker", said)
        self.assertEqual((code, "FAIL" in said, len(st.backups("personal"))), (0, False, 1), said)  # the first backup is part of the set-up
        self.assertEqual(call("backup")[0], 0)
        code, said = call("check")
        self.assertEqual((code, said.count("PASS"), "FAIL" in said, "SKIP" in said), (0, 11, False, False), said)
        with unittest.mock.patch.object(st, "SIZE_ALARM", 1000):
            code, said = call("check")
        self.assertEqual(code, 1)
        self.assertRegex(said, r"FAIL  personal: it has room: it holds \d+ MB, most of it in \w+ 0 MB, \w+ 0 MB: shorten the time")
        # No secret on a command line, on screen or readable by others.
        home, words = db.files(), [line.rsplit(":", 1)[1] for line in st.pass_lines()]
        self.assertEqual(len(set(words)), 5)
        seen = said + (self.tmp / "argv").read_text() + "".join(p.read_text() for p in st.backups("personal"))
        self.assertFalse([w for w in words + [OWNER] if w in seen])
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in [*home.iterdir(), *st.backups("personal")]}, {0o600})
        self.assertNotIn(OWNER, "".join(p.read_text() for p in home.iterdir()))
        # The agents' command works at once.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(db.main(["do", "task_add", "title=first"]), 0)
        self.assertEqual(json.loads(out.getvalue())["rows"], [True])
        # A second run changes nothing; a new login is added without touching the others.
        before = (home / "pgpass").read_text()
        self.assertIn("new passwords for: none", call(*SETUP)[1])
        self.assertEqual((home / "pgpass").read_text(), before)
        self.assertIn("new passwords for: scout\n", call(*SETUP, "--login", "scout:lead")[1])
        self.assertTrue((home / "pgpass").read_text().startswith(before))
        # A change by hand in the live database is a fault.
        self.assertEqual(self.owner("alter table config.task add column extra text; grant usage on schema config to anon").returncode, 0)
        code, said = call("check")
        self.assertEqual(code, 1)
        self.assertIn("FAIL  personal: the database is what the SQL files make", said)
        self.assertIn("FAIL  personal: public roles reach nothing: anon", said)

    def test_old_rows_go_to_a_file_and_nothing_else_goes(self):
        call(*SETUP)
        made = self.owner("""
            insert into config.ask (said_at, words, session, signature, author) values (now(), 'keep it', 's', 'x', 'hook');
            insert into config.task (id, title, status, owner, outcome, finished_at, created_by, ask_id) values
              (gen_random_uuid(), 'old', 'done', 'worker', 'ok', now() - interval '91 days', 'worker', null),
              (gen_random_uuid(), 'old, answers him', 'done', 'worker', 'ok', now() - interval '91 days', 'worker', (select id from config.ask)),
              (gen_random_uuid(), 'fresh', 'done', 'worker', 'ok', now() - interval '89 days', 'worker', null);
            insert into config.message (id, from_agent, to_agent, body, read_at) values
              (gen_random_uuid(), 'lead', 'worker', 'old read', now() - interval '31 days'),
              (gen_random_uuid(), 'lead', 'worker', 'old unread', null),
              (gen_random_uuid(), 'lead', 'worker', 'old read two', now() - interval '40 days')""")
        self.assertEqual(made.returncode, 0, made.stderr)
        with mock.patch.object(st, "TIDY_ROWS", 1):
            self.assertEqual(st.tidy("personal"), 3)
        self.assertEqual(st.tidy("personal"), 0)
        left = lambda what, table: sorted(db.query("personal", "orchestrator", f"select json_agg({what}) from config.{table};"))  # noqa: E731
        self.assertEqual((left("title", "task"), left("body", "message")), (["fresh", "old, answers him"], ["old unread"]))
        files = sorted((db.waiting_room("personal") / "archive").iterdir())
        kept = [json.loads(line) for f in files for line in f.read_text().splitlines()]
        self.assertEqual(sorted(r.get("body") if "to_agent" in r else r["title"] for r in kept), ["old", "old read", "old read two"])
        self.assertEqual({stat.S_IMODE(f.stat().st_mode) for f in files}, {0o600})

    def test_a_second_machine_never_locks_the_first_one_out(self):
        call(*SETUP)
        first = {f: (db.files() / f).read_bytes() for f in ("pgpass", "pg_service.conf")}
        self.machine("two")
        code, said = call(*SETUP)
        self.assertEqual(code, 1)
        self.assertIn("already had a password on another machine", said)
        self.assertIn("no password here for worker", said)
        for name, data in first.items():
            (db.files() / name).write_bytes(data)
            (db.files() / name).chmod(0o600)
        self.home = False  # a server keeps no backups, and its check says so instead of failing
        code, said = call("check")
        self.assertEqual((code, "SKIP  personal: backup is under 26 h old: the home machine keeps the backups" in said), (0, True), said)
        self.home = True
        self.assertIn("FAIL  personal: backup is under 26 h old: none yet", call("check")[1])

    def test_a_wrong_owner_password_changes_nothing(self):
        code, said = call(*SETUP, typed="wrong-word")
        self.assertEqual(code, 1)
        self.assertIn("password authentication failed", said)
        self.assertNotIn("wrong-word", said)
        self.assertFalse(db.files().exists())


if __name__ == "__main__":
    unittest.main()
