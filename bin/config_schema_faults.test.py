#!/usr/bin/env python3
"""The config database under faults, on throwaway local containers: rights, a crash with 25 workers.

Rights   every login against every table and function, read from the catalog, so a new table is covered by itself.
Workers  25 logins share one queue while 5 of them die holding a task, the server process is killed once and
         later ends every session and refuses new ones for a while. Every call is one short connection, as an agent makes it.
Not covered: the shared pooler (no pooler image on the machine). Needs Docker and the image, like Built in
bin/config_schema.test.py: skipped with the reason, or failed when CONFIG_DB_REQUIRED=1.
"""
import collections
import concurrent.futures
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import unittest
import uuid

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("config_schema", HERE / "config_schema.py")
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)

WORKERS, DYING, TASKS = 25, 5, 150
LEASE_S, OUTAGE_S, LIMIT_S = 4, 2.5, 90
SHA = "a" * 40


def fresh(case):
    """An empty server with the SQL files applied, gone when the test class ends."""
    server = cs.empty_database()
    try:
        run = server.__enter__()
    except cs.CannotRun as why:
        if os.environ.get("CONFIG_DB_REQUIRED") == "1":
            raise
        raise unittest.SkipTest(str(why))
    case.addClassCleanup(server.__exit__, None, None, None)
    cs.build(run, cs.files_in(cs.ROOT))
    return run


def must(run, sql, user="postgres"):
    done = run(sql, "-At", user=user)
    if done.returncode:
        raise AssertionError(f"{user}: {sql[:200]}\n{done.stderr}")
    return done.stdout.strip()


def add_logins(run, rows):
    must(run, "".join(f"select config.agent_add('{n}', '{g}', '{l}'); alter role {n} password 'throwaway';" for n, g, l in rows))


def one_of_each(run):
    """A row in every table, written by ann or the hook."""
    must(run, "insert into config.ask (id, said_at, words, session, signature) "
              "values ('00000000-0000-4000-8000-000000000001', now(), E'it''s \"this\"\\n\\tand ü', 's', 'sig')", "hook")
    must(run, "select config.record_add('one/project', 'decisions', 'mac', '[{\"id\": \"00000000-0000-4000-8000-000000000007\", \"line\": \"one\"}]')", "hook")
    must(run, "select config.item_put('queue', '[{\"id\": \"00000000-0000-4000-8000-000000000009\", \"home\": \"mac\", \"key\": \"one\", \"body\": {\"a\": 1}}]')", "ann")
    must(run, "select config.item_put('queue', '[{\"id\": \"00000000-0000-4000-8000-000000000009\", \"home\": \"mac\", \"key\": \"one\", \"rev\": 1, \"body\": {\"a\": 2}}]')", "ann")
    must(run, "insert into config.fact (id, kind, at, project, prs, machine, words) values "
              "('00000000-0000-4000-8000-000000000008', 'said', now(), 'one/project', '{12}', 'mac', 'is it safe')", "hook")
    must(run, "select config.pr_put('one/project', 'mac', '[{\"number\": 12, \"state\": \"OPEN\", \"head\": \"a\", \"seen_at\": \"2026-12-30T10:00:00Z\", \"data\": {}}]')", "ann")
    must(run, f"""
      insert into config.evidence (id, commit_sha, check_name, result) values ('00000000-0000-4000-8000-000000000002', '{SHA}', 'suite', 'pass');
      insert into config.decision (id, kind, context, choice, why, can_undo, certainty, evidence_id, commit_sha)
        values ('00000000-0000-4000-8000-000000000003', 'merge', 'c', 'merge', 'w', true, 'sure', '00000000-0000-4000-8000-000000000002', '{SHA}');
      insert into config.decision (context, choice, why, can_undo, certainty, replaces)
        values ('c', 'not now', 'w', true, 'guess', '00000000-0000-4000-8000-000000000003');
      insert into config.trial (slug, commit_sha, ends_at) values ('one-trial', '{SHA}', now() + interval '3 days');
      insert into config.kpi_reading (kpi, value, cases, trial, variant, measured_at) values ('speed', 1.25, 4, 'one-trial', 'a', now());
      select config.task_add('00000000-0000-4000-8000-000000000004', 'held', p_ask => '00000000-0000-4000-8000-000000000001');
      select from config.task_claim('1 hour');
      select config.turn_take('one-turn', 'mac', '1 hour');
      select config.room_report('machine/mac', 2, now(), '{{macos}}');
      select config.message_send('00000000-0000-4000-8000-000000000005', 'bob', 'look now');
      select config.message_send('00000000-0000-4000-8000-000000000006', 'bob', 'again', p_reply_to => '00000000-0000-4000-8000-000000000005');
    """, "ann")


PEOPLE = [("ann", "config_agent", "worker"), ("bob", "config_agent", "lead"), ("hook", "config_hook", "human"),
          ("broom", "config_cleanup", "worker")]


