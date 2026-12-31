#!/usr/bin/env python3
"""bin/config_checks.py: a failed or empty reading is never 'ok', only listed repairs run, what stays wrong gets one row,
and one machine at a time has the turn.

Turns runs on a throwaway local Postgres, like bin/config_schema_faults.test.py: skipped without Docker or the image,
failed when CONFIG_DB_REQUIRED=1.
"""
import concurrent.futures
import contextlib
import fcntl
import importlib.util
import json
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import config_checks as cc  # noqa: E402


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace(".", "_"), HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


real_has_database, real_refusals = cc.has_database, cc.refusals
NOW = 1798225200.0  # 2026-12-25T19:00:00Z
GOOD = {  # check: (an answer with nothing wrong, one with something wrong, its keys)
    "parts": ({"parts": {}, "scannedAt": NOW - 60}, {"parts": {"mcp:x": {"why": "CLOSED"}}, "scannedAt": NOW - 60}, ["mcp:x"]),
    "leftovers": ("parts without an owner or movement: 0\nparts dated by a living owner: 0\n", "one | part\nparts without an owner or movement: 1\nparts dated by a living owner: 2\n", ["leftovers"]),
    "timers": ({"state": "running", "why": "started"}, {"state": "stopped", "why": "inactive"}, ["cleanup-timer"]),
    "test-programs": ({"stopped": [], "kept": {}}, {"stopped": ["would stop pgid 7 bash in /tmp/reaper-test-x"], "kept": {}}, ["test-programs"]),
    "stale-tasks": ({"ts": 1, "items": []}, {"ts": 1, "items": [{"task": "b1", "sid": "s", "age_min": 90}]}, ["b1"]),
    "night-run": ({"lastSuccess": "2026-12-25T01:04:22Z", "pending": 3, "slo": {"pending": 50, "lagDays": 2}, "lag": {"lagDays": 0.5}, "installed": True,
                   "databaseRound": {"at": NOW - 3600, "failed": []}},
                  {"lastSuccess": "2026-12-22T01:04:22Z", "pending": 3, "installed": True, "databaseRound": {"at": NOW - 3600, "failed": ["config_feed"]}}, ["step", "late", "waiting"]),
    "outcomes": ({"past": 0, "rows": []}, {"rows": [{"id": "o1", "outcome": "it works", "firstDue": "17 Dec"}]}, ["o1"]),
    "machines": ({"at": NOW, "findings": []}, {"at": NOW - 2 * 86400, "findings": [{"machine": "a", "kind": "disk", "evidence": "full"}]}, ["late", "a:disk"]),
    "landing": ([], [{"branch": "b", "waiting_min": 90.0, "state": "not queued"}], ["b"]),
    "logins": ({"logins": [{"what": "a", "ends": "2027-01-21T00:00:00Z"}, {"what": "b", "ends": None}], "lost": []},
               {"logins": [{"what": "a", "ends": "2026-12-31T00:00:00Z"}], "lost": ["tailscale: OSError"]}, ["soon"]),
    "current": ("config abc (0 behind origin/main) · role worker", "config abc (7 behind origin/main) · role worker", ["behind"]),
    "database": ("PASS  psql is installed\nconfig-db: OK", "FAIL  me: it has room: it holds 301 MB\nconfig-db: 1 to fix", ["me:it has room"]),
}


class Case(unittest.TestCase):
    def test_leftovers_reads_the_real_dropped_command_output(self):
        import obligations as ob
        base = dict(state='open', source='request', owner='t7', part=1, item='build the menu',
                    next='build the menu after the hold', source_message=dict(at=NOW-2*86400), since=NOW-2*86400)
        items = dict(dated=dict(base, id='dated', due=NOW+3600, quiet_until=NOW+3600),
                     dropped=dict(base, id='dropped', due=NOW-1, quiet_until=NOW-1))
        out = io.StringIO()
        with mock.patch.object(ob, 'store_state', return_value=(items, {})), \
             mock.patch.object(ob, 'held_rows', return_value=list(items.values())), \
             mock.patch.object(ob, 'live_terminals', return_value=[]), mock.patch.object(ob, 'owner_alive', return_value=True), \
             mock.patch.object(ob, 'closed_parts', return_value=[]), mock.patch.object(ob, 'older_asks', return_value=0), \
             mock.patch.object(ob, '_root', return_value=self.tmp), mock.patch.object(ob, '_now', return_value=NOW), \
             contextlib.redirect_stdout(out):
            self.assertEqual(ob.main(['dropped', '--root', str(self.tmp)]), 0)
        text = out.getvalue()
        self.assertIn('parts without an owner or movement: 1\nparts dated by a living owner: 1', text)
        self.assertEqual(cc.leftovers(text), [('leftovers', '1 parts of his messages have no living owner or did not move for a day and 1 dated beside them')])
        with self.assertRaises(cc.Unknown):
            cc.leftovers('parts without an owner or movement: 1\n')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for patch in (mock.patch.dict(os.environ, AGENT_CHECKS_STATE=str(self.tmp / "state"), AGENT_CHECKS_NOW=str(NOW)),
                      mock.patch.object(cc, "is_home", return_value=True), mock.patch.object(cc, "has_database", return_value=False),
                      mock.patch("obligations.store_state", return_value=({}, {})), mock.patch("obligations.store_add"), mock.patch.object(cc, "refusals", return_value=({}, set()))):
            patch.start()
            self.addCleanup(patch.stop)

    def answers(self, **got):
        """Run once with these answers in place of the commands; a check that is not named finds nothing."""
        def look(name):
            return got.get(name.replace("-", "_"), ("ok", [], ""))
        with mock.patch.object(cc, "look", look), mock.patch.object(cc, "quota_reports", return_value={}):   # it writes this machine's plan readings
            return cc.run()

    def changes(self):
        path = self.tmp / "state/changes.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


