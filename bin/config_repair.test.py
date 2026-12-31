#!/usr/bin/env python3
"""bin/config_repair.py: the same fault is one row, two tries and it goes up, nothing starts in the first week or at the stop, and a trial
stays only when its measure got better and no KPI got worse. The database is a small stand-in with the same answers (the real functions have
their own tests: bin/config_schema.test.py, bin/config_rooms.test.py)."""
import functools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["AGENT_STEP_ASIDE"] = "off"  # upkeep under test never waits for the real machine
import config_repair as cr  # noqa: E402

REVERTS = cr.reverts

T0 = 1_800_000_000


class Base:
    """The tables task, trial and kpi_reading as rows in memory."""
    def __init__(self):
        self.tasks, self.trials, self.kpis, self.away, self.reads = {}, [], [], False, 0

    def __call__(self, verb, what, **v):
        if self.away:
            return 75, {"away": "test"}
        rows = []
        if verb == "read":
            self.reads += 1
            table = {"task": list(self.tasks.values()), "trial": self.trials, "kpi_reading": self.kpis}[what.replace("task_known", "task")]
            rows = [dict(r) for r in table if all(str(r[k]) in x if isinstance(x, list) else str(r[k]) == x for k, x in v.items() if k in r)][:cr.ASK_ROWS]
        elif what == "task_add":
            self.tasks.setdefault(v["id"], dict(id=v["id"], title=v["title"], body=v["body"], area=v["area"], priority=int(v["priority"]), status="open",
                                                attempt=0, created_at=cr.stamp(cr.now()), not_before=cr.stamp(cr.now()), finished_at=None, outcome=None))
        elif what == "task_claim":
            rows = [t for t in self.tasks.values() if t["status"] == "open" and v.get("id") in (None, t["id"]) and cr.at_epoch(t["not_before"]) <= cr.now()][:1]
            for t in rows:
                t.update(status="claimed", attempt=t["attempt"] + 1)
        elif what in ("task_finish", "task_release"):
            t = self.tasks[v["id"]]
            t.update(status="open", not_before=v["not_before"]) if what == "task_release" else t.update(status=v.get("status", "done"), outcome=v["outcome"], finished_at=cr.stamp(cr.now()))
        elif what == "trial":
            self.trials.append(dict(v, outcome=None, created_at=cr.stamp(cr.now())))
        elif what == "trial_end":
            next(t for t in self.trials if t["slug"] == v["slug"])["outcome"] = v["outcome"]
        return 0, {"rows": rows}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state, self.base, self.started, self.homes, self.logins = Path(tmp.name), Base(), [], [], [("mine", "")]
        import config_home, config_rooms, obligations  # noqa: E401
        self.real_week = getattr(cr, "fresh_week", None)

        def take(agent, area=None, lease="", cwd=None, ident=None, home=None):
            self.homes.append(home)
            got = self.base("do", "task_claim", area=area, id=ident)[1]["rows"]
            return (0, {"task": dict(got[0])}) if got else (3, {"why": "nothing fits"})
        for patch in (mock.patch.dict(os.environ, CONFIG_REPAIR_STATE=tmp.name), mock.patch.object(cr, "ask", self.base), mock.patch.object(config_rooms, "take", take),
                      mock.patch.object(config_home, "is_home", return_value=(True, "")), mock.patch.object(cr, "meter", return_value=("", 20.0)),
                      mock.patch.object(cr, "logins", lambda: self.logins), mock.patch.dict(cr.WEEKS, clear=True),
                      mock.patch.object(cr, "fresh_week", return_value={"pct": 20.0, "resets_at": 1000}, create=True),
                      mock.patch.object(cr, "reverts", return_value=[]), mock.patch.object(obligations, "store_add", side_effect=lambda root, row: self.rows.append(row))):
            patch.start()
            self.addCleanup(patch.stop)
        self.rows = []
        self.at(T0)

    def at(self, moment):
        os.environ["CONFIG_REPAIR_NOW"] = str(moment)

    def agent(self, status):
        def start(prompt, folder, login=None):
            self.assertEqual(login, self.homes[-1], "the agent starts on the login whose place it took")
            self.assertIn("local-capacity.py run --owner repair-", (folder / "prompt.md").read_text(), "2 GiB hold no build")
            self.started.append(prompt.read_text())
            if status:
                (folder / "result.json").write_text(json.dumps({"status": status, "cause": "a wrong path", "shown": "read good"}))
        return start


