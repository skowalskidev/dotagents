#!/usr/bin/env python3
"""bin/config_rooms.py: a machine takes a task only on its own fresh readings, and reading changes nothing on the machine.

Real runs on a throwaway local Postgres: skipped without Docker or the image, failed when CONFIG_DB_REQUIRED=1.
"""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import config_rooms as rooms  # noqa: E402
import machine_allocator as alloc  # noqa: E402

AUDIT = {"os": "linux", "hardware": {"cores": 8, "physical_cores": 8, "ram_gib": 32}, "capabilities": {"docker": True, "ios-simulator": False}}
REGISTRY = {"cpu_models": {}, "machines": [
    {"name": n, "local": n == "Box-One", "boundary": "shared", "role": "worker", "state": "ready", "ssh": None if n == "Box-One" else n,
     "audit": AUDIT, "audited_at": "2000-01-01T00:00:00Z", "subscriptions": []} for n in ("other", "Box-One", "third")]}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.registry = self.tmp / "machines.json"
        self.registry.write_text(json.dumps(REGISTRY))
        for patch in (mock.patch.object(alloc, "registry_path", return_value=self.registry),
                      mock.patch.object(alloc, "probe_load", return_value={"cores": 4, "ram_gib": 9}),   # differs from the audit
                      mock.patch.object(alloc, "worker_census", return_value=None),
                      mock.patch.object(alloc, "read_quiet", return_value={})):
            patch.start()
            self.addCleanup(patch.stop)


class Machine(Case):
    def test_reading_this_machine_leaves_every_row_of_the_registry(self):
        """26 Dec 2026: a first version read through live_loads with only this machine in hand, and the servers' rows were gone."""
        before = self.registry.read_bytes()
        with mock.patch.object(alloc, "fill_reason", return_value=None), \
                mock.patch.object(alloc, "write_registry", side_effect=AssertionError("wrote the registry")), \
                mock.patch.object(alloc, "_write_pacing", side_effect=AssertionError("wrote the pacing state")):
            room = rooms.machine_room()
        self.assertEqual((room["name"], room["free"]), ("machine/box-one", True))
        with mock.patch.object(alloc, "fill_reason", side_effect=lambda *a, **k: str(k)):
            self.assertEqual((rooms.machine_room()["why"], rooms.machine_room(2)["why"]), ("{}", "{'ram_gib': 2}"))
        self.assertEqual(room["offers"], sorted({"docker", "macos" if sys.platform == "darwin" else "linux"}))
        self.assertEqual(self.registry.read_bytes(), before)

    def test_a_missing_hc_is_no_failed_list(self):
        """The queue asks over ssh, whose PATH need not hold hc: that must not shut a server for good; a list that failed does."""
        seen = []
        with mock.patch.object(alloc, "fill_reason", side_effect=lambda m, load, fleet: seen.append(load.get("agents_unread")) and None), \
                mock.patch("work_queue.log_line") as log, mock.patch.dict(os.environ):
            os.environ.pop("AGENT_ALLOCATOR_HERDR_FIXTURE", None), os.environ.pop("AGENT_ALLOCATOR_PROBE_FIXTURE", None)
            for found in (None, "/x/hc"):
                with mock.patch.object(rooms.shutil, "which", return_value=found):
                    rooms.machine_room()
        self.assertEqual((seen, log.call_count), ([None, True], 1))

    def test_it_is_shut_with_the_allocators_reason_or_when_full(self):
        with mock.patch.object(alloc, "fill_reason", return_value="machine quiet by verified sleep order"):
            self.assertEqual((rooms.machine_room()["free"], rooms.machine_room()["why"]), (False, "machine quiet by verified sleep order"))
        with mock.patch.object(alloc, "crowd_reason", return_value="agent cap: 4 of 4 agents here"):
            self.assertEqual((rooms.machine_room()["free"], rooms.machine_room()["why"]), (False, "agent cap: 4 of 4 agents here"))
        self.registry.write_text('{"machines": []}')
        self.assertIsNone(rooms.machine_room()["name"])