class Readers(Case):
    def test_a_login_is_named_a_week_before_its_end_with_all_that_end_within_a_month(self):
        def said(**days):
            rows = [{"what": w, "ends": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + d * 86400))} for w, d in days.items()]
            return [text for _, text in cc.logins(json.dumps({"logins": rows, "lost": []}))]
        self.assertEqual(said(new=27, other=8), [], "a login one day old asks nobody for anything")
        self.assertEqual(said(far=41, second=25, first=6), ["renew in one sitting: first ends 2026-12-31; second ends 2027-01-19"])
        self.assertEqual(said(gone=-1), ["renew in one sitting: gone ends 2026-12-24"])
        with self.assertRaises(cc.Unknown):
            cc.logins(json.dumps({"logins": [], "lost": ["claude: OSError"]}))

    def test_a_machine_with_connection_files_has_a_database(self):
        (self.tmp / "db").mkdir()
        with mock.patch.dict(os.environ, CONFIG_DB_HOME=str(self.tmp / "db")), mock.patch("config_db.login_for", return_value="worker"), \
                mock.patch("config_db.profile_here", return_value="acme"):
            self.assertFalse(real_has_database())
            (self.tmp / "db/pg_service.conf").write_text("[acme]\n")
            self.assertTrue(real_has_database())

    def test_every_reader_tells_ok_red_and_unknown_apart(self):
        read = {n: c[2] for n, c in cc.CHECKS.items() if c[1]}
        self.assertEqual(set(read), set(GOOD), "a check without samples here")
        for name, (fine, wrong, keys) in GOOD.items():
            text = lambda x: x if isinstance(x, str) else json.dumps(x)  # noqa: E731
            self.assertEqual(read[name](text(fine)), [], name)
            self.assertEqual([k for k, _ in read[name](text(wrong))], keys, name)
            for nothing in ("", "\n", "Traceback (most recent call last):", "null", "{}" if isinstance(fine, (dict, str)) else '{"a": 1}'):
                with self.assertRaises(cc.Unknown, msg=f"{name} took {nothing!r} for an answer"):
                    read[name](nothing)

    def test_each_further_login_has_its_own_late_night_and_its_retry(self):
        good = GOOD["night-run"][0]
        late = {**good, "profiles": {"shopco": {"startedAt": "2026-12-20T00:00:00Z", "lastSuccess": None, "lastSkip": {"why": "7d is at 95 %"}},
                                     "other": {"lastSuccess": good["lastSuccess"]}}}
        found = cc.night_run(json.dumps(late))
        self.assertEqual([key for key, _ in found], ["late shopco"], found)
        self.assertIn("7d is at 95 %", found[0][1])
        pattern = next(p for name, p, *_ in cc.REPAIRS if name == "night-run")
        self.assertRegex(found[0][1], pattern)

    def test_a_nightly_database_round_that_is_old_or_missing_is_no_good_one(self):
        """28 Dec 2026: a file of nine days ago, or none, read as a night without faults."""
        good = GOOD["night-run"][0]
        for change, found in (({}, []), ({"databaseRound": {}}, ["step"]), ({"databaseRound": {"at": NOW - 9 * 86400, "failed": []}}, ["step"]),
                              ({"databaseRound": {}, "installed": False}, []), ({"lag": {"lagDays": 9}, "pending": 0}, ["waiting"]), ({"pending": 51}, ["waiting"])):
            with mock.patch.object(cc, "now", return_value=NOW):
                self.assertEqual([key for key, _ in cc.night_run(json.dumps({**good, **change}))], found, change)

    def test_a_command_that_fails_hangs_or_breaks_its_reader_is_unknown(self):
        def answer(code="", kind=cc.landing, good=(0,)):
            (self.tmp / "part.py").write_text(code)
            with mock.patch.object(cc, "BIN", self.tmp), mock.patch.object(cc, "EACH_S", 1), \
                    mock.patch.dict(cc.CHECKS, x=("each", ["part.py"], kind, good)):
                return cc.look("x")
        self.assertEqual(answer("print('[]')"), ("ok", [], ""))
        for code, why in (("print('[]'); raise SystemExit(3)", "exit 3"), ("import time; time.sleep(9)", "no answer in 1 s"),
                          ("pass", "no JSON"), ("print('[{}]')", "KeyError")):
            state, found, reason = answer(code)
            self.assertEqual((state, found), ("unknown", []), code)
            self.assertIn(why, reason)


class Timers(Case):
    def test_a_stopped_cleanup_timer_is_red_and_one_that_is_not_ours_to_start_is_skipped(self):
        calls, units = self.tmp / "calls", self.tmp / "units"
        units.mkdir()
        (self.tmp / "systemctl").write_text('#!/bin/sh\necho "$2" >> "%s"\nif [ "$2" = is-enabled ]; then echo enabled; '
                                            'else cat "%s/active"; fi\n' % (calls, self.tmp))
        (self.tmp / "systemctl").chmod(0o755)
        (units / "agents-session-reaper.timer").write_text("[Timer]\n")
        (self.tmp / "active").write_text("inactive\n")
        env = {"PATH": str(self.tmp) + os.pathsep + os.environ["PATH"], "HOME": str(self.tmp), "AGENT_SYSTEMD_USER_DIR": str(units),
               "AGENT_HEAVY_HOLD_FILE": str(self.tmp / "heavy-hold.json"), "AGENT_MACHINE_REGISTRY": str(self.tmp / "machines.json")}
        with mock.patch.dict(os.environ, env):
            state, found, _ = cc.look("timers")
            self.assertEqual((state, [k for k, _ in found]), ("red", ["cleanup-timer"]))
            (self.tmp / "active").write_text("active\n")
            self.assertEqual(cc.look("timers"), ("ok", [], ""))
            (self.tmp / "sleep-order.json").write_text('{"quiet": true, "until": null}')
            self.assertEqual(cc.look("timers")[::2], ("skip", "this machine is quiet on his sleep order"))
            (units / "agents-session-reaper.timer").unlink()
            self.assertEqual(cc.look("timers")[::2], ("skip", "the cleanup timer is not installed here"))
        self.assertEqual(set(calls.read_text().split()), {"is-enabled", "is-active"}, "it only reads")


class FarMachines(Case):
    def test_a_machine_without_a_fresh_hourly_check_is_named(self):
        import machine_allocator as ma
        names = ("never", "late", "fresh", "away", "out", "here")
        said = {"never": "none", "late": str(int(NOW - 5 * 3600)), "fresh": str(int(NOW - 1800))}
        rows = [dict(name=n, local=n == "here") for n in names]
        argv = lambda m: ["sh", "-c", f"echo {said[m['name']]}" if m["name"] in said else "exit 255"]
        with mock.patch.object(ma, "read_registry", return_value={"machines": rows}), mock.patch.object(ma, "is_ruled_out", lambda m: m["name"] == "out"), \
                mock.patch.object(ma, "ssh_argv", argv), mock.patch.object(cc, "now", lambda: NOW):
            self.assertEqual(cc.far(), [("late", "late: the last hourly check is 5 h old"), ("never", "never: no hourly check ever finished there")])

    def test_the_far_result_is_read_on_a_mac_and_on_linux(self):
        """31 Dec 2026: only Linux's `stat -c` was asked, so a Mac that had finished its check read as one that never did."""
        import machine_allocator as ma
        for home in ("done", "empty"):
            (self.tmp / home / ".agents/state/checks").mkdir(parents=True)
        last = self.tmp / "done/.agents/state/checks/last.json"
        last.write_text('{"at": 5}')
        os.utime(last, (NOW - 600, NOW - 600))
        with mock.patch.object(ma, "read_registry", return_value={"machines": [dict(name="done"), dict(name="empty")]}), mock.patch.object(ma, "is_ruled_out", lambda m: False):
            self.assertEqual(cc.far_reads(lambda m: ["env", f"HOME={self.tmp / m['name']}", "sh", "-c"]), {"done": (int(NOW - 600), {"at": 5}), "empty": (None, {})})


    def test_the_home_machine_brings_in_the_faults_of_one_that_has_no_database(self):
        """Until 28 Dec 2026 a refusal on a server stood in a file there that no program read."""
        import boundaries
        import config_repair
        found = lambda text: {"text": text, "since": NOW - 90000}  # noqa: E731
        last = {"at": NOW - 1800, "database": False, "checks": {
            "refused": {"state": "red", "found": {"ab12": found("chat ab12: stopped at a refusal, and nothing came after it: a guard 1x")}},
            "logins": {"state": "red", "found": {"off-x": found("the login of acme is out")}}}}
        reads, put, ended = {"one": (NOW - 1800, last), "own": (NOW, {**last, "database": True}), "stale": (NOW, {**last, "at": NOW - 90000}), "never": (None, {})}, [], []
        with mock.patch.object(cc, "far_reads", return_value=reads), mock.patch.object(boundaries, "folder_profile", return_value="mine"), \
                mock.patch.object(boundaries, "without_other", side_effect=lambda text, _: text.replace("acme", "[other work]")), \
                mock.patch.object(config_repair, "fault", side_effect=lambda key, text, there: put.append((key, text)) or "id"), \
                mock.patch.object(config_repair, "gone", side_effect=lambda key, shown, seen, there: ended.append((key, seen))), \
                mock.patch.dict(os.environ, CONFIG_REPAIR_STATE=str(self.tmp)):
            import obligations
            rows = {}
            store = lambda root, row: rows.update({row["id"]: {**row, "state": "open" if row["t"] == "open" else "closed", "since": NOW}})  # noqa: E731
            with mock.patch.object(obligations, "store_add", side_effect=store), mock.patch.object(obligations, "store_state", side_effect=lambda root: (dict(rows), {})):
                self.assertEqual(cc.bring_in(NOW), (2, 0))
                self.assertEqual({i: r["item"][:30] for i, r in rows.items()}, {"check-logins-one": "one: the check logins is red: ", "refused-ab12": "one: chat ab12: stopped at a r"})
                self.assertEqual(put, [("logins-off-x", "one: the login of [other work] is out")])
                last["checks"] = {"refused": {"state": "ok", "found": {}}, "logins": {"state": "ok", "found": {}}}
                rows["refused-ab12"]["since"] = NOW - cc.REFUSED_D * 86400
                self.assertEqual(cc.bring_in(NOW), (0, 1), "its look goes no further back, so its silence ends no older row")
                rows["refused-ab12"]["since"] = NOW
                self.assertEqual(cc.bring_in(NOW), (0, 1))
                self.assertEqual(ended, [("logins-off-x", "one: ")])