class Queue(Case):
    def test_the_same_fault_from_two_machines_is_one_row_and_a_return_comes_first(self):
        one, two = cr.fault("parts-hook X", "mac: broken"), cr.fault("parts-hook x", "asus: broken")
        self.assertEqual((one, len(self.base.tasks)), (two, 1))
        cr.gone("parts-hook X", "good again", "asus: ")
        self.assertEqual(self.base.tasks[one]["status"], "open", "another machine's good reading does not end it")
        cr.gone("parts-hook X", "good again", "mac: ")
        self.assertEqual(self.base.tasks[one]["status"], "done")
        again = cr.fault("parts-hook X", "mac: broken")
        self.assertNotEqual(again, one)
        self.assertEqual(self.base.tasks[again]["priority"], 1)

    def test_a_hundred_standing_faults_are_one_question(self):
        """30 Dec 2026: the hourly check asked for each fault in a connection of its own, 2,400 a day, the most this database was read for."""
        import config_checks as cc
        at = int(T0)
        stands = {f"part {n}": {"text": f"broken {n}", "since": at - 9000} for n in range(100)}
        def hand(found, state="red"):
            self.base.reads = 0
            cc.hand_over({"parts": {"state": state, "found": found}}, at)
            return self.base.reads, sum(t["status"] == "open" for t in self.base.tasks.values()), len(self.base.tasks)
        self.assertEqual(hand(stands), (1, 100, 100))
        self.assertEqual(hand(stands), (1, 100, 100), "each stands there once")
        self.assertEqual(hand(dict(list(stands.items())[10:])), (1, 90, 100), "ten were read good")
        self.assertEqual(hand(stands), (1, 100, 110), "a fault that came back is a new row")
        with mock.patch.object(cr, "ASK_ROWS", 50):  # it cannot say all: each is asked for itself, and none is taken for missing
            self.assertEqual(hand(stands), (101, 100, 110))

    def test_without_a_database_nothing_is_claimed_to_be_kept(self):
        self.base.away = True
        self.assertIsNone(cr.fault("x", "y"))

    def test_the_watching_ends_with_three_faults_and_a_day(self):
        for key in "ab":
            cr.fault(key, "mac: waits")
        for hour in range(30):
            self.at(T0 + hour * 3600)
            self.assertIn("watching", cr.work(start=self.agent("repaired")), "two faults, seen thirty times")
        self.assertEqual((cr.would_start(), len(cr.runs(9))), ({"a", "b"}, 2), "each fault is written down once")
        cr.fault("c", "mac: waits")
        cr.work(dry=True)
        self.assertNotIn("c", cr.would_start(), "a look changes nothing")
        self.assertIn("watching: 2 of 3", cr.work(start=self.agent("repaired")))
        self.assertIn("repaired", cr.work(start=self.agent("repaired")), "the third fault, and the day is over")

    def test_three_faults_in_the_first_hours_wait_for_the_day(self):
        for key in "abc":
            cr.fault(key, "mac: waits")
        for hour in (0, 1, 2, 23):
            self.at(T0 + hour * 3600)
            self.assertIn("watching", cr.work(start=self.agent("repaired")))
        self.at(T0 + 25 * 3600)
        self.assertIn("repaired", cr.work(start=self.agent("repaired")))

    def test_the_first_week_only_watches_then_one_fault_is_repaired(self):
        ident = cr.fault("landing-a", "mac: waits")
        self.assertIn("watching", cr.work(start=self.agent("repaired")))
        self.assertEqual((self.started, self.base.tasks[ident]["attempt"]), ([], 0))
        self.at(T0 + 8 * cr.DAY)
        self.assertIn("repaired", cr.work(start=self.agent("repaired")))
        self.assertEqual((len(self.started), self.base.tasks[ident]["status"]), (1, "done"))
        self.assertIn("DON'T land", self.started[0])

    def test_a_tried_fault_that_rests_gives_its_turn_to_the_next(self):
        """29 Dec 2026: the first fault was tried at 12:30 and rested for two hours; five passes asked for it alone and 62 others waited."""
        cr.write("begun", T0 - 30 * cr.DAY)
        first = cr.fault("landing-a", "mac: waits")
        self.at(T0 + 60)
        cr.fault("landing-b", "mac: is late")
        self.assertIn("landing-a: no result", cr.work(start=self.agent(None)))
        self.at(T0 + 1800)
        self.assertIn("landing-b: repaired", cr.work(start=self.agent("repaired")))
        self.assertIn("1 faults wait: no fault is due: the first rests until", cr.work(start=self.agent("repaired")))
        self.assertEqual((len(self.started), self.base.tasks[first]["attempt"]), (2, 1))
        self.assertIn("no fault is due", [r for r in cr.runs(7) if r["what"] == "waits"][-1]["why"], "the hourly run throws its answer away")
        self.assertFalse((self.state / "again.json").exists(), "the rest ends after this hour, so the next hourly pass takes it")
        self.at(T0 + 60 + 2 * 3600 - 300)
        cr.work(start=self.agent("repaired"))
        self.assertEqual(cr.read("again.json", {})["at"], T0 + 60 + 2 * 3600, "it ends within the hour: the next look stands at that moment")
        cr.work(dry=True)
        self.assertEqual(len(self.started), 2)
        self.at(T0 + 3 * 3600)
        self.assertIn("landing-a: repaired", cr.work(start=self.agent("repaired")), "its rest is over, so it has its turn again")

    def test_a_repaired_fault_that_rests_is_ended_by_a_later_good_reading(self):
        """Its row cannot be taken while it rests. The check forgot it after one good reading, so a second agent would have started on it."""
        import config_checks as cc
        cr.write("begun", T0 - 30 * cr.DAY)
        red = {"disk": {"state": "red", "found": {"space": {"text": "full", "since": T0 - 7200}}}}
        good = {"disk": {"state": "ok", "found": {}}}
        cc.hand_over(red, T0)
        ident = next(iter(self.base.tasks))
        cr.work(start=self.agent(None))
        self.at(T0 + 3600)
        cc.hand_over(good, T0 + 3600)
        self.assertEqual(self.base.tasks[ident]["status"], "open")
        self.at(T0 + 3 * 3600)
        cc.hand_over(good, T0 + 3 * 3600)
        self.assertEqual((self.base.tasks[ident]["status"], len(self.started)), ("done", 1))
        self.assertEqual(cr.read("handed", {}), {"disk": []})

    def test_a_fault_read_good_while_an_agent_holds_it_is_ended_once_it_is_free(self):
        """A held row was forgotten at the good reading. And an agent that starts before the next one reads the check first."""
        import config_checks as cc
        cc.hand_over({"disk": {"state": "red", "found": {"space": {"text": "full", "since": T0 - 7200}}}}, T0)
        row = next(iter(self.base.tasks.values()))
        for held, ends in (("claimed", "claimed"), ("open", "done")):
            row.update(status=held)
            cc.hand_over({"disk": {"state": "ok", "found": {}}}, T0)
            self.assertEqual(row["status"], ends)
        self.assertLess(cr.PROMPT.index("on the machine the text starts with. Good there: change nothing"), cr.PROMPT.index("Find the cause"))

    def test_two_tries_and_it_goes_to_an_owner_and_is_left_alone_for_a_week(self):
        cr.write("begun", T0 - 30 * cr.DAY)
        ident = cr.fault("landing-a", "mac: waits")
        for n in range(4):
            self.at(T0 + n * 3 * 3600)
            cr.work(start=self.agent(None))
        self.assertEqual((len(self.started), self.base.tasks[ident]["status"], len(self.rows)), (2, "dropped", 1))
        self.assertEqual(cr.fault("landing-a", "mac: waits"), ident)
        self.at(T0 + 9 * cr.DAY)
        self.assertNotEqual(cr.fault("landing-a", "mac: waits"), ident)

    def test_the_second_login_pays_for_itself_and_gets_no_fault_of_another_profile(self):
        import boundaries
        cr.write("begun", T0 - 30 * cr.DAY)
        self.logins = [("mine", ""), ("other", "/other")]
        meters = {"": ("7d is at 95 %", 95), "/other": ("", 20.0)}
        with mock.patch.object(cr, "meter", side_effect=lambda folder=None, fresh=None: meters[folder or ""]), \
                mock.patch.object(boundaries, "names_other", side_effect=lambda text, name: name == "other" and "of mine" in text):
            cr.fault("a", "mac: a thing of mine broke")
            self.assertIn("names another profile's work", cr.work(start=self.agent("repaired")))
            self.assertEqual(self.started, [])
            cr.fault("b", "mac: the timer is late")
            self.assertIn("repaired", cr.work(start=self.agent("repaired")))
            self.assertEqual((len(self.started), self.homes), (1, ["/other"]))
            self.assertIn("the timer is late", self.started[0])
            tried = [r for r in cr.runs(7) if r["what"] == "try"]
            self.assertEqual([r["login"] for r in tried], ["other"])
            cr.log(what="try", key="x", login="other", room=5.0)
            self.assertEqual((cr.used_room(login="mine"), cr.used_room(login="other")), (0, 5.0))
            cr.fault("c", "mac: the disk is full")
            self.assertIn("other: repairs and learning of 7 days used 5.0 %", cr.work(start=self.agent("repaired")))
            meters[""] = ("", 10.0)
            self.assertIn("repaired", cr.work(start=self.agent("repaired")))
            self.assertEqual(self.homes[-1], "", "the config's own login comes first as soon as it may")

    def test_a_further_logins_share_is_held_before_the_agent_starts_and_no_reading_counts_as_all_of_it(self):
        cr.write("begun", T0 - 30 * cr.DAY)
        self.logins = [("mine", ""), ("other", "/other")]
        week = lambda pct, reset=1000: {"pct": pct, "resets_at": reset}
        meters = {"": ("7d is at 95 %", 95), "/other": ("", 20.0)}
        seen = []

        def dies(prompt, folder, login=None):
            seen.append(cr.used_room(login="other"))
            raise RuntimeError("killed")
        import boundaries
        with mock.patch.object(cr, "meter", side_effect=lambda folder=None, fresh=None: meters[folder or ""]), \
                mock.patch.object(boundaries, "names_other", return_value=False):
            with mock.patch.object(cr, "fresh_week", return_value=None, create=True):
                cr.fault("a", "mac: b")
                self.assertIn("cannot be read now", cr.work(start=self.agent("repaired")))
            self.assertEqual(self.started, [], "no old reading starts it")
            with self.assertRaises(RuntimeError):
                cr.work(start=dies)
            self.assertEqual(cr.WEEKS, {}, "a run that was killed has used some of it too")
        self.assertEqual((seen, cr.used_room(login="other")), ([5.0], 5.0), "held before the start, so a killed run has counted")
        self.assertEqual([t["status"] for t in self.base.tasks.values()], ["open"], "and its task is given back")
        self.assertIn("5.0 %", cr.reserve("other", "/other", "learning", "run", week(20.0))[0], "the last share starts once")
        self.assertEqual(cr.used_room(login="mine"), 0, "the own login is counted as before")
        self.assertEqual(cr.taken(week(10), week(12), 4.0), (2.0, {}))
        self.assertEqual(cr.taken(week(90), week(3, 999999), 4.0), (3, {"reset": True}))
        self.assertEqual(cr.taken(week(10), None, 4.0), (4.0, {"unread": True}))

    def test_a_cut_line_costs_no_other_row_and_a_cut_start_row_counts_as_held(self):
        self.logins = [("mine", ""), ("other", "/other")]
        path = self.state / "runs.jsonl"
        cr.log(what="try", key="x", login="other", room=1.5)
        with open(path, "a") as out:
            out.write('{"at": %s, "what": "try", "key": "cu\n{"at": %s, "what": "hold", "of": "learning", "key": "run", "log' % (T0, T0))
        self.assertEqual((cr.used_room(login="other"), cr.used_room(login="mine")), (6.5, 0))
        cr.log(what="waits", why="later")
        self.assertEqual(cr.used_room(login="other"), 6.5, "a row written after it stays one row, and the share stays held")
        self.assertEqual(cr.runs(7)[-1]["why"], "later")

    def test_a_take_that_raises_releases_the_hold(self):
        import boundaries, config_rooms  # noqa: E401
        cr.write("begun", T0 - 30 * cr.DAY)
        self.logins = [("mine", ""), ("other", "/other")]
        meters = {"": ("7d is at 95 %", 95), "/other": ("", 20.0)}
        with mock.patch.object(cr, "meter", side_effect=lambda folder=None, fresh=None: meters[folder or ""]), \
                mock.patch.object(boundaries, "names_other", return_value=False), \
                mock.patch.object(config_rooms, "take", side_effect=OSError("no rooms")):
            cr.fault("a", "mac: b")
            with self.assertRaises(OSError):
                cr.work(start=self.agent("repaired"))
        self.assertEqual(([r["what"] for r in cr.runs(7) if "hold" in r], cr.used_room(login="other")), (["hold", "released"], 0))

    def test_an_agent_that_cannot_start_gives_the_share_and_the_task_back(self):
        import boundaries
        cr.write("begun", T0 - 30 * cr.DAY)
        self.logins = [("mine", ""), ("other", "/other")]
        meters = {"": ("7d is at 95 %", 95), "/other": ("", 20.0)}

        def missing(prompt, folder, login=None):
            raise FileNotFoundError("no claude")
        with mock.patch.object(cr, "meter", side_effect=lambda folder=None, fresh=None: meters[folder or ""]), \
                mock.patch.object(boundaries, "names_other", return_value=False):
            cr.fault("a", "mac: b")
            with self.assertRaises(FileNotFoundError):
                cr.work(start=missing)
        self.assertEqual(([r["what"] for r in cr.runs(7) if "hold" in r], cr.used_room(login="other")), (["hold", "released"], 0))
        self.assertEqual([t["status"] for t in self.base.tasks.values()], ["open"])

    def test_run_rows_nobody_can_read_give_no_fresh_share(self):
        import boundaries, nightly_learning  # noqa: E401
        cr.write("begun", T0 - 30 * cr.DAY)
        self.assertEqual(cr.runs(7), [], "no file is no run")
        cr.log(what="learning", key="x", login="other", room=5.0)
        rows = self.state / "runs.jsonl"
        rows.chmod(0o200)  # written to, not read
        self.addCleanup(rows.chmod, 0o600)
        self.logins = [("mine", ""), ("other", "/other")]
        cr.fault("a", "mac: b")
        with self.assertRaises(PermissionError):
            cr.used_room(login="other")
        with mock.patch.object(boundaries, "names_other", return_value=False):
            why, ticket = nightly_learning.take_share(nightly_learning.Login("other", "/other", True, True), "run")
            self.assertEqual((ticket, why.startswith("not now")), (None, True), why)
            self.assertIn("not now", cr.work(start=self.agent("repaired")))
        self.assertEqual(self.started, [])

    def test_a_week_nobody_used_yet_reads_as_zero(self):
        import quota_resume
        said = lambda line: mock.Mock(stdout=json.dumps({"num_turns": 0, "total_cost_usd": 0, "result": line}))
        real = self.real_week
        for line, want in (("Current week (all models): 0% used", {"pct": 0.0, "resets_at": 0}), ("Current week (all models): 9% used", None)):
            with mock.patch.object(quota_resume.subprocess, "run", return_value=said(line)), mock.patch.object(quota_resume, "state", lambda: self.state):
                self.assertEqual(real(""), want, line)

    def test_why_nothing_started_is_written_once_per_reason(self):
        import config_rooms
        cr.write("begun", T0 - 30 * cr.DAY)
        cr.fault("a", "mac: b")
        said = lambda: [r["why"] for r in cr.runs(7) if r["what"] == "waits"]
        for why in ("load 1.68 exceeds 1.5", "load 2.31 exceeds 1.5", "no login is free"):
            with mock.patch.object(config_rooms, "take", return_value=(3, {"why": why})):
                self.assertIn(why, cr.work(start=self.agent("repaired")))
        self.assertEqual(said(), ["load 1.68 exceeds 1.5", "no login is free"])
        with mock.patch.object(cr, "meter", return_value=("7d is at 95 %", 95)):
            cr.work(dry=True, start=self.agent("repaired"))
            self.assertEqual(len(said()), 2, "a look writes nothing")
            cr.work(start=self.agent("repaired"))
        self.assertIn("7d is at 95 %", said()[-1])
        self.assertEqual(self.started, [])

    def test_a_look_waits_for_a_quiet_moment_and_a_first_pass_does_not(self):
        """29 Dec 2026: room at 10:11, none at 10:14 when the look came, load 9 to 45 beside the hooks that started it."""
        import config_rooms
        clock, waited, during = [0], [], []

        def sleep(s):
            clock[0] += s
            self.at(T0 + clock[0])
            waited.append(cr.again_due())
            while during:
                during.pop()()

        def look(free, until=T0 + 3000):
            clock[0] = 0
            waited.clear()
            self.at(T0)
            cr.write("again.json", {"at": T0 - 5, "until": until})
            with mock.patch.object(config_rooms, "machine_room", lambda: {"free": free(clock[0])}):
                return cr.quiet_look(sleep, lambda: clock[0])
        self.assertTrue(look(lambda t: t >= 60))
        self.assertEqual((clock[0], waited, cr.again_due()), (60, [False] * 3, True), "one look at a time, and the pass after it is due")
        self.assertFalse(look(lambda t: False))
        self.assertLess(clock[0], cr.LOOK_S - 60, "it ends before the next look")
        self.assertEqual(cr.read("again.json", {}), {"at": T0 + 600, "until": T0 + 3000})
        self.assertFalse(look(lambda t: False, until=T0 + 100))
        self.at(T0 + 7200)
        self.assertFalse(cr.again_due(), "the hour is over: the next hourly pass takes over")
        self.assertTrue(look(lambda t: 1 / 0 if t < 40 else True), "a reading that fails is no room")
        during.append(lambda: (cr.state() / "again.json").unlink())
        self.assertFalse(look(lambda t: t >= 60), "an hourly pass ran meanwhile")
        cr.write("again.json", {"at": T0 + 9000, "until": T0 + 9999})
        self.assertFalse(cr.quiet_look(sleep, lambda: 0), "not due")
        with mock.patch.object(cr, "quiet_look", return_value=False) as asked, mock.patch.object(cr, "work", return_value="x") as work:
            cr.main(["work", "--again"])
            self.assertEqual((asked.call_count, work.call_count), (1, 0))
            cr.main(["work"])
            self.assertEqual((asked.call_count, work.call_count), (1, 1), "the hourly check does not wait")

    def test_room_that_goes_before_the_claim_does_not_end_the_look(self):
        """29 Dec 2026, 11:25: 6 GB free at the look, 5.0 at the claim seconds later; the next look was ten minutes away."""
        import config_rooms
        cr.write("begun", T0 - 30 * cr.DAY)
        cr.fault("a", "mac: b")
        clock, due, full = [0], [], {"why": "available RAM 5.0 GiB", "machine_only": True}

        def sleep(s):
            due.append(cr.again_due())
            clock[0] += s
            self.at(T0 + clock[0])

        def look(*answers, free=lambda: True):
            clock[0] = 0
            self.at(T0)
            cr.write("again.json", {"at": T0 - 5, "until": T0 + 3000})
            real, answers = config_rooms.take, list(answers)
            claims = []

            def take(*a, **k):
                claims.append(clock[0])
                return (config_rooms.NONE, answers.pop(0)) if answers else real(*a, **k)
            with mock.patch.object(config_rooms, "machine_room", lambda: {"free": free()}), mock.patch.object(config_rooms, "take", take), \
                    mock.patch.object(cr.time, "sleep", sleep), mock.patch.object(cr.time, "monotonic", lambda: clock[0]), \
                    mock.patch.object(cr, "quiet_look", functools.partial(cr.quiet_look, sleep, lambda: clock[0])), \
                    mock.patch.object(cr, "work", functools.partial(cr.work, start=self.agent("repaired"))):
                cr.main(["work", "--again"])
            return claims
        self.assertEqual((look(*[full] * 99)[-1], len(self.started)), (460, 0), "it ends after eight minutes")
        self.assertEqual(cr.read("again.json", {})["at"], T0 + 460 + 600)
        self.assertNotIn(True, due, "no second look starts in a pause of the first")
        self.assertEqual((look({"why": "the login is at 95 %", "machine_only": False}), cr.read("again.json", {})["at"]), ([0], T0 + 600), "no other no is asked again at once")
        self.assertEqual((look(full, full), len(self.started), cr.again_due()), ([0, 20, 40], 1, False))

    def test_the_usage_is_asked_once_in_a_look_and_afresh_after_a_repair(self):
        """29 Dec 2026, 11:25 and 11:36: the question itself took the memory the claim then measured, 5.9 GiB before and 4.9 after it."""
        asked = []
        import boundaries, config_rooms  # noqa: E401
        with mock.patch.object(cr, "fresh_week", side_effect=lambda home: asked.append(home) or answers.pop(0)):
            answers = [None, {"pct": 1}, {"pct": 2}, {"pct": 3}, {"pct": 4}]
            self.assertIsNone(cr.look_week("/a"))
            self.assertEqual([cr.look_week("/a"), cr.look_week("/a")], [{"pct": 1}] * 2, "no answer is asked again, an answer is not")
            self.assertEqual(cr.look_week("/b"), {"pct": 2}, "each login has its own")
            self.at(T0 + 479)
            self.assertEqual(cr.look_week("/a"), {"pct": 1})
            self.at(T0 + 481)
            self.assertEqual(cr.look_week("/a"), {"pct": 3}, "over eight minutes old")
            self.assertEqual(asked, ["/a", "/a", "/b", "/a"])
            asked.clear()
            cr.WEEKS.clear()
            answers = [{"pct": 20.0, "resets_at": 1}, {"pct": 21.0, "resets_at": 1}]
            cr.write("begun", T0 - 30 * cr.DAY)
            cr.fault("a", "mac: b")
            self.logins = [("mine", ""), ("other", "/other")]
            real, full = config_rooms.take, [{"why": "available RAM 4.9 GiB", "machine_only": True}] * 2
            with mock.patch.object(cr, "meter", side_effect=lambda folder=None, fresh=None: ("", 20.0) if folder else ("7d is at 95 %", 95)), \
                    mock.patch.object(boundaries, "names_other", return_value=False), \
                    mock.patch.object(config_rooms, "take", lambda *a, **k: (config_rooms.NONE, full.pop()) if full else real(*a, **k)):
                for _ in range(2):
                    cr.work(start=self.agent("repaired"))
                    self.assertEqual(asked, ["/other"], "a refused claim asks no second time")
                self.assertIn("repaired", cr.work(start=self.agent("repaired")))
            self.assertEqual(asked, ["/other"] * 2, "once before and once after the repair")

    def test_a_database_that_is_away_or_a_claim_that_raises_costs_one_look_not_the_hour(self):
        import config_rooms
        cr.write("begun", T0 - 30 * cr.DAY)
        cr.fault("a", "mac: b")
        due = lambda: cr.read("again.json", {}).get("at")  # noqa: E731
        with mock.patch.object(cr, "rows", return_value=None):
            self.assertEqual(cr.work(start=self.agent("repaired")), "the database gave no answer")
        self.assertEqual(due(), T0 + 600)
        cr.next_look(0)
        with mock.patch.object(config_rooms, "take", return_value=(config_rooms.AWAY, {"why": "away"})):
            cr.work(start=self.agent("repaired"))
        self.assertEqual(due(), T0 + 600)
        cr.next_look(0)
        with mock.patch.object(config_rooms, "take", side_effect=OSError("gone")), self.assertRaises(OSError):
            cr.work(start=self.agent("repaired"))
        self.assertEqual(due(), T0 + 600)
        with mock.patch.object(cr, "may_start", return_value="another machine is home"):
            cr.work(start=self.agent("repaired"))
        self.assertIsNone(due(), "an answer that is no in general asks for no look")
        self.assertIn("repaired", cr.work(start=self.agent("repaired")))
        self.assertIsNone(due())

    def test_an_agent_that_ends_just_as_its_time_runs_out_counts_as_run(self):
        """On macOS the stop of a process that has just ended raises PermissionError; as an OSError it gave back a share that was used."""
        import nightly_learning
        folder = cr.state() / "one"
        folder.mkdir(parents=True)
        with mock.patch.object(nightly_learning, "agent_command", return_value=["true"]), mock.patch.object(nightly_learning, "agent_env", return_value={}), \
             mock.patch.object(cr.subprocess, "Popen") as popen, mock.patch.object(cr.os, "killpg", side_effect=PermissionError):
            popen.return_value.wait.side_effect = [cr.subprocess.TimeoutExpired("x", 1), 0]
            self.assertEqual(cr.start_agent("p", folder), 0)

    def test_no_room_on_the_hour_is_looked_at_again_until_there_is_room_or_the_next_hour(self):
        """29 Dec 2026: 132 passes and not one try, because on the hour the machine was full."""
        import config_rooms
        cr.write("begun", T0 - 30 * cr.DAY)
        cr.fault("a", "mac: b")
        full = mock.patch.object(config_rooms, "take", return_value=(config_rooms.NONE, {"why": "CPU idle 14% under 15%"}))
        with full:
            cr.work(start=self.agent("repaired"))
        self.assertFalse(cr.again_due())
        self.assertEqual(cr.work(start=self.agent("repaired"), again=True), "no look is due")
        for look in range(1, 6):  # still full: the next look, while the hour lasts
            self.at(T0 + look * 600)
            self.assertTrue(cr.again_due(), look)
            with full:
                cr.work(start=self.agent("repaired"), again=True)
        self.at(T0 + 3600)
        self.assertFalse(cr.again_due(), "the next hourly pass takes over")
        with full:
            cr.work(start=self.agent("repaired"))  # which finds no room either
        self.at(T0 + 4200)
        self.assertEqual(cr.work(start=self.agent("repaired"), again=True).split(": ")[-1], "repaired")
        self.assertFalse(cr.again_due())
        self.assertEqual(len(self.started), 1)

    def test_nothing_starts_at_the_stop_over_its_share_or_away_from_home(self):
        import config_home
        cr.write("begun", T0 - 30 * cr.DAY)
        cr.fault("a", "mac: b")
        with mock.patch.object(cr, "meter", return_value=("7d is at 95 %", 95)):
            self.assertIn("7d is at 95 %", cr.work(start=self.agent("repaired")))
        with mock.patch.object(config_home, "is_home", return_value=(False, "")):
            self.assertIn("home machine", cr.work(start=self.agent("repaired")))
        cr.log(what="try", key="x", room=5.0)
        self.assertIn("5.0 % of a week", cr.work(start=self.agent("repaired")))
        self.assertEqual(self.started, [])


