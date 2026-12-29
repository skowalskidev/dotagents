#!/usr/bin/env python3
"""Tests for bin/config_db_setup.py on a throwaway local Postgres: a set-up from nothing, a second run, a second machine,
drift and new SQL files. The Supabase CLI is a stand-in here that runs the same files through psql and fails if a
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

    def test_a_write_that_waits_over_2_hours_is_red_and_a_fresh_one_is_not(self):
        room = db.waiting_room("acme")
        db.keep(room, {"verb": "do", "what": "message_send", "values": {}, "login": "worker"})
        with mock.patch.object(db, "query", side_effect=AssertionError("the check only reads")):
            st.part_waiting("acme")
            path, = db.kept(room, "messages")
            path.rename(path.with_name(f"{st.time.time_ns() - 3 * 3600 * 10**9:020d}-old.json"))
            with self.assertRaisesRegex(st.Stop, "1 writes have waited over 2 h"):
                st.part_waiting("acme")
            db.kept(room, "messages")[0].unlink()
            (room / "messages" / f"{st.time.time_ns():020d}-empty.json").write_text("")
            db.send_waiting("acme", "messages")
            with self.assertRaisesRegex(st.Stop, "0 writes have waited over 2 h and 1 were refused"):
                st.part_waiting("acme")

    def test_the_night_looks_after_each_database_and_one_fault_costs_the_other_nothing(self):
        log = self.tmp / "orchestrator-log.jsonl"
        def tidy(profile):
            if profile == "personal":
                raise st.Stop("the server is away")
            return 4
        with mock.patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(log)):
            self.assertEqual(st.nightly(), "no database on this machine")
            self.assertFalse(log.exists())
            with mock.patch.object(st.config_home, "is_home", return_value=(False, "a test")), \
                    mock.patch.object(st, "services", return_value={"personal": {}, "acme": {}}), mock.patch.object(st, "tidy", side_effect=tidy):
                said = st.nightly()
        self.assertEqual(said, "1 looked after, 4 old rows moved to a file; FAILED personal: the server is away")
        row = json.loads(log.read_text())
        self.assertEqual((row["t"], row["databases"], row["tidied"], row["failed"]), ("config-tidy", 1, 4, 1))

    def test_a_bad_address_level_profile_or_no_terminal_stops_before_anything_runs(self):
        with mock.patch.object(st.subprocess, "run", side_effect=AssertionError("ran a program")), mock.patch.object(db, "psql_path"), \
                mock.patch.object(st.boundaries, "origin", return_value=""):
            for words, why in ((("setup", "nobody", *SETUP[2:]), "no profile"), ((*SETUP, "--login", "ann:boss"), "name:level"),
                               ((*SETUP[:3], "h user=postgres", *SETUP[4:]), "no database address"), ((*SETUP, "--ca", "/none"), "no file")):
                code, said = call(*words)
                self.assertEqual(code, 1)
                self.assertIn(why, said)
            with mock.patch.object(st.sys, "stdin", io.StringIO(OWNER)), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(st.main(list(SETUP)), 1)
            self.assertIn("hidden prompt", err.getvalue())

    def test_the_account_key_reaches_the_config_project_alone(self):
        with mock.patch.object(st, "ref_of", return_value="abc"), mock.patch.object(account, "key", return_value=KEY), \
                mock.patch.object(account, "api", return_value={}) as api, mock.patch.object(st.sys, "stdin", io.StringIO("")):
            own = "/v1/projects/abc"
            for method, path in (("GET", own), ("get", own + "/advisors/security?x=1"), ("POST", own + "/restore"), ("PATCH", own + "/postgrest")):
                self.assertEqual(call("api", "personal", method, path)[0], 0, path)
            sent = api.call_count
            for method, path in (
                    ("GET", "/v1/projects"), ("GET", "/v1/projects/other"), ("POST", "/v1/projects/other/restore"), ("GET", own + "d"), ("GET", own + "/"),
                    ("GET", own + "/../other"), ("GET", own + "/%2e%2e/other"), ("GET", own + "/\\..\\other"), ("GET", "//evil" + own), ("GET", "https://evil" + own), ("GET", "/v1/organizations"),
                    ("GET", own + "/API-KEYS?reveal=true"), ("GET", own + "/api-keys"), ("GET", own + "/secrets"), ("GET", own + "/postgrest"), ("GET", own + "/pgsodium"), ("GET", own + "/config/auth"),
                    ("POST", own + "/upgrade"), ("POST", own + "/pause"), ("POST", own + "/cli/login-role"), ("POST", own + "/claim-token"), ("POST", own + "/database/query"), ("PATCH", own + "/database/password"),
                    ("POST", own + "/config/disk"), ("POST", own + "/read-replicas/setup"), ("POST", own + "/branches"), ("PATCH", own + "/billing/addons"), ("POST", own + "/transfer"),
                    ("DELETE", own), ("DELETE ", own), ("DELETE /V1/PROJECTS/OTHER?X=", own), ("PATCH", own), ("GET", own + "/hea\u00f6th"), ("GET", own + "?a b"), ("GET", own + "#x")):
                code, said = call("api", "personal", method, path)
                self.assertEqual((code, api.call_count), (1, sent), f"{method} {path} went out: {said}")
            api.return_value = [{"connection_string": "postgres://u:pw@h", "db_port": 5432}]
            said = call("api", "personal", "GET", own + "/config/database/pooler")[1]
            self.assertEqual(("pw" in said, "5432" in said), (False, True))
        self.assertEqual({m: len(p) for m, p in st.OPEN.items()}, {"GET": 14, "POST": 2, "PUT": 2, "PATCH": 2}, "a call was added: read what its answer holds and costs first")
        with mock.patch.object(st, "ref_of", return_value=""), mock.patch.object(account, "api", side_effect=AssertionError("sent")):
            self.assertEqual(call("api", "personal", "GET", "/v1/projects/")[0], 1)

    def test_a_projects_folder_opens_its_own_profiles_database_only(self):
        with mock.patch.dict(os.environ, CLAUDE_PROJECT_DIR=str(self.tmp)), mock.patch.object(st, "services", return_value={"personal": {}, "acme": {}}), \
                mock.patch.object(st, "update", return_value=False) as update, mock.patch.object(st, "owner_word", return_value=None), \
                mock.patch.object(st.boundaries, "origin", side_effect=lambda d: "git@x:me/config" if str(d) == str(cs.ROOT) else self.remote):
            for self.remote, own, other in (("git@x:Acme-Inc/app", "acme", "personal"), ("git@x:acme-inc/app", "acme", "personal"), ("git@x:me/garden", "personal", "acme")):
                for words in (("sql", other), ("api", other, "GET", "/v1/projects/abc"), ("update", other), ("setup", other), ("key", other), ("check", other)):
                    code, said = call(*words)
                    self.assertEqual((code, "is not opened from here" in said), (1, True), words)
                self.assertNotIn("is not opened", call("sql", own)[1])
                update.reset_mock()
                self.assertEqual(call("update")[0], 0)  # no name means its own, not all
                self.assertEqual(update.call_args_list, [mock.call(own)])
            for self.remote in ("git@x:me/config", ""):  # the config repository, or no repository, serves every profile
                update.reset_mock()
                call("update")
                self.assertEqual(update.call_count, 2)

    def test_the_update_after_a_config_change_serves_every_profile_whichever_folder_started_it(self):
        with mock.patch.dict(os.environ, CLAUDE_PROJECT_DIR=str(self.tmp)), mock.patch.object(st.subprocess, "Popen") as start:
            st.poke()
        self.assertEqual((start.call_args[1]["cwd"], "CLAUDE_PROJECT_DIR" in start.call_args[1]["env"]), (cs.ROOT, False))

    def test_a_key_that_opens_more_than_the_config_project_is_named_and_never_kept(self):
        # Two other projects in the account. What each key may do: list them all, open these, write.
        keys = {"wide-old-key": (True, {"abc", "shop", "bank"}, True), "wide-new-key": (True, {"abc", "shop", "bank"}, True),
                "two-projects": (False, {"abc", "shop"}, True), "reads-only": (False, {"abc"}, False), "wrong-project": (False, {"shop"}, True), "lists-itself": ("own", {"abc"}, True), "lists-little": ("own", {"abc", "bank"}, True), "narrow-key": (False, {"abc"}, True)}

        def api(word, method, path, body=None):
            lists, refs, writes = keys[word]
            if path == "/v1/projects":
                if lists:
                    return [{"id": r} for r in (["abc"] if lists == "own" else sorted(refs))]
                raise st.Stop("Supabase answered 403 to GET /v1/projects: no")
            ref = path.split("/")[3]
            if ref not in refs or body and "create schema" in body["query"] and not writes:
                raise st.Stop(f"Supabase answered 403 to {method} {path}: no")
            return [] if path.endswith("/query") else {"id": ref}
        with mock.patch.object(st, "ref_of", return_value="abc"), mock.patch.object(account, "api", side_effect=api):
            account.keep_key("personal", "wide-old-key")
            with self.assertRaisesRegex(st.Stop, "opens 2 other projects"):
                st.part_key("personal")
            with mock.patch.object(st, "opened", side_effect=AssertionError("listed again")), self.assertRaisesRegex(st.Skip, "NOT FINISHED: the key opens 2 other projects"):
                st.part_key("personal")
            st.seen_file("personal").unlink()
            for typed, why in (("wide-new-key", "opens 2 other"), ("two-projects", "opens 1 other"), ("reads-only", "old key stays"), ("wrong-project", "old key stays"),
                               ("\u2026", "no token"), ("", "no token")):
                code, said = call("key", "personal", typed=typed)
                self.assertEqual((code, account.key("personal"), why in said), (1, "wide-old-key", True), said)
                self.assertTrue(len(typed) < 2 or typed not in said, said)
            code, said = call("key", "personal", typed="narrow-key")
            self.assertEqual((code, account.key("personal"), "narrow-key" in said, "project alone" in said), (0, "narrow-key", False, True), said)
            st.part_key("personal")
            self.assertEqual(call("key", "personal", typed="lists-itself")[0], 0)  # its short list does not replace the long one
            code, said = call("key", "personal", typed="lists-little")
            self.assertEqual((code, "opens 1 other" in said, st.seen("personal")), (1, True, ["bank", "shop"]), said)
            with mock.patch.object(db, "psql_path", return_value="/x/psql"), mock.patch.object(st, "services", return_value={"personal": {}}), mock.patch.object(st, "part_key", side_effect=st.Stop("too wide")):
                self.assertIn("too wide", call("check", "personal")[1])
            st.remember("personal", ["tent"])  # a project made since is added, and the older ones stay
            self.assertEqual(st.seen("personal"), ["bank", "shop", "tent"])
            account.keep_key("personal", "two-projects")  # it may not list, and still it is found out
            with self.assertRaisesRegex(st.Stop, "opens 1 other"):
                st.part_key("personal")
            st.seen_file("personal").unlink()  # nothing to try: never a PASS
            with self.assertRaises(st.Skip):
                st.part_key("personal")

    def test_a_one_project_key_sets_a_machine_up_again(self):
        args = mock.Mock(profile="personal", project=None, org=None, region="r")
        with mock.patch.object(account, "project", side_effect=st.Stop("Supabase answered 403 to GET /v1/projects: no")), mock.patch.object(account, "awake") as awake:
            self.assertEqual(st.the_project("k", args, "abc"), "abc")
            awake.assert_called_once_with("k", "abc")
            with self.assertRaisesRegex(st.Stop, "--project <its id>"):  # a new machine names the project
                st.the_project("k", args, "")
            args.project = "abc"
            self.assertEqual(st.the_project("k", args, ""), "abc")

    def test_the_pooler_port_and_user_forms(self):
        self.assertEqual((st.session_port(6543), st.session_port(5433)), (5432, 5433))
        self.assertEqual((st.full_name("ann", "postgres.example"), st.full_name("ann", "postgres")), ("ann.example", "ann"))

    def test_sql_files_that_have_not_landed_run_nowhere(self):
        """29 Dec 2026: `sql-waits` in a checkout on a branch would have run that branch's SQL files in the database."""
        repo = self.tmp / "repo"
        git = lambda *words: subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.invalid", "-c", "user.name=t", *words],  # noqa: E731
                                            check=True, capture_output=True)
        (repo / cs.FILES).mkdir(parents=True)
        first, loose = repo / cs.FILES / "0001_a.sql", repo / cs.FILES / "0002_b.sql"
        first.write_text("select 1;\n")
        for words in (("init", "-q"), ("add", "-A"), ("commit", "-qm", "seed"), ("update-ref", "refs/remotes/origin/main", "HEAD")):
            git(*words)

        def runs():
            with mock.patch.object(st.cs, "ROOT", repo), mock.patch.object(st, "part_same", side_effect=[st.Stop("new files"), None]), \
                    mock.patch.object(st, "owner_word", return_value=("section", "owner", "word")), mock.patch.object(st, "run_files") as ran:
                try:
                    return st.update("personal"), ran.call_count
                except st.Stop as why:
                    return str(why).rpartition(": ")[2], ran.call_count
        self.assertEqual(runs(), (True, 1))

        def set_up(host):
            args = mock.Mock(owner="owner", profile="personal")
            with mock.patch.object(st.cs, "ROOT", repo), mock.patch.object(st, "as_owner", return_value=""), \
                    mock.patch.object(st, "run_files", side_effect=st.Stop("ran")) as ran:
                with self.assertRaises(st.Stop):
                    st.build(args, {}, {"host": host}, "word")
                return ran.call_count
        self.assertEqual((set_up("db.example.invalid"), set_up("localhost")), (1, 1))
        loose.write_text("select 2;\n")
        self.assertEqual((set_up("db.example.invalid"), set_up("localhost")), (0, 1), "the first setup runs no loose file either")
        self.assertEqual(runs(), (f"{cs.FILES} holds a change that is not committed", 0))
        loose.unlink()
        first.write_text("select 3;\n")
        self.assertEqual(runs(), (f"{cs.FILES} holds a change that is not committed", 0))
        git("commit", "-qam", "a branch of its own")
        self.assertEqual(runs(), ("its commit is not in origin/main", 0))