class Balance(Case):
    def test_quota_reports_validate_at_completion_not_the_pass_start(self):
        import subscription_balance as sb
        with mock.patch.object(cc, 'now', return_value=NOW+30), \
                mock.patch.object(cc, 'far_reads', return_value={}), \
                mock.patch.object(sb, 'report_readings', return_value={'unknown': 0}) as report:
            cc.quota_reports({'readings': {}})
        self.assertEqual(report.call_args.args[2], NOW+30)

    def test_native_quota_signal_is_present_only_after_the_exact_plan_aggregate_was_read(self):
        import orchestrator_log
        for quota, expected in (({},None),({'unknown':2},2),({'unknown':0},0)):
            with mock.patch.object(cc,'run',return_value=dict(checks={n:dict(state='unknown',found={}) for n in ('programs','test-programs')},quota=quota)), \
                    mock.patch.object(orchestrator_log,'signal') as told, contextlib.redirect_stdout(io.StringIO()):
                cc.main(['run','--json'])
            self.assertEqual(told.call_args.kwargs.get('quota_unknown'),expected)

    def test_the_existing_clock_reads_each_machine_and_only_home_queues_plan_reports(self):
        import subscription_balance as sb
        self.assertEqual(cc.CHECKS['quota-readings'][:2], ('each', None))
        with mock.patch.object(sb, 'read_on_clock', return_value=[]) as read:
            self.assertEqual(cc.quota_readings(), [])
            read.assert_called_once_with()
        local = {'a': {'read_at': NOW}}
        remote = {'b': {'read_at': NOW-60}}
        with mock.patch.object(cc, 'far_reads', return_value={'box': (None, {'balance': {'readings': remote}})}), \
                mock.patch.object(sb, 'report_readings', return_value={'unknown': 0}) as report:
            self.assertEqual(cc.quota_reports({'readings': local}, NOW), {'unknown': 0})
            report.assert_called_once_with([{'a': dict(read_at=NOW, origin=cc.machine())},
                                            {'b': dict(read_at=NOW-60, origin='box')}], cc.BIN.parent, NOW)
        self.assertIn('quota-readings', cc.NO_FAULT)
        self.assertIn('quota-readings', cc.ROWLESS)

    """28 Dec 2026: the provider first in the order got no worker all day, and the servers had another order."""

    def read(self, here, others=None, order=("openai", "anthropic"), waiting=0, age=600, mine=None, theirs=None):
        started = lambda a, c: {"openai": {"3h": a}, "anthropic": {"3h": c}}  # noqa: E731
        far = {name: (NOW, {"at": NOW - age, "balance": {"order": list(o), "started": started(*n), **(theirs or {})}}) for name, (o, n) in (others or {}).items()}
        with mock.patch.object(cc, "balance_here", return_value={"order": list(order), "started": started(*here), "open": list(order), **(mine or {})}), \
                mock.patch.object(cc, "far_reads", return_value=far), mock.patch.object(cc, "waiting_long", return_value=waiting), \
                mock.patch.object(cc, "now", return_value=NOW):
            return dict(cc.balance())

    def test_one_that_only_just_became_first_is_not_judged_and_an_unread_meter_is_named(self):
        self.assertEqual(self.read((0, 4), mine={"first_since": NOW - 3600}), {})
        self.assertEqual(list(self.read((0, 4), mine={"first_since": NOW - 4 * 3600})), ["idle"])
        self.assertEqual(self.read((1, 0), {"box": (("openai", "anthropic"), (0, 0))}, theirs={"unread": ["openai Pro"]}),
                         {"unread": "a signed-in subscription's meter was not read for 75 minutes: box openai Pro"})

    def test_machines_that_read_other_accounts_may_hold_another_order(self):
        far = {"box": (("anthropic", "openai"), (0, 1))}
        self.assertEqual(self.read((1, 0), far, mine={"accounts": ["openai Pro"]}, theirs={"accounts": ["anthropic Max"]}), {})

    def test_it_is_red_when_the_first_of_the_order_gets_no_worker_while_others_start_or_work_waits(self):
        self.assertIn("2 started on another", self.read((0, 2))["idle"])
        self.assertEqual(list(self.read((0, 0), waiting=1)), ["idle"])
        self.assertEqual(list(self.read((0, 1), {"box": (("openai", "anthropic"), (0, 1))})), ["idle"])

    def test_it_is_green_when_nothing_was_launched_or_the_first_got_one_anywhere(self):
        for got in (self.read((0, 0)), self.read((0, 1)), self.read((1, 5)), self.read((0, 4), {"box": (("openai", "anthropic"), (1, 0))})):
            self.assertEqual(got, {})

    def test_machines_with_another_order_are_named(self):
        got = self.read((1, 0), {"box": (("anthropic", "openai"), (0, 1))})
        self.assertEqual(got, {"orders": "the machines' worker orders differ: here openai > anthropic, box anthropic > openai"})
        self.assertEqual(self.read((1, 0), {"box": (("anthropic", "openai"), (0, 1))}, age=9 * 3600), {})
        with self.assertRaises(cc.Skip):
            self.read((0, 0), order=())

    def test_the_hourly_row_counts_what_is_wrong_with_the_balance_only_when_it_was_read(self):
        import contextlib
        import io
        import orchestrator_log
        def row(state, found):
            checks = {n: {"state": "ok", "found": {}} for n in ("programs", "test-programs")}
            with mock.patch.object(cc, "run", return_value={"checks": {**checks, "balance": {"state": state, "found": found}}}), \
                    mock.patch.object(orchestrator_log, "signal") as told, contextlib.redirect_stdout(io.StringIO()):
                cc.main(["run", "--json"])
            return told.call_args.kwargs.get("starved")
        self.assertEqual((row("red", {"idle": "x"}), row("ok", {}), row("skip", {}), row("unknown", {})), (1, 0, None, None))

    def test_a_first_that_nothing_could_start_on_is_never_red(self):
        self.assertEqual(self.read((0, 4), mine={"open": ["anthropic"]}, waiting=3), {})
        self.assertEqual(list(self.read((0, 4), {"box": (("openai", "anthropic"), (0, 0))}, mine={"open": []}, theirs={"open": ["openai"]})), ["idle"])

    def test_waiting_work_is_what_the_first_may_take_and_has_waited_hours(self):
        import machine_allocator as ma
        import work_queue
        rows = [{"label": "old", "state": "queued", "at": NOW - 4 * 3600}, {"label": "new", "state": "queued", "at": NOW - 60},
                {"label": "bound", "state": "queued", "at": NOW - 4 * 3600, "agent": "claude", "agent_why": "his words"}]
        with mock.patch.object(ma, "read_parked", return_value=rows), mock.patch.object(cc, "now", return_value=NOW):
            with mock.patch.object(work_queue, "paused", return_value=""):
                self.assertEqual((cc.waiting_long("openai"), cc.waiting_long("anthropic")), (1, 2))
            with mock.patch.object(work_queue, "paused", return_value="paused"):
                self.assertEqual(cc.waiting_long("openai"), 0)


