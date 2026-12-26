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
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

HERE = Path(__file__).resolve().parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


st, shared = load("config_db_setup", "config_db_setup.py"), load("config_db_test", "config_db.test.py")
cs, db, account = st.cs, st.db, st.account
OWNER, KEY = "throwaway", "sbp_testkey"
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
            with mock.patch.object(st.config_home, "is_home", return_value=(False, "a test")), mock.patch.object(st, "services", return_value={"personal": {}, "acme": {}}), mock.patch.object(st, "backup", side_effect=backup), \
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
if [ "$1" = login ]; then echo {KEY} > "$SUPABASE_HOME/access-token"; exit; fi
[ "$1 $2" = "db push" ] && [ -n "$PGPASSWORD" ] || {{ echo "wrong call" >&2; exit 9; }}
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
        self.assertEqual((code, said.count("PASS"), "FAIL" in said, "SKIP" in said), (0, 12, False, True), said)
        self.assertRegex(said, r"SKIP  personal: a new machine finds the connection in the Vault: only a Supabase project")
        with unittest.mock.patch.object(st, "SIZE_ALARM", 1000):
            code, said = call("check")
        self.assertEqual(code, 1)
        self.assertRegex(said, r"FAIL  personal: it has room: it holds \d+ MB, most of it in \w+ 0 MB, \w+ 0 MB: shorten the time")
        # No secret on a command line, on screen or readable by others.
        home, words = db.files(), list(st.words_here("127.0.0.1", "postgres").values())
        self.assertEqual((len(set(words)), words.count(OWNER)), (6, 1))
        seen = said + (self.tmp / "argv").read_text() + "".join(p.read_text() for p in st.backups("personal"))
        self.assertFalse([w for w in words if w in seen])
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in [*home.iterdir(), *st.backups("personal")]}, {0o600})
        # The agents' command works at once.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(db.main(["do", "task_add", "title=first"]), 0)
        self.assertEqual(json.loads(out.getvalue())["rows"], [True])
        # A second run changes nothing; a new login is added without touching the others.
        before = (home / "pgpass").read_text()
        self.assertIn("new passwords for: none", call(*SETUP, typed="not asked again")[1])
        lines = lambda text: sorted(text.splitlines())  # noqa: E731
        self.assertEqual(lines((home / "pgpass").read_text()), lines(before))
        self.assertIn("new passwords for: scout\n", call(*SETUP, "--login", "scout:lead")[1])
        self.assertLessEqual(set(before.splitlines()), set((home / "pgpass").read_text().splitlines()))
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

    def test_new_sql_files_run_without_a_human_after_a_backup(self):
        call(*SETUP)
        self.assertFalse(st.update("personal"))
        self.assertEqual(len(st.backups("personal")), 1)
        real, said = st.part_same, iter([st.Stop("new files"), None])
        with mock.patch.object(st, "part_same", side_effect=lambda p: (_ for _ in ()).throw(e) if (e := next(said)) else None), \
                mock.patch.object(st, "backup") as saved, mock.patch.object(st, "run_files", wraps=st.run_files) as ran:
            self.assertTrue(st.update("personal"))
        self.assertEqual((saved.call_count, ran.call_args.args[1:]), (1, ("postgres", OWNER)))
        real("personal")
        with mock.patch.object(st.sys, "stdin", io.StringIO("select 40 + 2;")), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(st.main(["sql", "personal"]), 0)
        self.assertEqual(out.getvalue().strip(), "42")
        # Without the owner's password it says what to do and changes nothing.
        kept = [line for line in st.pass_lines() if "postgres:postgres" not in line]
        (db.files() / "pgpass").write_text("\n".join(kept) + "\n")
        with mock.patch.object(st, "part_same", side_effect=st.Stop("new files")), self.assertRaisesRegex(st.Stop, "setup personal"):
            st.update("personal")