class Guide(unittest.TestCase):
    def test_every_command_and_link_target_in_the_guide_exists(self):
        guide = (cs.ROOT / "references/config-database.md").read_text()
        helps = {}
        for tool, word in set(re.findall(r"(config_db(?:_setup)?\.py) ([a-z-]+[a-z])", guide)):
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
        (self.tmp / "identity.json").write_text(json.dumps({"profiles": {"personal": {"owner": True, "emails": ["ann@example.com"]}}}))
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
        self.assertEqual((code, "FAIL" in said), (0, False), said)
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
        seen = said + (self.tmp / "argv").read_text()
        self.assertFalse([w for w in words if w in seen])
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in home.iterdir()}, {0o600})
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

    def test_the_check_names_who_asks_most_and_what_the_month_reaches_for_all(self):
        call(*SETUP)
        code, said = call("check")
        self.assertRegex(said, r"PASS  personal: its traffic is small: \d+ MB by \d\d \w{3}, this machine only \(no other reported\); \d+ read here since .*; "
                               r"MB in the last day: config_db_setup\.")
        folder = db.waiting_room("personal") / "traffic"
        self.assertRegex((folder / "first-day").read_text(), r"^\d{1,2}$", "the day the plan's month starts comes from the database")
        self.assertEqual(self.owner("insert into config.kpi_reading (kpi, value, cases, measured_at, author) values "
                                    "('traffic.box', 3000000000, 1, now(), 'worker')").returncode, 0)
        said = call("check")[1]
        self.assertRegex(said, r"PASS  personal: its traffic is small: 30\d\d MB by \d\d \w{3}, all 2 machines that reported")
        with mock.patch.dict(os.environ, CONFIG_DB_MACHINE="another"):
            with (folder / st.time.strftime("%Y-%m", st.time.gmtime())).open("a") as file:
                file.write(f"50000000 {int(st.time.time())} item_sync._one:note\n")
            code, said = call("check")
        self.assertEqual(code, 1)
        self.assertRegex(said, r"FAIL  personal: its traffic is small: \d+ MB by .*item_sync\._one:note 50")
        # Over the free plan: one line names the cause, not one alarm for each part that asks.
        with mock.patch.object(db, "query", side_effect=db.Restricted("Supabase refuses this project, over the free plan")):
            code, said = call("check")
        failed = [line for line in said.splitlines() if line.startswith("FAIL")]
        self.assertEqual([line for line in failed if "its traffic" not in line and "Vault" not in line],
                         ["FAIL  personal: Supabase refuses this project, over the free plan. Work goes on from this machine's files"], said)
        self.assertIn("refused, as said above", said)

    def test_old_rows_go_to_a_file_and_nothing_else_goes(self):
        call(*SETUP)
        made = self.owner("""
            insert into config.ask (said_at, words, session, signature, author) values (now(), 'keep it', 's', 'x', 'hook');
            insert into config.task (id, title, status, owner, outcome, finished_at, created_by, ask_id) values
              (gen_random_uuid(), 'old', 'done', 'worker', 'ok', now() - interval '91 days', 'worker', null),
              (gen_random_uuid(), 'old, answers him', 'done', 'worker', 'ok', now() - interval '91 days', 'worker', (select id from config.ask)),
              (gen_random_uuid(), 'fresh', 'done', 'worker', 'ok', now() - interval '89 days', 'worker', null);
            insert into config.message (id, from_agent, to_agent, body, read_at, created_at) values
              (gen_random_uuid(), 'lead', 'worker', 'old read', now(), now() - interval '31 days'),
              (gen_random_uuid(), 'lead', 'worker', 'young', now(), now() - interval '29 days'),
              (gen_random_uuid(), 'lead', 'worker', 'old unread', null, now() - interval '40 days')""")
        self.assertEqual(made.returncode, 0, made.stderr)
        with mock.patch.object(st, "TIDY_ROWS", 1):
            self.assertEqual(st.tidy("personal"), 3)
        self.assertEqual(st.tidy("personal"), 0)
        left = lambda what, table: sorted(db.query("personal", "orchestrator", f"select json_agg({what}) from config.{table};"))  # noqa: E731
        self.assertEqual((left("title", "task"), left("body", "message")), (["fresh", "old, answers him"], ["young"]))
        files = sorted((db.waiting_room("personal") / "archive").iterdir())
        kept = [json.loads(line) for f in files for line in f.read_text().splitlines()]
        self.assertEqual(sorted(r.get("body") if "to_agent" in r else r["title"] for r in kept), ["old", "old read", "old unread"])
        self.assertEqual({stat.S_IMODE(f.stat().st_mode) for f in files}, {0o600})

    def test_the_old_copies_are_closed_and_nothing_else_is(self):
        call(*SETUP)
        made = self.owner("""
            insert into config.task (id, title, area, body, status, owner, lease_until, needs_level, question, created_by, created_at) values
              (gen_random_uuid(), 'copy', 'moved', '{"id": "aa1"}', 'open', null, null, null, null, 'worker', '2026-01-01Z'),
              (gen_random_uuid(), 'copy that asks', 'moved', '{"id":"bb2"}', 'waiting', 'lead', null, 'human', 'may I?', 'worker', '2026-01-01Z'),
              (gen_random_uuid(), 'nobody copied', 'moved', '{"id": "cc3"}', 'open', null, null, null, null, 'worker', '2026-01-01Z'),
              (gen_random_uuid(), 'claim ran out', 'moved', '{"id": "aa1"}', 'claimed', 'lead', now() - interval '1 hour', null, null, 'worker', '2026-01-01Z'),
              (gen_random_uuid(), 'held now', 'moved', '{"id": "aa1"}', 'claimed', 'lead', now() + interval '1 hour', null, null, 'worker', '2026-01-01Z'),
              (gen_random_uuid(), 'made later', 'moved', '{"id": "aa1"}', 'open', null, null, null, null, 'worker', '2026-01-03Z'),
              (gen_random_uuid(), 'real', 'reviews', '', 'open', null, null, null, null, 'worker', '2026-01-01Z');
            insert into config.record (project, store, n, id, machine, line, author) values
              ('me/thing', 'obligations', 1, gen_random_uuid(), 'mac', '{"t": "open", "id": "aa1"}', 'worker'),
              ('me/thing', 'obligations', 2, gen_random_uuid(), 'mac', '{"t":"close","id":"bb2"}', 'worker'),
              ('me/thing', 'obligations', 3, gen_random_uuid(), 'mac', 'a line that is no JSON', 'worker')""")
        self.assertEqual(made.returncode, 0, made.stderr)
        rows = lambda: self.owner("select string_agg(concat_ws('|', title, status), ';' order by title) from config.task", "-At").stdout.strip()  # noqa: E731
        before = rows()
        close = lambda *more, at="2026-01-02T00:00:00Z": call("close-area", "personal", "moved", "--moved-at", at, *more)  # noqa: E731
        code, said = close("--dry-run")
        self.assertEqual((code, rows()), (0, before), said)
        self.assertIn("before: 3 open, 2 claimed, 1 waiting, 0 done, 0 dropped", said)
        self.assertIn("3 would be closed, skipped 3 (1 under a live claim, 1 made after the move, 1 with no row in the open work); nothing was changed", said)
        named = {line.split("  ")[3]: line.rpartition("  ")[2] for line in said.splitlines() if line.startswith("  ")}
        self.assertEqual(named, {"nobody copied": "(skipped: no row in the open work)", "held now": "(skipped: under a live claim)",
                                 "made later": "(skipped: made after the move)"})
        self.assertRegex(said, r"  [0-9a-f-]{36}  2026-01-01T\S+  nobody copied")
        for words, why in ((("close-area", "personal", "reviews", "--moved-at", "2026-01-02T00:00:00Z"), "only the area moved"),
                           (("close-area", "personal", "moved", "--moved-at", "2026-01-02"), "with its zone"),
                           (("close-area", "personal", "moved", "--moved-at", "2999-01-01T00:00:00Z"), "in the future")):
            code, said = call(*words)
            self.assertEqual((code, rows()), (1, before))
            self.assertIn(why, said)
        with self.assertRaises(SystemExit):
            call("close-area", "personal", "moved")
        log = self.tmp / "log.jsonl"
        with mock.patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(log)):
            code, said = close()
        self.assertEqual(code, 0, said)
        row = json.loads(log.read_text())
        self.assertEqual((row["t"], row["left"], row["skipped"]), ("config-db-old-copies", 0, 3))
        self.assertIn("after: 2 open, 1 claimed, 0 waiting, 0 done, 3 dropped", said)
        self.assertIn("skipped 3 (1 under a live claim, 1 made after the move, 1 with no row in the open work)", said)
        self.assertNotIn("nobody copied", said)
        self.assertEqual(rows(), "claim ran out|dropped;copy|dropped;copy that asks|dropped;held now|claimed;made later|open;nobody copied|open;real|open")
        asked = self.owner("select concat_ws('|', owner, outcome, body) from config.task where title = 'copy that asks'", "-At").stdout.strip()
        self.assertEqual(asked, 'lead|moved to the open work record|{"id":"bb2"}\n\nAsked: may I?')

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
        code, said = call("check")
        self.assertEqual((code, "FAIL" in said), (0, False), said)

    def test_a_wrong_owner_password_changes_nothing(self):
        code, said = call(*SETUP, typed="wrong-word")
        self.assertEqual(code, 1)
        self.assertIn("password authentication failed", said)
        self.assertNotIn("wrong-word", said)
        self.assertFalse(db.files().exists())

    def test_new_sql_files_run_without_a_human(self):
        call(*SETUP)
        self.assertFalse(st.update("personal"))
        real, said = st.part_same, iter([st.Stop("new files"), None])
        with mock.patch.object(st, "part_same", side_effect=lambda p: (_ for _ in ()).throw(e) if (e := next(said)) else None), \
                mock.patch.object(st, "not_landed", return_value=""), mock.patch.object(st, "run_files", wraps=st.run_files) as ran:
            self.assertTrue(st.update("personal"))
        self.assertEqual(ran.call_args.args[1:], ("postgres", OWNER))
        real("personal")
        with mock.patch.object(st.sys, "stdin", io.StringIO("select 40 + 2;")), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(st.main(["sql", "personal"]), 0)
        self.assertEqual(out.getvalue().strip(), "42")
        # Without the owner's password it says what to do and changes nothing.
        kept = [line for line in st.pass_lines() if "postgres:postgres" not in line]
        (db.files() / "pgpass").write_text("\n".join(kept) + "\n")
        with mock.patch.object(st, "part_same", side_effect=st.Stop("new files")), mock.patch.object(st, "not_landed", return_value=""), \
                self.assertRaisesRegex(st.Stop, "setup personal"):
            st.update("personal")