class Login(Case):
    def read(self, agent="claude", pct=10, who="me@example.com", at=None, windows=None):
        import quota_resume as quota
        windows = {"five_hour": {"pct": pct, "resets_at": time.time() + 900}} if windows is None else windows
        meter = {"windows": windows, "read_at": at or 1000, "accounts": {"9999999999": {"account": who, "read_at": 2000, "windows": windows}}}
        with mock.patch.object(quota, "read_json", return_value=meter), mock.patch.object(quota, "login_key", return_value={'account': who}), \
                mock.patch.object(quota, "claude_windows", return_value=windows), mock.patch.object(quota, "threshold", return_value=95.0), \
                mock.patch.object(rooms, "codex_account", return_value=who):
            return rooms.login_room(agent)

    def test_it_is_named_by_a_hash_and_shut_at_its_stop(self):
        room = self.read()
        self.assertEqual((room["free"], room["read_at"], room["offers"]), (True, 2000, ["claude"]))
        self.assertNotIn("example", json.dumps(room))
        self.assertNotEqual(room["name"], self.read(who="you@example.com")["name"])
        full = self.read(pct=96)
        self.assertEqual((full["free"], full["why"]), (False, "five_hour is at 96 %"))

    def test_two_organizations_have_distinct_rooms_and_the_legacy_name_stays(self):
        import hashlib
        import quota_resume as quota
        account, now = 'you@acme.example', time.time()
        windows = {'seven_day': {'pct': 1, 'resets_at': now + 3600}}
        meter = {'accounts': {str(int(now + 3600)): dict(account=account, organization='0000-a', read_at=now, windows=windows),
                              str(int(now + 7200)): dict(account=account, organization='0000-b', read_at=now - 5, windows=windows)}}
        found = []
        with mock.patch.object(quota, 'read_json', return_value=meter), mock.patch.object(quota, 'claude_windows', return_value=windows), \
                mock.patch.object(quota, 'soft_stop', return_value=None):
            for organization in ('0000-a', '0000-b', ''):
                if not organization:
                    meter['accounts'] = {str(int(now + 3600)): dict(account=account, read_at=now, windows=windows)}
                with mock.patch.object(quota, 'login_key', return_value=dict(account=account, organization=organization)):
                    found.append(rooms.login_room('claude'))
        self.assertNotEqual(found[0]['name'], found[1]['name'])
        self.assertEqual(found[1]['read_at'], now - 5)
        self.assertEqual(found[2]['name'], 'login/' + hashlib.sha256(f'claude:{account}'.encode()).hexdigest()[:12])

    def test_an_old_reading_is_read_anew_before_a_task_is_taken_on_it(self):
        import quota_resume as quota
        rows = [dict(name="login/abc", free=True, read_at=time.time() - 885 * 60), dict(name="login/abc", free=True, read_at=time.time())]
        for old, want, agent in ((True, 1, "claude"), (False, 0, "claude"), (True, 1, "codex")):
            with mock.patch.object(rooms, "login_room", side_effect=rows if old else rows[1:]), mock.patch.object(quota, "read_claude_meter") as claude, \
                    mock.patch.object(quota, "read_codex_meter") as codex:
                self.assertEqual(rooms.read_login(agent, "/x")["read_at"], rows[1]["read_at"])
                self.assertEqual((claude if agent == "claude" else codex).call_count, want)
        with mock.patch.object(rooms, "login_room", side_effect=rows), mock.patch.object(quota, "read_claude_meter", side_effect=OSError("no claude here")):
            self.assertEqual(rooms.read_login("claude"), rows[0], "an unread login keeps its old time, and the database gives nothing on it")

    def test_without_a_name_or_a_meter_it_is_unknown(self):
        for case in (dict(who=""), dict(windows={}), dict(agent="codex", who="")):
            room = self.read(**case)
            self.assertEqual((room["name"], room["free"]), (None, False), case)

    def test_an_organization_without_an_address_never_names_a_room(self):
        import quota_resume as quota
        with mock.patch.object(quota, 'login_key', return_value=dict(account='', organization='0000-a')), \
                mock.patch.object(quota, 'claude_windows', side_effect=AssertionError('an unnamed login has no meter')):
            room = rooms.login_room('claude')
        self.assertEqual((room['name'], room['free']), (None, False))