class Ready(Case):
    """30 Dec 2026: three finished branches stood for 4 to 6 hours, because nobody was told."""
    def setUp(self):
        super().setUp()
        import agent_roles
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.lead, self.sent, self.answer = Path(tmp.name), {"address": "t9"}, [], (0, "t9")
        self.git("init", "-q", "-b", "main")
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

        def find(roles, role, **where):
            self.assertEqual((role, where["scope"]), ("sub-orchestrator", "config"))
            return self.lead

        def send(roles, role, cwd, text, **how):
            self.assertEqual((role, how), ("sub-orchestrator", {"scope": "config", "wake": False}), "it starts nobody")
            self.sent.append(text)
            if isinstance(self.answer, BaseException):
                raise self.answer
            return self.answer
        for patch in (mock.patch.object(cr, "BIN", self.root / "bin"), mock.patch.object(agent_roles, "load", return_value={}),
                      mock.patch.object(agent_roles, "find", side_effect=find), mock.patch.object(agent_roles, "send", side_effect=send),
                      mock.patch.object(cr, "may_start", return_value="")):
            patch.start()
            self.addCleanup(patch.stop)
        cr.fault("parts-hook x", "mac: the hook\nis broken")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, branch=""):
        if branch:
            self.git("checkout", "-q", "-B", branch)
        self.git("commit", "-q", "--allow-empty", "-m", f"fix: {self.git('rev-list', '--all', '--count')}")
        return self.git("rev-parse", "HEAD")

    def repair(self, branch="config-update/repair-parts-hook-x"):
        def start(prompt, folder, login=None):
            if branch:
                self.head = self.commit(branch)
            self.agent("branch ready")(prompt, folder, login)
        return cr.work(start=start)

    def hours(self, n):
        self.at(T0 + n * 3600)

    def test_a_finished_branch_is_one_line_to_the_live_config_lead_once_per_head(self):
        self.assertIn("branch ready", self.repair())
        self.assertEqual(len(self.sent), 1)
        for part in ("[from config-repair] ", "parts-hook-x", "a wrong path", "config-update/repair-parts-hook-x", self.head[:12], "read good"):
            self.assertIn(part, self.sent[0])
        self.assertNotIn("\n", self.sent[0])
        self.assertIn("told", [r["what"] for r in cr.runs(1)])
        self.hours(2)
        cr.work()
        self.assertEqual(len(self.sent), 1, "the same head is told once")
        self.hours(31)
        self.repair()
        self.assertEqual(len(self.sent), 2, "the second try made a new head")
        self.assertIn(self.head[:12], self.sent[1])

    def test_a_send_that_failed_is_tried_again_an_hour_later_with_the_same_words(self):
        for n, bad in enumerate(((2, "PENDING t9"), (3, "BLOCKED"), (4, "held"), SystemExit("hc ls failed"), subprocess.TimeoutExpired("hc", 60))):
            self.answer = bad
            self.hours(n)
            self.assertTrue(self.repair() if not n else cr.work())
            self.assertEqual(len(self.sent), n + 1, bad)
        cr.write("again.json", {"at": cr.now() + 600, "until": cr.now() + 3600})
        self.at(cr.now() + 601)
        cr.work(again=True)
        self.assertEqual(len(self.sent), 5, "a look ten minutes later is no hourly run")
        self.answer = (0, "t9")
        self.hours(5)
        cr.work()
        self.hours(6)
        cr.work()
        self.assertEqual((len(self.sent), len(set(self.sent))), (6, 1), "one text, so a send still under way is recognised and not doubled")

    def test_without_a_live_lead_nothing_is_sent_and_a_landed_branch_is_forgotten(self):
        self.lead = None
        self.assertIn("branch ready", self.repair())
        self.assertEqual((self.sent, self.base.tasks and next(iter(self.base.tasks.values()))["status"]), ([], "open"))
        self.git("update-ref", "refs/remotes/origin/main", self.head)  # the nightly run landed it
        self.lead = {"address": "t9"}
        self.hours(5)
        cr.work()
        self.assertEqual((self.sent, cr.read("ready.json", None)), ([], {}))

    def test_a_line_that_went_out_is_noted_under_a_clock_that_runs(self):
        """now() gives another number at each call in real use; the frozen clock of the other tests hides a note that rests on equal times."""
        ticks = iter(range(10 ** 6))
        with mock.patch.object(cr, "now", lambda: T0 + next(ticks) / 1000):
            self.repair()
            self.assertIn("told", next(iter(cr.read("ready.json", {}).values())))
            for _ in range(3):
                cr.tell_ready()
        self.hours(3)
        cr.tell_ready()
        self.assertEqual(len(self.sent), 1)

    def test_a_ready_without_its_branch_is_said_as_such(self):
        self.repair(branch="")
        self.assertIn("no commit found", self.sent[0])

    def test_no_message_trouble_ends_the_repair_run(self):
        self.repair()
        for broken in ("[]", '{"a": 1}', "{"):
            (cr.state() / "ready.json").write_text(broken)
            self.hours(1)
            self.assertIn("no fault is due", cr.work())
        with mock.patch.object(cr.subprocess, "run", side_effect=OSError("no git")):
            self.hours(31)
            self.assertIn("branch ready", self.repair(branch=""))