class Acts(Case):
    def setUp(self):
        super().setUp()
        self.rows = {}
        def add(root, row):
            self.rows[row["id"]] = {**self.rows.get(row["id"], {}), **row, "state": "open" if row["t"] == "open" else "closed"}
        for patch in (mock.patch("obligations.store_state", lambda root: (dict(self.rows), {})), mock.patch("obligations.store_add", add)):
            patch.start()
            self.addCleanup(patch.stop)

    def at(self, hours, **got):
        os.environ["AGENT_CHECKS_NOW"] = str(NOW + hours * 3600)
        return self.answers(**got)

    def test_a_fault_that_stands_opens_one_row_and_the_first_good_reading_closes_it(self):
        red, ident = ("red", [("a", "b waits to land")], ""), f"check-landing-{cc.machine()}"
        self.at(0, landing=red)
        self.assertEqual(self.rows, {}, "one reading is no fault that stands")
        self.at(1, landing=red)
        self.assertEqual((self.rows[ident]["state"], self.rows[ident]["owner"]), ("open", "config"))
        self.assertIn("b waits to land", self.rows[ident]["item"])
        self.at(2, landing=("unknown", [], "no answer"))
        self.assertEqual(self.rows[ident]["state"], "open", "an unknown reading closes nothing")
        self.at(3)
        self.assertEqual(self.rows[ident]["state"], "closed")
        self.assertIn("nothing wrong", self.rows[ident]["evidence"])

    def test_a_result_that_did_not_hold_is_red_until_it_is_repaired(self):
        rows = {"a": {"id": "a", "state": "reopened", "outcome": "it lands in 30 min"}, "b": {"id": "b", "state": "reopened"}, "c": {"id": "c", "state": "pending"}}
        with mock.patch("outcome_verification.read", return_value=rows), mock.patch("outcome_verification.missed_only", lambda r: r["id"] == "b"):
            self.assertEqual([k for k, _ in cc.failed()], ["a"])

    def test_an_agent_that_works_on_old_rules_is_named_and_an_idle_one_is_not(self):
        came = NOW - 7200  # a source archive has no reflog; this case owns its activation time
        rows = [dict(terminal=name, pid=1, behind=old, seen=came + after) for name, old, after in
                (("t1a", True, 3600), ("t1b", True, -3600), ("t1c", False, 3600), ("t1d", True, 60))]
        import rules_reread
        with mock.patch.object(rules_reread, "behind", return_value={"agents": rows}), \
                mock.patch.object(cc.subprocess, "run", return_value=mock.Mock(stdout=str(int(came)), returncode=0)):
            self.assertEqual([k for k, _ in cc.agents()], ["agent t1a"])
        with mock.patch.object(rules_reread, "behind", return_value=None):
            self.assertRaises(cc.Unknown, cc.agents)

    def test_a_memory_that_is_only_true_tonight_is_named_and_judged_once(self):
        import learning_durability
        import nightly_learning
        at = self.tmp / "login/projects/p/memory"
        at.mkdir(parents=True)
        (at / "MEMORY.md").write_text("only for tonight")
        (at / "tonight.md").write_text("---\nname: x\n---\n\nuse the other login tonight")
        (at / "lasting.md").write_text("answer him first")
        asked = []
        judge = lambda text: asked.append(text) or {**learning_durability.fallback(text), "lands": learning_durability.fallback(text)["class"] == "PERMANENT"}
        with mock.patch.object(cc, "BIN", self.tmp / "config/bin"), mock.patch.object(nightly_learning, "own_login", return_value=("p", str(self.tmp / "login"))), \
             mock.patch.object(learning_durability, "classify", judge):
            first, second = cc.memories(), cc.memories()
        self.assertEqual(([k for k, _ in first], second, len(asked)), (["memory tonight"], first, 2))

    def test_a_project_on_a_node_version_that_ends_gets_a_suggestion(self):
        import boundaries
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) if hasattr(self, "enterContext") else Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        for name, pin in (("old", "v20.1.0"), ("good", "24"), ("theirs", "18")):
            (root / "dev" / name).mkdir(parents=True)
            (root / "dev" / name / ".nvmrc").write_text(pin + "\n")
        table = root / "config/state/config-checks/node-schedule.json"
        table.parent.mkdir(parents=True)
        table.write_text(json.dumps({"v18": {"lts": "2022-10-25", "end": "2025-04-30"}, "v20": {"lts": "2023-10-24", "end": "2026-04-30"},
                                     "v24": {"lts": "2025-10-28", "end": "2099-04-30"}, "v99": {"lts": "2098-10-28", "end": "2101-04-30"}}))
        with mock.patch.object(cc.Path, "home", return_value=root), mock.patch.object(cc, "BIN", root / "config/bin"), \
                mock.patch.object(boundaries, "folder_profile", lambda f: "work" if f.endswith("theirs") else "mine"), \
                mock.patch.object(boundaries, "profiles", return_value={"mine": {"class": "personal"}, "work": {"class": "work"}}):
            (key, why), = cc.node()
        self.assertEqual(key, "node old")
        self.assertIn("suggest 24", why)

    def test_a_key_file_others_may_read_is_named_and_never_opened(self):
        folder = self.tmp / ".config/agents/connectors"
        folder.mkdir(parents=True)
        for name, mode in (("open.key", 0o644), ("closed.key", 0o600), ("notes.json", 0o644)):
            (folder / name).write_text("value")
            (folder / name).chmod(mode)
        with mock.patch.object(cc.Path, "home", return_value=self.tmp), mock.patch.object(cc.Path, "read_text", side_effect=AssertionError("opened")):
            self.assertEqual([k for k, _ in cc.keys()], [".config/agents/connectors/open.key"])

    def test_a_known_repair_runs_once_and_is_read_again(self):
        found = {"b": {"text": "me: the database is what the SQL files make: no", "since": NOW - 7200}}
        with mock.patch.object(cc.subprocess, "run", return_value=mock.Mock(returncode=0)) as ran, mock.patch.object(cc, "look", return_value=("ok", [], "")):
            cc.state().mkdir(parents=True)
            after = {"database": {"state": "red", "found": dict(found), "why": ""}}
            self.assertEqual(cc.repair(after, NOW), [("database", 0)])
            self.assertEqual((after["database"]["state"], after["database"]["found"], ran.call_args.args[0][1:]), ("ok", {}, [str(cc.BIN / "config_db_setup.py"), "update"]))
            self.assertEqual(cc.repair({"database": {"state": "red", "found": dict(found), "why": ""}}, NOW + 3600), [], "again after 6 h")
            late = lambda: {"night-run": {"state": "red", "found": {"late": {"text": "the last good night run is 55 h old", "since": NOW - 7200}}, "why": ""}}  # noqa: E731
            ran.return_value.returncode = cc.LATER
            self.assertEqual(cc.repair(late(), NOW), [], "a repair that waits is no try")
            ran.return_value.returncode = 0
            self.assertEqual([cc.repair(late(), NOW + h * 3600) for h in (1, 2)], [[("night-run", 0)], []], "so the next hour asks again")
            self.assertEqual(cc.repair({"database": {"state": "red", "found": {"b": {**found["b"], "since": NOW + 90000}}, "why": ""}}, NOW + 90000), [], "a first reading repairs nothing")

    def test_sql_files_run_on_the_home_machine_and_once_for_one_finding(self):
        red = lambda since: {"database": {"state": "red", "found": {"b": {"text": "me: the database is what the SQL files make: no", "since": since}}, "why": ""}}  # noqa: E731
        with mock.patch.object(cc.subprocess, "run", return_value=mock.Mock(returncode=1)), mock.patch.object(cc, "look", return_value=("unknown", [], "")):
            cc.state().mkdir(parents=True)
            with mock.patch.object(cc, "is_home", return_value=False):
                self.assertEqual(cc.repair(red(NOW - 7200), NOW), [])
            with mock.patch.object(cc, "is_home", return_value=True):
                self.assertEqual([cc.repair(red(NOW - 7200), at) for at in (NOW, NOW + 90000)], [[("database", 1)], []])
                self.assertEqual(cc.repair(red(NOW + 95000), NOW + 99000), [], "the same words with a later start are the same finding")
                other = red(NOW + 95000)
                other["database"]["found"]["b"]["text"] += " (2 files)"
                self.assertEqual(cc.repair(other, NOW + 99000), [("database", 1)], "another finding is tried again")

    def chat(self, name, *some):
        """A transcript of (hours, command, answer) calls and the rows the event log holds of its refusals."""
        lines, rows, size = [], [], lambda: sum(len(json.dumps(line)) + 1 for line in lines)
        for n, (hours, command, answer) in enumerate(some):
            at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + hours * 3600))
            ident, bad = f"{name}-{n}", answer != "ok"
            lines.append({"timestamp": at, "type": "assistant", "message": {"content": [{"type": "tool_use", "id": ident, "name": "Bash", "input": {"command": command}}]}})
            start = size()
            lines.append({"timestamp": at, "uuid": ident, "message": {"content": [{"type": "tool_result", "tool_use_id": ident, "is_error": bad, "content": answer}]}})
            if bad:
                rows.append(dict(kind="hook_block", component="Bash", outcome="denied", session_id=name, ts=at, source_ref=dict(file=f"p/{name}.jsonl", uuid=ident, offset=start)))
        folder = self.tmp / "projects/p"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
        return rows

    def refusals(self, rows, closed=None):
        import blocked_work
        items = {chat: dict(state="closed", evidence=evidence, since=str(NOW + hours * 3600)) for chat, (hours, evidence) in (closed or {}).items()}
        with mock.patch("config_events.query", lambda since: rows), mock.patch.object(blocked_work, "roots", return_value={self.tmp / "projects"}), \
                mock.patch("obligations.store_state", return_value=(items, {})):
            return real_refusals()

    def test_only_a_chat_that_stopped_at_its_refusal_counts(self):
        """The real cases of 27 and 31 Dec 2026, in neutral words."""
        no = "Blocked: this prints whole command lines"
        ran = self.chat("aaaaaaaa", (-5, "watch the run", no), (-4, "ask once", "ok"))
        never = self.chat("bbbbbbbb", (-6, "make report", no), (-5, "make report", no))
        stop = [dict(never[1], session_id="dddddddd", outcome=no_guard) for no_guard in ("blocked", "user_rejected")]
        fresh = self.chat("eeeeeeee", (-0.3, "make report", no))
        self.assertEqual(self.refusals(ran + never + stop + fresh), ({"bbbbbbbb": {"Bash": 1}}, {"aaaaaaaa"}))
        self.assertEqual(self.refusals([never[1], dict(never[1], component="bin/x.py")])[0], {"bbbbbbbb": {"Bash": 1}}, "one call under two parts is one")
        self.assertEqual(self.refusals([dict(never[0], source_ref=dict(file="p/gone.jsonl", uuid="x", offset=0))])[0],
                         {"bbbbbbbb": {"Bash": 1}}, "a transcript that cannot be read settles nothing")
        row = "refused-bbbbbbbb"
        self.assertEqual(self.refusals(never, {row: (-2, "right: the search can print a key")}), ({}, {"bbbbbbbb"}))
        for closed in ((-7, "right: an earlier one"), (-2, f"{cc.RAN_LATER} in chat bbbbbbbb")):
            self.assertEqual(self.refusals(never, {row: closed})[0], {"bbbbbbbb": {"Bash": 1}}, closed[1])
        # Taken up again: the new chat starts with a copy of the old one. What went on in one, or was closed for one, is over in both.
        copy = [dict(never[1], session_id="ffffffff", source_ref=dict(never[1]["source_ref"], file="p/aaaaaaaa.jsonl", offset=ran[0]["source_ref"]["offset"]))]
        self.assertEqual(self.refusals([never[1], *copy])[0], {})
        copy[0]["source_ref"] = never[1]["source_ref"]
        for rows in ([never[1], *copy], [*copy, never[1]]):
            self.assertEqual(self.refusals(rows, {row: (-2, "right: it can print a key")})[0], {})

    def test_a_refused_action_stays_open_until_the_chat_goes_on_or_somebody_closed_it(self):
        left, met = {"aaaaaaaa": {"Bash": 1}}, set()
        red = ("red", [("aaaaaaaa", "x")], "")
        with mock.patch.object(cc, "refusals", return_value=(left, met)):
            self.at(0, refused=red)
        self.assertEqual(self.rows["refused-aaaaaaaa"]["state"], "open")
        self.at(80)
        self.assertEqual(self.rows["refused-aaaaaaaa"]["state"], "open", "time alone closes no refusal")
        self.rows["refused-aaaaaaaa"].update(state="closed", evidence="named to Simon as blocked")
        with mock.patch.object(cc, "refusals", return_value=(left, met)):
            self.at(81, refused=red)
        self.assertEqual(self.rows["refused-aaaaaaaa"]["state"], "closed")
        self.rows["refused-aaaaaaaa"]["evidence"] = f"{cc.RAN_LATER} in chat aaaaaaaa"
        with mock.patch.object(cc, "refusals", return_value=(left, met)):
            self.at(82, refused=red)
        self.assertEqual(self.rows["refused-aaaaaaaa"]["state"], "open", "what this check closed itself opens again")

    def test_a_refusal_by_a_guard_that_is_gone_is_no_open_row(self):
        row = self.chat("dddddddd", (-5, "make report", "Blocked: no"))[0]
        rows = [dict(row, component=part) for part in ("hooks/no-longer-here.py", "hooks/secret-echo-guard.py")]
        self.assertEqual(self.refusals(rows)[0], {"dddddddd": {"hooks/secret-echo-guard.py": 1}})
        self.assertEqual(self.refusals(rows[:1])[0], {})

    def test_another_projects_promise_stays_out_of_this_record(self):
        import outcome_verification as ov
        row = dict(id="o1", outcome="the client sees the bill", state="reopened", history=[])
        with mock.patch.object(ov, "read", return_value={"o1": row}), mock.patch.object(ov, "missed_only", return_value=False):
            with mock.patch.object(ov, "repo_of", return_value=Path("/elsewhere")):
                self.assertNotIn("client", cc.failed()[0][1])
                self.assertNotIn("client", cc.past_outcomes(json.dumps({"rows": [dict(row, date="2026-12-01")]}))[0][1])
            with mock.patch.object(ov, "repo_of", return_value=Path(os.environ.get("AGENT_HOME") or Path.home() / ".agents").resolve()):
                self.assertIn("the client sees", cc.failed()[0][1])