class Cloud(Real):
    """The way with an account's key, against a stand-in of Supabase's Management API whose SQL goes to the same throwaway Postgres."""
    test_from_an_empty_database_to_all_pass_then_drift_is_seen = test_old_rows_go_to_a_file_and_nothing_else_goes = None
    test_a_second_machine_never_locks_the_first_one_out = test_a_wrong_owner_password_changes_nothing = None
    test_new_sql_files_run_without_a_human_after_a_backup = None

    def setUp(self):
        super().setUp()
        cloud = self.cloud = dict(orgs=[dict(slug="acme", name="Acme Inc")], projects=[], members={"acme": 4}, plan="free", calls=[], state="ACTIVE_HEALTHY")
        def run(text, *flags):  # not as the owner, whose password changes here
            return self.owner(text, *flags, user="supabase_admin")

        class Server(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def answer(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
                path = self.path.split("/")[2:]
                cloud["calls"].append((self.command, self.path))
                if self.headers["Authorization"] != "Bearer " + KEY:
                    return 401, {"message": "bad key"}
                if path == ["organizations"]:
                    if self.command == "POST":
                        cloud["orgs"].append(dict(slug="own", name=body["name"]))
                        return 201, cloud["orgs"][-1]
                    return 200, cloud["orgs"]
                if path[0] == "organizations":
                    return 200, [{}] * cloud["members"].get(path[1], 1) if path[2:] else dict(plan=cloud["plan"])
                if path == ["projects"]:
                    if self.command == "POST":
                        cloud["projects"].append(dict(ref="abc", name=body["name"], organization_slug=body["organization_slug"]))
                        run(f"alter role postgres password '{body['db_pass']}'")
                        return 201, cloud["projects"][-1]
                    return 200, cloud["projects"]
                row = next(p for p in cloud["projects"] if p["ref"] == path[1])
                if path[2:] == ["restore"]:
                    cloud["state"] = "ACTIVE_HEALTHY"
                    return 201, {}
                if path[2:] == ["config", "database", "pooler"]:
                    return 200, [dict(database_type="PRIMARY", db_host="127.0.0.1", db_name="postgres", db_port=6543)]
                if path[2:] == ["database", "password"]:
                    return 200, run(f"alter role postgres password '{body['password']}'") and {}
                if path[2:] == ["database", "query"]:
                    text = body["query"]
                    for n, value in reversed(list(enumerate(body["parameters"], 1))):
                        text = text.replace(f"${n}", db.literal(value))
                    done = run(f"with q as ({text}) select coalesce(json_agg(q), '[]') from q" if text.startswith("select") and "vault.create" not in text
                               and "vault.update" not in text else text, "-At")
                    return (400, {"message": done.stderr}) if done.returncode else (201, json.loads(done.stdout) if done.stdout.startswith("[") else [])
                if self.command == "PATCH":
                    row["name"] = body["name"]
                return 200, dict(row, status=cloud["state"])

            def do_GET(self):
                code, said = self.answer()
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(said).encode())
            do_POST = do_PATCH = do_GET
        server = HTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        # The throwaway Postgres has no pooler and no TLS: the two places that name them are set back.
        def address(word, ref):
            return dict(host="127.0.0.1", port="5432", dbname="postgres"), "postgres"
        plain = st.as_owner, st.run_files, st.write_files
        self.during(mock.patch.multiple(account, address=address, certificate=lambda profile, text="": "/dev/null"))
        self.during(mock.patch.multiple(
            st, as_owner=lambda s, *a: plain[0]({k: v for k, v in s.items() if not k.startswith("ssl")}, *a),
            run_files=lambda s, *a: plain[1]({k: v for k, v in s.items() if not k.startswith("ssl")}, *a),
            write_files=lambda p, s, w: plain[2](p, {**{k: v for k, v in s.items() if not k.startswith("ssl")}, "sslmode": "disable"}, w),
            ref_of=lambda profile: "abc"))
        self.during(mock.patch.object(account.getpass, "getuser", return_value="ann"))
        self.during(mock.patch.dict(os.environ, CONFIG_DB_API=f"http://127.0.0.1:{server.server_port}", HOME=str(self.tmp / "home-one")))

    def during(self, patch):  # unittest has enterContext from Python 3.11 on
        patch.__enter__()
        self.addCleanup(patch.__exit__, None, None, None)

    def test_one_sign_in_sets_up_all_and_a_new_machine_gets_in(self):
        code, said = call("setup", "personal")
        self.assertEqual((code, "FAIL" in said), (0, False), said)
        # Its own organization, never the company's; the name says what it is.
        self.assertEqual([(p["name"], p["organization_slug"]) for p in self.cloud["projects"]], [("dotagents-personal", "own")])
        self.assertEqual(self.cloud["orgs"][-1]["name"], "Ann's Personal dotagents")
        words = st.words_here("127.0.0.1", "postgres")
        self.assertFalse([w for w in [KEY, *words.values()] if w in said + (self.tmp / "argv").read_text()])
        self.assertEqual(stat.S_IMODE(account.key_file("personal").stat().st_mode), 0o600)
        # Nothing is typed or signed in again, and nothing is written twice.
        with mock.patch.object(account, "sign_in", side_effect=AssertionError("asked again")):
            self.assertEqual(call("setup", "personal")[0], 0)
            self.assertIn("is in its Vault", call("keep")[1])
            # The Vault holds the connection and nothing else: private files stay where they are.
            self.assertEqual([r["name"] for r in account.sql(KEY, "abc", "select name from vault.secrets")], [account.CONNECTION])
            # Agents cannot read it with their own logins.
            for login in ("worker", "orchestrator", "hook"):
                with self.assertRaises(db.Refused):
                    db.query("personal", login, "select json_agg(decrypted_secret) from vault.decrypted_secrets;")
        # A new machine: the same words, one sign-in, all back, and the first machine is not locked out.
        first = dict(os.environ)
        self.machine("two")
        with mock.patch.dict(os.environ, HOME=str(self.tmp / "home-two")):
            code, said = call("setup", "personal")
            self.assertEqual((code, "FAIL" in said, "new passwords for: none" in said), (0, False, True), said)
        with mock.patch.dict(os.environ, first):
            self.assertEqual(st.words_here("127.0.0.1", "postgres"), words)
            st.part_owner("personal")

    def test_a_shared_or_paid_organization_a_strange_name_and_a_pause(self):
        with self.assertRaisesRegex(st.Stop, "3 other people"):
            account.new_project(KEY, "personal", "acme", "ap-southeast-1")
        self.cloud["plan"] = "pro"
        with self.assertRaisesRegex(st.Stop, "costs money"):
            account.new_project(KEY, "personal", "", "ap-southeast-1")
        self.assertEqual(self.cloud["projects"], [])
        self.cloud["projects"].append(dict(ref="abc", name="tools", organization_slug="acme"))
        self.assertEqual(account.project(KEY, "personal", ref="abc"), "abc")
        self.assertEqual(self.cloud["projects"][0]["name"], "dotagents-personal")
        account.keep_key("personal", KEY)
        with self.assertRaisesRegex(st.Stop, "3 other people"):
            st.part_alone("personal")
        self.cloud["state"] = "INACTIVE"
        self.assertTrue(account.awake(KEY, "abc", wait=False))
        self.assertFalse(account.awake(KEY, "abc", wait=False))
        with self.assertRaisesRegex(st.Stop, "401.*sign in again"):
            account.api("old", "GET", "/v1/projects")


if __name__ == "__main__":
    unittest.main()