class Trials(Case):
    def setUp(self):
        super().setUp()
        self.file = dict(question="q", measure="kpi3.speed", better="lower", days=7, cases=3, commit="a" * 40, back="revert")
        patch = mock.patch.object(cr, "trial_file", side_effect=lambda name: self.file)
        patch.start()
        self.addCleanup(patch.stop)
        self.back = []

    def reading(self, kpi, day, value):
        self.base.kpis.append(dict(kpi=kpi, value=value, measured_at=cr.stamp(T0 + day * cr.DAY)))

    def play(self, **during):
        for day in range(1, 8):
            self.reading("kpi3.speed", -day, 8)
            self.reading("kpi2.quality", -day, 4)
            for name, value in during.items():
                self.reading({"speed": "kpi3.speed", "quality": "kpi2.quality"}[name], day - .5, value)
        cr.trial_start("trials/short.json")
        self.at(T0 + 7.1 * cr.DAY)
        return cr.trial_verdict(revert=lambda name, got: self.back.append(name))

    def test_kept_when_better_and_nothing_got_worse(self):
        self.assertIn("kept", self.play(speed=6, quality=4))
        self.assertEqual((self.base.trials[0]["outcome"], self.back), ("kept", []))

    def test_taken_back_when_another_kpi_got_worse(self):
        self.assertIn("quality got worse", self.play(speed=6, quality=9))
        self.assertEqual((self.base.trials[0]["outcome"], self.back), ("taken_back", ["short"]))

    def after(self, days, *new, old=(8, 7, 9, 8, 8, 7, 9), quality=()):
        """A trial with these readings before it and one new reading a day; its verdict after `days`."""
        self.base.kpis.clear(), self.base.trials.clear(), self.back.clear()
        (self.state / "runs.jsonl").unlink(missing_ok=True)  # each call stands alone: the brake counts what earlier ones took back
        self.at(T0)
        for n, value in enumerate(old, 1):
            self.reading("kpi3.speed", -n + .5, value)
            self.reading("kpi2.quality", -n + .5, 6 + n % 2)
        cr.trial_start("trials/short.json")
        for name, values in (("kpi3.speed", new), ("kpi2.quality", quality)):
            for n, value in enumerate(values, 1):
                self.reading(name, n - .5, value)
        self.at(T0 + days * cr.DAY)
        return cr.trial_verdict(revert=lambda name, got: self.back.append(name))

    def test_a_clear_answer_ends_the_trial_early_and_an_unclear_one_never(self):
        self.assertIn("kept", self.after(3.1, 6, 5, 6))
        self.assertIn("taken back", self.after(3.1, 11, 12, 10))
        self.assertIn("quality got worse", self.after(3.1, 8, 8, 8, quality=(9, 9, 8)))
        self.assertIn("more days at most", self.after(2.1, 6, 5), "too few readings")
        self.assertIn("more days at most", self.after(3.1, 6, 7, 6), "one reading is as good as one before")
        self.assertIn("more days at most", self.after(3.1, 6, 5, 6, old=(8, 8, 8)), "too little to compare with")

    def test_a_part_nobody_uses_goes_and_one_not_used_enough_is_not_kept_early(self):
        self.file["uses"] = {"agent": "sk:planner", "least": 5}
        with mock.patch.object(cr, "uses", return_value=2):
            self.assertIn("used 2 of 5 times", self.after(3.1, 6, 5, 6))
            self.assertIn("nobody needs it", self.after(7.1, 6, 5, 6))
            self.assertEqual(self.back, ["short"])
        with mock.patch.object(cr, "uses", return_value=5):
            self.assertIn("kept", self.after(3.1, 6, 5, 6))

    def test_starts_of_the_part_are_counted_in_the_chats_of_every_login(self):
        with tempfile.TemporaryDirectory() as tmp:
            for home, lines in ((".claude", 2), (".claude-personal", 1)):
                chat = Path(tmp, home, "projects", "x", "a.jsonl")
                chat.parent.mkdir(parents=True)
                chat.write_text('{"input": {"subagent_type":"sk:planner"}}\n' * lines + '{"input": {"subagent_type":"sk:other"}}\n')
            with mock.patch.object(Path, "home", return_value=Path(tmp)):
                self.assertEqual(cr.uses({"uses": {"agent": "sk:planner", "least": 5}}, 0), 3)
                self.assertEqual(cr.uses({"uses": {"agent": "sk:planner", "least": 5}}, time.time() + 60), 0, "chats untouched since then")
        self.assertIsNone(cr.uses({}, 0))

    def test_no_trial_without_readings_to_compare_with(self):
        with self.assertRaisesRegex(cr.Stop, "nothing could judge"):
            cr.trial_start("trials/short.json")
        self.assertEqual(self.base.trials, [])

    def test_too_few_readings_run_on_once_then_go_back(self):
        self.assertIn("runs on until", self.play())
        self.assertIsNone(self.base.trials[0]["outcome"])
        self.at(T0 + 14.2 * cr.DAY)
        self.assertIn("taken back", cr.trial_verdict(revert=lambda name, got: self.back.append(name)))

    def test_one_at_a_time_and_none_under_the_brake(self):
        for day in (1, 2, 3):
            self.reading("kpi3.speed", -day, 8)
        cr.trial_start("trials/short.json")
        with self.assertRaisesRegex(cr.Stop, "one trial at a time"):
            cr.trial_start("trials/other.json")
        self.base.trials.clear()
        with mock.patch.object(cr, "reverts", return_value=["a revert x", "b revert y"]), self.assertRaisesRegex(cr.Stop, "repairs only"):
            cr.trial_start("trials/other.json")
        cr.write("settling", T0 + cr.DAY)
        self.assertIn("settling", cr.brake())

    def test_only_a_change_that_was_live_counts_as_taken_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            far, root = Path(tmp) / "far.git", Path(tmp) / "repo"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(far)], check=True)
            subprocess.run(["git", "clone", "-q", str(far), str(root)], check=True, capture_output=True)
            git = lambda *a: subprocess.run(["git", "-C", str(root), "-c", "user.name=a", "-c", "user.email=a@example.com", *a], check=True, capture_output=True)
            for step in ("first", "live", "push", "-live", "never live", "-never live", "push"):  # - takes the newest change back
                if step == "push":
                    git("push", "-q", "origin", "HEAD:main")
                elif step[0] == "-":
                    git("revert", "--no-edit", "HEAD")
                else:
                    git("commit", "-q", "--allow-empty", "-m", step)
                    (root / step).write_text(step)
                    git("add", "-A")
                    git("commit", "-q", "--amend", "-m", step)
            with mock.patch.object(cr, "BIN", root / "bin"), mock.patch.object(cr, "now", return_value=time.time()):
                self.assertEqual([line.split(" ", 1)[1] for line in REVERTS()], ['Revert "live"'])

    def test_the_way_back_is_a_real_revert_on_its_own_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"

            def git(*args, cwd=root):
                return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True, text=True).stdout.strip()
            root.mkdir()
            git("init", "-q", "-b", "main")
            git("config", "user.name", "t")
            git("config", "user.email", "t@t")
            (root / "a").write_text("old\n")
            git("add", "a")
            git("commit", "-qm", "chore: old")
            (root / "a").write_text("new\n")
            git("commit", "-qam", "feat: trial")
            sha = git("rev-parse", "HEAD")
            git("remote", "add", "origin", str(root))
            git("fetch", "-q", "origin")
            with mock.patch.object(cr, "BIN", root / "bin"):
                self.assertEqual(cr.take_back("short", dict(commit=sha)), "config-update/back-short")
            self.assertEqual((root / ".claude/worktrees/config-update-back-short/a").read_text(), "old\n")
            self.assertEqual((root / "a").read_text(), "new\n")
            self.assertEqual([t["title"] for t in self.base.tasks.values()], ["trial-back-short"])


class PastFaults(unittest.TestCase):
    def test_the_checks_and_repairs_never_speak_to_slack(self):
        for name in ("config_checks.py", "config_repair.py", "config_rooms.py"):
            self.assertNotIn("slack", Path(cr.__file__).with_name(name).read_text(encoding="utf-8").lower(), name)

    def test_every_fault_that_happened_has_a_test_that_exists(self):
        root = Path(__file__).resolve().parent.parent
        rows = json.loads((root / "contracts/past_faults.json").read_text(encoding="utf-8"))["faults"]
        self.assertGreater(len(rows), 10)
        for row in rows:
            file, _, name = row["test"].partition("#")
            self.assertIn(f"def {name}(", (root / file).read_text(encoding="utf-8"), row["fault"])


if __name__ == "__main__":
    unittest.main()