class Take(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("faults", HERE / "config_schema_faults.test.py")
        cls.faults = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.faults)
        cls.run_sql = staticmethod(cls.faults.fresh(cls))
        cls.faults.add_logins(cls.run_sql, [("ann", "config_agent", "worker")])

    def setUp(self):
        self.faults.must(self.run_sql, "truncate config.room, config.task cascade")
        self.machine = dict(name="machine/box", free=True, why="", offers=["linux"], read_at=time.time())
        self.login = dict(name="login/abc", free=True, why="", offers=["claude"], read_at=time.time())
        import config_db as db
        import quota_resume as quota

        def run(verb, what, values, cwd=None, profile=None):
            return 0, {"ok": True, "rows": json.loads(self.faults.must(self.run_sql, db.sql_for(verb, what, values), "ann"))}
        for patch in (mock.patch.object(db, "run", run), mock.patch.object(rooms, "machine_room", lambda: dict(self.machine)),
                      mock.patch.object(rooms, "login_room", lambda agent, home=None: dict(self.login)),
                      mock.patch.object(quota, "read_claude_meter"), mock.patch.object(quota, "read_codex_meter")):  # an old reading asks the real tool
            patch.start()
            self.addCleanup(patch.stop)

    def add(self, n, needs="{}"):
        self.faults.must(self.run_sql, f"select config.task_add('{uuid.UUID(int=n)}', 't{n}', p_needs => '{needs}')", "ann")

    def fresh(self):
        self.machine["read_at"] = self.login["read_at"] = time.time()

    def test_each_take_reads_again_and_gets_the_next_task_until_a_room_shuts(self):
        self.add(1, "{linux,claude}"), self.add(2, "{claude}"), self.add(3)
        got = []
        for _ in range(2):
            self.fresh()
            code, answer = rooms.take("claude")
            got.append((code, answer["task"]["title"]))
        self.assertEqual(got, [(0, "t1"), (0, "t2")])
        self.fresh()
        self.machine.update(free=False, why="load is high")
        self.assertEqual(rooms.take("claude"), (3, {"ok": True, "task": None, "why": "load is high", "machine_only": True}))
        self.machine.update(free=True, why="")
        self.fresh()
        self.login.update(free=False, why="seven_day is at 99 %")
        self.assertEqual(rooms.take("claude"), (3, {"ok": True, "task": None, "why": "seven_day is at 99 %", "machine_only": False}))
        self.assertEqual(self.faults.must(self.run_sql, "select places, taken, free, why from config.room_now where name = 'login/abc'"),
                         "2|2|0|seven_day is at 99 %")

    def test_an_old_meter_or_a_task_that_does_not_fit_gives_nothing(self):
        self.add(1, "{macos}")
        self.assertEqual(rooms.take("claude")[0], 3)
        self.add(2)
        self.machine["read_at"] = time.time()
        self.login["read_at"] = time.time() - 700
        self.login["name"] = "login/old"
        self.assertEqual(rooms.take("claude")[0], 3)
        self.fresh()
        self.assertEqual(rooms.take("claude")[1]["task"]["title"], "t2")


    def test_a_start_takes_its_own_place_once_and_no_other_pull_gets_it(self):
        self.machine["read_at"] = self.login["read_at"] = time.time()
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        code, got = rooms.start(first, "claude", "personal")
        self.assertEqual((code, got["task"]["id"], got["task"]["title"], got["task"]["body"]), (0, first, "start", ""))
        self.machine["free"], self.machine["why"] = False, "it holds as many agents as it can"
        code, got = rooms.start(second, "claude", "personal")
        self.assertEqual((code, got["why"]), (rooms.NONE, "it holds as many agents as it can"))


class Asked(unittest.TestCase):
    """What the queue makes of the machine's answer. The machine itself is not asked here."""
    def place(self, answer, on=("acme",)):
        asked = []
        with mock.patch.object(rooms, "on_for", return_value=list(on)), \
                mock.patch.object(rooms, "ask_machine", side_effect=lambda machine, words, timeout=40: asked.append(words) or answer):
            why, done = rooms.place_for("claim", "claude", "acme", {"name": "box"})
            done()
        return why, [w[0] for w in asked]

    def test_only_a_clear_no_stops_a_start(self):
        self.assertEqual(self.place((0, {"task": {"attempt": 1}})), ("", ["start", "started"]))
        why, asked = self.place((rooms.NONE, {"why": "load is high"}))
        self.assertEqual((why, asked), ("box has no place by its own reading: load is high", ["start"]))
        for unread in ((rooms.AWAY, {"away": "x"}), (255, {}), (1, {})):
            self.assertEqual(self.place(unread), ("", ["start"]), unread)
        self.assertEqual(self.place((rooms.NONE, {"why": "x"}), on=()), ("", []), "off: nobody is asked")

    def test_a_machine_that_said_no_is_left_out_for_ten_minutes(self):
        import work_queue as wq
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(wq, "shut_path", return_value=Path(tmp) / "shut"), \
                mock.patch.object(wq.alloc, "live_loads", side_effect=lambda data: ({"box": {"cores": 4}, "other": {"cores": 4}}, None)), \
                mock.patch.object(wq.alloc, "read_registry", return_value={}), mock.patch.object(wq.alloc, "apply_reservations"), \
                mock.patch.object(wq, "charge_queue_claims"):
            (Path(tmp) / "shut").write_text(json.dumps({"box": 1600}))
            machines = {"box": {"name": "box"}, "other": {"name": "other"}}
            self.assertIsNone(wq.fleet_loads(machines, [], 1000)["box"])
            self.assertEqual(set(filter(None, wq.fleet_loads(machines, [], 1601))), {"box", "other"})
            self.assertIsNotNone(wq.fleet_loads(machines, [], 1601)["box"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