class ListedCommands(Case):
    def test_a_live_wish_that_nothing_starts_is_named(self):
        import ask_audit
        import kpi
        root = self.tmp / "repo"
        git = lambda *a: subprocess.run(["git", "-C", str(root), "-c", "user.name=a", "-c", "user.email=a@example.com", *a],  # noqa: E731
                                        check=True, capture_output=True, text=True).stdout.strip()
        for place in ("bin", "hooks", "contracts"):
            (root / place).mkdir(parents=True)
        git("init", "-q")

        def land(**files):
            for name, text in files.items():
                (root / name.replace("__", "/").replace("_py", ".py").replace("_json", ".json")).write_text(text)
            git("add", "-A")
            git("commit", "-qm", "x")
            return git("rev-parse", "HEAD")
        first = land(settings_json='{"command": "hooks/door.py"}', hooks__door_py="import helper\n")
        used = land(bin__helper_py="import deeper\n", bin__deeper_py="x = 1\n")
        alone = land(bin__forgotten_py="x = 1\n")
        rows = {n: {"ref": sha, "live_at": 1} for n, sha in (("used", used[:8]), ("alone", alone))} | {"branch": {"ref": "", "live_at": 0}}
        history = [{"result": "landed", "sha": sha, "landed_at": n} for n, sha in enumerate((first, used, alone))]
        with mock.patch.object(cc, "BIN", root / "bin"), mock.patch.object(ask_audit, "clause_rows", return_value=rows), \
                mock.patch.object(kpi, "config_landing_history", return_value=history):
            self.assertEqual({p: w for p, w in cc.starters(root).items() if p.startswith("bin/")},
                             {"bin/helper.py": "in each chat, by a hook", "bin/deeper.py": "in each chat, by a hook"})
            self.assertEqual(cc.unstarted(), [("alone", f"nothing starts what {alone[:8]} brought")])

    def test_more_than_twenty_of_one_part_for_ten_minutes_open_a_row_at_once(self):
        """28 Dec 2026: 226 record passes stood in line for hours and a person saw it first."""
        line = lambda age, part: f"   {age} /opt/x/Python /Users/a/.agents/{part} run home --token abc"  # noqa: E731
        old, wt = [line(a, "bin/item_sync.py") for a in ["10:00", "01:00:00", "3-04:00:00"] * 7], ".claude/worktrees/w/bin/item_sync.py"
        for text, found in ((old, ["bin/item_sync.py"]), (old[:20], []), (old[:20] + [line("09:59", "bin/item_sync.py")] * 9, []), (old[:20] + [line("10:00", wt)], ["bin/item_sync.py"]),
                            (old[:20] + [line("10:00", "bin/other.py")], []), (["10:00 /Users/a/dev/shop/bin/item_sync.py"] * 30, []),
                            (["10:00 python3 -W ignore bin/item_sync.py run"] * 21, ["bin/item_sync.py"]), (["10:00 python3 bin/no_part_of_ours.py"] * 30, []),
                            (["10:00 bash /Users/a/.agents/hooks/x.sh"] * 21, ["hooks/x.sh"]), (["10:00 bash -euo pipefail /Users/a/.agents/hooks/x.sh"] * 21, ["hooks/x.sh"]),
                            (["10:00 bash -lc /Users/a/.agents/hooks/x.sh"] * 30, []),
                            (["10:00 claude look at ~/.agents/bin/item_sync.py run"] * 30, []), (["10:00 /bin/sh -c python3 /Users/a/.agents/bin/item_sync.py run"] * 30, []),
                            (["10:00 tail -f /Users/a/.agents/bin/item_sync.py"] * 30, [])):
            got = cc.pile_up("\n".join(text))
            self.assertEqual([key for key, _ in got], found, text[-1])
            self.assertNotIn("abc", str(got), "nothing else of a command line is kept")
        with self.assertRaises(cc.Unknown):
            cc.pile_up("ps: no answer")
        with self.assertRaises(cc.Unknown):
            cc.test_programs(json.dumps({"skipped": "no process list"}))
        import obligations
        self.answers(programs=("red", cc.pile_up("\n".join(old)), ""), disk=("red", [("space", "1% free")], ""))
        rows = [c.args[1] for c in obligations.store_add.call_args_list]
        self.assertEqual([(r["id"].startswith("check-programs-"), r["owner"]) for r in rows], [(True, "config")], "the disk waits for its second reading")
        self.assertIn("bin/item_sync.py runs 21 times", rows[0]["item"])
        obligations.store_add.reset_mock()
        self.answers(file_watcher=("red", [("restart", "restart due")], ""))
        self.assertEqual([c.args[1]["owner"] for c in obligations.store_add.call_args_list], ["config"], "at the first reading")

    def test_the_hourly_row_counts_piles_only_when_both_were_read(self):
        import contextlib
        import io
        import orchestrator_log
        def row(**states):
            checks = {n.replace("_", "-"): {"state": s, "found": f} for n, (s, f) in states.items()}
            with mock.patch.object(cc, "run", return_value={"checks": checks}), mock.patch.object(orchestrator_log, "signal") as told, contextlib.redirect_stdout(io.StringIO()):
                cc.main(["run", "--json"])
            return told.call_args.kwargs.get("piles")
        two = {"a": "x", "b": "y"}
        self.assertEqual(row(programs=("red", two), test_programs=("red", {"c": "z"}), disk=("red", two)), 3)
        self.assertEqual(row(programs=("ok", {}), test_programs=("ok", {}), disk=("red", two)), 0)
        self.assertIsNone(row(programs=("unknown", {}), test_programs=("ok", {})))

    def test_a_stuck_file_watcher_of_the_mac_says_that_a_restart_is_due(self):
        """28 Dec 2026: it took a whole core and 2.3 GB, for days, and nothing was changing on the disk."""
        def read(minute, used, mb=60):
            with mock.patch.dict(os.environ, AGENT_CHECKS_NOW=str(NOW + minute * 60)), mock.patch.object(cc.sys, "platform", "darwin"):
                return [t for _, t in cc.file_watcher(f"  900 0:01.00 /sbin/launchd\n{mb * 1024} {used} /System/Library/Support/fseventsd\n")]
        self.assertEqual(read(0, "2243:26.00"), [], "one reading says nothing about its speed")
        self.assertEqual(read(60, "2272:00.00"), [], "28 of 60 minutes")
        self.assertIn("restart due: fseventsd takes 100% of a core", read(120, "2332:00.00")[0])
        self.assertEqual(len(read(125, "2332:01.00")), 1, "a look five minutes later goes by the last long one")
        self.assertEqual(read(180, "0:20.00"), [], "it started anew")
        self.assertIn("2.3 GB of memory", read(240, "0:30.00", 2355)[0])
        self.assertEqual(read(2000, "0:40.00"), [])
        self.assertEqual(read(300, "1:00.00"), [], "the clock was set back")
        self.assertEqual(len(read(360, "61:00.00")), 1, "and it sees again an hour later")
        with mock.patch.object(cc.sys, "platform", "darwin"), self.assertRaises(cc.Unknown):
            cc.file_watcher("900 0:01.00 /sbin/launchd\n")
        with mock.patch.object(cc.sys, "platform", "linux"), self.assertRaises(cc.Skip):
            cc.file_watcher("")

    def test_it_can_start_these_commands_and_no_other(self):
        self.assertEqual({n: (c[1] or [None])[:2] for n, c in cc.CHECKS.items()}, {
            "quota-readings": [None],
            "parts": ["config_health.py", "open"], "stale-tasks": ["supervisor.py", "kpi"], "disk": [None], "programs": [None], "file-watcher": [None], "test-programs": ["session-reaper.py", "orphan-tests"],
            "timers": ["session-reaper.py", "timer-state"],
            "current": ["settings_split.py", "version"], "leftovers": ["obligations.py", "dropped"], "roles": [None], "starts": [None], "far": [None], "balance": [None], "agents": [None], "node": [None], "memories": [None], "night-run": ["nightly_learning.py", "status"],
            "outcomes": ["outcome_verification.py", "due"], "machines": ["machine_health.py", "status"],
            "landing": ["config_land_queue.py", "waiting"], "logins": ["login_ends.py", "list"], "database": ["config_db_setup.py", "check"], "refused": [None], "failed": [None], "keys": [None], "file-rows": [None]})
        self.assertEqual({tuple(c) for _, _, c, _ in cc.REPAIRS}, {("config_db_setup.py", "update"), ("settings_split.py", "activate"), ("nightly_learning.py", "again"), ("session-reaper.py", "orphan-tests"),
                                                                    ("config_health.py", "scan")})

    @unittest.skipUnless(sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").exists(), "needs macOS sandbox-exec")
    def test_the_real_commands_answer_with_every_other_write_forbidden(self):
        """A throwaway config folder has no records, so most answers are unknown. What counts: the run ends, and nothing was written."""
        home = self.tmp / "home"
        home.mkdir()
        rules = f'(version 1)(allow default)(deny file-write* (subpath "{home.resolve()}") (subpath "{HERE.parent}"))'
        env = dict(os.environ, HOME=str(home), AGENT_HOME=str(home / ".agents"), PYTHONDONTWRITEBYTECODE="1")
        env.pop("AGENT_CHECKS_NOW")
        done = subprocess.run(["/usr/bin/sandbox-exec", "-p", rules, sys.executable, str(HERE / "config_checks.py"), "run", "--json"],
                              capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-600:])
        self.assertEqual(set(json.loads(done.stdout)["checks"]), set(cc.CHECKS))
        self.assertEqual(list(home.iterdir()), [])


