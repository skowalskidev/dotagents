#!/usr/bin/env python3
"""Tests for bin/config_schema.py and the SQL files it builds.

Files* run anywhere, on throwaway Git repositories. Built needs Docker and the image; without them it is skipped with
the reason, and fails instead when CONFIG_DB_REQUIRED=1 (the contract check on the home machine sets it).
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("config_schema", HERE / "config_schema.py")
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)


class Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / cs.FILES).mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.write("0001_a.sql", "select 1;\n")
        self.write("0002_b.sql", "select 2;\n")
        self.save()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "core.hooksPath=/dev/null", *args], check=True, capture_output=True)

    def save(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")

    def write(self, name, text):
        (self.root / cs.FILES / name).write_text(text)

    def page(self, body="body\n"):
        head = cs.HEAD.format(files=cs.files_digest(cs.files_in(self.root)), page=cs.digest(body.encode()))
        (self.root / cs.PAGE).write_text(head + "\n" + body)

    def check(self, *flags):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cs.main(["check", "--root", str(self.root), *flags])
        return code, err.getvalue()

    def test_unchanged_files_and_page_pass(self):
        self.page()
        self.assertEqual(self.check("--files"), (0, ""))

    def test_a_new_file_passes_and_an_edited_landed_file_is_refused(self):
        self.write("0003_c.sql", "select 3;\n")
        self.page()
        self.assertEqual(self.check("--files")[0], 0)
        self.write("0001_a.sql", "select 9;\n")
        self.page()
        code, err = self.check("--files")
        self.assertEqual(code, 1)
        self.assertIn("0001_a.sql has landed", err)

    def test_an_edit_hidden_in_a_commit_and_a_removed_file_are_refused(self):
        self.write("0002_b.sql", "select 9;\n")
        self.page()
        self.save()
        self.assertIn("0002_b.sql has landed", self.check("--files")[1])
        (self.root / cs.FILES / "0002_b.sql").unlink()
        self.page()
        self.assertIn("0002_b.sql has landed", self.check("--files")[1])

    def test_a_gap_a_double_and_a_bad_name_are_refused(self):
        self.write("0004_d.sql", "select 4;\n")
        self.assertIn("file numbers run [1, 2, 4]", self.check("--files")[1])
        self.write("0002_e.sql", "select 4;\n")
        self.assertIn("file numbers run [1, 2, 2, 4]", self.check("--files")[1])
        self.write("later.sql", "")
        self.assertIn("later.sql: name it", self.check("--files")[1])

    def test_a_missing_old_or_hand_edited_page_is_refused(self):
        self.assertIn("is missing", self.check("--files")[1])
        self.page()
        with open(self.root / cs.PAGE, "a") as page:
            page.write("one more line\n")
        self.assertIn("edited by hand or is older", self.check("--files")[1])
        self.page()
        self.write("0003_c.sql", "select 3;\n")
        self.assertIn("edited by hand or is older", self.check("--files")[1])

    def test_a_machine_holds_only_so_many_test_databases_and_an_ended_holder_frees_its_place(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, CONFIG_SCHEMA_PLACES=folder, AGENT_ORCHESTRATOR_LOG=f"{folder}/log.jsonl"), \
                mock.patch.multiple(cs, WAIT_S=0, SERVER_PLACES=2), mock.patch.object(cs.sys, "platform", "linux"), mock.patch.object(cs, "HELD", []) as held, mock.patch.object(cs, "REFUSED", []) as refused:
            calls = []

            def docker(*words, **_):
                calls.append(words)
                return subprocess.CompletedProcess(words, 0, "left-over\n" if words[0] == "ps" and words[-1].endswith("0.lock") else "{}" if words[0] == "image" else "", "")

            def other(n):
                got = subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time; f = open(sys.argv[1], 'w'); fcntl.flock(f, 2); print(1, flush=True); time.sleep(60)",
                                        f"{folder}/{n}.lock"], stdout=subprocess.PIPE)
                self.addCleanup(got.wait)
                self.addCleanup(got.kill)
                self.addCleanup(got.stdout.close)
                got.stdout.readline()
                return got
            with mock.patch.object(cs, "docker", side_effect=docker):
                first, second = other(0), other(1)
                with self.assertRaisesRegex(cs.CannotRun, "no place"), cs.empty_database():
                    self.fail("a third one got in")
                self.assertFalse([w for w in calls if w[0] == "run"], "a database started without a place")
                second.kill()
                second.wait()
                with cs.empty_database(), cs.empty_database(wait_s=0):  # a test that needs two holds one place, and never waits for itself
                    started = [w for w in calls if w[0] == "run"]
                    with open(f"{folder}/1.lock", "w") as again, self.assertRaises(OSError):  # held for as long as the database is in use
                        cs.fcntl.flock(again, cs.fcntl.LOCK_EX | cs.fcntl.LOCK_NB)
                self.assertEqual([w[w.index("--label") + 1] for w in started], [f"{cs.LABEL}={folder}/1.lock"] * 2)
                self.assertNotIn(("rm", "-f", "left-over"), calls)
                held.pop().close()  # as the end of that process does
                first.kill()
                first.wait()
                self.assertEqual(cs.place(), f"{folder}/0.lock")
                self.assertIn(("rm", "-f", "left-over"), calls)  # a killed holder's database goes before the next one starts
                held.pop().close()
                other(0)
                with mock.patch.object(cs.sys, "platform", "darwin"), self.assertRaises(cs.CannotRun):
                    cs.place()  # a Mac has one
                self.assertEqual(refused, [])  # it did not wait, so the next one may try
                other(1)
                start = time.monotonic()
                for _ in range(20):  # a file of many tests waits once, then each says why
                    with self.assertRaisesRegex(cs.CannotRun, "no place for a test database in 1 s"):
                        cs.place(wait_s=1)
                self.assertLess(time.monotonic() - start, 5)
                refused.clear()
                Path(folder, "shut").mkdir(mode=0o500)
                with mock.patch.dict(os.environ, CONFIG_SCHEMA_PLACES=f"{folder}/shut/in"), self.assertRaisesRegex(cs.CannotRun, "can be kept"):
                    cs.place()
            self.assertEqual([json.loads(line)["place"] for line in Path(folder, "log.jsonl").read_text().splitlines()], [None, 1, 0, None, None])

    def test_no_docker_and_no_image_say_so_and_never_pass(self):
        self.page()
        with mock.patch.object(cs.subprocess, "run", side_effect=self.without("docker")):
            code, err = self.check()
        self.assertEqual(code, 75)
        self.assertIn("Docker is not installed", err)
        with mock.patch.object(cs, "docker", side_effect=lambda *a, **k: subprocess.CompletedProcess(a, a[0] == "image", "", "")):
            code, err = self.check()
        self.assertEqual(code, 75)
        self.assertIn("is not on this machine", err)

    @staticmethod
    def without(program):
        real = subprocess.run

        def run(cmd, *args, **kw):
            if cmd[0] == program:
                raise FileNotFoundError(program)
            return real(cmd, *args, **kw)
        return run


ID = "00000000-0000-4000-8000-%012d"
SHA = "a" * 40


class Built(unittest.TestCase):
    """The real files on one empty database; every test uses its own ids."""

    @classmethod
    def setUpClass(cls):
        cls.database = cs.empty_database()
        try:
            cls.run_sql = staticmethod(cls.database.__enter__())
        except cs.CannotRun as why:
            if os.environ.get("CONFIG_DB_REQUIRED") == "1":
                raise
            raise unittest.SkipTest(str(why))
        cls.addClassCleanup(cls.database.__exit__, None, None, None)
        cs.build(cls.run_sql, cs.files_in(cs.ROOT))
        done = cls.run_sql("""
          select config.agent_add('ann', 'config_agent', 'worker'), config.agent_add('bob', 'config_agent', 'worker'),
                 config.agent_add('lea', 'config_agent', 'lead'), config.agent_add('hook', 'config_hook', 'human'),
                 config.agent_add('broom', 'config_cleanup', 'worker');
          alter role ann password 'throwaway'; alter role bob password 'throwaway'; alter role lea password 'throwaway';
          alter role hook password 'throwaway'; alter role broom password 'throwaway';""")
        assert done.returncode == 0, done.stderr

    def ok(self, user, sql):
        done = self.run_sql(sql, "-At", user=user)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def refused(self, user, sql, why):
        done = self.run_sql("\\set VERBOSITY verbose\n" + sql, "-At", user=user)
        self.assertNotEqual(done.returncode, 0, f"{user} was allowed: {sql}")
        self.assertIn(why, done.stderr)

    def ask(self, n):
        self.ok("hook", f"insert into config.ask (id, said_at, words, session, signature) values ('{ID % n}', now(), 'do it', 's', 'sig')")
        return ID % n

    def test_page_is_what_a_clean_rebuild_gives(self):
        schema = cs.read_schema(self.run_sql)
        self.assertEqual(cs.comment_problems(schema), [])
        self.assertEqual((cs.ROOT / cs.PAGE).read_text().partition("\n")[2], cs.body_of(schema, cs.files_in(cs.ROOT)))

    def test_nothing_is_open_to_everybody_and_every_table_has_row_rules(self):
        schema = cs.read_schema(self.run_sql)
        for part in schema["tables"]:
            self.assertNotIn("everybody", [g["who"] for g in part["grants"] or []], part["name"])
            self.assertTrue(part["view"] or part["row_rules"], part["name"])
        for part in schema["functions"]:
            self.assertNotIn("everybody", part["who"] or [], part["name"])

    def test_a_task_is_claimed_once_and_finished_by_its_holder(self):
        task = ID % 100
        add = f"select config.task_add('{task}', 'one', p_area => 'a100')"
        self.assertEqual((self.ok("ann", add), self.ok("ann", add)), ("t", "f"))
        self.refused("bob", f"select config.task_add('{task}', 'other')", "CF004")
        self.assertEqual(self.ok("ann", "select attempt from config.task_claim('1 minute', 'a100')"), "1")
        self.assertEqual(self.ok("bob", "select attempt from config.task_claim('1 minute', 'a100')"), "")
        self.refused("bob", f"select config.task_finish('{task}', 1, 'mine')", "CF001")
        finish = f"select config.task_finish('{task}', 1, 'built')"
        self.assertEqual((self.ok("ann", finish), self.ok("ann", finish)), ("t", "f"))
        self.refused("ann", f"select config.task_finish('{task}', 1, 'something else')", "CF001")

    def test_a_claim_that_names_no_area_passes_over_the_moved_copies(self):
        self.ok("ann", f"select config.task_add('{ID % 105}', 'old copy', p_area => 'moved', p_priority => 1)")
        claim = "select string_agg(title, ',') from config.task_claim('1 minute'%s)"
        for extra in ("", f", p_id => '{ID % 105}'"):
            self.assertNotIn("old copy", self.ok("ann", claim % extra), extra)
        self.assertEqual(self.ok("ann", claim % ", 'moved'"), "old copy")

    def test_a_late_result_from_a_lease_that_ran_out_is_refused(self):
        task = ID % 110
        self.ok("ann", f"select config.task_add('{task}', 'slow', p_area => 'a110')")
        self.ok("ann", "select from config.task_claim('1 second', 'a110'); select pg_sleep(1.1)")
        self.refused("ann", f"select config.task_finish('{task}', 1, 'late, nobody took it yet')", "CF001")
        self.refused("ann", f"select config.task_renew('{task}', 1)", "CF001")
        self.assertEqual(self.ok("bob", "select attempt, owner from config.task_claim('1 minute', 'a110')"), "2|bob")
        self.refused("ann", f"select config.task_finish('{task}', 1, 'late')", "CF001")
        self.assertEqual(self.ok("bob", f"select config.task_finish('{task}', 2, 'done')"), "t")

    def test_the_same_login_cannot_use_its_older_claim(self):
        task = ID % 115
        self.ok("ann", f"select config.task_add('{task}', 'twice', p_area => 'a115')")
        self.ok("ann", "select from config.task_claim('1 second', 'a115'); select pg_sleep(1.1); select from config.task_claim('1 minute', 'a115')")
        self.refused("ann", f"select config.task_finish('{task}', 1, 'from the first session')", "CF001")

    def test_a_released_task_and_an_answered_one_are_free_again(self):
        task = ID % 120
        self.ok("ann", f"select config.task_add('{task}', 'ask up', p_area => 'a120'); select from config.task_claim('1 minute', 'a120')")
        self.ok("ann", f"select config.task_release('{task}', 1); select from config.task_claim('1 minute', 'a120')")
        self.refused("ann", f"select config.task_ask('{task}', 2, 'worker', 'may I?')", "CF002")
        self.ok("ann", f"select config.task_ask('{task}', 2, 'lead', 'may I?')")
        decide = "insert into config.decision (id, context, choice, why, can_undo, certainty, task_id) values ('%s', 'c', 'yes', 'w', true, 'sure', '%s')"
        self.ok("bob", decide % (ID % 121, task))
        self.refused("bob", f"select config.task_answer('{task}', '{ID % 121}')", "CF002")
        self.refused("lea", f"select config.task_answer('{task}', '{ID % 121}')", "CF002")
        self.ok("lea", decide % (ID % 122, task) + f"; select config.task_answer('{task}', '{ID % 122}')")
        self.assertEqual(self.ok("bob", "select attempt from config.task_claim('1 minute', 'a120')"), "3")

    def test_a_message_is_sent_once_and_read_by_its_receiver_only(self):
        note = ID % 130
        send = f"select config.message_send('{note}', 'bob', 'look now')"
        self.assertEqual((self.ok("ann", send), self.ok("ann", send)), ("t", "f"))
        self.refused("ann", f"select config.message_send('{note}', 'bob', 'other words')", "CF004")
        self.refused("lea", send, "CF004")
        self.assertEqual(self.ok("lea", "select count(*) from config.message_take()"), "0")
        self.assertEqual(self.ok("bob", "select attempt, from_agent from config.message_take(5, '1 second')"), "1|ann")
        self.assertEqual(self.ok("bob", "select count(*) from config.message_take()"), "0")
        self.ok("bob", "select pg_sleep(1.1)")
        self.assertEqual(self.ok("bob", "select attempt from config.message_take()"), "2")
        self.refused("bob", f"select config.message_read('{note}', 1)", "CF001")
        read = f"select config.message_read('{note}', 2)"
        self.assertEqual((self.ok("bob", read), self.ok("bob", read)), ("t", "f"))

    def test_a_message_to_a_role_stands_there_once_until_its_holder_has_it(self):
        call = f"select config.role_message('{ID % 131}', 'checks', 't5 on box', 'the plan is wrong', now()%s)"
        waits = f"select count(*) from config.message where role = 'checks' and read_at is null and id = '{ID % 131}'"
        self.ok("ann", call % "")
        self.ok("ann", call % "")
        self.assertEqual(self.ok("bob", waits), "1")
        self.ok("bob", call % ", timestamptz '2026-12-31 07:00Z'")
        self.ok("bob", call % ", now()")
        self.assertEqual(self.ok("ann", f"select read_at = '2026-12-31 07:00Z' from config.message where id = '{ID % 131}'"), "t")
        self.assertEqual(self.ok("ann", "select count(*) from config.message_take()"), "0", "no terminal's own message")

    def test_only_the_hook_writes_words_and_nobody_changes_them(self):
        ask = self.ask(140)
        self.refused("ann", "insert into config.ask (said_at, words, session, signature) values (now(), 'fake', 's', 'x')", "42501")
        for user in ("hook", "ann", "broom"):
            self.refused(user, f"update config.ask set words = 'x' where id = '{ask}'", "42501")
            self.refused(user, f"delete from config.ask where id = '{ask}'", "42501")
        for change in ("update config.ask set words = 'x'", "delete from config.decision", "truncate config.evidence cascade"):
            self.refused("postgres", change, "CF003")

    def test_nobody_writes_as_somebody_else_or_at_another_level(self):
        row = "insert into config.decision (context, choice, why, can_undo, certainty, %s) values ('c', 'x', 'w', true, 'sure', '%s')"
        self.refused("ann", row % ("author", "bob"), "42501")
        self.refused("ann", row % ("level", "human"), "42501")
        self.refused("ann", "insert into config.task (id, title) values (gen_random_uuid(), 'past the function')", "42501")
        self.refused("ann", f"update config.task set status = 'done' where id = '{ID % 100}'", "42501")
        self.refused("ann", "select config.agent_add('eve', 'config_agent', 'lead')", "42501")

    def test_a_decision_is_replaced_once_and_never_from_below(self):
        row = "insert into config.decision (id, context, choice, why, can_undo, certainty, replaces, ask_id) values ('%s', 'c', '%s', 'w', true, 'sure', %s, %s)"
        ask = self.ask(150)
        self.refused("hook", row % (ID % 151, "no quote", "null", "null"), "human_decision_quotes_an_ask")
        self.ok("ann", row % (ID % 152, "first", "null", "null"))
        self.ok("hook", row % (ID % 153, "his", f"'{ID % 152}'", f"'{ask}'"))
        self.refused("bob", row % (ID % 154, "fork", f"'{ID % 152}'", "null"), "23505")
        self.refused("lea", row % (ID % 155, "over his", f"'{ID % 153}'", "null"), "CF002")
        self.assertEqual(self.ok("ann", f"select choice from config.decision_now where id in ('{ID % 152}', '{ID % 153}')"), "his")

    def test_a_merge_needs_a_pass_on_the_same_commit(self):
        merge = "insert into config.decision (kind, context, choice, why, can_undo, certainty, evidence_id, commit_sha) values ('merge', 'c', 'merge', 'w', true, 'sure', %s, '%s')"
        proof = "insert into config.evidence (id, commit_sha, check_name, result) values ('%s', '%s', 'suite', '%s')"
        self.refused("ann", merge % ("null", SHA), "merge_names_its_proof")
        self.ok("ann", proof % (ID % 160, SHA, "fail") + ";" + proof % (ID % 161, SHA, "pass"))
        self.refused("ann", merge % (f"'{ID % 160}'", SHA), "merge_proof_passed_on_that_commit")
        self.refused("ann", merge % (f"'{ID % 161}'", "b" * 40), "merge_proof_passed_on_that_commit")
        self.ok("ann", merge % (f"'{ID % 161}'", SHA))

    def test_an_ask_stays_open_until_something_is_done_or_decided(self):
        ask = self.ask(170)
        is_open = f"select count(*) from config.ask_open where id = '{ask}'"
        self.assertEqual(self.ok("ann", is_open), "1")
        for n, end, left in ((171, "dropped", "1"), (172, "done", "0")):
            self.ok("ann", f"select config.task_add('{ID % n}', 't', p_area => 'a{n}', p_ask => '{ask}')")
            self.assertEqual(self.ok("ann", is_open), "1")
            self.ok("ann", f"select from config.task_claim('1 minute', 'a{n}'); select config.task_finish('{ID % n}', 1, 'o', '{end}')")
            self.assertEqual(self.ok("ann", is_open), left)

    def test_one_trial_runs_at_a_time(self):
        start = "insert into config.trial (slug, commit_sha, ends_at) values ('%s', '" + SHA + "', now() + interval '3 days')"
        self.ok("ann", start % "first-trial")
        self.refused("bob", start % "second-trial", "23505")
        self.refused("bob", "select config.trial_end('first-trial', 'kept')", "CF002")
        self.ok("lea", "select config.trial_end('first-trial', 'taken_back')")
        self.ok("bob", start % "second-trial")

    def test_clean_up_removes_only_what_is_old_finished_and_unasked(self):
        ask = self.ask(180)
        for n, link in ((181, "null"), (182, f"'{ask}'"), (183, "null")):
            self.ok("ann", f"select config.task_add('{ID % n}', 't', p_area => 'a{n}', p_ask => {link}); select from config.task_claim('1 minute', 'a{n}'); select config.task_finish('{ID % n}', 1, 'o')")
        self.ok("postgres", f"update config.task set finished_at = now() - interval '91 days' where id in ('{ID % 181}', '{ID % 182}')")
        self.ok("broom", "delete from config.task")
        self.assertEqual(self.ok("ann", f"select string_agg(right(id::text, 3), ',' order by id) from config.task where id in ('{ID % 181}', '{ID % 182}', '{ID % 183}')"), "182,183")

    def test_a_login_that_exists_is_never_taken_over(self):
        self.refused("postgres", "select config.agent_add('authenticated', 'config_agent', 'lead')", "CF004")
        self.assertEqual(self.ok("ann", "select count(*) from config.agent where login = 'authenticated'"), "0")

    def test_a_retired_login_is_out(self):
        self.ok("postgres", "select config.agent_add('old', 'config_agent', 'worker'); alter role old password 'throwaway'")
        self.ok("old", "select count(*) from config.task")
        self.ok("postgres", "select config.agent_retire('old')")
        self.refused("old", "select 1", "not permitted to log in")
        self.assertEqual(self.ok("postgres", "select count(*) from config.agent_logins()"), "0")


if __name__ == "__main__":
    unittest.main()