class Cloud(Real):
    """The way with an account's key, against a stand-in of Supabase's Management API whose SQL goes to the same throwaway Postgres."""
    test_from_an_empty_database_to_all_pass_then_drift_is_seen = test_old_rows_go_to_a_file_and_nothing_else_goes = None
    test_a_second_machine_never_locks_the_first_one_out = test_a_wrong_owner_password_changes_nothing = None
    test_new_sql_files_run_without_a_human = None

    def setUp(self):
        super().setUp()
        cloud = self.cloud = dict(orgs=[dict(slug="acme", name="Acme Inc")], projects=[], members={"acme": 4}, plan="free", mail="Ann@example.com", roles={}, calls=[], state="ACTIVE_HEALTHY")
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
                if path == ["profile"]:
                    return 200, dict(primary_email=cloud["mail"])
                if path == ["organizations"]:
                    if self.command == "POST":
                        cloud["orgs"].append(dict(slug="own", name=body["name"]))
                        return 201, cloud["orgs"][-1]
                    return 200, cloud["orgs"]
                if path[0] == "organizations":
                    return 200, [dict(email=cloud["mail"], role_name=cloud["roles"].get(path[1], "Owner"))] * cloud["members"].get(path[1], 1) if path[2:] else dict(plan=cloud["plan"])
                if path == ["projects"]:
                    if self.command == "POST":
                        cloud["projects"].append(dict(ref="abc" if len(cloud["projects"]) < 2 else "abd", name=body["name"], organization_slug=body["organization_slug"]))
                        run(f"alter role postgres password '{body['db_pass']}'")
                        return 201, cloud["projects"][-1]
                    return 200, cloud["projects"]
                row = next(p for p in cloud["projects"] if p["ref"] == path[1])
                if path[2:] == ["functions"]:
                    return 200, []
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
            st, as_owner=lambda s, *a, **kw: plain[0]({k: v for k, v in s.items() if not k.startswith("ssl")}, *a, **kw),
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

    # A database of its own for one agent (bin/config_db_instance.py)

    def instance(self, *words, typed=""):
        one = load("config_db_instance", "config_db_instance.py")
        one.st = st
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), mock.patch.object(sys, "stdin", io.StringIO(typed)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True, create=True):
            code = one.main(list(words))
        return code, out.getvalue()

    def github(self, code=0):
        tool = self.tmp / "bin/gh"
        tool.write_text(f'#!/bin/bash\necho "$@" >> {self.tmp}/gh-argv\ncat > {self.tmp}/secret\nexit {code}\n')
        tool.chmod(0o755)
        return self.tmp / "secret"

    def test_an_agent_gets_a_free_database_of_its_own_and_opens_one_schema(self):
        self.cloud["projects"].append(dict(ref="xyz", name="dotagents-personal", organization_slug="mine", status="ACTIVE_HEALTHY"))
        secret, words = self.github(), ("make", "personal", "--agent", "shop-watch-agent:watch:acme/shop:monitor:WATCH_DB")
        code, said = self.instance(*words)
        self.assertEqual(code, 0, said)
        made = self.cloud["projects"][-1]
        self.assertEqual((made["name"], made["organization_slug"]), ("shop-watch-agent", "own"))
        self.assertEqual(self.cloud["orgs"][-1]["name"], "Personal agents")
        self.assertRegex(said, r"signed in as ann@example.com; it holds 1 organizations: Acme Inc; 1 projects: dotagents-personal\n(.*\n)*read back: the 1 projects")
        self.assertEqual((self.tmp / "gh-argv").read_text().split(), ["secret", "set", "WATCH_DB", "--env", "monitor", "--repo", "acme/shop"])
        url = secret.read_text()
        bot = url.split(":")[2].split("@")[0]
        self.assertRegex(url, r"^postgresql://watch_agent:[\w-]{40,}@127\.0\.0\.1:5432/postgres\?sslmode=verify-full$")
        # The sign-in's key and the login's password stay nowhere on the machine, the screen or a command line.
        files = [p for p in self.tmp.rglob("*") if p.is_file() and p not in (secret, self.tmp / "bin/supabase")]
        self.assertFalse([p for p in files if KEY in p.read_text(errors="replace") or bot in p.read_text(errors="replace")])
        self.assertFalse(KEY in said or bot in said)
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in db.files().iterdir()}, {0o600})
        # The agent's tables come as the owner; the login works in its schema and nowhere else.
        code, said = self.instance("apply", "personal", "shop-watch-agent", typed="create table watch.memory (id bigint generated always as identity, said jsonb)")
        self.assertEqual(code, 0, said)

        self.owner("create function public.whoami() returns text language sql security definer as 'select current_user::text'", user="supabase_admin")

        def as_bot(text):
            return subprocess.run(["docker", "exec", "-i", "-e", "PGPASSWORD=" + bot, self.owner.container, "psql", "-X", "-At", "-v", "ON_ERROR_STOP=1",
                                   "-h", "127.0.0.1", "-U", "watch_agent", "-d", "postgres", "-c", text], capture_output=True, text=True)
        self.assertEqual(as_bot("insert into memory (said) values ('{}') returning id").stdout.split()[0], "1")
        self.assertEqual(as_bot("select count(*) from memory").stdout.strip(), "1")
        for text in ("drop table watch.memory", "create table watch.more (n int)", "create table public.more (n int)", "create schema more",
                     "select * from vault.decrypted_secrets", "select * from auth.users", "create role more", "set role postgres", "select public.whoami()"):
            self.assertRegex(as_bot(text).stderr, "denied|must be owner|does not exist", text)
        # Again: no sign-in, no second project, a new password; a refusal of GitHub is said without the password.
        with mock.patch.object(account, "browser_key", side_effect=AssertionError("asked again")):
            self.assertEqual(self.instance(*words)[0], 0)
            self.assertNotEqual(secret.read_text(), url)
            self.assertRegex(self.instance("make", "personal", "--agent", "shop-watch-agent:reports")[1], "belongs to the schema watch, not reports")
            self.github(code=1)
            code, said = self.instance(*words)
        self.assertEqual((code, "GitHub took no secret" in said, len(self.cloud["projects"])), (1, True, 2))
        self.cloud["members"]["own"] = 2  # the agents' organization may have more members, and the next agent goes into the same one
        self.assertEqual(account.new_project(KEY, "x", "", "ap-southeast-1", agents="Personal agents", name="shop-help-agent")["organization_slug"], "own")
        self.assertEqual([o["name"] for o in self.cloud["orgs"]], ["Acme Inc", "Personal agents"])

    def test_no_free_place_or_a_strange_account_makes_nothing(self):
        def made():
            return [c for c in self.cloud["calls"] if c[0] != "GET"]
        self.cloud["mail"] = "bob@other.example"
        self.assertRegex(self.instance("make", "personal", "--agent", "shop-watch-agent:watch", "--agent", "shop-help-agent:help")[1], "bob@other.example is no address of personal. Nothing was made")
        self.cloud["mail"] = "ann@example.com"
        self.cloud["projects"] += [dict(ref=r, name=n, organization_slug="acme", status="ACTIVE_HEALTHY") for r, n in (("x", "dotagents-personal"), ("y", "shop"))]
        self.assertRegex(self.instance("make", "personal", "--agent", "shop-watch-agent:watch", "--agent", "shop-help-agent:help")[1], "no free place at ann@example.com: dotagents-personal, shop are active")
        for words in (("make", "nobody", "--agent", "shop-a:a1"), ("make", "personal", "--agent", "shop-a:auth"), ("make", "personal", "--agent", "a;b:a1"),
                      ("make", "personal", "--agent", "dotagents-x:a1"), ("make", "personal", "--agent", "shop-a:a1:x"), ("apply", "personal", "shop-a")):
            self.assertEqual(self.instance(*words)[0], 1, words)
        self.assertEqual((made(), list(db.files().glob("*.instance"))), ([], []))
        self.cloud["projects"].append(dict(ref="z", name="shop-help-agent", organization_slug="acme", status="ACTIVE_HEALTHY"))
        self.assertRegex(self.instance("make", "personal", "--agent", "shop-watch-agent:watch", "--agent", "shop-help-agent:help")[1],
                         "shop-help-agent exists already, outside Personal agents. Nothing was made or changed")
        # One made by hand in the agents' organization is taken over while it is empty, and left alone when anything stands in it.
        self.cloud["orgs"].append(dict(slug="own", name="Personal agents"))
        self.cloud["projects"][-1]["organization_slug"] = "own"
        self.owner("create table public.orders (n int)", user="supabase_admin")
        self.assertRegex(self.instance("make", "personal", "--agent", "shop-help-agent:help")[1], r"in use \(public.orders\). Nothing was made or changed")
        self.owner("drop table public.orders; create role help_agent bypassrls", user="supabase_admin")
        self.assertRegex(self.instance("make", "personal", "--agent", "shop-help-agent:help")[1], r"in use \(the login help_agent\)")
        self.owner("drop role help_agent", user="supabase_admin")
        self.cloud["projects"].append(dict(self.cloud["projects"][-1], ref="z2"))
        self.assertRegex(self.instance("make", "personal", "--agent", "shop-help-agent:help")[1], "shop-help-agent exists twice in this account")
        self.cloud["projects"].pop()
        for key, value, word in (("plan", "pro", "not on the free plan"), ("state", "INACTIVE", "is inactive: restore it in the dashboard first")):
            with mock.patch.dict(self.cloud, {key: value}):
                self.assertRegex(self.instance("make", "personal", "--agent", "shop-help-agent:help")[1], word + ".*Nothing was made or changed")
        self.assertEqual({path for _, path in made()}, {"/v1/projects/z/database/query"})  # looked, changed nothing
        self.assertEqual(self.instance("make", "personal", "--agent", "shop-help-agent:help")[0], 0)
        self.assertEqual(([o["name"] for o in self.cloud["orgs"]], len(self.cloud["projects"])), (["Acme Inc", "Personal agents"], 3))
        db.files().joinpath("personal-shop-help-agent.instance").unlink()
        self.assertEqual(self.instance("make", "personal", "--agent", "shop-help-agent:help")[0], 0)  # its own schema is no stranger's
        db.files().joinpath("personal-shop-help-agent.instance").unlink()
        self.cloud["projects"].pop()
        # The stand-in has one Postgres for all projects, so here they share one owner's password.
        same = mock.patch.object(account.secrets, "token_urlsafe", return_value="p" * 43)
        same.start()
        self.addCleanup(same.stop)
        # One place left: the first is made, the second is named. A paused project takes no place.
        self.cloud["projects"][1]["status"] = "INACTIVE"
        code, said = self.instance("make", "personal", "--agent", "shop-watch-agent:watch", "--agent", "shop-help-agent:help")
        self.assertEqual((code, "shop-watch-agent: ready" in said, "shop-help-agent: NOT made, no free place left" in said), (1, True, True), said)
        # Projects of an organization that somebody else owns take none: the missing one follows with a sign-in of its own.
        self.cloud["roles"]["acme"] = "Developer"
        code, said = self.instance("make", "personal", "--agent", "shop-watch-agent:watch", "--agent", "shop-help-agent:help")
        self.assertEqual((code, said.count(": ready"), [p["name"] for p in self.cloud["projects"][2:]]), (0, 2, ["shop-watch-agent", "shop-help-agent"]), said)
        self.assertRegex(st.nightly(), "2 looked after")


if __name__ == "__main__":
    unittest.main()