class Runs(Case):
    RED = ("red", [("a", "a is broken")], "")

    def test_a_thing_is_noted_when_it_comes_and_when_it_goes_and_not_between(self):
        for got in (self.RED, self.RED, ("ok", [], "")):
            self.answers(parts=got)
        self.assertEqual([(c["check"], c.get("new"), c.get("gone")) for c in self.changes()], [("parts", "a", None), ("parts", None, "a")])

    def test_an_unknown_answer_neither_clears_nor_adds_anything(self):
        self.answers(parts=self.RED)
        os.environ["AGENT_CHECKS_NOW"] = str(NOW + 7200)
        for _ in range(2):
            row = self.answers(parts=("unknown", [], "no answer"))["checks"]["parts"]
        self.assertEqual((row["state"], row["found"]["a"]["since"], row["read_at"]), ("unknown", NOW, NOW))
        self.assertEqual([c for c in self.changes() if "gone" in c], [])
        self.assertEqual(len([c for c in self.changes() if "unknown" in c]), 1, "said once, not every hour")

    def test_a_real_run_sends_the_notes_and_the_queue_and_a_test_run_does_not(self):
        """A worker on a server starts no pass of its own, so what it wrote stayed there until 28 Dec 2026."""
        import item_sync
        import record_sync
        with mock.patch.object(record_sync, "shared", return_value=["/a", "/b"]), mock.patch.object(record_sync, "poke") as record, mock.patch.object(item_sync, "poke") as sent, mock.patch.object(cc, "hand_over"), mock.patch.object(cc, "bring_in"), mock.patch.object(cc.subprocess, "Popen"):
            self.answers()
            sent.assert_not_called()
            os.environ.pop("AGENT_CHECKS_NOW")
            self.answers()
            sent.assert_called_once_with(hourly=True)
            self.assertEqual(record.call_args_list, [mock.call("/a"), mock.call("/b")])

    def test_a_slow_check_ends_as_unknown_and_the_others_still_count(self):
        def look(name):
            time.sleep(1.5 if name == "parts" else 0)
            return "ok", [], ""
        with mock.patch.object(cc, "look", look), mock.patch.object(cc, "ALL_S", 0.4):
            checks = cc.run()["checks"]
        self.assertEqual((checks["parts"]["state"], checks["disk"]["state"]), ("unknown", "ok"))

    def test_two_runs_never_overlap(self):
        (self.tmp / "state").mkdir()
        with (self.tmp / "state/lock").open("a") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            self.assertIsNone(self.answers())
        self.assertIsNotNone(self.answers())

    def test_records_of_the_home_machine_are_skipped_elsewhere_with_the_reason(self):
        with mock.patch.object(cc, "is_home", return_value=False):
            checks = self.answers()["checks"]
        self.assertEqual({n for n, r in checks.items() if r["state"] == "skip"}, {n for n, c in cc.CHECKS.items() if c[0] != "each"})
        self.assertTrue(all(r["why"] for r in checks.values() if r["state"] == "skip"))


    def test_a_server_reads_its_own_connections_without_a_turn(self):
        """29 Dec 2026: 897 writes waited on a server whose own folder has no database, and its check was skipped."""
        asked = []
        for has in (False, True):
            with mock.patch.object(cc, "is_home", return_value=False), mock.patch.object(cc, "connected", return_value=["acme"], create=True), \
                    mock.patch.object(cc, "has_database", return_value=has), \
                    mock.patch.object(cc, "ask_database", lambda verb, what, **v: asked.append(what) or (75, {})):
                checks = self.answers(database=("red", [("acme:wait", "acme: waits")], ""))["checks"]
            self.assertEqual(checks["database"]["state"], "red", has)
        self.assertFalse([w for w in asked if w.startswith("turn_")])

    def test_every_real_run_starts_the_drain_of_the_waiting_writes(self):
        import config_db
        with mock.patch.object(config_db, "poke") as drained, mock.patch("item_sync.poke"), mock.patch.object(cc, "hand_over"), \
                mock.patch.object(cc, "bring_in"), mock.patch.object(cc.subprocess, "Popen"):
            self.answers()
            drained.assert_not_called()
            os.environ.pop("AGENT_CHECKS_NOW")
            self.answers()
            drained.assert_called_once_with()