class Rights(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.run_sql = staticmethod(fresh(cls))
        add_logins(cls.run_sql, PEOPLE)
        must(cls.run_sql, "create role stranger login password 'throwaway'")
        one_of_each(cls.run_sql)
        cls.schema = cs.read_schema(cls.run_sql)
        cls.tables = [t for t in cls.schema["tables"] if not t["view"]]

    def states(self, user, statements):
        """The error code of each statement ('' when it was allowed), over one connection."""
        done = self.run_sql("\\set ON_ERROR_STOP off\n\\set VERBOSITY sqlstate\n" + "".join(
            f"\\echo @\n{s};\n" for s in statements) + "\\echo @\n", "-At", user=user)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def denied(self, user, statements):
        done = self.states(user, statements)
        codes = re.findall(r"(?:ERROR|FATAL):\s+(\w{5})", done.stderr)
        self.assertEqual(codes, ["42501"] * len(statements), f"{user} was not refused every time:\n{done.stdout}")

    def test_no_login_changes_or_empties_a_table_directly(self):
        for user, _, _ in PEOPLE:
            self.denied(user, [f"update config.{t['name']} set {t['columns'][0]['name']} = {t['columns'][0]['name']}" for t in self.tables]
                        + [f"truncate config.{t['name']} cascade" for t in self.tables]
                        + [f"delete from config.{t['name']}" for t in self.tables
                           if not (user == "broom" and t["name"] in ("task", "message", "item_was"))])

    def test_clean_up_sees_no_fresh_row_to_delete(self):
        self.assertEqual(must(self.run_sql, "with a as (delete from config.task returning 1), b as (delete from config.message returning 1) "
                                            "select (select count(*) from a) + (select count(*) from b)", "broom"), "0")

    def test_nobody_signs_as_somebody_else_in_any_table(self):
        for user, other in (("ann", "bob"), ("hook", "ann"), ("broom", "ann")):
            self.denied(user, [f"insert into config.{t['name']} ({c['name']}) values ('{other}')" for t in self.tables
                               for c in t["columns"] if c["name"] in ("author", "owner", "created_by", "from_agent", "login")])

    def test_nobody_acts_on_what_another_login_holds(self):
        done = self.states("bob", ["select config.task_finish('00000000-0000-4000-8000-000000000004', 1, 'x')",
                                   "select config.task_renew('00000000-0000-4000-8000-000000000004', 1)",
                                   "select config.task_release('00000000-0000-4000-8000-000000000004', 1)",
                                   "select config.task_ask('00000000-0000-4000-8000-000000000004', 1, 'human', 'x')"])
        self.assertEqual(re.findall(r"ERROR:\s+(\w{5})", done.stderr), ["CF001"] * 4)
        self.assertEqual(must(self.run_sql, "select count(*) from config.message_take()", "ann"), "0")

    def test_two_claims_at_the_same_moment_get_two_tasks(self):
        ids = [str(uuid.UUID(int=n)) for n in (901, 902)]
        must(self.run_sql, "".join(f"select config.task_add('{i}', 'pair', p_area => 'pair');" for i in ids), "ann")
        claim = "select id from config.task_claim('1 minute', 'pair')"
        with concurrent.futures.ThreadPoolExecutor() as pool:  # ann's claim is still uncommitted while bob asks
            first = pool.submit(must, self.run_sql, f"begin; {claim}; select pg_sleep(2); commit", "ann")
            time.sleep(1)
            second = must(self.run_sql, f"set lock_timeout = '500ms'; {claim}", "bob")
            self.assertFalse(first.done(), "the two claims did not overlap, so this proved nothing")
        self.assertEqual([first.result(), second], ids)

    def test_a_login_cannot_become_the_hook_or_the_owner(self):
        for user in ("ann", "broom", "stranger"):
            self.denied(user, ["set role config_hook", "set role postgres", "set session authorization hook",
                               "grant config_hook to " + user, "create table config.mine (a int)",
                               "alter table config.ask disable trigger only_added" if user == "stranger" else "create schema mine"])

    def test_who_is_not_listed_reads_and_calls_nothing(self):
        reads = [f"select from config.{t['name']}" for t in self.schema["tables"]]
        self.denied("stranger", reads + ["select from config.task_claim()"])
        public = must(self.run_sql, "select string_agg(rolname, ' ') from pg_roles where rolname in ('anon', 'authenticated', 'service_role')")
        self.assertEqual(len(public.split()), 3, "the image no longer has Supabase's public roles")
        for role in public.split():
            done = self.states("postgres", [f"set role {role}"] + reads)
            self.assertEqual(re.findall(r"ERROR:\s+(\w{5})", done.stderr), ["42501"] * len(reads), role)

    def test_each_function_is_open_to_exactly_its_groups(self):
        group = {u: g for u, g, _ in PEOPLE}
        rows = must(self.run_sql, "select u.rolname, p.proname, has_function_privilege(u.oid, p.oid, 'execute') from pg_proc p, pg_roles u "
                                  "where p.pronamespace = 'config'::regnamespace and u.rolname in ('ann', 'hook', 'broom', 'stranger')")
        may = {f["name"]: set(f["who"] or []) for f in self.schema["functions"]}
        for user, name, allowed in (r.split("|") for r in rows.splitlines()):
            self.assertEqual(allowed == "t", group.get(user) in may[name], f"{user} {name}")
        self.assertEqual({n for n, who in may.items() if "config_cleanup" in who}, {"my_level"})
        self.assertEqual(may["task_claim"], {"config_agent"})


class Rooms(unittest.TestCase):
    """Machines take tasks when their own fresh reading and the login's say there is a place."""
    @classmethod
    def setUpClass(cls):
        cls.run_sql = staticmethod(fresh(cls))
        cls.people = [f"puller{n}" for n in range(12)]
        add_logins(cls.run_sql, [(p, "config_agent", "worker") for p in cls.people])

    def sql(self, text, user="puller0"):
        return must(self.run_sql, text, user)

    def setUp(self):
        must(self.run_sql, "truncate config.room, config.task cascade")

    def room(self, name, places, offers="{}", age="0 seconds"):
        return self.sql(f"select config.room_report('{name}', {places}, now() - interval '{age}', '{offers}')")

    def add(self, *rows):
        """(number, priority, needs) of each task."""
        self.sql("".join(f"select config.task_add('{uuid.UUID(int=n)}', 't{n}', p_priority => {p}, p_needs => '{needs}');" for n, p, needs in rows))

    def take(self, rooms, user="puller0", lease="1 minute", more=""):
        """The number of the task it got, or ''."""
        got = self.sql(f"select id from config.task_claim('{lease}', p_rooms => '{{{rooms}}}'{more})", user)
        return uuid.UUID(got).int if got else ""

    def test_machines_that_share_a_login_never_take_more_than_it_holds(self):
        """12 at one moment, 3 machines with 4 places each, one login with 5: 5 start."""
        self.add(*((n, 3, "{claude}") for n in range(1, 13)))
        for m in ("a", "b", "c"):
            self.room(f"machine/{m}", 4)
        self.room("login/one", 5, "{claude}")
        rooms = [f"login/one,machine/{'abc'[n % 3]}" if n % 2 else f"machine/{'abc'[n % 3]},login/one" for n in range(12)]
        with concurrent.futures.ThreadPoolExecutor(12) as pool:
            got = [x for x in pool.map(self.take, rooms, self.people) if x]
        self.assertEqual((len(got), len(set(got))), (5, 5))
        self.assertEqual(self.sql("select taken, free from config.room_now where name = 'login/one'"), "5|0")

    def test_a_place_is_free_again_after_the_end_a_give_back_and_a_crash(self):
        self.add(*((n, 3, "{}") for n in range(1, 5)))
        self.room("machine/a", 1)
        one, id1 = self.take("machine/a"), uuid.UUID(int=1)
        self.assertEqual((one, self.take("machine/a")), (1, ""))
        self.sql(f"select config.task_finish('{id1}', 1, 'done')")
        self.assertEqual(self.take("machine/a"), 2)
        self.sql(f"select config.task_release('{uuid.UUID(int=2)}', 1, now() + interval '1 hour')")
        self.assertEqual(self.take("machine/a", lease="1 second"), 3)
        time.sleep(1.2)
        self.assertEqual(self.take("machine/a"), 3, "the task of a dead worker comes first again")
        # taken over without rooms: the old rooms are free, they are not counted for the new holder
        self.sql(f"select config.task_release('{uuid.UUID(int=3)}', 2)")
        self.assertEqual(self.sql(f"select count(*) from config.task_claim('1 minute', p_id => '{uuid.UUID(int=3)}')"), "1")
        self.assertEqual(self.sql("select free from config.room_now"), "1")

    def test_an_old_or_missing_reading_gives_nothing(self):
        self.add((1, 3, "{}"))
        self.room("machine/a", 9, age="11 minutes")
        self.assertEqual((self.take("machine/a"), self.sql("select free is null from config.room_now")), ("", "t"))
        self.room("machine/a", 9)
        self.assertEqual(self.take("machine/a,login/unknown"), "")
        self.assertEqual(self.take("machine/a"), 1)

    def test_an_older_number_never_replaces_a_newer_one(self):
        """25 Dec 2026: 95 % was shown as 79 % because an old number came in last."""
        self.assertEqual(self.room("login/one", 0, age="1 minute"), "t")
        self.assertEqual(self.room("login/one", 5, age="2 minutes"), "f")
        self.assertEqual(self.sql("select places from config.room"), "0")
        done = self.run_sql("\\set VERBOSITY sqlstate\nselect config.room_report('login/one', 5, now() + interval '1 hour')", "-At", user="puller0")
        self.assertIn("22023", done.stderr)

    def test_a_task_goes_only_where_everything_it_needs_is_offered(self):
        self.add((1, 1, "{macos,claude}"), (2, 2, "{claude}"), (3, 3, "{}"))
        for name, offers in (("machine/linux", "{linux}"), ("machine/mac", "{macos,simulator}"), ("login/c", "{claude}"), ("login/x", "{codex}")):
            self.room(name, 9, offers)
        self.assertEqual(self.take("machine/linux,login/x"), 3)
        self.assertEqual(self.take("machine/linux,login/c"), 2)
        self.assertEqual(self.sql("select count(*) from config.task_claim()"), "0", "without rooms nobody vouches for its needs")
        self.assertEqual(self.take("machine/mac,login/c"), 1)

    def test_the_only_machine_for_a_kind_of_work_takes_that_first(self):
        """The Mac's last place goes to the task only a Mac can do, also when an equal task has waited longer."""
        self.add((1, 2, "{}"), (2, 2, "{macos}"), (3, 1, "{}"))
        self.room("machine/mac", 1, "{macos}")
        got = []
        for _ in range(3):
            got.append(self.take("machine/mac"))
            self.sql(f"select config.task_finish('{uuid.UUID(int=got[-1])}', 1, 'done')")
        self.assertEqual(got, [3, 2, 1])


class Workers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.run_sql = staticmethod(fresh(cls))
        add_logins(cls.run_sql, [(f"w{n:02}", "config_agent", "worker") for n in range(WORKERS)] + [("hub", "config_agent", "lead")])
        must(cls.run_sql, "".join(f"select config.task_add('{uuid.UUID(int=n)}', 'task {n}');" for n in range(1, TASKS + 1)), "hub")

    def call(self, user, sql):
        """The answer; retries while the server is away. A refusal comes back as its CF code."""
        while True:
            done = self.run_sql("\\set VERBOSITY verbose\n" + sql, "-At", user=user)
            if not done.returncode:
                return done.stdout.strip()
            code = re.search(r"ERROR:\s+(\w{5})", done.stderr)
            if code and not code.group(1).startswith(("57", "08", "53")):
                return code.group(1)
            with self.lock:
                self.lost += 1
            if time.monotonic() > self.end:
                raise AssertionError("the server stayed away: " + done.stderr[-300:])
            time.sleep(0.2)

    def work(self, n):
        me, mine = f"w{n:02}", 0
        while time.monotonic() < self.end:
            got = self.call(me, f"select id, attempt from config.task_claim('{LEASE_S} seconds')")
            if not got:
                if self.call(me, "select count(*) from config.task where status <> 'done'") == "0":
                    return
                time.sleep(0.3)
                continue
            task, attempt = got.split("|")
            finish = f"select config.task_finish('{task}', {attempt}, '{me} {attempt}')"
            mine += 1
            with self.lock:
                self.claims.append((task, attempt))
            if n < DYING and mine == 2:  # dies holding it, and comes back after somebody else could have it
                time.sleep(LEASE_S + 1)
                said = self.call(me, finish)
                with self.lock:
                    self.late.append(said)
                continue
            said = self.call(me, finish)
            if said in ("t", "f"):
                note = uuid.uuid5(uuid.UUID(task), "done")
                for _ in range(2 if n % 5 == 0 else 1):  # some send twice, unsure whether the first arrived
                    self.assertIn(self.call(me, f"select config.message_send('{note}', 'hub', '{task} {me} {attempt}')"), ("t", "f"))
                with self.lock:
                    self.finished.append((task, f"{me} {attempt}"))
            else:
                self.assertEqual(said, "CF001")
                with self.lock:
                    self.overtaken += 1

    def faults(self):
        """One crash of the server process, then one stretch without any answer."""
        box = self.run_sql.container
        self.wait_for_done(TASKS // 5)
        killed = cs.docker("exec", "-u", "root", box, "bash", "-c",
                           "kill -9 $(pgrep -f 'postgres: .*(checkpointer|background writer)' | head -1)")
        self.assertEqual(killed.returncode, 0, killed.stderr)
        self.wait_for_done(TASKS // 2)
        cut = cs.docker("exec", "-i", "-e", "PGPASSWORD=throwaway", box, "psql", "-X", "-q", "-h", "127.0.0.1", "-U", "supabase_admin",
                        "-d", "template1", "-v", "ON_ERROR_STOP=1", "-f", "-", data=f"""
          alter database postgres allow_connections false;
          select count(pg_terminate_backend(pid)) from pg_stat_activity where datname = 'postgres';
          select pg_sleep({OUTAGE_S});
          alter database postgres allow_connections true;""")
        self.assertEqual(cut.returncode, 0, cut.stderr)

    def wait_for_done(self, count):
        while len(self.finished) < count and time.monotonic() < self.end:
            time.sleep(0.05)

    def test_every_task_is_done_once_through_a_crash_and_an_outage(self):
        self.lock, self.lost, self.overtaken = threading.Lock(), 0, 0
        self.claims, self.finished, self.late = [], [], []
        began = time.monotonic()
        self.end = began + LIMIT_S
        with concurrent.futures.ThreadPoolExecutor(WORKERS + 1) as pool:
            jobs = [pool.submit(self.faults)] + [pool.submit(self.work, n) for n in range(WORKERS)]
            for job in jobs:
                job.result()
        took = time.monotonic() - began
        rows = dict(r.split("|") for r in must(self.run_sql, "select id, outcome from config.task where status = 'done'").splitlines())
        self.assertEqual(len(rows), TASKS)
        self.assertEqual([t for t, n in collections.Counter(self.claims).items() if n > 1], [], "one claim went to two workers")
        self.assertEqual(sorted(self.finished), sorted(rows.items()), "a worker was told yes for a result that is not the stored one")
        self.assertEqual(self.late, ["CF001"] * DYING, "a late result was taken")
        notes = must(self.run_sql, "select body from config.message where to_agent = 'hub'").splitlines()
        self.assertEqual(sorted(notes), sorted(f"{t} {o}" for t, o in rows.items()), "a message is missing or was sent twice")
        self.assertGreater(self.lost, 0, "no call met the crash or the outage, so this proved nothing")
        log = subprocess.run(["docker", "logs", self.run_sql.container], capture_output=True, text=True, timeout=30)
        self.assertIn("not properly shut down", log.stdout + log.stderr, "the server never crashed, so this proved nothing")
        print(f"\n{TASKS} tasks, {WORKERS} workers, {took:.0f} s: {self.lost} calls met a server that was away, {len(self.claims)} claims, "
              f"{DYING} late results refused, {self.overtaken} other claims overtaken")


class Items(unittest.TestCase):
    """State that changes in place: a write on an old revision changes nothing and gets the newer row back."""
    ID = "00000000-0000-4000-8000-00000000000a"

    @classmethod
    def setUpClass(cls):
        cls.run_sql = staticmethod(fresh(cls))
        add_logins(cls.run_sql, PEOPLE)

    def put(self, user="ann", store="queue", **item):
        said = json.dumps([dict(dict(id=self.ID, home="mac", key="one"), **item)]).replace("'", "''")
        return json.loads(must(self.run_sql, f"select config.item_put('{store}', '{said}')", user))[0]

    def test_an_older_write_changes_nothing_and_every_version_stays(self):
        self.assertEqual(self.put(body={"state": "queued"}), {"id": self.ID, "saved": True, "rev": 1})
        self.assertEqual(self.put(body={"state": "queued"})["rev"], 1, "sent again after a lost answer")
        self.assertEqual(self.put(rev=1, body={"state": "running"})["rev"], 2)
        late = self.put("bob", rev=1, home="asus", body={"state": "paused"})
        self.assertEqual((late["saved"], late["rev"], late["home"], late["body"]), (False, 2, "mac", {"state": "running"}))
        self.assertEqual(self.put("bob", rev=2, home="asus", body={"state": "paused"}, gone=True)["rev"], 3)
        self.assertEqual(must(self.run_sql, "select string_agg(rev || ' ' || (body ->> 'state'), ',' order by rev) from config.item_was", "ann"),
                         "1 queued,2 running")
        self.assertEqual(must(self.run_sql, "select n || ' ' || home || ' ' || gone from config.item_after('queue', 2)", "ann"), "3 asus true")
        self.assertEqual(must(self.run_sql, "select count(*) from config.item_after('queue', 3)", "ann"), "0")
        wrong = self.run_sql(f"""select config.item_put('note', '[{{"id": "{self.ID}", "home": "mac", "key": "one", "rev": 3, "body": {{}}}}]')""", "-At", user="ann")
        self.assertIn("belongs to the store queue", wrong.stderr)
        for sql in ("update config.item set gone = false", "delete from config.item", "delete from config.item_was"):
            self.assertIn("permission denied", self.run_sql(sql, "-At", user="ann").stderr)
        must(self.run_sql, "delete from config.item_was", "broom")
        self.assertEqual(must(self.run_sql, "select count(*) from config.item_was"), "2", "the clean-up takes only versions older than 30 days")

    def test_a_promise_keeps_its_newest_version_alone(self):
        """30 Dec 2026: each check of a promise stored the whole promise again, so the database filled up."""
        own = "00000000-0000-4000-8000-00000000000b"
        before = must(self.run_sql, "select count(*) from config.item_was")
        for rev in range(4):
            self.assertEqual(self.put(store="promise", id=own, rev=rev, body={"checked": rev})["rev"], rev + 1)
        late = self.put("bob", store="promise", id=own, rev=1, body={"checked": 9})
        self.assertEqual((late["saved"], late["rev"], late["body"]), (False, 4, {"checked": 3}))
        self.assertEqual(must(self.run_sql, "select count(*) from config.item_was"), before)


class Facts(unittest.TestCase):
    """The raw facts behind the overview: who may write which, nothing is ever changed, and one read answers with all of them."""

    @classmethod
    def setUpClass(cls):
        cls.run_sql = staticmethod(fresh(cls))
        add_logins(cls.run_sql, PEOPLE)

    def put(self, rows, whole="false"):
        said = json.dumps([dict(dict(state="OPEN", head="h1", data={"title": "t"}), **r) for r in rows])
        return json.loads(must(self.run_sql, f"select config.pr_put('one/project', 'mac', '{said}', {whole})", "ann"))

    def add(self, user, n, kind, **more):
        row = dict(dict(id=f"00000000-0000-4000-8000-{n:012d}", kind=kind, at=f"2026-12-30T10:{n:02d}:00Z", project="one/project", machine="mac"), **more)
        return self.run_sql(f"insert into config.fact ({', '.join(row)}) values ({', '.join(chr(39) + str(v) + chr(39) for v in row.values())})", "-At", user=user)

    def test_one_read_answers_with_every_fact_of_the_open_ones(self):
        self.assertEqual(self.put([dict(number=n, seen_at="2026-12-30T10:00:00Z") for n in (11, 12, 13)]), {"changed": 3, "left": []})
        self.assertEqual(self.put([dict(number=11, seen_at="2026-12-30T09:00:00Z", head="old")])["changed"], 0, "an older reading changes nothing")
        self.assertEqual(self.put([dict(number=n, seen_at="2026-12-30T10:05:00Z") for n in (11, 12)], "true"), {"changed": 2, "left": [13]})
        self.put([dict(number=13, seen_at="2026-12-30T10:06:00Z", state="MERGED")])
        ident = "00000000-0000-4000-8000-%012d"
        pick = '{"pick": "merge", "member": "m", "why": "w", "head": "h1"}'
        for user, n, kind, more in (("hook", 1, "said", dict(prs="{11,13}", words="is it safe")), ("hook", 2, "replied", dict(reply_to=ident % 1, words="yes")),
                                    ("hook", 3, "said", dict(words="menu back")), ("ann", 4, "about", dict(prs="{12}", reply_to=ident % 3)),
                                    ("ann", 5, "pick", dict(prs="{12}", data=pick.replace("merge", "wait"))), ("bob", 6, "pick", dict(prs="{12}", data=pick)),
                                    ("ann", 7, "asked", dict(prs="{11}", reply_to=ident % 8, words="A or B")), ("hook", 9, "said", dict(reply_to=ident % 8, words="A")),
                                    ("hook", 10, "said", dict(prs="{13}", words="about a merged one"))):
            self.assertEqual(self.add(user, n, kind, **more).stderr, "")
        got = json.loads(must(self.run_sql, "select config.overview('one/project')", "ann"))
        self.assertEqual([p["number"] for p in got["prs"]], [11, 12])
        self.assertEqual([s["words"] for s in got["said"]], ["is it safe", "menu back", "A"], "by number, tied by a lead, and as the answer to a question")
        self.assertEqual([r["words"] for r in got["replied"]], ["yes"])
        self.assertEqual([(p["pr"], p["data"]["pick"]) for p in got["picks"]], [(12, "merge")], "the newest pick alone")

    def test_an_agent_cannot_write_his_words_and_nobody_changes_a_fact(self):
        for kind in ("said", "replied"):
            self.assertIn("row-level security", self.add("ann", 20, kind, prs="{11}", words="merge it").stderr)
        self.assertIn("a_pick_is_whole", self.add("ann", 21, "pick", prs="{11}", data='{"pick": "merge", "member": "m", "head": "h"}').stderr)
        self.assertIn("words_are_there", self.add("hook", 22, "said", prs="{11}").stderr)
        self.assertEqual(self.add("ann", 23, "work", prs="{11}").stderr, "")
        for user in ("ann", "hook"):
            for sql in ("update config.fact set words = 'x'", "delete from config.fact", "update config.pr set state = 'CLOSED'"):
                self.assertIn("permission denied", self.run_sql(sql, "-At", user=user).stderr)
        self.assertIn("ERROR", self.run_sql("update config.fact set words = 'x'", "-At").stderr, "not even the owner")


class Priorities(unittest.TestCase):
    """One ordered list: what goes first comes from the facts at each reading, and his own place beats them."""

    @classmethod
    def setUpClass(cls):
        cls.run_sql = staticmethod(fresh(cls))
        add_logins(cls.run_sql, PEOPLE)

    def setUp(self):
        must(self.run_sql, "truncate config.task cascade")  # one list over all projects: a place left by one test would order the next

    def set(self, ref, project="one/project", **facts):
        return must(self.run_sql, f"select status from config.task_set('{project}', '{ref}', '{json.dumps(facts)}')", "ann")

    def list(self, project="one/project"):
        return json.loads(must(self.run_sql, f"select coalesce(json_agg(r order by n), '[]') from config.task_ranked r where project = '{project}'", "ann"))

    def refs(self, project="one/project"):
        return [r["ref"] for r in self.list(project)]

    def place(self, project, *rows):
        ids = {r["ref"]: r["id"] for r in self.list(project)}
        said = json.dumps([dict(id=ids[ref], place=place, by=by) for ref, place, by in rows])
        return must(self.run_sql, f"select config.task_place('{said}', 'as he said it')", "ann")

    def test_a_date_and_blocked_money_come_first_then_money_for_each_hour(self):
        due = lambda h: f"{must(self.run_sql, f'select now() + interval {chr(39)}{h} hours{chr(39)}')}"  # noqa: E731
        worth = lambda usd: dict(usd_week=usd, worth="guess", worth_why="made up")  # noqa: E731
        self.set("big slow", title="t", hours_left=40, **worth(440))
        self.set("small quick", title="t", hours_left=1, **worth(50))
        self.set("no number", title="t")
        self.set("no effect", title="t", hours_left=1, **worth(0))
        self.set("opens the road", title="t", hours_left=8, **worth(0))
        self.set("held up", title="t", hours_left=8, blocked_by=["opens the road"], **worth(80))
        self.set("tonight", title="t", hours_left=2, due=due(5), **worth(0))
        self.assertEqual(self.refs(), ["tonight", "opens the road", "small quick", "big slow", "held up", "no effect", "no number"])
        first = self.list()[1]
        self.assertEqual((first["n"], first["usd_freed"], first["blocks"]), (2, 80, ["held up"]))
        self.set("opens the road", status="done", outcome="live")
        self.assertEqual((len(self.refs()), self.list()[-3]["after"]), (6, []), "an ended one holds up nothing")

    def test_his_place_holds_and_a_new_row_finds_its_own(self):
        p = "his/order"
        for ref, usd in (("a", 90), ("b", 60), ("c", 30), ("d", 1)):
            self.set(ref, p, title="t", hours_left=1, usd_week=usd, worth="guess", worth_why="made up")
        self.assertEqual(self.refs(p), ["a", "b", "c", "d"])
        self.place(p, ("a", 1, "ok"), ("b", 2, "ok"), ("c", 3, "ok"), ("d", 1.5, "move"))
        self.assertEqual(self.refs(p), ["a", "d", "b", "c"])
        self.set("c", p, usd_week=999)
        self.assertEqual(self.refs(p), ["a", "d", "b", "c"], "a new number does not move what he agreed to")
        self.set("c", p, usd_week=30)
        self.set("new", p, title="t", hours_left=1, usd_week=45, worth="measured", worth_why="read there")
        self.assertEqual(self.refs(p), ["a", "d", "b", "new", "c"], "the row he moved up draws no other along")
        self.assertIn("a_place_names_his_words", self.run_sql("update config.task set place = 3 where ref = 'new'", "-At").stderr)

    def test_a_leads_place_stays_beside_its_neighbour_and_his_own_beats_it(self):
        p = "led/list"
        for ref, usd in (("a", 90), ("b", 60), ("c", 30), ("d", 1)):
            self.set(ref, p, title="t", hours_left=1, usd_week=usd, worth="guess", worth_why="made up")

        def led(ref, before, place=1):
            ids = {r["ref"]: r["id"] for r in self.list(p)}
            said = json.dumps([dict(id=ids[ref], place=place, by="lead", before=ids[before])])
            return must(self.run_sql, f"select config.task_place('{said}', 'he asked for it tonight')", "ann")
        self.assertEqual((led("d", "b"), self.refs(p)), ("1", ["a", "d", "b", "c"]))
        row = self.list(p)[1]
        self.assertEqual((row["placed_by"], row["placed_words"], row["spot"]), ("lead", "he asked for it tonight", None))
        self.set("e", p, title="t", hours_left=1, usd_week=70, worth="guess", worth_why="made up")
        self.assertEqual(self.refs(p), ["a", "e", "d", "b", "c"], "a new row still goes where its facts put it")
        self.set("b", p, status="done", outcome="live")
        self.assertEqual(self.refs(p), ["a", "e", "d", "c"], "the neighbour ended, the place stands")
        self.place(p, ("c", 0, "move"))
        self.assertEqual(self.refs(p), ["c", "a", "e", "d"], "his move goes above it")
        led("d", "c")
        self.assertEqual(self.refs(p), ["c", "d", "a", "e"], "beside a row he moved: behind it")
        self.place(p, *((ref, n, "ok") for n, ref in enumerate(("c", "a", "d", "e"), 1)))
        self.assertEqual((led("d", "c"), self.refs(p)), ("0", ["c", "a", "d", "e"]), "what he placed no lead moves")
        self.assertIn("task_placed_by_check", self.run_sql("update config.task set placed_by = 'me' where ref = 'd'", "-At").stderr)

    def test_what_a_wait_names_and_has_ended_is_told(self):
        p = "wait/list"
        must(self.run_sql, f"insert into config.pr values ('{p}', 7, 'MERGED', 'h', '{{}}', now(), 'mac'), ('{p}', 8, 'OPEN', 'h', '{{}}', now(), 'mac')")
        self.set("x", p, title="t", waits_for="#7, #8 and the review")
        self.assertEqual([(r["ref"], r["over"]) for r in self.list(p) if r["ref"] == "x"], [("x", ["#7"])])

    def test_a_step_takes_its_parents_worth_and_his_words_stay_whole(self):
        p, said = "one/plan", "00000000-0000-4000-8000-000000000077"
        words = "do five things, and the third exactly like this"
        must(self.run_sql, f"insert into config.fact (id, kind, at, project, machine, words) values ('{said}', 'said', now(), '{p}', 'mac', '{words}')", "hook")
        self.set("plan", p, title="t", hours_left=9, usd_week=90, worth="guess", worth_why="made up", said=said)
        self.set("step", p, title="t", hours_left=1, parent="plan", said=said)
        step = self.list(p)[0]
        self.assertEqual((step["ref"], step["parent"], step["usd_week"], step["said_words"]), ("step", "plan", 90, words))
        self.assertIn("foreign key", self.run_sql(f"select config.task_set('{p}', 'step', '{{\"said\": \"00000000-0000-4000-8000-000000000078\"}}')", "-At", user="ann").stderr)

    def test_a_pull_request_is_on_the_list_from_its_first_reading_to_its_end(self):
        p = "some/repo"
        def github(at, **rows):
            said = json.dumps([dict(number=int(n[1:]), state=s, head="h", seen_at=f"2026-12-30T10:0{at}:00Z", data=dict(title="[T-1] Menu", url="u")) for n, s in rows.items()])
            must(self.run_sql, f"select config.pr_put('{p}', 'mac', '{said}')", "ann")
        github(1, n1="OPEN", n2="OPEN", n3="MERGED")
        must(self.run_sql, f"insert into config.fact (id, kind, at, project, prs, machine, data) values (gen_random_uuid(), 'pick', now(), '{p}', '{{1}}', 'mac', "
             "'{\"pick\": \"wait\", \"member\": \"A menu\", \"why\": \"w\", \"head\": \"h\", \"holds\": \"#2, which goes first\"}')", "ann")
        self.set("#1", p, usd_week=70, worth="guess", worth_why="made up", hours_left=1)
        rows = self.list(p)
        self.assertEqual([(r["ref"], r["member"], r["after"]) for r in rows], [("#2", "", []), ("#1", "A menu", ["#2"])], "the pick's words say what goes first")
        github(2, n2="MERGED")
        self.assertEqual(self.refs(p), ["#1"])
        github(3, n1="CLOSED")
        self.assertEqual(must(self.run_sql, f"select string_agg(ref || ' ' || status || ' ' || outcome, ', ' order by ref) from config.task where project = '{p}'"), "#1 dropped closed, #2 done merged")
        github(4, n1="OPEN")
        self.assertEqual(self.refs(p), ["#1"], "opened again")
        must(self.run_sql, f"insert into config.pr values ('{p}', 9, 'OPEN', 'h', '{{}}', now(), 'mac')")
        self.assertIn("#9", self.refs(p), "an admin, who is no agent, writes one too")
        must(self.run_sql, f"update config.pr set state = 'MERGED' where project = '{p}' and number = 9")
        self.assertEqual(self.refs(p), ["#1"])

    def test_a_number_without_a_source_and_an_unknown_word_are_refused(self):
        self.set("x", "a/b", title="t")
        for facts, why in ((dict(usd_week=5, worth="guess"), "a_number_names_its_source"), (dict(usd_week=5), "a_number_names_its_source"), (dict(owner="me"), "no fact of a task"),
                           (dict(blocked_by=["nobody"]), "no task nobody"), (dict(status="open"), "ends done or dropped"), (dict(hours_left=0), "hours_left")):
            self.assertIn(why, self.run_sql(f"select config.task_set('a/b', 'x', '{json.dumps(facts)}')", "-At", user="ann").stderr)
        self.assertIn("a new one needs its title", self.run_sql("select config.task_set('a/b', 'y', '{}')", "-At", user="ann").stderr)
        self.assertIn("permission denied", self.run_sql("update config.task set place = 1", "-At", user="ann").stderr)


if __name__ == "__main__":
    unittest.main()