class Counts(Case):
    """What goes to the database, with its answers played here."""
    def run_with(self, got, fence=7, code=0):
        said = []

        def ask(verb, what, **values):
            said.append((what, values))
            return (0, {"rows": [fence]}) if what == "turn_take" else (code, {})
        with mock.patch.object(cc, "has_database", return_value=True), mock.patch.object(cc, "ask_database", ask):
            result = self.answers(**got)
        return result, said

    def test_a_count_goes_out_when_it_changes_and_once_a_day(self):
        kinds = lambda said: sorted(v["kpi"].split(".")[1] + v["value"] for w, v in said if w == "kpi_reading")  # noqa: E731
        first = kinds(self.run_with({"parts": Runs.RED, "disk": ("unknown", [], "x")})[1])
        self.assertIn("parts1", first)
        self.assertFalse([k for k in first if k.startswith("disk")], "an unknown count was sent")
        self.assertEqual(kinds(self.run_with({"parts": Runs.RED, "disk": ("unknown", [], "x")})[1]), [])
        self.assertEqual(kinds(self.run_with({"disk": ("unknown", [], "x")})[1]), ["parts0"])
        os.environ["AGENT_CHECKS_NOW"] = str(NOW + 90000)
        self.assertEqual(kinds(self.run_with({"disk": ("unknown", [], "x")})[1]), sorted(k.replace("parts1", "parts0") for k in first))

    def test_a_count_that_was_not_taken_is_sent_again(self):
        self.run_with({}, code=75)
        self.assertTrue([1 for w, _ in self.run_with({})[1] if w == "kpi_reading"])

    def test_a_database_that_stays_away_a_day_raises_one_finding(self):
        """A paused project was only "away": the home machine skipped the database check for days and nothing said so."""
        answer = [(75, {"ok": False, "away": "connection refused"})]

        def at(hours):
            with mock.patch.dict(os.environ, AGENT_CHECKS_NOW=str(NOW + hours * 3600)), mock.patch.object(cc, "has_database", return_value=True), \
                    mock.patch.object(cc, "connected", return_value=[]), mock.patch.object(cc, "ask_database", lambda *a, **k: answer[0]):
                return self.answers()["checks"]["database"]
        self.assertEqual([at(0)["state"], at(23)["state"]], ["skip", "skip"])
        late = at(25)
        self.assertEqual((late["state"], list(late["found"]), late["found"]["away"]["since"]), ("red", ["away"], NOW))
        self.assertIn("has not answered this machine since", late["found"]["away"]["text"])
        self.assertIn("connection refused", late["found"]["away"]["text"])
        self.assertEqual(at(26)["found"]["away"]["text"], late["found"]["away"]["text"], "one finding, not a new one each hour")
        kept, answer[0] = answer[0], (0, {"rows": [None]})  # it answers: another machine has the turn
        self.assertEqual(at(27)["state"], "skip")
        answer[0] = kept
        self.assertEqual(at(60)["state"], "skip", "the day is counted from the start anew")

    def test_only_the_machine_with_the_turn_checks_the_database(self):
        result, said = self.run_with({}, fence=None)
        self.assertEqual(result["checks"]["database"]["state"], "skip")
        self.assertNotIn("turn_end", [w for w, _ in said])
        result, said = self.run_with({"database": ("red", [("k", "t")], "")})
        self.assertEqual((said[-1][0], said[-1][1]["fence"], said[-1][1]["result"]), ("turn_end", "7", "database red 1"))


class Turns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        faults = load("config_schema_faults.test")
        cls.run_sql = staticmethod(faults.fresh(cls))
        cls.must = staticmethod(lambda sql, user="ann": faults.must(cls.run_sql, sql, user))
        faults.add_logins(cls.run_sql, [("ann", "config_agent", "worker"), ("bob", "config_agent", "worker")])

    def refused(self, sql, code, user="ann"):
        done = self.run_sql("\\set VERBOSITY sqlstate\n" + sql, "-At", user=user)
        self.assertIn(code, done.stderr, f"{user}: {sql}")

    def pass_by(self, change, name):
        """The time is over: the turn's own stamp moves back, so no test counts on how fast this machine asks."""
        self.must(f"update config.turn set {change} where name = '{name}'", "postgres")

    def test_machines_that_ask_at_the_same_moment_get_one_turn(self):
        for n in range(3):
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                got = list(pool.map(lambda i: self.must(f"select config.turn_take('same-{n}', 'm{i}')", "ann" if i % 2 else "bob"), range(8)))
            self.assertEqual(sorted(got), [""] * 7 + ["1"])

    def test_who_wakes_up_late_is_refused_everywhere(self):
        self.assertEqual(self.must("select config.turn_take('late', 'mac')"), "1")
        self.pass_by("lease_until = lease_until - interval '5 minutes'", "late")
        self.refused("select config.turn_end('late', 1, 'too late')", "CF001")   # nobody took over yet; still too late
        self.assertEqual(self.must("select config.turn_take('late', 'server')"), "2")  # the same login on another machine
        for call in ("turn_end('late', 1, 'old')", "turn_renew('late', 1)", "turn_end('late', 3, 'guess')"):
            self.refused(f"select config.{call}", "CF001")
        self.refused("select config.turn_end('late', 2, 'not mine')", "CF001", "bob")
        self.must("select config.turn_renew('late', 2), config.turn_end('late', 2, 'fine')")
        self.assertEqual(self.must("select result, holder is null from config.turn where name = 'late'"), "fine|t")

    def test_a_finished_turn_is_due_again_later_and_not_before(self):
        self.must("select config.turn_end('due', config.turn_take('due', 'mac'), 'done', '1 hour')")
        self.assertEqual(self.must("select config.turn_take('due', 'mac')"), "")
        self.pass_by("next_at = next_at - interval '1 hour'", "due")
        self.assertEqual(self.must("select config.turn_take('due', 'mac')"), "2")

    def test_nobody_writes_the_table_and_wrong_words_are_refused(self):
        for sql, code in (("update config.turn set fence = 0", "42501"), ("insert into config.turn (name) values ('x-y')", "42501"),
                          ("select config.hold_turn('late', 1)", "42501"), ("select config.turn_take('late', '')", "22023"),
                          ("select config.turn_take('late', 'mac', '2 days')", "22023"), ("select config.turn_end('late', 2, '')", "22023")):
            self.refused(sql, code)

    def test_the_program_and_the_real_functions_fit_together(self):
        """take_turn and turn_end as run() sends them, through config_db's own SQL."""
        import config_db as db

        def ask(verb, what, **values):
            return 0, {"rows": json.loads(self.must(db.sql_for(verb, what, values)))}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, AGENT_CHECKS_STATE=tmp, AGENT_CHECKS_NOW=str(time.time())), \
                mock.patch.object(cc, "is_home", return_value=True), mock.patch.object(cc, "has_database", return_value=True), \
                mock.patch.object(cc, "ask_database", ask), mock.patch.object(cc, "look", return_value=("ok", [], "")):
            self.assertEqual(cc.run()["checks"]["database"]["state"], "ok")
            again = cc.run()["checks"]["database"]
        self.assertEqual((again["state"], again["why"]), ("skip", "another machine has the turn, or did it this hour"))
        self.assertEqual(self.must(f"select fence, result, holder is null from config.turn where name = '{cc.TURN}'"), "1|database ok 0|t")
        self.assertEqual(self.must("select count(*), max(value) from config.kpi_reading where kpi like 'check.%'"), f"{len(cc.CHECKS)}|0")



class LateScan(Case):
    def test_a_machine_where_no_chat_starts_gets_its_scan_from_the_hourly_check(self):
        late = {"found": {"late": {"text": "the last scan of the parts is 48 h old", "since": NOW - 90000}}, "state": "red"}
        broken = {"found": {"a hook": {"text": "a hook: broken", "since": NOW - 90000}}, "state": "red"}
        for parts, want in ((late, [["config_health.py", "scan"]]), (broken, [])):
            with mock.patch.object(cc.subprocess, "run", return_value=mock.Mock(returncode=0)) as ran:
                (cc.state() / "repairs.json").unlink(missing_ok=True) if cc.state().exists() else cc.state().mkdir(parents=True)
                cc.repair({"parts": parts}, NOW)
            self.assertEqual([[Path(c.args[0][1]).name, *c.args[0][2:]] for c in ran.call_args_list if "open" not in c.args[0]], want)


class HandOver(Case):
    def test_what_stands_goes_into_the_one_queue_and_leaves_it_with_a_good_reading(self):
        import config_repair
        put, ended = [], []
        row = lambda text, since: {"text": text, "since": since}  # noqa: E731
        at = 2_000_000_000
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, CONFIG_REPAIR_STATE=tmp), \
                mock.patch.object(config_repair, "fault", side_effect=lambda key, text, there: put.append(key) or "id"), \
                mock.patch.object(config_repair, "gone", side_effect=lambda key, shown, seen, there: ended.append(key)):
            after = {"parts": {"state": "red", "found": {"hook a": row("broken", at - 9000), "hook b": row("just now", at)}},
                     "refused": {"state": "red", "found": {"chat": row("x", 0)}}, "keys": {"state": "unknown", "found": {"k": row("x", 0)}}}
            cc.hand_over(after, at)
            self.assertEqual((put, ended), (["parts-hook a"], []), "a fresh one, a chat's refusal and an unread check are no faults")
            cc.hand_over({"parts": {"state": "unknown", "found": {}}}, at)
            self.assertEqual(ended, [], "no reading is not a good reading")
            cc.hand_over({"parts": {"state": "ok", "found": {}}}, at)
            self.assertEqual(ended, ["parts-hook a"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
