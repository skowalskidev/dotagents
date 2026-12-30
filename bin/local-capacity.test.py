#!/usr/bin/env python3
"""Offline tests for the cooperative capacity lease."""

import contextlib
import datetime
import importlib.util
import io
import fcntl
import json
import multiprocessing
import os
import re
import signal
import shutil
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).with_name("local-capacity.py")
# Waits that only catch a hang scale with host load: AGENT_TEST_TIME_SCALE, which the contract suite sets per child
# from its load-scaled timeout (hooks/config-contract.test.py run()), else 1. A child that starts in 2 s idle
# missed an 8 s wait at load 37 on 8 CPUs and refused a landing (2026-12-13). No assertion here is about speed,
# so a longer wait never weakens one.
TIME_SCALE = max(1.0, float(os.environ.get("AGENT_TEST_TIME_SCALE") or 1))


def wait_s(seconds: float) -> float:
    return seconds * TIME_SCALE
os.environ["AGENT_HEAVY_HOLD_FILE"] = os.path.join(tempfile.mkdtemp(), "heavy-hold.json")  # never this machine's hold
# Every test reads the conservative profile unless it pins one: no registry, so never this box's own `dedicated`
# (a run on a dedicated machine would otherwise waive the CPU lines the tests below check).
os.environ["AGENT_MACHINE_REGISTRY"] = os.path.join(tempfile.mkdtemp(), "no-machines.json")
spec = importlib.util.spec_from_file_location("local_capacity", SCRIPT)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
SIM = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
SIM2 = "11111111-2222-3333-4444-555555555555"


# Executed child interpreters do not inherit setUpModule mocks. Give both lifecycle fixtures one
# coherent available host sample, so live CPU history or swap paging cannot defer their temp leases.
CHILD_HOST_SAMPLE = "h=mock.patch.object(g,'sample_host',return_value=(90,0,8,None)); h.start(); m=mock.patch.object(g.host_platform,'memory_capacity',return_value={}); m.start(); c=mock.patch.object(g,'load_counts_io',return_value=False); c.start(); "


REAL_BACKGROUND_CPU_PERCENT = gate.background_cpu_percent  # setUpModule stubs it; its own test uses this


DOCKER_JSON_LINES = gate.docker_json_lines  # the real one: setUpModule puts a stand-in in its place


def setUpModule():
    # These offline fixtures own temporary leases, not the enclosing test runner's real lease.
    samples = tempfile.mkdtemp()  # child processes the tests spawn keep their CPU history away from the host's
    unittest.addModuleCleanup(lambda: shutil.rmtree(samples, ignore_errors=True))
    environment = mock.patch.dict(os.environ, dict({
        key: value for key, value in os.environ.items() if not key.startswith("LOCAL_CAPACITY_")
    }, AGENT_CPU_SAMPLES=os.path.join(samples, "cpu.json"), LOCAL_CAPACITY_OFFLINE="1",
       HERDR_WAITS_DIR=os.path.join(samples, "waits"),
       AGENT_ORCHESTRATOR_LOG=os.path.join(samples, "orchestrator-log.jsonl")), clear=True)
    environment.start()
    unittest.addModuleCleanup(environment.stop)
    # Offline: the host's real swap paging never decides a fixture test (a thrashing test host would defer it).
    # ...and recorded CPU history never carries one test's idle into the next (the smoothing has its own test).
    smoothing = mock.patch.object(gate.host_platform, "smoothed_idle", side_effect=lambda idle, now=None: idle)
    smoothing.start()
    unittest.addModuleCleanup(smoothing.stop)
    # In-process samples default to the Linux load rule on any test host; MacLoadTests patch macOS in explicitly.
    linux = mock.patch.object(gate, "load_counts_io", return_value=False)
    linux.start()
    unittest.addModuleCleanup(linux.stop)
    paging = mock.patch.object(gate.host_platform, "swap_pages", return_value=None)
    paging.start()
    unittest.addModuleCleanup(paging.stop)
    memory = mock.patch.object(gate.host_platform, "memory_capacity", return_value={})
    memory.start()
    unittest.addModuleCleanup(memory.stop)
    reports = mock.patch.object(gate, "KILL_REPORTS", Path(samples, "no-kill-reports"))
    reports.start()
    unittest.addModuleCleanup(reports.stop)
    # These fixtures stand in for simctl themselves, so a Linux machine judges the simulator rules too.
    has = gate.host_platform.has
    simulator = mock.patch.object(gate.host_platform, "has", side_effect=lambda cap: has(cap) or (
        cap == "ios-simulator" and "AGENT_HOST_PLATFORM_FIXTURE" not in os.environ))
    simulator.start()
    unittest.addModuleCleanup(simulator.stop)
    # Offline: no test reaches the host's Docker, its session park or its real stack leases. A test that needs
    # docker patches docker_json_lines itself (StackTests). Without this, a deferral test's reclaim path ran
    # the real idle sweep and stopped a live session's leased stack (2026-12-02).
    for name, value in (("docker_json_lines", mock.Mock(side_effect=FileNotFoundError("offline test: no docker"))),
                        ("PARK", Path("/nonexistent/offline-test/session_park.py")),
                        ("machine_stack_leases", mock.Mock(return_value={})),
                        ("background_cpu_percent", mock.Mock(return_value=0.0))):
        offline = mock.patch.object(gate, name, value)
        offline.start()
        unittest.addModuleCleanup(offline.stop)


def competing(root, queue, event, owner):
    with mock.patch.object(gate, "observe_booted", return_value=[]), \
         mock.patch.object(gate, "cpu_idle_percent", return_value=90):
        event.wait()
        for _ in range(200):
            try:
                queue.put(("ok", gate.acquire(Path(root), owner, os.getpid(), None)))
            except gate.Busy as exc:
                if "being checked by another session" in str(exc):
                    time.sleep(0.01)  # state-lock contention is a retry; only a full ceiling is the answer
                    continue
                queue.put(("busy", ""))
            return


def hold_lock(root, ready, done):
    gate.secure_root(Path(root))
    fd = gate.secure_open(Path(root) / "lock")
    fcntl.flock(fd, fcntl.LOCK_EX)
    ready.set()
    done.wait(10)
    os.close(fd)


def on_a_mac():
    """The macOS reader of cpu_idle_percent, on any test machine (its iostat is mocked)."""
    return mock.patch.object(gate, "PROC_STAT", Path("/nonexistent/proc-stat"))


class PlatformProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "capacity"
        self.platform = self.base / "platform.json"
        self.platform.write_text(json.dumps({"os": "linux", "capabilities": {"ios-simulator": False}}))
        environment = mock.patch.dict(os.environ, {
            "AGENT_HOST_PLATFORM_FIXTURE": str(self.platform),
            "LOCAL_CAPACITY_LEGACY_SLOT_DIR": str(self.base / "legacy"),
        })
        environment.start()
        self.addCleanup(environment.stop)
        fixture = mock.patch.object(gate, "SIMCTL_FIXTURE", None)
        fixture.start()
        self.addCleanup(fixture.stop)

    def test_linux_web_admission_never_runs_simctl(self):
        with mock.patch.object(gate, "pid_start", return_value="fixture-start"), \
                mock.patch.object(gate.subprocess, "run", side_effect=AssertionError("unexpected subprocess")) as run:
            token = gate._acquire(self.root, "linux-web", os.getpid(), None, sample=(90, 0, 8, None))
            self.assertEqual(gate.read_state(self.root)["token"], token)
            self.assertEqual(gate.observe_booted(), [])
            gate.release(self.root, token)
        run.assert_not_called()
        self.assertIsNone(gate.read_state(self.root))

    def test_linux_native_admission_names_mac_handoff_without_a_probe(self):
        with mock.patch.object(gate.subprocess, "run", side_effect=AssertionError("unexpected subprocess")) as run:
            with self.assertRaisesRegex(gate.GateError, "not available on this host.*Mac host"):
                gate._acquire(self.root, "linux-native", os.getpid(), SIM, sample=(90, 0, 8, None))
            with self.assertRaisesRegex(gate.GateError, "Mac host"):
                gate.claim_sim(self.root, SIM, "linux-native")
        run.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_capable_mac_still_reads_simctl_and_fails_closed_on_error(self):
        self.platform.write_text(json.dumps({"os": "macos", "capabilities": {"ios-simulator": True}}))
        result = subprocess.CompletedProcess([], 0, json.dumps({"devices": {"iOS": [
            {"udid": SIM, "state": "Booted"}]}}))
        with mock.patch.object(gate.subprocess, "run", return_value=result) as run:
            self.assertEqual(gate.observe_booted(), [SIM])
        self.assertEqual(run.call_args.args[0], ["/usr/bin/xcrun", "simctl", "list", "devices", "--json"])
        with mock.patch.object(gate.subprocess, "run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(gate.ProbeFailed, "simulator probe failed"):
                gate.observe_booted()


class GateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "capacity"
        self.probe = mock.patch.object(gate, "observe_booted", return_value=[])
        self.probe.start()
        self.addCleanup(self.probe.stop)
        self.pressure = mock.patch.object(gate, "simulator_pressure", return_value=(0, 8))
        self.pressure.start()
        self.addCleanup(self.pressure.stop)
        self.idle = mock.patch.object(gate, "cpu_idle_percent", return_value=90)
        self.idle.start()
        self.addCleanup(self.idle.stop)
        sessions = mock.patch.object(gate, "live_session_cwds", return_value=["/w/alpha", "/w/beta"])
        sessions.start()
        self.addCleanup(sessions.stop)

    def test_competing_processes_get_exactly_the_ceiling(self):
        ctx = multiprocessing.get_context("fork")
        queue, event = ctx.Queue(), ctx.Event()
        children = [ctx.Process(target=competing, args=(str(self.root), queue, event, "competitor%d" % number))
                    for number in range(gate.HEAVY_SLOTS + 1)]
        for child in children:
            child.start()
        event.set()
        answers = [queue.get(timeout=wait_s(10)) for _ in children]
        for child in children:
            child.join(10)
            self.assertEqual(child.exitcode, 0)
        self.assertEqual(sorted(item[0] for item in answers), ["busy"] + ["ok"] * gate.HEAVY_SLOTS)
        admitted = {value for kind, value in answers if kind == "ok"}
        self.assertEqual({gate.read_state(self.root, slot=name)["token"] for name in gate.SLOTS}, admitted)

    def test_busy_lock_returns_without_waiting_for_holder(self):
        ctx = multiprocessing.get_context("fork")
        ready, done = ctx.Event(), ctx.Event()
        child = ctx.Process(target=hold_lock, args=(str(self.root), ready, done))
        child.start()
        self.assertTrue(ready.wait(5))
        start = time.monotonic()
        with self.assertRaises(gate.Busy):
            gate.acquire(self.root, "mine", os.getpid(), None)
        self.assertLess(time.monotonic() - start, 1)
        done.set()
        child.join(5)
        self.assertEqual(child.exitcode, 0)

    def test_wrong_token_and_orphan_never_auto_clear(self):
        token = gate.acquire(self.root, "my session", os.getpid(), None)
        with self.assertRaises(gate.GateError):
            gate.release(self.root, "0" * 64)
        lease = gate.read_state(self.root)
        lease["pid"] = 999999
        gate.write_state(self.root, lease)
        self.assertIn("orphan", gate.holder_text(self.root, lease))
        other = gate.acquire(self.root, "another", os.getpid(), None)
        filler = gate.acquire(self.root, "filler", os.getpid(), None)
        with self.assertRaises(gate.Busy) as refused:
            gate.acquire(self.root, "fourth", os.getpid(), None)
        self.assertIn("orphan", str(refused.exception))
        gate.release(self.root, filler)
        gate.release(self.root, other)
        gate.release(self.root, token)

    def test_a_start_time_reads_the_same_in_every_zone_and_language(self):
        seen = set()
        for zone, language in (("Asia/Bangkok", "de_DE.UTF-8"), ("America/New_York", "C"), ("UTC", "en_US.UTF-8")):
            with mock.patch.dict(os.environ, TZ=zone, LC_ALL=language):
                seen.add(gate.pid_start(os.getpid()))
        self.assertEqual(len(seen), 1, seen)
        mine = seen.pop()
        self.assertTrue(gate.same_start(os.getpid(), mine))
        self.assertFalse(gate.same_start(os.getpid(), "UTC Sat Dec  5 22:00:12 2026"))
        env = {**os.environ, "LC_ALL": "C"}
        old = subprocess.run(["/bin/ps", "-p", str(os.getpid()), "-o", "lstart="], capture_output=True, text=True, env=env).stdout.strip()
        self.assertTrue(gate.same_start(os.getpid(), old), "a lease from before this change keeps its live owner")
        self.assertFalse(gate.same_start(os.getpid(), "Sat Dec  5 22:00:12 2026"))
        with mock.patch.object(gate, "pid_start", return_value=None):
            self.assertIsNone(gate.same_start(1, mine), "a process that cannot be read is unknown, not reused")

    def test_an_unread_memory_level_on_a_mac_is_not_room(self):
        for memory, want in (({}, "memory is unread"), ({"memory_pressure_level": 4}, "critical"), ({"memory_pressure_level": 1}, None)):
            with mock.patch.object(gate, "load_counts_io", return_value=True), mock.patch.object(gate, "memory_now", return_value=memory):
                said = gate.background_hold(self.root, sample=(90, 0, 8, None))[0]
            self.assertIn(want, said) if want else self.assertIsNone(said)

    def test_pid_reuse_is_visible(self):
        gate.acquire(self.root, "mine", os.getpid(), None)
        lease = gate.read_state(self.root)
        lease["pid_start"] = "old process start"
        gate.write_state(self.root, lease)
        self.assertIn("PID reused", gate.holder_text(self.root, lease))
        gate.acquire(self.root, "other", os.getpid(), None)
        gate.acquire(self.root, "filler", os.getpid(), None)
        with self.assertRaises(gate.Busy) as refused:
            gate.acquire(self.root, "fourth", os.getpid(), None)
        self.assertIn("PID reused", str(refused.exception))

    def test_foreign_booted_simulator_and_probe_failure_block(self):
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy):
                gate.acquire(self.root, "mine", os.getpid(), SIM)
        with mock.patch.object(gate, "observe_booted", side_effect=gate.GateError("probe failed")):
            with self.assertRaises(gate.GateError):
                gate.acquire(self.root, "mine", os.getpid(), None)
        self.assertIsNone(gate.read_state(self.root))

    def test_load_preflight_blocks_every_heavy_command(self):
        with mock.patch.object(gate, "simulator_pressure", return_value=(17, 8)), \
             mock.patch.object(gate, "cpu_idle_percent", return_value=30):
            with self.assertRaises(gate.Busy):
                gate.acquire(self.root, "build", os.getpid(), None)
        self.assertIsNone(gate.read_state(self.root))

    def test_a_machine_with_up_to_four_cores_runs_one_heavy_step(self):
        # 24 Dec 2026: two to three at once per machine, 126 ran and 2 were put off; load went to 600 on the Mac
        calm = {"psi_memory_some10": 0.0, "mem_available_gib": 5.0, "ram_gib": 7.3}
        for dedicated in (True, False):
            with self.subTest(dedicated=dedicated), \
                    mock.patch.object(gate, "dedicated_profile", return_value=(dedicated, calm)), \
                    mock.patch.object(gate, "simulator_pressure", return_value=(0, 4)):
                first = gate.acquire(self.root, "alpha", os.getpid(), None)
                with self.assertRaisesRegex(gate.Busy, "1 of 1 heavy steps .*up to 4 cores.*alpha"):
                    gate.acquire(self.root, "beta", os.getpid(), None)
                gate.release(self.root, first)
                gate.release(self.root, gate.acquire(self.root, "beta", os.getpid(), None))

    def test_a_bigger_dedicated_box_keeps_its_ram_cap(self):
        # 2026-12-11: three heavy suites on a 7 GiB box OOM-killed npm ci; the cap is fixed before memory grows
        calm = (True, {"psi_memory_some10": 0.0, "mem_available_gib": 5.0, "ram_gib": 7.3})
        with mock.patch.object(gate, "dedicated_profile", return_value=calm):
            first = gate.acquire(self.root, "alpha", os.getpid(), None)
            gate.acquire(self.root, "beta", os.getpid(), None)
            with self.assertRaisesRegex(gate.Busy, "2 of 2 heavy steps"):
                gate.acquire(self.root, "gamma", os.getpid(), None)
            gate.release(self.root, first)
            gate.acquire(self.root, "gamma", os.getpid(), None)

    def test_three_owners_are_admitted_and_a_fourth_is_refused_naming_all(self):
        first = gate.acquire(self.root, "alpha", os.getpid(), None)
        second = gate.acquire(self.root, "beta", os.getpid(), None)
        third = gate.acquire(self.root, "gamma", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root)["token"], first)
        self.assertEqual(gate.read_state(self.root, slot=gate.SECOND_SLOT)["token"], second)
        self.assertEqual(gate.read_state(self.root, slot=gate.THIRD_SLOT)["token"], third)
        with self.assertRaises(gate.Busy) as refused:
            gate.acquire(self.root, "delta", os.getpid(), None)
        for name in ("alpha", "beta", "gamma"):
            self.assertIn("holder=" + name, str(refused.exception))
        self.assertIn("all %d heavy slots busy" % gate.HEAVY_SLOTS, str(refused.exception))
        gate.release(self.root, first)
        fourth = gate.acquire(self.root, "delta", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root)["token"], fourth)
        for token in (second, third, fourth):
            gate.release(self.root, token)

    def test_ceiling_is_the_named_constant_and_matches_the_slot_files(self):
        self.assertEqual(gate.HEAVY_SLOTS, 3)
        self.assertEqual(len(gate.SLOTS), gate.HEAVY_SLOTS)

    def test_nested_run_is_refused_without_a_retryable_exit(self):
        """A child of a leased run retrying for its owner's lease would wait out its whole budget."""
        self.root.mkdir(mode=0o700, exist_ok=True)
        for action in (["run", "--owner", "alpha", "--wait-min", "0", "--", "true"],
                       ["acquire", "--owner", "alpha", "--pid", str(os.getpid())]):
            with mock.patch.dict(os.environ, LOCAL_CAPACITY_RUN_ROOT=str(self.root)):
                with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                    code = gate.main(["--root", str(self.root), *action])
            self.assertEqual(code, 1, action)
            self.assertIn("nested lease refused", err.getvalue())
            self.assertIn("stage", err.getvalue())
        self.assertIsNone(gate.read_state(self.root))

    def test_a_run_on_another_capacity_root_is_not_nested(self):
        other = self.root.parent / "other-root"
        with mock.patch.dict(os.environ, LOCAL_CAPACITY_RUN_ROOT=str(other)):
            gate.refuse_nested_lease(self.root)

    def test_one_owner_holds_at_most_one_lease(self):
        gate.acquire(self.root, "alpha", os.getpid(), None)
        with self.assertRaises(gate.Busy) as refused:
            gate.acquire(self.root, "alpha", os.getpid(), None)
        self.assertIn("one owner holds at most one lease", str(refused.exception))
        self.assertIn("stage", str(refused.exception))
        self.assertIsNone(gate.read_state(self.root, slot=gate.SECOND_SLOT))

    def test_load_guard_defers_the_second_admission_too(self):
        gate.acquire(self.root, "alpha", os.getpid(), None)
        with mock.patch.object(gate, "simulator_pressure", return_value=(17, 8)), \
             mock.patch.object(gate, "cpu_idle_percent", return_value=30):
            with self.assertRaises(gate.Busy) as refused:
                gate.acquire(self.root, "beta", os.getpid(), None)
        self.assertIn("1-minute load 17.0 exceeds 1.5 x 8 logical cores", str(refused.exception))
        self.assertIsNone(gate.read_state(self.root, slot=gate.SECOND_SLOT))

    def test_a_lease_already_in_the_second_file_still_counts_with_no_migration(self):
        gate.acquire(self.root, "alpha", os.getpid(), None)
        lease = gate.read_state(self.root)
        gate.write_state(self.root, lease, gate.SECOND_SLOT)
        gate.write_state(self.root, None)
        self.assertEqual((self.root / "priority-lease.json").read_text().count(lease["token"]), 1)
        beta = gate.acquire(self.root, "beta", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root)["token"], beta)
        gamma = gate.acquire(self.root, "gamma", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root, slot=gate.THIRD_SLOT)["token"], gamma)
        with self.assertRaises(gate.Busy):
            gate.acquire(self.root, "delta", os.getpid(), None)

    def test_each_simulator_is_owned_by_one_lease(self):
        gate.acquire(self.root, "alpha", os.getpid(), SIM)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy):
                gate.acquire(self.root, "beta", os.getpid(), SIM)
            with self.assertRaisesRegex(gate.Busy, "a simulator run has this machine to itself .*alpha"):
                gate.acquire(self.root, "beta", os.getpid(), None)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM, "99999999-2222-3333-4444-555555555555"]):
            with self.assertRaises(gate.Busy):
                gate.acquire(self.root, "gamma", os.getpid(), None)

    def test_a_simulator_waits_for_other_work_and_a_linux_load(self):
        token = gate.acquire(self.root, "suite", os.getpid(), None)
        with self.assertRaisesRegex(gate.Busy, "other heavy work runs here .*suite.*native_reach.py") as behind:
            gate.acquire(self.root, "walk", os.getpid(), SIM)
        self.assertEqual(behind.exception.wait_kind, 'slot')
        gate.release(self.root, token)
        with self.assertRaisesRegex(gate.Busy, "1-minute load 13.0 exceeds 1.5 x 8"):
            gate.acquire(self.root, "walk", os.getpid(), SIM, sample=(90, 13, 8, None))  # Linux load is runnable work
        gate.acquire(self.root, "walk", os.getpid(), SIM)  # the control: a calm machine takes it

    def test_his_named_priority_starts_beside_other_work(self):
        self.assertIsNone(gate.simulator_waits(1, 8, []))
        gate.acquire(self.root, "suite", os.getpid(), None)
        with mock.patch.object(gate, "priority_scope", return_value=True), \
                mock.patch.object(gate, "read_priority", return_value={"owner": "walk", "workspaces": []}), \
                mock.patch.object(gate, "priority_binding", return_value=None):
            gate.acquire(self.root, "walk", os.getpid(), SIM)

    def test_simulator_cap_is_one_named_constant(self):
        self.assertEqual(gate.MAX_BOOTED_SIMULATORS, 1)

    def test_second_simulator_refused_while_one_is_booted_naming_the_holder(self):
        gate.acquire(self.root, "alpha", os.getpid(), SIM)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy) as refused:
                gate.acquire(self.root, "beta", os.getpid(), SIM2)
            with self.assertRaises(gate.Busy):
                gate.claim_sim(self.root, SIM2, "beta")
        self.assertIn("holder=alpha", str(refused.exception))
        self.assertIn("1 of 1 machine-wide simulator", str(refused.exception))
        self.assertIsNone(gate.read_state(self.root, slot=gate.SECOND_SLOT))
        self.assertEqual(gate.read_claims(self.root), {})

    def test_an_unleased_booted_simulator_is_named_and_stops_no_other_step(self):
        said = io.StringIO()
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]), contextlib.redirect_stderr(said):
            gate.release(self.root, gate.acquire(self.root, "beta", os.getpid(), None))
        self.assertIn(SIM, said.getvalue())
        self.assertEqual(said.getvalue().count("\n"), 1, said.getvalue())

    def test_unleased_booted_simulator_blocks_a_new_simulator(self):
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy) as refused:
                gate.acquire(self.root, "beta", os.getpid(), SIM2)
        self.assertIn("booted with no claim or lease", str(refused.exception))

    def test_a_claim_holds_the_cap_even_for_its_own_owner(self):
        gate.claim_sim(self.root, SIM, "alpha")
        for owner in ("alpha", "beta"):
            with self.assertRaises(gate.Busy) as refused:
                gate.acquire(self.root, owner, os.getpid(), SIM2)
            self.assertIn("claimed by alpha", str(refused.exception))
        with self.assertRaises(gate.Busy):
            gate.claim_sim(self.root, SIM2, "beta")
        with self.assertRaises(gate.Busy):  # the owner kept its first device on purpose
            gate.claim_sim(self.root, SIM2, "alpha", keep_previous=True)
        token = gate.acquire(self.root, "alpha", os.getpid(), SIM)
        gate.release(self.root, token)
        gate.release_sim(self.root, SIM, "alpha")
        gate.claim_sim(self.root, SIM2, "beta")

    def test_an_owner_claiming_its_next_simulator_hands_off_the_previous_one(self):
        """One runtime at a time per owner: claiming SIM2 shuts down and unclaims the owner's unleased SIM;
        a leased one, or another owner's, is never touched."""
        with mock.patch.object(gate, "probe_devices", return_value={SIM: "Booted"}), \
             mock.patch.object(gate, "shutdown_owned") as shut:
            gate.claim_sim(self.root, SIM, "alpha")
            gate.claim_sim(self.root, SIM2, "alpha")
            shut.assert_called_once_with(SIM)
        self.assertEqual(gate.read_claims(self.root), {SIM2: "alpha"})
        gate.release_sim(self.root, SIM2, "alpha")
        gate.claim_sim(self.root, SIM, "alpha")
        token = gate.acquire(self.root, "alpha", os.getpid(), SIM)
        with mock.patch.object(gate, "shutdown_owned") as shut, self.assertRaises(gate.Busy):
            gate.claim_sim(self.root, SIM2, "alpha")  # SIM is leased, so it stays and the cap refuses
        shut.assert_not_called()
        gate.release(self.root, token)

    def test_memory_pressure_defers_live_admission_but_not_offline_fixtures(self):
        with mock.patch.object(gate.host_platform, "memory_capacity", return_value={"memory_pressure_level": 4}) as memory:
            with self.assertRaisesRegex(gate.Busy, "memory pressure"):
                gate.acquire(self.root, "build", os.getpid(), None)
            self.assertIn("memory pressure", gate.host_reading(priority_allowance=True)[1])
            fixture = self.root.parent / "pressure.json"
            fixture.write_text('{"load":0,"cores":8}')
            memory.reset_mock()
            with mock.patch.object(gate, "PRESSURE_FIXTURE", fixture):
                token = gate.acquire(self.root, "build", os.getpid(), None)
                self.assertIsNone(gate.host_reading()[1])
            gate.release(self.root, token)
            memory.assert_not_called()

    def test_status_reports_memory_and_the_allocator_verdict(self):
        # 2026-12-16: 24 GiB Mac, kernel pressure normal, 54% free, 6.5 GiB available, stale swap 9.6/11 GiB (88%).
        today = {"ram_gib": 24, "mem_available_gib": 6.5, "swap_total_gib": 11.0, "swap_free_gib": 1.4,
                 "memory_pressure_level": 1}
        line = gate.memory_status_line(today)
        self.assertEqual(line, "memory: pressure normal, available 6.5 GiB, swap 9.6/11.0 GiB: GO")
        warn = gate.memory_status_line(dict(today, memory_pressure_level=2))
        self.assertEqual(warn, "memory: pressure warn, available 6.5 GiB, swap 9.6/11.0 GiB: GO")
        for level in (1, 2):  # a Mac that states its level: little memory is a line of ours and refuses nothing
            line = gate.memory_status_line(dict(today, memory_pressure_level=level, mem_available_gib=1.5))
            self.assertTrue(line.endswith(": GO"), line)
        self.assertIn("pressure critical", gate.memory_status_line(dict(today, memory_pressure_level=4)))
        low = gate.memory_status_line(dict(today, memory_pressure_level=None, mem_available_gib=1.5))
        self.assertIn("DEFER heavy work (available RAM 1.5 GiB under 4)", low)
        linux = {"psi_memory_some10": 30.0, "mem_available_gib": 6, "swap_total_gib": 0, "swap_free_gib": 0}
        self.assertTrue(gate.memory_status_line(linux).startswith("memory: pressure PSI some 30%"))
        with mock.patch.object(gate.host_platform, "memory_capacity", return_value=today), \
                mock.patch.object(gate, "sample_host", return_value=(90, 1, 4, 0)), \
                mock.patch.object(gate, "dedicated_profile", return_value=(False, None)):
            self.assertIsNone(gate.host_reading()[1])

    def test_full_swap_and_low_available_ram_share_the_allocator_guard(self):
        memory = {"ram_gib": 16, "mem_available_gib": 8, "swap_total_gib": 8, "swap_free_gib": 33 / 1024}
        self.assertIsNone(gate.host_reading(sample=(90, 1, 4, 0), profile=(True, memory))[1])
        with mock.patch.object(gate, "sample_host", return_value=(90, 1, 4, 0)), \
                mock.patch.object(gate, "dedicated_profile", return_value=(False, None)), \
                mock.patch.object(gate.host_platform, "memory_capacity", return_value=memory), \
                mock.patch.object(gate.Path, "exists", return_value=True):
            self.assertIsNone(gate.host_reading()[1])
            memory.update(mem_available_gib=0.1)
            self.assertIn("available RAM", gate.host_reading()[1])

    def test_a_dedicated_box_runs_flat_out_and_defers_on_memory(self):
        # asus 2026-12-11: 4 cores at 0.7% idle, load 5.8, PSI memory 0, 5 GiB of 7.1 available
        saturated = (0.7, 5.8, 4, 0.0)
        calm = {"psi_memory_some10": 0.0, "mem_available_gib": 5.0, "ram_gib": 7.1}
        before = gate.host_reading(sample=saturated, profile=(False, None))
        self.assertTrue(before[0].startswith("DEFER"))
        self.assertIn("CPU idle", before[1])
        line, reason = gate.host_reading(sample=saturated, profile=(True, calm))
        self.assertTrue(line.startswith("GO dedicated"), line)
        self.assertIsNone(reason)
        self.assertIn("memory stall", gate.host_reading(sample=saturated, profile=(True, dict(calm, psi_memory_some10=30.0)))[1])
        self.assertIn("available RAM 0.5 GiB under 1", gate.host_reading(sample=saturated, profile=(True, dict(calm, mem_available_gib=0.5)))[1])
        self.assertIn("memory thrash", gate.host_reading(sample=(0.7, 5.8, 4, 20.0), profile=(True, calm))[1])
        self.assertEqual(gate.dedicated_profile(), (False, None))  # no registry entry: conservative

    def test_a_linux_heavy_job_runs_in_its_own_memory_scope(self):
        # 2026-12-11: three suites on asus (7.1 GiB, 2 heavy slots) OOM-killed npm ci; each job gets its own cgroup
        with mock.patch.object(gate, "SCOPE_PROBE", True):
            wrapped = gate.memory_scope(["npm", "ci"], ram_gib=7.1, cap=2)
        self.assertEqual(wrapped[:5], ["systemd-run", "--user", "--scope", "-q", "--collect"])
        self.assertIn("MemoryMax=3686M", wrapped)    # 7.1 - 1.0 reserve - 2.5 for the other job
        self.assertIn("MemoryHigh=3174M", wrapped)   # 85% of it (3.1 GiB): throttle first, kill last
        self.assertIn("MemorySwapMax=1024M", wrapped)
        self.assertEqual(wrapped[-3:], ["--", "npm", "ci"])
        with mock.patch.object(gate, "SCOPE_PROBE", False):  # macOS, or no user manager: unchanged
            self.assertEqual(gate.memory_scope(["npm", "ci"], ram_gib=7.1, cap=2), ["npm", "ci"])

    def test_a_dedicated_small_box_caps_heavy_leases_by_ram(self):
        # 2026-12-11: asus (4 cores, 7.3 GB) OOM-killed npm ci with three heavy suites at once
        with mock.patch.object(gate, "dedicated_profile", return_value=(True, {"ram_gib": 7.3})), \
                mock.patch.object(gate.os, "cpu_count", return_value=4):
            cap, why = gate.dedicated_heavy_cap()
        self.assertEqual(cap, 2)
        self.assertIn("4 cores", why)
        with mock.patch.object(gate, "dedicated_profile", return_value=(False, None)):
            self.assertIsNone(gate.dedicated_heavy_cap())

    def test_swap_paging_defers_a_heavy_lease_until_it_clears(self):
        # measured 2026-12-03: a thrashing Mac paged 7-17 MiB/s with CPU idle still 5-20%
        line, reason = gate.host_reading(sample=(60, 1, 8, 10.0))
        self.assertTrue(line.startswith("DEFER"))
        self.assertIn("swap paging 10.0 MiB/s", reason)
        self.assertIsNone(gate.host_reading(sample=(60, 1, 8, 0.0))[1])
        # a priority waives CPU contention, never memory thrash (2026-12-03: load 768, paging 14.7 MiB/s)
        self.assertIn("1-minute load", gate.host_reading(priority_allowance=True, sample=(0, 768, 8, 14.7))[1])
        self.assertIn("1-minute load", gate.host_reading(priority_allowance=True, sample=(0, 768, 8, 0.0))[1])
        samples = iter([(60, 1, 8, 10.0), (60, 1, 8, 0.2)])
        with mock.patch.object(gate, "sample_host", side_effect=lambda: next(samples)), \
             mock.patch.object(gate, "RETRY_SECONDS", 0.05):
            self.assertEqual(gate.run_command(self.root, "build", None, [sys.executable, "-c", "pass"],
                                              wait_seconds=5), 0)
        self.assertIsNone(gate.read_state(self.root))
        result = [json.loads(line) for line in (self.root / "telemetry.jsonl").read_text().splitlines()][-1]
        self.assertGreaterEqual(result["refused_seconds"], 0.05)

    def test_waiting_behind_another_run_is_no_refusal_by_the_machine(self):
        tries = iter([gate.Busy("heavy slot busy: other; keep editing"), 0])
        def attempt(root, owner, simulator, command, max_seconds, metrics, *rest):
            got = next(tries)
            if got:
                raise got
            metrics["start"] = time.monotonic()
            metrics["wait"] = metrics["start"] - metrics["requested"]
            return 0
        with mock.patch.object(gate, "_run_command", side_effect=attempt), mock.patch.object(gate, "RETRY_SECONDS", 0.05), \
             mock.patch.object(gate, "sample_host", return_value=(60, 1, 8, 0.0)):
            self.assertEqual(gate.run_command(self.root, "build", None, ["true"], wait_seconds=5), 0)
        result = [json.loads(line) for line in (self.root / "telemetry.jsonl").read_text().splitlines()][-1]
        self.assertGreaterEqual(result["wait_seconds"], 0.05)
        self.assertEqual(result["refused_seconds"], 0)

    def test_one_result_splits_wait_without_more_probes_or_attempt_rows(self):
        clock = [100.0]
        blockers = []
        for kind in ('host', 'slot', 'own', 'other'):
            busy = gate.Busy('fixture is held')
            busy.wait_kind = kind
            blockers.append(busy)
        attempts = [0]
        def sample():
            clock[0] += 1
            return (90, 0, 8, None)
        def run(root, owner, simulator, command, maximum, metrics, *args):
            attempts[0] += 1
            clock[0] += .25
            if blockers:
                raise blockers.pop(0)
            metrics['start'] = clock[0]
            metrics['wait'] = clock[0] - metrics['requested']
            return 0
        with mock.patch.object(gate.time, 'monotonic', side_effect=lambda: clock[0]), \
             mock.patch.object(gate.time, 'sleep', side_effect=lambda n: clock.__setitem__(0, clock[0]+n)), \
             mock.patch.object(gate, 'sample_host', side_effect=sample) as probe, \
             mock.patch.object(gate, '_run_command', side_effect=run), \
             mock.patch.object(gate, 'run_estimate', return_value={'place': 0}) as estimate:
            self.assertEqual(gate.run_command(self.root, 'first', None, ['unused']), 0)
        rows = [json.loads(line) for line in (self.root/'telemetry.jsonl').read_text().splitlines()]
        self.assertEqual(len(rows), 1, 'the existing result row is the only telemetry write')
        self.assertEqual(probe.call_count, attempts[0], 'one existing host probe per attempt')
        estimate.assert_called_once()
        split = rows[0]['wait_breakdown']
        self.assertEqual(split, dict(attempts=5, sampling_seconds=5.0, host_seconds=10.0,
                                    slot_seconds=10.0, own_step_seconds=10.0, other_seconds=10.0,
                                    startup_seconds=1.25))
        self.assertEqual(rows[0]['wait_seconds'], 46.25)
        self.assertEqual(rows[0]['refused_seconds'], 0, 'the existing host-refusal field keeps its original rule')

    def test_held_slot_and_own_step_keep_the_existing_lease_format(self):
        with mock.patch.object(gate, 'simulator_pressure', return_value=(0, 4)):
            first = gate.acquire(self.root, 'earlier', os.getpid(), None)
            with self.assertRaises(gate.Busy) as own:
                gate.acquire(self.root, 'earlier', os.getpid(), None)
            self.assertEqual(own.exception.wait_kind, 'own')
            with self.assertRaises(gate.Busy) as held:
                gate.acquire(self.root, 'first', os.getpid(), None)
            self.assertEqual(held.exception.wait_kind, 'slot')
            gate.release(self.root, first)

    def test_a_new_lease_carries_only_the_fields_every_older_copy_accepts(self):
        token = gate.acquire(self.root, 'writer', os.getpid(), None)
        self.assertEqual(set(json.loads((self.root/gate.LEASE_SLOT).read_text())),
                         {'owner', 'pid', 'pid_start', 'simulator', 'token', 'created', 'child', 'stages'})
        hold, _ = gate.read_hold(self.root, token)
        self.assertEqual(set(hold), {'pid_ns', 'held'})
        gate.release(self.root, token)

    def test_a_pressure_defer_reclaims_an_abandoned_stack_once(self):
        samples = iter([(60, 1, 8, 10.0), (60, 1, 8, 10.0), (60, 1, 8, 0.0)])
        with mock.patch.object(gate, "sample_host", side_effect=lambda: next(samples)), \
             mock.patch.object(gate, "RETRY_SECONDS", 0.05), \
             mock.patch.object(gate, "stack_sweep", return_value=["stopped idle stack done (/w/done)"]) as sweep:
            self.assertEqual(gate.run_command(self.root, "build", None, [sys.executable, "-c", "pass"],
                                              wait_seconds=5), 0)
        sweep.assert_called_once()
        self.assertTrue(sweep.call_args.args[0])  # apply=True: the done session's stack is stopped

    def test_a_deferral_in_tests_reaches_no_host_docker_or_park(self):
        samples = iter([(60, 1, 8, 10.0), (60, 1, 8, 0.0)])
        with mock.patch.object(gate, "sample_host", side_effect=lambda: next(samples)), \
             mock.patch.object(gate, "RETRY_SECONDS", 0.05), \
             mock.patch.object(gate.subprocess, "run", wraps=gate.subprocess.run) as run:
            self.assertEqual(gate.run_command(self.root, "build", None, [sys.executable, "-c", "pass"],
                                              wait_seconds=5), 0)
        self.assertFalse([c for c in run.call_args_list if "session_park" in " ".join(map(str, c.args[0]))])
        self.assertTrue(all(c.args and c.args[0] and c.args[0][0] != "docker" for c in run.call_args_list))

    def test_no_test_or_child_engine_ever_invokes_the_docker_cli(self):
        """Every capacity test runs offline: the engine, in-process or a child started with --root, never
        execs `docker`, and never stops a real stack (LOCAL_CAPACITY_OFFLINE is inherited by children)."""
        shim = Path(self.tmp.name) / "bin"
        shim.mkdir()
        log = Path(self.tmp.name) / "docker.log"
        (shim / "docker").write_text("#!/bin/sh\necho \"$*\" >> %s\n" % log)
        (shim / "docker").chmod(0o755)
        env = dict(os.environ, PATH="%s:%s" % (shim, os.environ.get("PATH", "")))
        engine = Path(__file__).with_name("local-capacity.py")
        for action in (["stack-sweep", "--apply"], ["status"], ["watchdog"]):
            subprocess.run([sys.executable, str(engine), "--root", str(self.root), *action], env=env,
                           capture_output=True, text=True, timeout=60, check=False)
        with mock.patch.dict(os.environ, {"PATH": env["PATH"]}):
            self.assertEqual(gate.stack_sweep(True), [])
            self.assertRaises(gate.GateError, gate.stop_stack, "acme-real-1")
        self.assertFalse(log.exists(), log.read_text() if log.exists() else "")
        with mock.patch.dict(os.environ, {"LOCAL_CAPACITY_OFFLINE": ""}), \
             mock.patch.object(gate, "MACHINE_ROOT", False):
            self.assertIn("--root", gate.stop_refusal())

    def test_background_qos_cpu_counts_as_available_on_macos(self):
        ps = mock.Mock(returncode=0, stdout="  4 170.0\n 31  50.0\n  4  10.0\n 46 100.0\n")
        with mock.patch.object(gate, "capacity_probe", return_value=ps), \
             mock.patch.object(gate.sys, "platform", "darwin"):
            self.assertAlmostEqual(REAL_BACKGROUND_CPU_PERCENT(8), 22.5)
        with mock.patch.object(gate, "capacity_probe", side_effect=OSError("no ps")), \
             mock.patch.object(gate.sys, "platform", "darwin"):
            self.assertEqual(REAL_BACKGROUND_CPU_PERCENT(8), 0.0)
        with mock.patch.object(gate.sys, "platform", "linux"):
            self.assertEqual(REAL_BACKGROUND_CPU_PERCENT(8), 0.0)
        # Reclaimable CPU helps below the backlog ceiling. Above it, new work still waits.
        self.assertIsNone(gate.host_reading(sample=(15 + 22.5, 12.0, 8, None))[1])
        self.assertIn('1-minute load 15.0 exceeds', gate.host_reading(sample=(15 + 22.5, 15.0, 8, None))[1])

    def test_a_memory_defer_runs_the_session_park_once_and_a_cpu_defer_does_not(self):
        with mock.patch.object(gate, "stack_sweep", return_value=[]), \
             mock.patch.object(gate, "PARK", Path(__file__).resolve()), \
             mock.patch.object(gate, "read_stack_leases", return_value={}), \
             mock.patch.object(gate, "sandboxed", return_value=False), \
             mock.patch.object(gate.subprocess, "run", return_value=mock.Mock(stdout="parked t9 (x)\n")) as run:
            self.assertEqual(gate.reclaim_under_pressure(self.root, memory=True), ["parked t9 (x)"])
            self.assertEqual(run.call_args.args[0][-1], "auto")
            run.reset_mock()
            self.assertEqual(gate.reclaim_under_pressure(self.root, memory=False), [])
            run.assert_not_called()

    def test_swap_paging_is_read_over_the_same_interval_as_cpu_idle(self):
        reads = iter([(1000, 16384), (1640, 16384)])
        with mock.patch.object(gate.host_platform, "swap_pages", side_effect=lambda: next(reads)), \
             mock.patch.object(gate, "simulator_pressure", return_value=(1, 8)), \
             mock.patch.object(gate.time, "monotonic", side_effect=[0.0, 2.0]):
            idle, load, cores, swap = gate.sample_host()
        self.assertEqual((idle, swap), (90, 5.0))  # 640 pages x 16 KiB over 2 s

    @on_a_mac()
    def test_cpu_idle_is_read_from_the_second_iostat_sample(self):
        self.idle.stop()
        try:
            output = "      cpu\n us sy id\n  2  1 97\n 70 20 10\n"
            with mock.patch.object(gate.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=output)) as probe:
                self.assertEqual(gate.cpu_idle_percent(), 10.0)
            self.assertEqual(probe.call_args.args[0], ["/usr/sbin/iostat", "-d", "-C", "-n", "0", "-c", "2", "-w", "1"])
            with mock.patch.object(gate.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="cpu\nus sy id\n2 1 97")):
                with self.assertRaises(gate.GateError):
                    gate.cpu_idle_percent()
        finally:
            self.idle.start()

    def test_choked_cpu_defers_acquire_and_claim_with_the_reading(self):
        with mock.patch.object(gate, "cpu_idle_percent", return_value=12):
            for call in (lambda: gate.acquire(self.root, "build", os.getpid(), None),
                         lambda: gate.claim_sim(self.root, SIM, "build")):
                with self.assertRaises(gate.Busy) as refused:
                    call()
                self.assertIn("CPU idle 12% is below 20%", str(refused.exception))
        self.assertIsNone(gate.read_state(self.root))
        self.assertEqual(gate.read_claims(self.root), {})

    def test_admission_samples_cpu_and_load_once_even_when_deferred(self):
        for idle in (90, 2):
            with self.subTest(idle=idle), \
                 mock.patch.object(gate, "cpu_idle_percent", return_value=idle) as cpu, \
                 mock.patch.object(gate, "simulator_pressure", return_value=(0, 8)) as load:
                if idle == 90:
                    gate.release(self.root, gate.acquire(self.root, "sample", os.getpid(), None))
                else:
                    with self.assertRaises(gate.Busy):
                        gate.acquire(self.root, "sample", os.getpid(), None)
                cpu.assert_called_once_with()
                load.assert_called_once_with()

    @on_a_mac()
    def test_cpu_probe_failure_classifies_without_exposing_output(self):
        self.idle.stop()
        try:
            cases = ((subprocess.TimeoutExpired("iostat", 5, output="private-output"), "timed out after 5 seconds"),
                     (OSError("private-path"), "iostat unavailable"),
                     (mock.Mock(returncode=3, stdout="private-output"), "iostat exited 3"),
                     (mock.Mock(returncode=0, stdout="private-output"), "header or two-sample output changed"),
                     (mock.Mock(returncode=0, stdout="cpu\nus sy id\n2 1 97\n0 0 101"), "invalid CPU sample"))
            for result, reason in cases:
                kwargs = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
                with self.subTest(reason=reason), mock.patch.object(gate.subprocess, "run", **kwargs):
                    with self.assertRaises(gate.ProbeFailed) as failed:
                        gate.cpu_idle_percent()
                    self.assertIn(reason, str(failed.exception))
                    self.assertNotIn("private-", str(failed.exception))
        finally:
            self.idle.start()

    @on_a_mac()
    def test_cpu_probe_requires_two_valid_rows_and_exact_cpu_header(self):
        self.idle.stop()
        try:
            outputs = ("cpu\nus sy id\n2 1 97", "cpu\nus id sy\n2 1 97\n70 20 10",
                       "disk0 cpu\nKB/t tps MB/s us sy id\n0 0 0 2 1 97\n0 0 0 70 20 10",
                       "cpu\nus sy id\n2 1 97\n70 nan 10", "cpu\nus sy id\n2 1 97\n70 20 50",
                       "cpu\nus sy id\n2 1 97\n70 20 -10", "cpu\nus sy id\n2 1 97\n70 20",
                       "cpu\nus sy id\n2 1 97\n70 20 10\n0 0 100")
            for output in outputs:
                with mock.patch.object(gate.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=output)):
                    with self.assertRaises(gate.ProbeFailed):
                        gate.cpu_idle_percent()
        finally:
            self.idle.start()

    def test_load_guard_is_one_and_a_half_per_core(self):
        self.assertEqual(gate.LOAD_PER_CORE, 1.5)
        with mock.patch.object(gate, "cpu_idle_percent", return_value=30):
            with mock.patch.object(gate, "simulator_pressure", return_value=(12, 8)):
                gate.release(self.root, gate.acquire(self.root, "at-limit", os.getpid(), None))
            with mock.patch.object(gate, "simulator_pressure", return_value=(12.5, 8)):
                with self.assertRaises(gate.Busy):
                    gate.acquire(self.root, "over", os.getpid(), None)

    def test_overloaded_host_defers_with_or_without_measured_idle(self):
        for idle in (10, 30, 57):
            with mock.patch.object(gate, "simulator_pressure", return_value=(200, 8)), \
                 mock.patch.object(gate, "cpu_idle_percent", return_value=idle):
                self.assertIn("1-minute load 200.0 exceeds", gate.host_reading()[1])
                with self.assertRaises(gate.Busy):
                    gate.acquire(self.root, "saturated", os.getpid(), None)
        self.assertIsNone(gate.read_state(self.root))

    def test_explicit_migration_preserves_old_live_receipt(self):
        token = gate.acquire(self.root, "mine", os.getpid(), None)
        old = gate.read_state(self.root)
        del old["stages"]
        gate.write_state(self.root, old)
        with self.assertRaises(gate.GateError):
            gate.read_state(self.root)
        self.assertIn("migrated", gate.migrate(self.root))
        migrated = gate.read_state(self.root)
        self.assertEqual(migrated["token"], token)
        self.assertEqual(migrated["pid_start"], old["pid_start"])
        self.assertEqual(migrated["stages"], [])

    @mock.patch.object(gate, "pid_start", return_value="offline-claim-owner")
    def test_completed_simulator_run_drops_its_claim_on_success_and_failure(self, _identity):
        for exit_code in (0, 7):
            with self.subTest(exit_code=exit_code):
                gate.secure_root(self.root)
                gate.write_claims(self.root, {SIM: "mine"})
                with mock.patch.object(gate, "shutdown_owned") as shutdown:
                    code = gate.run_command(self.root, "mine", SIM,
                                            [sys.executable, "-c", "raise SystemExit(%d)" % exit_code])
                self.assertEqual(code, exit_code)
                shutdown.assert_called_once_with(SIM)
                self.assertIsNone(gate.read_state(self.root))
                self.assertEqual(gate.read_claims(self.root), {})

    @mock.patch.object(gate, "pid_start", return_value="offline-claim-owner")
    def test_release_drops_only_the_exact_owned_simulator_claim(self, _identity):
        token = gate.acquire(self.root, "mine", os.getpid(), SIM)
        gate.write_claims(self.root, {SIM: "mine", SIM2: "someone-else"})
        gate.release(self.root, token)
        self.assertEqual(gate.read_claims(self.root), {SIM2: "someone-else"})

    @mock.patch.object(gate, "pid_start", return_value="offline-claim-owner")
    def test_release_keeps_claims_when_owned_simulator_is_still_booted(self, _identity):
        token = gate.acquire(self.root, "mine", os.getpid(), SIM)
        gate.write_claims(self.root, {SIM: "mine"})
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy):
                gate.release(self.root, token)
        self.assertEqual(gate.read_claims(self.root), {SIM: "mine"})
        self.assertEqual(gate.read_state(self.root)["token"], token)

    @mock.patch.object(gate, "pid_start", return_value="offline-claim-owner")
    def test_release_does_not_drop_a_changed_claim_owner(self, _identity):
        token = gate.acquire(self.root, "mine", os.getpid(), SIM)
        gate.write_claims(self.root, {SIM: "someone-else"})
        gate.release(self.root, token)
        self.assertEqual(gate.read_claims(self.root), {SIM: "someone-else"})

    def test_release_needs_shutdown(self):
        token = gate.acquire(self.root, "mine", os.getpid(), SIM)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy):
                gate.release(self.root, token)
        self.assertEqual(gate.read_state(self.root)["token"], token)
        gate.release(self.root, token)
        self.assertIsNone(gate.read_state(self.root))

    def test_metadata_contains_no_command_or_environment(self):
        token = gate.acquire(self.root, "mine", os.getpid(), None)
        data = (self.root / "lease.json").read_text()
        self.assertIn(token, data)
        self.assertEqual(set(json.loads(data)), {"owner", "pid", "pid_start", "simulator", "token", "created", "child", "stages"})
        self.assertNotIn("PATH", data)
        self.assertNotIn("argv", data)

    def test_corrupt_state_and_symlink_fail_closed(self):
        gate.secure_root(self.root)
        (self.root / "lease.json").write_text("{broken")
        with self.assertRaises(gate.GateError):
            gate.acquire(self.root, "mine", os.getpid(), None)
        (self.root / "lease.json").unlink()
        (self.root / "lease.json").symlink_to(self.root / "target")
        with self.assertRaises(gate.GateError):
            gate.acquire(self.root, "mine", os.getpid(), None)

    def test_symlinked_parent_and_dotdot_root_fail_closed(self):
        target = Path(self.tmp.name).resolve() / "real"
        target.mkdir()
        link = Path(self.tmp.name).resolve() / "linked"
        link.symlink_to(target, target_is_directory=True)
        with self.assertRaises(gate.GateError):
            gate.secure_root(link / "capacity")
        with self.assertRaises(gate.GateError):
            gate.secure_root(target / ".." / "capacity")

    def test_bad_metadata_types_fail_closed(self):
        gate.acquire(self.root, "mine", os.getpid(), None)
        for key, bad in (("owner", 42), ("pid", True), ("simulator", 1),
                         ("token", 3), ("created", True), ("child", {"pid": True})):
            lease = gate.read_state(self.root)
            original = lease[key]
            lease[key] = bad
            gate.write_state(self.root, lease)
            with self.assertRaises(gate.GateError):
                gate.read_state(self.root)
            lease[key] = original
            gate.write_state(self.root, lease)

    def test_run_success_and_failure_clear_only_when_safe(self):
        self.assertEqual(gate.run_command(self.root, "mine", None, [sys.executable, "-c", "pass"]), 0)
        self.assertIsNone(gate.read_state(self.root))
        self.assertEqual(gate.run_command(self.root, "mine", None, [sys.executable, "-c", "raise SystemExit(7)"]), 7)
        self.assertIsNone(gate.read_state(self.root))

    def test_run_retains_lease_on_simulator_or_child_group(self):
        with mock.patch.object(gate, "observe_booted", side_effect=[[], [SIM]]), \
             mock.patch.object(gate, "shutdown_owned", side_effect=gate.GateError("still active")):
            self.assertEqual(gate.run_command(self.root, "mine", SIM, [sys.executable, "-c", "pass"]), gate.BUSY)
        self.assertIsNotNone(gate.read_state(self.root))

    def test_stage_has_its_own_deadline_inside_run(self):
        code = gate.run_command(self.root, "mine", None,
                                [sys.executable, str(SCRIPT), "stage", "--timeout-seconds", "0.2", "--", "sleep", "5"])
        self.assertEqual(code, gate.TIMEOUT)
        self.assertIsNone(gate.read_state(self.root))

    def test_whole_run_timeout_with_stage_cleans_or_retains_stage_receipt(self):
        code = gate.run_command(self.root, "mine", None,
                                [sys.executable, str(SCRIPT), "stage", "--timeout-seconds", "30", "--", "sleep", "30"],
                                max_seconds=0.6)
        self.assertIn(code, (gate.TIMEOUT, gate.BUSY))
        lease = gate.read_state(self.root)
        if lease is not None:
            for stage in lease["stages"]:
                if gate.group_alive(stage["pgid"]):
                    with self.assertRaises(gate.Busy):
                        gate.release(self.root, lease["token"])

    def stage_fixture(self):
        gate.acquire(self.root, "mine", os.getpid(), None)
        for patch in (mock.patch.dict(os.environ, {"LOCAL_CAPACITY_RUN_ROOT": str(self.root)}),
                      mock.patch.object(gate, "owns_group", return_value=True)):
            patch.start()
            self.addCleanup(patch.stop)
        marker = Path(self.tmp.name) / "stage-runs"
        return marker, [sys.executable, "-c", "open(%r, 'a').write('once\\n')" % str(marker)]

    def test_stage_retries_each_metadata_boundary_without_relaunch(self):
        marker, command = self.stage_fixture()
        original = gate.locked
        for boundary in (1, 2, 3):  # lookup, registration, completion
            calls = [0]
            @contextlib.contextmanager
            def locked(root):
                calls[0] += 1
                if calls[0] == boundary:
                    raise gate.StateLockBusy("contended")
                with original(root):
                    yield
            with mock.patch.object(gate, "locked", locked):
                self.assertEqual(gate.stage_command(self.root, 5, command), 0)
            self.assertEqual(gate.read_state(self.root)["stages"], [])
        self.assertEqual(marker.read_text(), "once\n" * 3)

    def test_stage_persistent_contention_is_bounded_before_payload(self):
        marker, command = self.stage_fixture()
        for seconds, expected, elapsed in ((60, gate.BUSY, 30), (0.5, gate.TIMEOUT, 0.5)):
            now = [0]
            with mock.patch.object(gate, "locked", side_effect=gate.StateLockBusy("contended")), \
                 mock.patch.object(gate.time, "monotonic", side_effect=lambda: now[0]), \
                 mock.patch.object(gate.time, "sleep", side_effect=lambda n: now.__setitem__(0, now[0] + n)), \
                 mock.patch.object(gate, "launch_granted") as launch:
                self.assertEqual(gate.stage_command(self.root, seconds, command), expected)
                launch.assert_not_called()
            self.assertEqual(now[0], elapsed)
        self.assertFalse(marker.exists())

    def test_stage_cancellation_during_lookup_or_registration_never_starts_payload(self):
        marker, command = self.stage_fixture()
        original = gate.locked
        for boundary in (1, 2):
            calls = [0]
            @contextlib.contextmanager
            def locked(root):
                calls[0] += 1
                if calls[0] >= boundary:
                    raise gate.StateLockBusy("contended")
                with original(root):
                    yield
            def cancel(_seconds):
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            with mock.patch.object(gate, "locked", locked), mock.patch.object(gate.time, "sleep", cancel):
                self.assertEqual(gate.stage_command(self.root, 5, command), 128 + signal.SIGTERM)
        self.assertFalse(marker.exists())
        self.assertEqual(gate.read_state(self.root)["stages"], [])

    def test_stage_retry_rejects_replaced_lease_before_grant(self):
        marker, command = self.stage_fixture()
        original = gate.record_stage
        replacement = gate.read_state(self.root)
        replacement["token"] = "f" * 64
        calls = []
        def record(root, pid, start, token):
            calls.append(token)
            if len(calls) == 1:
                gate.write_state(root, replacement)
                raise gate.StateLockBusy("contended")
            return original(root, pid, start, token)
        with mock.patch.object(gate, "record_stage", side_effect=record):
            self.assertEqual(gate.stage_command(self.root, 5, command), gate.BUSY)
        self.assertEqual(len(calls), 2)
        self.assertFalse(marker.exists())
        self.assertEqual(gate.read_state(self.root), replacement)

    def test_stage_persistent_registration_contention_never_grants_payload(self):
        marker, command = self.stage_fixture()
        with mock.patch.object(gate, "record_stage", side_effect=gate.StateLockBusy("contended")), \
             mock.patch.object(gate, "CLEANUP_WAIT_SECONDS", 0.05):
            self.assertEqual(gate.stage_command(self.root, 5, command), gate.BUSY)
        self.assertFalse(marker.exists())
        self.assertEqual(gate.read_state(self.root)["stages"], [])

    def test_stage_completion_contention_preserves_result_and_receipt(self):
        marker, command = self.stage_fixture()
        command[-1] += "; raise SystemExit(7)"
        with mock.patch.object(gate, "finish_stage", side_effect=gate.StateLockBusy("contended")), \
             mock.patch.object(gate, "CLEANUP_WAIT_SECONDS", 0.05):
            self.assertEqual(gate.stage_command(self.root, 5, command), 7)
        self.assertEqual(marker.read_text(), "once\n")
        stages = gate.read_state(self.root)["stages"]
        self.assertEqual(len(stages), 1)
        self.assertFalse(gate.group_alive(stages[0]["pgid"]))

    def test_stage_does_not_grant_after_registration_exhausts_deadline(self):
        marker, command = self.stage_fixture()
        original = gate.record_stage
        now = [0]
        def record(*args):
            stage = original(*args)
            now[0] = 6
            return stage
        with mock.patch.object(gate, "record_stage", side_effect=record), \
             mock.patch.object(gate.time, "monotonic", side_effect=lambda: now[0]):
            self.assertEqual(gate.stage_command(self.root, 5, command), gate.TIMEOUT)
        self.assertFalse(marker.exists())
        for stage in gate.read_state(self.root)["stages"]:
            self.assertFalse(gate.group_alive(stage["pgid"]))

    def test_stage_does_not_retry_ownership_or_resource_refusal(self):
        marker, command = self.stage_fixture()
        for refusal in (gate.GateError("owner changed"), gate.Busy("resource refused")):
            with mock.patch.object(gate, "record_stage", side_effect=refusal) as record:
                self.assertEqual(gate.stage_command(self.root, 5, command), gate.BUSY)
                record.assert_called_once()
        self.assertFalse(marker.exists())

    def test_stage_receipt_limit_rejects_before_writing(self):
        gate.acquire(self.root, "mine", os.getpid(), None, child_pending=True)
        lease = gate.read_state(self.root)
        pgid = os.getpgrp()
        lease["child"] = {"pid": pgid, "pgid": pgid, "pid_start": "known"}
        lease["stages"] = [{"pid": 1000 + index, "pgid": 1000 + index, "pid_start": "known"}
                           for index in range(64)]
        gate.write_state(self.root, lease)
        with self.assertRaises(gate.GateError):
            gate.record_stage(self.root, 2000, "known", lease["token"])
        self.assertEqual(gate.read_state(self.root), lease)

    def test_python_wrapper_preserves_bridge_or_fails_before_payload(self):
        # Exercise the real run -> Python -> stage boundary, with no live state or simctl.
        self.root.mkdir(mode=0o700)
        lock_path = Path(self.tmp.name).resolve() / "legacy.lock"
        (self.root / "bridge.json").write_text(json.dumps({"lockPaths": [str(lock_path)]}))
        sim_fixture = self.root / "booted.json"
        sim_fixture.write_text('{"devices":{}}')
        pressure_fixture = self.root / "pressure.json"
        pressure_fixture.write_text('{"load":0,"cores":8}')
        env = dict(os.environ, LOCAL_CAPACITY_SIMCTL_JSON=str(sim_fixture),
                   LOCAL_CAPACITY_PRESSURE_JSON=str(pressure_fixture))
        marker = self.root / "payload-ran"
        # This independent process opens the lock afresh; inherited bridge FDs cannot
        # turn its flock into a same-open-description success.
        competitor = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(75)
finally:
    os.close(fd)
"""
        payload = """
import subprocess, sys
from pathlib import Path
result = subprocess.run([sys.executable, '-c', sys.argv[1], sys.argv[2]],
                        capture_output=True, timeout=%s)
assert result.returncode == 75, result.stderr
Path(sys.argv[3]).write_text('competitor excluded')
""" % wait_s(5)
        wrapper = """
import os, subprocess, sys
fds = tuple(int(value) for value in
            os.environ.get('LOCAL_CAPACITY_LEGACY_FDS', '').split(',') if value)
assert fds and all(fd > 0 for fd in fds)
options = {'pass_fds': fds} if sys.argv[1] == 'preserve' else {}
result = subprocess.run(sys.argv[2:], env=os.environ.copy(), timeout=%s, **options)
sys.exit(result.returncode)
""" % wait_s(10)
        for mode in ("preserve", "omit"):
            with self.subTest(mode=mode):
                marker.unlink(missing_ok=True)
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "--root", str(self.root),
                     "run", "--owner", "wrapper-test", "--", sys.executable, "-c", wrapper,
                     mode, sys.executable, str(SCRIPT), "stage", "--timeout-seconds", str(wait_s(5)),
                     "--", sys.executable, "-c", payload, competitor, str(lock_path), str(marker)],
                    env=env, capture_output=True, text=True, timeout=wait_s(20))
                if mode == "preserve":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(marker.read_text(), "competitor excluded")
                else:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("stage legacy lock descriptors are unavailable", result.stderr)
                    self.assertFalse(marker.exists(), "stage executed after losing its bridge FDs")
                self.assertIsNone(gate.read_state(self.root))
                # Normal exit relinquishes the bridge as well as the capacity receipt.
                fd = os.open(lock_path, os.O_RDONLY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)

    def test_legacy_flock_survives_supervisor_death_while_child_runs(self):
        lock_path = Path(self.tmp.name).resolve() / "old.lock"
        self.root.mkdir()
        (self.root / "bridge.json").write_text(json.dumps({"lockPaths": [str(lock_path)]}))
        sim_fixture = self.root / "booted.json"
        sim_fixture.write_text('{"devices":{}}')
        pressure_fixture = self.root / "pressure.json"
        pressure_fixture.write_text('{"load":0,"cores":8}')
        env = dict(os.environ, LOCAL_CAPACITY_SIMCTL_JSON=str(sim_fixture),
                   LOCAL_CAPACITY_PRESSURE_JSON=str(pressure_fixture))
        runner = subprocess.Popen([sys.executable, str(SCRIPT), "--root", str(self.root),
                                   "run", "--owner", "runner", "--", "sleep", "30"],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        group = None
        try:
            deadline = time.monotonic() + wait_s(8)
            while time.monotonic() < deadline:
                lease = gate.read_state(self.root)
                if lease and lease["child"] and "pgid" in lease["child"]:
                    group = lease["child"]["pgid"]
                    break
                time.sleep(0.05)
            self.assertIsNotNone(group)
            runner.kill()
            runner.wait(timeout=wait_s(5))
            fd = os.open(lock_path, os.O_RDONLY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
        finally:
            if group is not None:
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if runner.poll() is None:
                runner.kill()
                runner.wait()
            runner.stderr.close()

    def test_manual_release_rejects_live_recorded_group(self):
        token = gate.acquire(self.root, "mine", os.getpid(), None, child_pending=True)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        try:
            gate.record_child(self.root, token, child.pid, gate.pid_start(child.pid))
            with self.assertRaises(gate.Busy):
                gate.release(self.root, token)
        finally:
            gate.terminate_group(child)
        gate.release(self.root, token)

    def test_simulator_cleanup_targets_exact_device_and_verifies_shutdown(self):
        states = [{SIM: "Booted", "11111111-2222-3333-4444-555555555555": "Booted"},
                  {SIM: "Shutdown", "11111111-2222-3333-4444-555555555555": "Booted"}]
        with mock.patch.object(gate, "probe_devices", side_effect=states), \
             mock.patch.object(gate.subprocess, "run", return_value=mock.Mock(returncode=0)) as called:
            gate.shutdown_owned(SIM)
        self.assertEqual(called.call_args.args[0], ["/usr/bin/xcrun", "simctl", "shutdown", SIM])
        self.assertEqual(called.call_count, 1)

    def test_simulator_cleanup_failure_retains_lease(self):
        with mock.patch.object(gate, "shutdown_owned", side_effect=gate.GateError("still Booting")):
            self.assertEqual(gate.run_command(self.root, "mine", SIM, [sys.executable, "-c", "pass"]), gate.BUSY)
        self.assertIsNotNone(gate.read_state(self.root))

    def test_successful_run_shuts_exact_simulator_before_release(self):
        with mock.patch.object(gate, "shutdown_owned") as shutdown:
            self.assertEqual(gate.run_command(self.root, "mine", SIM, [sys.executable, "-c", "pass"]), 0)
        shutdown.assert_called_once_with(SIM)
        self.assertIsNone(gate.read_state(self.root))

    def test_completed_payload_retries_only_release_lock_without_relaunch(self):
        original = gate.release
        calls = []
        marker = Path(self.tmp.name) / "runs"

        def release(root, token):
            calls.append(token)
            if len(calls) == 1:
                raise gate.StateLockBusy("contended")
            return original(root, token)

        with mock.patch.object(gate, "release", side_effect=release), \
             mock.patch.object(gate.time, "sleep"):
            code = gate.run_command(self.root, "mine", None,
                                    [sys.executable, "-c", "open(%r, 'a').write('once\\n')" % str(marker)])
        self.assertEqual(code, 0)
        self.assertEqual(marker.read_text(), "once\n")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertIsNone(gate.read_state(self.root))

    def test_a_group_that_ends_a_moment_later_is_not_called_running(self):
        real, seen = gate.group_alive, []

        def lingering(pgid):
            seen.append(pgid)
            return len(seen) < 3 or real(pgid)
        with mock.patch.object(gate, "group_alive", side_effect=lingering):
            self.assertEqual(gate.run_command(self.root, "mine", None, [sys.executable, "-c", "pass"]), 0)
        self.assertIsNone(gate.read_state(self.root))
        with mock.patch.object(gate, "group_alive", return_value=True), mock.patch.object(gate, "GROUP_EXIT_SECONDS", 0.2):
            self.assertEqual(gate.run_command(self.root, "mine", None, [sys.executable, "-c", "pass"]), gate.BUSY)
        self.assertIsNotNone(gate.read_state(self.root))

    def test_cleanup_contention_has_a_deadline_and_keeps_the_receipt(self):
        token = gate.acquire(self.root, "mine", os.getpid(), None)
        now = [0]
        with mock.patch.object(gate.time, "monotonic", side_effect=lambda: now[0]), \
             mock.patch.object(gate.time, "sleep", side_effect=lambda n: now.__setitem__(0, now[0] + n)), \
             mock.patch.object(gate, "release", side_effect=gate.StateLockBusy("contended")):
            with self.assertRaises(gate.StateLockBusy):
                gate.cleanup_run(self.root, token, None)
        self.assertEqual(now[0], gate.CLEANUP_WAIT_SECONDS)
        self.assertEqual(gate.read_state(self.root)["token"], token)

    def test_cleanup_retry_revalidates_replacement_token(self):
        token = gate.acquire(self.root, "mine", os.getpid(), None)
        replacement = gate.read_state(self.root)
        replacement["token"] = "f" * 64
        original = gate.release
        calls = []

        def release(root, candidate):
            calls.append(candidate)
            if len(calls) == 1:
                gate.write_state(root, replacement)
                raise gate.StateLockBusy("contended")
            return original(root, candidate)

        with mock.patch.object(gate, "release", side_effect=release), mock.patch.object(gate.time, "sleep"):
            with self.assertRaisesRegex(gate.GateError, "does not match"):
                gate.cleanup_run(self.root, token, None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(gate.read_state(self.root), replacement)

    def test_cleanup_does_not_retry_resource_or_identity_refusals(self):
        for refusal in (gate.Busy("group still alive"), gate.GateError("identity changed")):
            with mock.patch.object(gate, "release", side_effect=refusal) as release, \
                 mock.patch.object(gate.time, "sleep") as sleep:
                with self.assertRaises(type(refusal)):
                    gate.cleanup_run(self.root, "0" * 64, None)
                release.assert_called_once()
                sleep.assert_not_called()

    def test_status_asks_the_slow_programs_together_and_each_once(self):
        """26 Dec 2026: one after another they were 1.2 s of every session start, `docker ps` three times."""
        started, begun = [], threading.Barrier(4, timeout=5)

        def run(args, **_):
            started.append(tuple(args))
            begun.wait()  # passes only when all four run at the same time
            return mock.Mock(returncode=0, stdout='{"devices": {}}' if "simctl" in args else "1 0 0.0 00:01 x" if args[0] == "/bin/ps" else "")
        env = {k: v for k, v in os.environ.items() if k not in ("LOCAL_CAPACITY_OFFLINE", "LOCAL_CAPACITY_PROBE_SOCKET")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(gate.subprocess, "run", side_effect=run), \
             mock.patch.object(gate, "HOST_FIXTURE", None), mock.patch.object(gate, "SIMCTL_FIXTURE", None), \
             mock.patch.object(gate.host_platform, "has", return_value=True):
            try:
                gate.start_status_reads()
                self.assertEqual(gate.probe_devices(), {})
                self.assertEqual(gate.process_table(), [(1, 0, 0.0, 1, "x")])
                for _ in range(3):
                    self.assertEqual(DOCKER_JSON_LINES(["ps", "--format", "{{json .}}"]), "")
                self.assertEqual(len(started), 4)
                self.assertNotIn(gate.SIMCTL_LIST, gate.EARLY, "a second simulator read is a fresh one")
            finally:
                gate.EARLY.clear()

    def test_status_external_probes_do_not_hold_the_state_lock(self):
        gate.acquire(self.root, "mine", os.getpid(), None)
        checked = []

        def probe(label, result):
            def run(*args):
                with gate.locked(self.root):
                    checked.append(label)
                return result
            return run

        with mock.patch.object(gate, "observe_booted", side_effect=probe("simctl", [])), \
             mock.patch.object(gate, "holder_text", side_effect=probe("holder", "mine")), \
             mock.patch.object(gate, "process_table", side_effect=probe("processes", [])), \
             mock.patch.object(gate, "print_stacks", side_effect=probe("stacks", None)), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.main(["--root", str(self.root), "status"]), 0)
        self.assertEqual(checked, ["simctl", "holder", "processes", "stacks"])

    def test_stale_report_cannot_reclaim_a_replaced_live_owner(self):
        gate.secure_root(self.root)
        gate.write_claims(self.root, {SIM: "ended"})
        snapshot = gate.report_snapshot(self.root)
        gate.write_claims(self.root, {SIM: "current"})
        with mock.patch.object(gate, "owner_session_live", side_effect=lambda owner, workspace: owner == "current"), \
             mock.patch.object(gate, "shutdown_owned") as shutdown:
            self.assertIn("reclaim it", gate.reclaim_hint(self.root, snapshot["states"], SIM, snapshot))
            with self.assertRaisesRegex(gate.GateError, "current.*live session"):
                gate.reclaim_sim(self.root, SIM)
            shutdown.assert_not_called()
        self.assertEqual(gate.read_claims(self.root), {SIM: "current"})

    def test_running_child_group_defers_simulator_shutdown(self):
        with mock.patch.object(gate, "group_alive", return_value=True), \
             mock.patch.object(gate, "shutdown_owned") as shutdown:
            self.assertEqual(gate.run_command(self.root, "mine", SIM, [sys.executable, "-c", "pass"]), gate.BUSY)
        shutdown.assert_not_called()
        self.assertIsNotNone(gate.read_state(self.root))

    def test_reaped_child_never_authorizes_another_group_signal(self):
        child = mock.Mock(pid=43210, returncode=0)
        with mock.patch.object(gate.os, "killpg") as signal_group:
            gate.terminate_group(child)
        signal_group.assert_not_called()
        child.wait.assert_not_called()

    def test_ordinary_teardown_accepts_only_proven_zombie_only_eperm(self):
        child = mock.Mock(pid=43210, returncode=None)
        child.wait.side_effect = lambda **kwargs: setattr(child, "returncode", 0)
        with mock.patch.object(gate, "pid_start", return_value="child-start"), \
             mock.patch.object(gate.OwnedGroup, "child_identity", return_value=(43210, os.getpid(), 43210, ["child-start"], "Z")), \
             mock.patch.object(gate.OwnedGroup, "group_running", return_value=False), \
             mock.patch.object(gate.os, "killpg", side_effect=PermissionError("denied")) as signal_group:
            gate.terminate_group(child)
            gate.terminate_group(child)
        signal_group.assert_called_once_with(43210, signal.SIGTERM)
        child.wait.assert_called_once()

    def test_live_group_eperm_retains_evidence_and_never_retries_signal(self):
        child = mock.Mock(pid=43210, returncode=None)
        with mock.patch.object(gate, "pid_start", return_value="child-start"), \
             mock.patch.object(gate.OwnedGroup, "child_identity", return_value=(43210, os.getpid(), 43210, ["child-start"], "S")), \
             mock.patch.object(gate.OwnedGroup, "group_running", return_value=True), \
             mock.patch.object(gate.os, "killpg", side_effect=PermissionError("denied")) as signal_group:
            for _ in range(2):
                with self.assertRaises(gate.GateError):
                    gate.terminate_group(child)
        signal_group.assert_called_once_with(43210, signal.SIGTERM)
        child.wait.assert_not_called()

    def test_teardown_keeps_leader_unreaped_until_descendants_stop(self):
        child = mock.Mock(pid=43210, returncode=None)
        events, alive, now = [], [True], [0]

        def send(pid, sig):
            events.append(sig)
            if sig == signal.SIGKILL:
                alive[0] = False

        def reap(**kwargs):
            events.append("reap")
            child.returncode = 0

        child.wait.side_effect = reap
        with mock.patch.object(gate, "pid_start", return_value="child-start"), \
             mock.patch.object(gate.OwnedGroup, "child_identity", return_value=(43210, os.getpid(), 43210, ["child-start"], "Z")), \
             mock.patch.object(gate.OwnedGroup, "group_running", side_effect=lambda: alive[0]), \
             mock.patch.object(gate.time, "monotonic", side_effect=lambda: now[0]), \
             mock.patch.object(gate.time, "sleep", side_effect=lambda n: now.__setitem__(0, now[0] + n)), \
             mock.patch.object(gate.os, "killpg", side_effect=send):
            gate.terminate_group(child)
        self.assertEqual(events, [signal.SIGTERM, signal.SIGKILL, "reap"])

    def test_teardown_rejects_foreign_parent_or_changed_group_before_signalling(self):
        for parent, group in ((os.getpid() + 1, 43210), (os.getpid(), 999)):
            child = mock.Mock(pid=43210, returncode=None)
            with mock.patch.object(gate, "pid_start", return_value="child-start"), \
                 mock.patch.object(gate.OwnedGroup, "child_identity", return_value=(43210, parent, group, ["child-start"], "S")), \
                 mock.patch.object(gate.os, "killpg") as signal_group:
                with self.assertRaises(gate.GateError):
                    gate.terminate_group(child)
                signal_group.assert_not_called()

    def test_booting_device_blocks_release(self):
        token = gate.acquire(self.root, "mine", os.getpid(), SIM)
        self.probe.stop()
        try:
            with mock.patch.object(gate, "probe_devices", return_value={SIM: "Booting"}):
                with self.assertRaises(gate.Busy):
                    gate.release(self.root, token)
        finally:
            self.probe.start()

    def test_failed_receipt_never_grants_command_and_pending_needs_inspection(self):
        marker = Path(self.tmp.name) / "started"
        with mock.patch.object(gate, "record_child", side_effect=gate.GateError("receipt failed")):
            self.assertEqual(gate.run_command(self.root, "mine", None,
                             [sys.executable, "-c", "from pathlib import Path; Path(%r).touch()" % str(marker)]), gate.BUSY)
        self.assertFalse(marker.exists())
        lease = gate.read_state(self.root)
        self.assertEqual(lease["child"], {"state": "pending"})
        with self.assertRaises(gate.Busy):
            gate.release(self.root, lease["token"])
        with self.assertRaises(gate.Busy):
            gate.release(self.root, lease["token"], orphan_inspected=True)
        lease["pid"] = 999999
        gate.write_state(self.root, lease)
        gate.release(self.root, lease["token"], orphan_inspected=True)

    def test_parent_death_before_grant_cannot_start_command(self):
        marker = Path(self.tmp.name) / "started-after-death"
        code = ("import importlib.util,os,subprocess,sys; from pathlib import Path; from unittest import mock; "
                "sys.path.insert(0,str(Path(sys.argv[1]).parent)); s=importlib.util.spec_from_file_location('g',sys.argv[1]); "
                "g=importlib.util.module_from_spec(s); s.loader.exec_module(g); "
                "p=mock.patch.object(g,'observe_booted',return_value=[]); p.start(); "
                + CHILD_HOST_SAMPLE +
                "g.acquire(Path(sys.argv[2]),'crashed',os.getpid(),None,child_pending=True); "
                "r,w=os.pipe(); "
                "subprocess.Popen(['/bin/sh','-c',"
                "'IFS= read -r ready <&%d && [ \"$ready\" = go ] && exec \"$@\"'%r,"
                "'gate',sys.executable,'-c','from pathlib import Path; Path(sys.argv[1]).touch()',sys.argv[3]],"
                "pass_fds=(r,),start_new_session=True); os._exit(0)")
        parent = subprocess.run([sys.executable, "-c", code, str(SCRIPT), str(self.root), str(marker)],
                                capture_output=True, text=True, timeout=wait_s(5))
        self.assertEqual(parent.returncode, 0, parent.stderr)
        time.sleep(0.3)
        self.assertFalse(marker.exists())
        lease = gate.read_state(self.root)
        self.assertEqual(lease["child"], {"state": "pending"})
        gate.release(self.root, lease["token"], orphan_inspected=True)

    def test_real_run_signal_stops_group_before_releasing(self):
        code = ("import importlib.util,sys; from pathlib import Path; from unittest import mock; "
                "sys.path.insert(0,str(Path(sys.argv[1]).parent)); s=importlib.util.spec_from_file_location('g',sys.argv[1]); "
                "g=importlib.util.module_from_spec(s); s.loader.exec_module(g); "
                "p=mock.patch.object(g,'observe_booted',return_value=[]); p.start(); "
                + CHILD_HOST_SAMPLE +
                "sys.exit(g.run_command(Path(sys.argv[2]),'runner',None,"
                "[sys.executable,'-c','import time; time.sleep(30)']))")
        runner = subprocess.Popen([sys.executable, "-c", code, str(SCRIPT), str(self.root)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + wait_s(8)
            while time.monotonic() < deadline:
                if (self.root / "lease.json").exists():
                    try:
                        lease = gate.read_state(self.root)
                        if lease and lease["child"] and "pgid" in lease["child"]:
                            break
                    except gate.GateError:
                        pass
                time.sleep(0.03)
            else:
                self.fail("runner did not record child")
            runner.send_signal(signal.SIGINT)
            _, stderr = runner.communicate(timeout=wait_s(10))
            self.assertEqual(runner.returncode, 130, stderr)
            self.assertFalse(gate.group_alive(lease["child"]["pgid"]))
            current = gate.read_state(self.root)
            if current is not None:
                self.assertEqual(current["child"], lease["child"])
        finally:
            if runner.poll() is None:
                runner.kill()
                runner.wait()


class StartingThreadTests(unittest.TestCase):
    """Codex on Linux asks for a stop when the THREAD that started a command ends (github.com/openai/codex/issues/46702)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "capacity"
        self.log = Path(self.tmp.name) / "log.jsonl"
        for name, value in (("observe_booted", []), ("simulator_pressure", (0, 8)), ("cpu_idle_percent", 90)):
            patch = mock.patch.object(gate, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def runner(self, seconds):
        """The real run, started the way Codex starts a command."""
        code = ("import importlib.util,sys; from pathlib import Path; from unittest import mock; "
                "sys.path.insert(0,str(Path(sys.argv[1]).parent)); s=importlib.util.spec_from_file_location('g',sys.argv[1]); "
                "g=importlib.util.module_from_spec(s); s.loader.exec_module(g); "
                "p=mock.patch.object(g,'observe_booted',return_value=[]); p.start(); " + CHILD_HOST_SAMPLE +
                "sys.exit(g.run_command(Path(sys.argv[2]),'runner',None,[sys.executable,'-c','import time; time.sleep(%s)']))" % seconds)
        import ctypes
        libc = ctypes.CDLL(None)
        return subprocess.Popen([sys.executable, "-c", code, str(SCRIPT), str(self.root)], stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True, env=dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(self.log)),
                                preexec_fn=lambda: libc.prctl(gate.PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0))

    def recorded(self):
        deadline = time.monotonic() + wait_s(8)
        while time.monotonic() < deadline:
            try:
                lease = gate.read_state(self.root) if self.root.exists() else None
            except gate.GateError:
                lease = None
            if lease and lease["child"] and "pgid" in lease["child"]:
                return lease["child"]["pgid"]
            time.sleep(0.03)
        self.fail("runner did not record child")

    @unittest.skipUnless(sys.platform.startswith("linux"), "the kernel request exists on Linux only")
    def test_a_retired_thread_never_stops_a_job(self):
        started = []

        def start():
            started.append(self.runner(3))
            self.recorded()
        thread = threading.Thread(target=start)
        thread.start()
        thread.join()
        _, said = started[0].communicate(timeout=wait_s(20))
        self.assertEqual(started[0].returncode, 0, said)
        self.assertEqual([row["stopped"] for row in map(json.loads, self.log.read_text().splitlines())
                          if row["t"] == "thread-safe-run"], [0])

    def test_a_dead_starter_ends_the_job_and_the_wait(self):
        job = [sys.executable, "-c", "import time; time.sleep(30)"]
        with mock.patch.object(gate, "outlive_starting_thread", return_value=-1), mock.patch.object(gate, "_run_command") as ran:
            self.assertEqual(gate.run_command(self.root, "mine", None, job), 143)
            ran.assert_not_called()
        # Gone only once the job runs: its lease names the child.
        def gone(_starter):
            lease = gate.read_state(self.root) if (self.root / "lease.json").exists() else None
            return bool(lease and lease["child"] and "pgid" in lease["child"])
        with mock.patch.object(gate, "outlive_starting_thread", return_value=os.getppid()), mock.patch.object(gate, "starter_gone", side_effect=gone):
            began = time.monotonic()
            self.assertEqual(gate.run_command(self.root, "mine", None, job), 143)
            self.assertLess(time.monotonic() - began, wait_s(15))
        self.assertIsNone(gate.read_state(self.root))

    def test_nobody_else_is_watched(self):
        gate.outlive_starting_thread()  # drops the request of who runs this test: Ubuntu's `timeout` makes one too
        self.assertIsNone(gate.outlive_starting_thread())
        self.assertFalse(gate.starter_gone(None))
        self.assertFalse(gate.starter_gone(os.getppid()))
        self.assertTrue(gate.starter_gone(-1))


class AutoReleaseTests(unittest.TestCase):
    """A provably dead lease frees its slot on admission; anything live, simulator-bound or unknown stays."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "capacity"
        for name, value in (("observe_booted", []), ("simulator_pressure", (0, 8)),
                            ("cpu_idle_percent", 90),
                            ("live_session_cwds", ["/w/alpha"])):
            patch = mock.patch.object(gate, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        gate.secure_root(self.root)

    def exited_group(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        child.wait()
        return child.pid

    def live_group(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child.pid

    def hold(self, slot, owner, pid, pid_start, pgid, simulator=None):
        lease = {"owner": owner, "pid": pid, "pid_start": pid_start, "simulator": simulator,
                 "token": os.urandom(32).hex(), "created": time.time(),
                 "child": {"pid": pgid, "pgid": pgid, "pid_start": "child start"}, "stages": []}
        gate.write_state(self.root, lease, slot)
        gate.write_hold(self.root, lease["token"], held=False)  # as acquire does: taken in this PID namespace
        return lease

    def fill_other_slots(self):
        for slot in gate.SLOTS[:2]:
            self.hold(slot, "live-" + slot, os.getpid(), gate.pid_start(os.getpid()), self.live_group())

    def telemetry(self):
        path = self.root / "telemetry.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_dead_owner_with_exited_group_and_no_simulator_is_released_on_admission(self):
        self.fill_other_slots()
        dead = self.exited_group()
        self.hold(gate.THIRD_SLOT, "pending-prod-replay", dead, "old start", dead)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            token = gate.acquire(self.root, "newcomer", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root, slot=gate.THIRD_SLOT)["token"], token)
        self.assertIn("auto-released heavy slot 3 of 3: holder=pending-prod-replay (owner pid %d not running" % dead,
                      stderr.getvalue())
        event = self.telemetry()[-1]
        self.assertEqual((event["event"], event["owner"], event["slot"], event["pgid"]),
                         ("auto-release", "pending-prod-replay", 3, dead))
        self.assertIn("not running", event["reason"])

    def test_deferred_row_carries_the_reading_and_never_changes_the_refusal(self):
        import machine_allocator
        reading = dict(available_gib=5.3, committed_gib=4, paging_mib_s=0.6, working_agents=1, idle_agents=2)
        for effect, expected in ((dict(return_value=reading), reading), (dict(side_effect=OSError("hc gone")), {})):
            with self.subTest(expected=expected), \
                 mock.patch.object(gate, "sample_host", return_value=(2, 1.0, 8, 0.6)), \
                 mock.patch.object(machine_allocator, "refusal_reading", **effect):
                with self.assertRaisesRegex(gate.Busy, "CPU idle 2% is below"):
                    gate.run_command(self.root, "waiter", None, ["true"], wait_seconds=0, resource="compute")
                row = self.telemetry()[-1]
                self.assertEqual((row["event"], row["result"]), ("deferred", gate.BUSY))
                self.assertEqual({k: row[k] for k in reading if k in row}, expected)

    def test_reused_owner_pid_with_exited_group_is_released(self):
        self.fill_other_slots()
        dead = self.exited_group()
        self.hold(gate.THIRD_SLOT, "reused", os.getpid(), "old process start", dead)
        with contextlib.redirect_stderr(io.StringIO()):
            gate.acquire(self.root, "newcomer", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root, slot=gate.THIRD_SLOT)["owner"], "newcomer")
        self.assertIn("reused", self.telemetry()[-1]["reason"])

    def test_live_process_in_the_recorded_group_keeps_the_lease(self):
        self.fill_other_slots()
        dead = self.exited_group()
        lease = self.hold(gate.THIRD_SLOT, "still-building", dead, "old start", self.live_group())
        with self.assertRaises(gate.Busy):
            gate.acquire(self.root, "newcomer", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root, slot=gate.THIRD_SLOT), lease)
        self.assertEqual(self.telemetry(), [])

    def test_live_stage_group_keeps_the_lease(self):
        dead = self.exited_group()
        lease = self.hold(gate.THIRD_SLOT, "staged", dead, "old start", dead)
        stage = self.live_group()
        lease["stages"] = [{"pid": stage, "pgid": stage, "pid_start": "stage start"}]
        gate.write_state(self.root, lease, gate.THIRD_SLOT)
        self.assertEqual(gate.reap_dead_leases(self.root), [])
        self.assertEqual(gate.read_state(self.root, slot=gate.THIRD_SLOT), lease)

    def test_simulator_lease_is_kept_while_its_device_is_booted_or_unread(self):
        dead = self.exited_group()
        lease = self.hold(gate.THIRD_SLOT, "sim-holder", dead, "old start", dead, simulator=SIM)
        for booted, claims in (([SIM], {}), ([SIM2], {SIM2: "sim-holder"})):
            with self.subTest(booted=booted, claims=claims), \
                 mock.patch.object(gate, "observe_booted", return_value=booted):
                gate.write_claims(self.root, claims)
                self.assertEqual(gate.reap_dead_leases(self.root), [])
                self.assertEqual(gate.read_state(self.root, slot=gate.THIRD_SLOT), lease)
        gate.write_claims(self.root, {})
        with mock.patch.object(gate, "observe_booted", side_effect=gate.ProbeFailed("simulator probe failed")):
            self.assertEqual(gate.reap_dead_leases(self.root), [])
        self.assertEqual(gate.read_state(self.root, slot=gate.THIRD_SLOT), lease)

    def test_dead_simulator_lease_with_its_device_shut_down_self_reaps(self):
        # A runner killed by the background tool's time limit left a simulator lease that blocked its own
        # owner's later native runs until a manual inspected release (the fix for that session).
        self.fill_other_slots()
        dead = self.exited_group()
        self.hold(gate.THIRD_SLOT, "killed-runner", dead, "old start", dead, simulator=SIM)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            token = gate.acquire(self.root, "killed-runner", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root, slot=gate.THIRD_SLOT)["token"], token)
        self.assertIn("holder=killed-runner (owner pid %d not running; command group %d exited; simulator %s shut down"
                      % (dead, dead, SIM), stderr.getvalue())

    def test_own_booted_orphan_names_its_inspected_release_in_the_wait_line(self):
        dead = self.exited_group()
        lease = self.hold(gate.THIRD_SLOT, "killed-runner", dead, "old start", dead, simulator=SIM)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy) as own:
                gate.acquire(self.root, "killed-runner", os.getpid(), None)
            self.fill_other_slots()
            with self.assertRaises(gate.Busy) as full:
                gate.acquire(self.root, "newcomer", os.getpid(), None)
        for message in (str(own.exception), str(full.exception)):
            self.assertIn("shut down %s if it is booted, then release it" % SIM, message)
            self.assertIn("release --orphan-inspected --token", message)
            self.assertIn(str(self.root / gate.THIRD_SLOT), message)
            self.assertNotIn(lease["token"], message)

    def test_dead_simulator_lease_names_its_inspected_release_without_the_token(self):
        # A hold killed by the tool's background cap leaves a simulator lease that is never auto-released;
        # status, release-sim and reclaim-sim must all point at the inspected token release (the fix for a
        # session that had to read the slot file by hand after both sim commands refused).
        dead = self.exited_group()
        lease = self.hold(gate.THIRD_SLOT, "sim-holder", dead, "old start", dead, simulator=SIM)
        hint = gate.orphan_release_hint(self.root, gate.THIRD_SLOT, lease)
        self.assertIn("release --orphan-inspected --token", hint)
        self.assertIn(str(self.root / gate.THIRD_SLOT), hint)
        self.assertIn("shut down %s" % SIM, hint)
        self.assertNotIn(lease["token"], hint)
        reader = hint.split('"$(', 1)[1].rsplit(')"', 1)[0]
        token = subprocess.run(["bash", "-c", reader], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(token, lease["token"])
        with mock.patch.object(gate, "legacy_claims", return_value={}):
            with self.assertRaisesRegex(gate.GateError, "no claim.*release that lease.*--orphan-inspected"):
                gate.reclaim_sim(self.root, SIM)
            with self.assertRaisesRegex(gate.GateError, "owner does not match.*release that lease.*--orphan-inspected"):
                gate.release_sim(self.root, SIM, "sim-holder")
        gate.release(self.root, token, orphan_inspected=True)
        self.assertIsNone(gate.read_state(self.root, slot=gate.THIRD_SLOT))

    def test_live_or_running_lease_gets_no_release_hint(self):
        live = self.hold(gate.LEASE_SLOT, "live", os.getpid(), gate.pid_start(os.getpid()), self.exited_group(),
                         simulator=SIM)
        self.assertEqual(gate.orphan_release_hint(self.root, gate.LEASE_SLOT, live), "")
        running = self.hold(gate.SECOND_SLOT, "running", self.exited_group(), "old start", self.live_group(),
                            simulator=SIM2)
        self.assertEqual(gate.orphan_release_hint(self.root, gate.SECOND_SLOT, running), "")

    def test_unrecorded_group_and_unknown_owner_are_kept(self):
        dead = self.exited_group()
        bare = self.hold(gate.SECOND_SLOT, "acquire-only", dead, "old start", dead)
        bare["child"] = None
        gate.write_state(self.root, bare, gate.SECOND_SLOT)
        unknown = self.hold(gate.THIRD_SLOT, "unknown", os.getpid(), "old start", dead)
        with mock.patch.object(gate, "pid_start", return_value=None):
            self.assertEqual(gate.reap_dead_leases(self.root), [])
        self.assertEqual([gate.read_state(self.root, slot=name) for name in gate.SLOTS[1:]], [bare, unknown])

    def pending(self, slot, owner, pid, start, simulator=None):
        lease = self.hold(slot, owner, pid, start, self.exited_group(), simulator=simulator)
        lease["child"] = {"state": "pending"}
        gate.write_state(self.root, lease, slot)
        return lease

    def test_a_pending_lease_is_freed_once_its_runner_is_dead(self):
        """The command waits on its runner's pipe for the grant, so a dead runner's pending command never ran."""
        live = self.pending(gate.LEASE_SLOT, "starting", os.getpid(), gate.pid_start(os.getpid()))
        self.pending(gate.SECOND_SLOT, "lost-start", self.exited_group(), "old start")
        booted = self.pending(gate.THIRD_SLOT, "lost-sim-start", self.exited_group(), "old start", simulator=SIM)
        stderr = io.StringIO()
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]), contextlib.redirect_stderr(stderr):
            self.assertEqual(len(gate.reap_dead_leases(self.root)), 1)
        self.assertIn("holder=lost-start", stderr.getvalue())
        self.assertIn("its command never started", stderr.getvalue())
        self.assertEqual([gate.read_state(self.root, slot=name) for name in gate.SLOTS], [live, None, booted])

    def test_a_dead_runners_pending_lease_does_not_hold_the_next_start(self):
        live = self.pending(gate.LEASE_SLOT, "starting", os.getpid(), gate.pid_start(os.getpid()))
        dead = self.pending(gate.SECOND_SLOT, "lost-start", self.exited_group(), "old start")
        level = {"memory_pressure_level": 1}
        with mock.patch.object(gate, "load_counts_io", return_value=True):
            self.assertEqual(gate.heavy_cap(8, level, [live], self.root)[0], 1)
            self.assertEqual(gate.heavy_cap(8, level, [dead], self.root)[0], gate.MAC_HEAVY_SLOTS)

    def test_a_start_is_recorded_when_the_state_lock_is_busy_for_a_moment(self):
        lease = self.pending(gate.LEASE_SLOT, "starting", os.getpid(), gate.pid_start(os.getpid()))
        fd = os.open(str(self.root / "lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        other = threading.Timer(0.3, lambda: (fcntl.flock(fd, fcntl.LOCK_UN), os.close(fd)))
        other.start()
        self.addCleanup(other.join)
        gate.record_child(self.root, lease["token"], os.getpid(), "its start")
        self.assertEqual(gate.read_state(self.root)["child"],
                         {"pid": os.getpid(), "pgid": os.getpid(), "pid_start": "its start"})

    def test_live_priority_sessions_dead_lease_is_released_with_its_allowance(self):
        # A live priority session keeps its live leases; a dead one only blocked its own owner.
        gate.prioritize(self.root, "vip", 30, False, workspace=None)
        live = self.hold(gate.LEASE_SLOT, "vip-live", os.getpid(), gate.pid_start(os.getpid()), self.live_group())
        dead = self.exited_group()
        lease = self.hold(gate.THIRD_SLOT, "vip", dead, "old start", dead)
        gate.write_state(self.root, {"token": lease["token"]}, gate.ALLOWANCE_SLOT)
        stderr = io.StringIO()
        with mock.patch.object(gate, "owner_session_live", return_value=True), contextlib.redirect_stderr(stderr):
            self.assertEqual(len(gate.reap_dead_leases(self.root)), 1)
        self.assertIn("holder=vip (owner pid %d not running" % dead, stderr.getvalue())
        self.assertIsNone(gate.read_state(self.root, slot=gate.THIRD_SLOT))
        self.assertEqual(gate.read_state(self.root, slot=gate.LEASE_SLOT), live)
        with gate.locked(self.root):
            self.assertIsNone(gate.allowance_token(self.root))

    def test_release_ignores_an_unrelated_unclaimed_simulator_but_not_its_own(self):
        gate.write_claims(self.root, {SIM2: "other-session"}, {SIM2: "/w/other"})
        unrelated = "99999999-8888-7777-6666-555555555555"
        for booted, claim_owner, refused in (([unrelated], None, None), ([SIM], None, "owned simulator"),
                                             ([SIM2], None, None), ([SIM2], "mine", "claimed by this owner")):
            with self.subTest(booted=booted, claim_owner=claim_owner):
                if claim_owner:
                    gate.write_claims(self.root, {SIM2: claim_owner}, {SIM2: "/w/alpha"})
                dead = self.exited_group()
                lease = self.hold(gate.LEASE_SLOT, "mine", dead, "old start", dead,
                                  simulator=SIM if booted == [SIM] else None)
                with mock.patch.object(gate, "observe_booted", return_value=booted):
                    if refused:
                        with self.assertRaisesRegex(gate.Busy, refused):
                            gate.release(self.root, lease["token"], orphan_inspected=True)
                        self.assertEqual(gate.read_state(self.root, slot=gate.LEASE_SLOT), lease)
                        gate.write_state(self.root, None, gate.LEASE_SLOT)
                    else:
                        gate.release(self.root, lease["token"], orphan_inspected=True)
                        self.assertIsNone(gate.read_state(self.root, slot=gate.LEASE_SLOT))

    def test_ownership_probe_failure_never_aborts_admission(self):
        gate.prioritize(self.root, "vip", 30, False, workspace="/")
        failure = gate.GateError("workspace ownership probe failed; idle stacks are unknown")
        with mock.patch.object(gate.Path, "cwd", return_value=Path("/w/elsewhere")), \
             mock.patch.object(gate, "checkout_path", side_effect=lambda path: str(path)), \
             mock.patch.object(gate, "session_owns_workspace", side_effect=failure):
            token = gate.acquire(self.root, "vip", os.getpid(), None, child_pending=True)
            self.assertEqual(gate.read_state(self.root)["owner"], "vip")
            with mock.patch.object(gate, "cpu_idle_percent", return_value=5):
                with self.assertRaisesRegex(gate.Busy, "ownership is unknown"):
                    gate.acquire(self.root, "vip", os.getpid(), None, child_pending=True)
        gate.write_state(self.root, None, gate.LEASE_SLOT)
        del token

    def test_a_lease_replaced_after_the_probe_is_not_released(self):
        dead = self.exited_group()
        self.hold(gate.THIRD_SLOT, "gone", dead, "old start", dead)
        original = gate.provably_dead

        def replace_then_judge(lease, *args):
            verdict = original(lease, *args)
            self.hold(gate.THIRD_SLOT, "replacement", dead, "old start", dead)
            return verdict

        with mock.patch.object(gate, "provably_dead", side_effect=replace_then_judge):
            self.assertEqual(gate.reap_dead_leases(self.root), [])
        self.assertEqual(gate.read_state(self.root, slot=gate.THIRD_SLOT)["owner"], "replacement")

    def test_status_and_watchdog_release_and_print_the_owner_and_slot(self):
        for action in ("status", "watchdog"):
            dead = self.exited_group()
            self.hold(gate.THIRD_SLOT, "ended-" + action, dead, "old start", dead)
            stderr = io.StringIO()
            with mock.patch.object(gate, "process_table", return_value=[]), \
                 mock.patch.object(gate, "stack_sweep", return_value=[]), \
                 mock.patch.object(gate, "print_stacks"), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                self.assertEqual(gate.main(["--root", str(self.root), action]), 0)
            self.assertIn("auto-released heavy slot 3 of 3: holder=ended-" + action, stderr.getvalue())
            self.assertIsNone(gate.read_state(self.root, slot=gate.THIRD_SLOT))


class PidNamespaceTests(unittest.TestCase):
    """A sandboxed worker has its own PID namespace, so a lease's pids mean nothing across one: its hold lock decides.
    A machine with no namespaces stands in for them by the recorded inode."""

    BOX = 4026599999  # a namespace other than the host's
    HOST = 0xEFFFFFFC

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "capacity"
        for name, value in (("observe_booted", []), ("simulator_pressure", (0, 8)),
                            ("sample_host", (90, 0, 8, None))):
            patch = mock.patch.object(gate, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        gate.secure_root(self.root)

    def namespace(self, inode):
        return mock.patch.object(gate, "pid_namespace", return_value=inode, create=True)

    def exited(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        child.wait()
        return child.pid

    def killpg(self, pgid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)

    def job(self):
        """A real supervised run holding a lease: (supervisor, its lease once the command runs)."""
        marker = Path(self.tmp.name) / "started"
        command = "import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); time.sleep(60)"
        code = ("import importlib.util,sys; from pathlib import Path; from unittest import mock; "
                "sys.path.insert(0,str(Path(sys.argv[1]).parent)); s=importlib.util.spec_from_file_location('g',sys.argv[1]); "
                "g=importlib.util.module_from_spec(s); s.loader.exec_module(g); "
                "p=mock.patch.object(g,'observe_booted',return_value=[]); p.start(); " + CHILD_HOST_SAMPLE +
                "sys.exit(g.run_command(Path(sys.argv[2]),'runner',None,[sys.executable,'-c',%r,sys.argv[3]]))" % command)
        runner = subprocess.Popen([sys.executable, "-c", code, str(SCRIPT), str(self.root), str(marker)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(runner.wait)
        self.addCleanup(runner.kill)
        deadline = time.monotonic() + wait_s(20)
        while not marker.exists():
            self.assertLess(time.monotonic(), deadline, "the run never started its command")
            time.sleep(0.05)
        lease = gate.read_state(self.root)
        self.addCleanup(self.killpg, lease["child"]["pgid"])
        return runner, lease

    def unseen(self, lease, pid=None):
        """The same lease with numbers that name no such process here, which is what another namespace reads."""
        dead = self.exited()
        lease = dict(lease, pid=pid or dead, pid_start="another start",
                     child={"pid": dead, "pgid": dead, "pid_start": "another start"})
        gate.write_state(self.root, lease)
        return lease

    def recorded_in(self, lease, inode):
        if not hasattr(gate, "hold_path"):  # an engine without hold files still fails these tests on what it does
            return
        path = gate.hold_path(self.root, lease["token"])
        record = json.loads(path.read_text())
        path.write_text(json.dumps(dict(record, pid_ns=inode)))

    def reap(self):
        with contextlib.redirect_stderr(io.StringIO()):
            return gate.reap_dead_leases(self.root)

    def freed_within(self, seconds):
        deadline = time.monotonic() + wait_s(seconds)
        while time.monotonic() < deadline:
            lines = self.reap()
            if lines:
                return lines
            time.sleep(0.05)
        return []

    def test_a_reader_in_a_sandbox_keeps_a_running_jobs_lease(self):
        _, lease = self.job()
        lease = self.unseen(lease)
        with self.namespace(self.BOX):
            self.assertEqual(self.reap(), [])
            self.assertEqual(gate.read_state(self.root), lease)
            self.assertEqual(gate.orphan_release_hint(self.root, gate.LEASE_SLOT, lease), "")
            self.assertIn("live (it holds its lock", gate.holder_text(self.root, lease))
            with self.assertRaisesRegex(gate.Busy, "still running"):
                gate.release(self.root, lease["token"], orphan_inspected=True)

    def test_a_host_reader_keeps_a_running_sandboxed_jobs_lease(self):
        _, lease = self.job()
        lease = self.unseen(lease, pid=os.getpid())  # the box's pid 3 is some other program out here
        self.recorded_in(lease, self.BOX)
        self.assertEqual(self.reap(), [])
        self.assertEqual(gate.read_state(self.root), lease)

    def test_a_killed_job_is_freed_by_the_next_reader_in_another_namespace(self):
        runner, lease = self.job()
        pgid = lease["child"]["pgid"]
        lease = self.unseen(lease)
        with self.namespace(self.BOX):
            self.assertEqual(self.reap(), [])
            runner.kill()
            runner.wait()
            self.assertEqual(self.reap(), [], "the command still runs and holds the lock")
            self.assertEqual(gate.read_state(self.root), lease)
            self.killpg(pgid)
            self.assertIn("its lock is free", "".join(self.freed_within(10)))
        self.assertIsNone(gate.read_state(self.root))
        self.assertEqual(list(self.root.glob(gate.HOLD_PREFIX + "*")), [])

    def test_a_run_that_ends_normally_releases_itself_and_its_hold(self):
        held = dict(gate.HELD)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.run_command(self.root, "quick", None, [sys.executable, "-c", "pass"]), 0)
        self.assertEqual(gate.HELD, held)
        self.assertEqual(list(self.root.glob(gate.HOLD_PREFIX + "*")), [])

    def rows(self):
        return [json.loads(line) for line in (self.root / "telemetry.jsonl").read_text().splitlines()]

    def test_a_run_records_whether_its_lease_was_taken_from_it(self):
        slot = str(self.root / gate.LEASE_SLOT)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.run_command(self.root, "kept", None, [sys.executable, "-c", "pass"]), 0)
            self.assertEqual(self.rows()[-1]["lease_lost"], 0)
            self.assertEqual(gate.run_command(self.root, "robbed", None,
                                              [sys.executable, "-c", "open(%r, 'w').close()" % slot]), gate.BUSY)
        self.assertEqual(self.rows()[-1]["lease_lost"], 1)

    def test_a_row_that_cannot_be_written_never_changes_the_run_or_keeps_its_lease(self):
        with mock.patch.object(gate, "telemetry", side_effect=gate.GateError("full disk")), \
             contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(gate.run_command(self.root, "quiet", None, [sys.executable, "-c", "pass"]), 0)
        self.assertIn("telemetry could not be written", said.getvalue())
        self.assertIsNone(gate.read_state(self.root))

    def test_a_bare_acquire_is_never_judged_ended_from_another_namespace(self):
        token = gate.acquire(self.root, "bare", os.getpid(), None)
        lease = dict(gate.read_state(self.root), pid=self.exited(), pid_start="another start")
        gate.write_state(self.root, lease)
        with self.namespace(self.BOX):
            self.assertEqual(self.reap(), [])
            self.assertEqual(gate.orphan_release_hint(self.root, gate.LEASE_SLOT, lease), "")
            gate.release(self.root, token)  # its own token still gives it back from any namespace
        self.assertIsNone(gate.read_state(self.root))

    def test_a_lease_from_before_hold_files_waits_where_its_pids_may_be_foreign(self):
        dead = self.exited()
        lease = {"owner": "older", "pid": dead, "pid_start": "old start", "simulator": None,
                 "token": os.urandom(32).hex(), "created": time.time(),
                 "child": {"pid": dead, "pgid": dead, "pid_start": "child start"}, "stages": []}
        gate.write_state(self.root, lease)
        with self.namespace(self.HOST):
            self.assertEqual(self.reap(), [])
            with self.assertRaisesRegex(gate.Busy, "cannot be seen"):
                gate.release(self.root, lease["token"])
            gate.write_state(self.root, dict(lease, created=time.time() - gate.OLD_LEASE_S - 1))
            self.assertEqual(len(self.reap()), 1)
        gate.write_state(self.root, lease)
        with self.namespace(self.HOST):
            gate.release(self.root, lease["token"], orphan_inspected=True)
        gate.write_state(self.root, lease)
        with self.namespace(0):  # macOS: one set of pids, so they decide at once
            self.assertEqual(len(self.reap()), 1)

    def test_a_stage_never_joins_a_lease_whose_group_number_is_another_namespaces(self):
        mine = os.getpgrp()
        for slot, owner, start in ((gate.LEASE_SLOT, "other-box", "other start"),
                                   (gate.SECOND_SLOT, "mine", gate.pid_start(os.getpid()))):
            lease = {"owner": owner, "pid": os.getpid(), "pid_start": start, "simulator": None,
                     "token": os.urandom(32).hex(), "created": time.time(),
                     "child": {"pid": mine, "pgid": mine, "pid_start": "child start"}, "stages": []}
            gate.write_state(self.root, lease, slot)
            if hasattr(gate, "write_hold"):
                gate.write_hold(self.root, lease["token"], held=False)
            if owner == "other-box":
                self.recorded_in(lease, self.BOX)
        stage = gate.record_stage(self.root, 4321, "stage start", lease["token"])
        self.assertEqual(gate.read_state(self.root, slot=gate.SECOND_SLOT)["stages"], [stage])
        self.assertEqual(gate.read_state(self.root)["stages"], [])

    def test_a_retained_host_lease_stays_when_its_leftover_dropped_the_lock(self):
        # The command ends and leaves a process that kept no descriptor: the lock is free, the job is not over.
        leftover = "import subprocess; subprocess.Popen(['sleep','60'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
        with self.namespace(self.HOST), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.run_command(self.root, "leaky", None, [sys.executable, "-c", leftover]), gate.BUSY)
        lease = gate.read_state(self.root)
        self.addCleanup(self.killpg, lease["child"]["pgid"])
        lease = self.unseen(lease)
        with self.namespace(self.BOX):
            self.assertEqual(self.reap(), [])
        self.assertEqual(gate.read_state(self.root), lease)

    def older(self, pid=None, start="old start", pgid=None, child=True):
        """A lease as the engine before hold files wrote it."""
        dead = self.exited()
        lease = {"owner": "older", "pid": pid or dead, "pid_start": start, "simulator": None,
                 "token": os.urandom(32).hex(), "created": time.time(),
                 "child": {"pid": pgid or dead, "pgid": pgid or dead, "pid_start": "child start"} if child else
                          {"state": "pending"}, "stages": []}
        gate.write_state(self.root, lease)
        return lease

    def test_the_hold_file_reaches_the_disk_as_the_lease_does(self):
        synced, real = set(), os.fsync

        def record(fd):
            synced.add(os.fstat(fd).st_ino)
            real(fd)

        with mock.patch.object(gate.os, "fsync", side_effect=record):
            gate.acquire(self.root, "bare", os.getpid(), None)
        hold = gate.hold_path(self.root, gate.read_state(self.root)["token"])
        self.assertLessEqual({hold.stat().st_ino, self.root.stat().st_ino}, synced)

    def test_a_cut_off_hold_file_waits_like_a_missing_one_and_never_for_good(self):
        for text in ("", "{"):
            for inode, age, freed in ((0, 0, 1), (self.HOST, 0, 0), (self.HOST, 7 * 3600, 1)):
                with self.subTest(text=text, inode=inode, age=age):
                    lease = self.older()
                    lease["created"] -= age
                    gate.write_state(self.root, lease)
                    gate.hold_path(self.root, lease["token"]).write_text(text)
                    with self.namespace(inode):
                        self.assertEqual(len(self.reap()), freed)
                    gate.write_state(self.root, None)

    def test_an_inspected_release_still_refuses_what_is_seen_alive_here(self):
        alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.addCleanup(alive.wait)
        self.addCleanup(alive.kill)
        mine = gate.pid_start(os.getpid())
        for name, held in (("its owner", dict(pid=os.getpid(), start=mine)), ("its group", dict(pgid=alive.pid)),
                           ("its pending owner", dict(pid=os.getpid(), start=mine, child=False))):
            with self.subTest(name):
                lease = self.older(**held)
                with self.namespace(self.HOST), self.assertRaisesRegex(gate.Busy, "still (running|live)"):
                    gate.release(self.root, lease["token"], orphan_inspected=True)
                self.assertEqual(gate.read_state(self.root), lease)

    def test_a_bare_acquire_from_an_ended_sandbox_names_its_release_after_the_wait(self):
        token = gate.acquire(self.root, "bare", os.getpid(), None)
        lease = dict(gate.read_state(self.root), pid=self.exited(), pid_start="another start",
                     created=time.time() - 7 * 3600)
        gate.write_state(self.root, lease)
        with self.namespace(self.BOX):
            self.assertEqual(self.reap(), [], "a hint is never a release")
            hint = gate.orphan_release_hint(self.root, gate.LEASE_SLOT, lease)
            self.assertIn("release --orphan-inspected --token", hint)
            self.assertNotIn(token, hint)
            gate.release(self.root, token, orphan_inspected=True)

    def test_a_host_with_another_namespace_number_is_no_sandbox(self):
        proc = Path(self.tmp.name) / "proc"
        (proc / "2").mkdir(parents=True)
        (proc / "self").symlink_to(str(os.getpid()))
        kernel = "2 (kthreadd) S 0 0 0 0 -1 %d 0 0\n" % 0x00208040
        ordinary = "2 (kthreadd) S 1 2 2 0 -1 %d 0 0\n" % 0x00400100  # a box's own pid 2, whatever it is called
        with self.namespace(self.BOX), mock.patch.object(gate, "PROC", proc, create=True):
            (proc / "2/stat").write_text(kernel)
            self.assertFalse(gate.sandboxed())
            (proc / "2/stat").write_text(ordinary)
            self.assertTrue(gate.sandboxed())
            (proc / "2/stat").write_text(kernel)
            (proc / "self").unlink()
            (proc / "self").symlink_to("1")  # another namespace's /proc
            self.assertTrue(gate.sandboxed())
            with self.namespace(self.HOST):
                self.assertFalse(gate.sandboxed(), "the fixed number needs no reading")

    def test_a_sandbox_takes_no_session_it_cannot_see_for_ended(self):
        empty = mock.Mock(returncode=0, stdout="")
        with self.namespace(self.BOX), mock.patch.object(gate, "sandboxed", return_value=True), \
             mock.patch.object(gate.subprocess, "run", return_value=empty) as run:
            with self.assertRaisesRegex(gate.GateError, "idle stacks are unknown"):
                gate.live_session_cwds()
            with mock.patch.object(gate, "PARK", Path(__file__).resolve()), \
                 mock.patch.object(gate, "stack_sweep", return_value=[]), \
                 mock.patch.object(gate, "read_stack_leases", return_value={}):
                self.assertEqual(gate.reclaim_under_pressure(self.root, memory=True), [])
            run.assert_not_called()


class PriorityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "capacity"
        for name, value in (("observe_booted", []), ("simulator_pressure", (0, 8)), ("cpu_idle_percent", 90)):
            patch = mock.patch.object(gate, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def cli(self, *args, load=0, host=None, simctl='{"devices":{}}'):
        self.root.mkdir(mode=0o700, exist_ok=True)
        (self.root / "booted.json").write_text(simctl)
        (self.root / "pressure.json").write_text(json.dumps({"load": load, "cores": 8}))
        (self.root / "host.json").write_text(json.dumps(host or {}))
        env = dict(os.environ, LOCAL_CAPACITY_SIMCTL_JSON=str(self.root / "booted.json"),
                   LOCAL_CAPACITY_PRESSURE_JSON=str(self.root / "pressure.json"),
                   LOCAL_CAPACITY_HOST_JSON=str(self.root / "host.json"))
        return subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), *args],
                              env=env, capture_output=True, text=True, timeout=wait_s(20))

    def test_ten_runs_at_once_leave_the_next_step_free_to_start(self):
        """Ten real runs contend for the state lock, round after round: none loses a start it was granted and none
        leaves a lease behind that holds the step after them (2026-12-30: 4 of 8 rounds stuck for an hour)."""
        self.cli("cpu")  # writes the fixtures; then the Mac's rule with a normal level
        (self.root / "pressure.json").write_text(json.dumps(
            {"load": 1, "cores": 8, "os": "macos", "memory_pressure_level": 1}))
        env = dict(os.environ, LOCAL_CAPACITY_SIMCTL_JSON=str(self.root / "booted.json"),
                   LOCAL_CAPACITY_PRESSURE_JSON=str(self.root / "pressure.json"),
                   LOCAL_CAPACITY_HOST_JSON=str(self.root / "host.json"))
        def run(owner):
            return subprocess.Popen([sys.executable, str(SCRIPT), "--root", str(self.root), "run", "--owner", owner,
                                     "--wait-min", "0", "--", "true"], env=env, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True)
        for round_number in range(4):
            with self.subTest(round=round_number):
                crowd = [run("crowd%d-%d" % (round_number, number)) for number in range(10)]
                said = [child.communicate(timeout=wait_s(30))[1] for child in crowd]
                codes = [child.returncode for child in crowd]
                self.assertTrue(set(codes) <= {0, gate.BUSY}, "\n".join(said))
                self.assertIn(0, codes, "\n".join(said))
                self.assertNotIn("command receipt failed", "".join(said))
                after = run("after%d" % round_number)
                text = after.communicate(timeout=wait_s(30))[1]
                self.assertEqual(after.returncode, 0, text)

    def test_unreadable_simctl_defers_run_with_75_and_never_launches(self):
        """A failed simulator probe is unknown host state: exit 75 like the CPU probe, never 1 or a launch."""
        marker = Path(self.tmp.name).resolve() / "started"
        result = self.cli("run", "--owner", "alpha", "--wait-min", "0", "--",
                          sys.executable, "-c", "from pathlib import Path; Path(%r).touch()" % str(marker),
                          host={"idle": 90}, simctl="not json")
        self.assertEqual(result.returncode, gate.BUSY, result.stderr)
        self.assertIn("simulator probe failed", result.stderr)
        self.assertFalse(marker.exists())
        self.assertIsNone(gate.read_state(self.root))

    def hold_bridge(self):
        lock_path = Path(self.tmp.name).resolve() / "old.lock"
        self.root.mkdir(mode=0o700, exist_ok=True)
        (self.root / "bridge.json").write_text(json.dumps({"lockPaths": [str(lock_path)]}))
        fd = os.open(lock_path, os.O_RDONLY | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(os.close, fd)

    def pr_host(self, prs, transcripts=None):
        host = self.root.parent / "host.json"
        host.write_text(json.dumps({"prs": prs, "transcripts": transcripts or {"914113e1": 60}}))
        return mock.patch.object(gate, "HOST_FIXTURE", host)

    def expire(self):
        with gate.locked(self.root):
            fd = gate.secure_open(self.root / "priority.json")
            record = json.loads(os.read(fd, 4097))
            os.close(fd)
            scope = gate.read_priority_scope(self.root, record)
            gate.write_priority(self.root, dict(record, expires=time.time() - 1, workspaces=scope), keep_prs=True)

    def test_a_pr_bound_priority_stays_until_its_prs_merge(self):
        """Simon's priority on named PRs outlives every timer while one is open and clears once all are merged or
        closed (the fix for a #1938/#1931 grant that expired at the 180-minute cap mid-work)."""
        now = time.time()
        with self.pr_host({"1938": {"state": "OPEN", "updated": now}, "1931": {"state": "MERGED", "updated": now}}):
            print_out = gate.prioritize(self.root, "914113e1", 60, False, workspace="/", prs=[1938, 1931])
            self.assertIn("held while any of PR #1931, #1938 is open", print_out)
            for _ in range(10):  # ten expiries, 5 hours of re-checks: still live
                self.expire()
                with gate.locked(self.root):
                    record = gate.read_priority(self.root)
                self.assertIsNotNone(record)
                self.assertEqual(record["workspaces"], ["/"], "renewal keeps the session scope")
                self.assertGreater(record["expires"], time.time() + 25 * 60)
        with self.pr_host({"1938": {"state": "MERGED", "updated": now}, "1931": {"state": "CLOSED", "updated": now}}):
            self.expire()
            with gate.locked(self.root):
                self.assertIsNone(gate.read_priority(self.root))
                self.assertIsNone(gate.read_priority_prs(self.root))

    def test_a_pr_bound_priority_survives_a_failed_probe_and_ends_only_for_a_dead_owner(self):
        old = time.time() - 7 * 3600
        gate.prioritize(self.root, "914113e1", 60, False, workspace="/", prs=[1938])
        with self.pr_host({}), mock.patch.object(gate, "pr_states", side_effect=gate.GateError("gh down")):
            self.expire()
            with gate.locked(self.root):
                self.assertIsNotNone(gate.read_priority(self.root), "a failed probe keeps Simon's priority")
        with self.pr_host({"1938": {"state": "OPEN", "updated": old}}, {"914113e1": 60}):
            self.expire()
            with gate.locked(self.root):
                self.assertIsNotNone(gate.read_priority(self.root), "a live owner keeps a quiet PR's priority")
        with self.pr_host({"1938": {"state": "OPEN", "updated": old}}, {"914113e1": 7 * 3600}):
            self.expire()
            with gate.locked(self.root):
                self.assertIsNone(gate.read_priority(self.root), "no PR activity and no owner for 6 h ends it")

    def test_a_timed_priority_without_prs_still_expires(self):
        gate.prioritize(self.root, "914113e1", 30, False, workspace="/")
        self.expire()
        with gate.locked(self.root):
            self.assertIsNone(gate.read_priority(self.root))

    def test_background_work_waits_while_a_priority_is_held_then_runs(self):
        """Simon's priority is front of the line: a config suite defers while any grant is live, even on an idle
        host, re-checks on its interval, and runs once the grant clears."""
        gate.prioritize(self.root, "914113e1", 30, False, workspace="/")
        self.assertIn("Simon's priority 914113e1", gate.background_defer_reason(self.root, sample=(90, 0, 8, None)))
        checks = []

        def clear_on_second_check(seconds):
            checks.append(seconds)
            if len(checks) == 2:
                gate.prioritize(self.root, "914113e1", 0, True)

        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertTrue(gate.background_wait(self.root, "config suite", 3600, recheck=180,
                                                 sleep=clear_on_second_check, sample=(90, 0, 8, None)))
        self.assertEqual(checks, [180, 180])
        self.assertEqual(err.getvalue().count("\n"), 1, "one status line, not one per re-check")
        self.assertIn("config suite waits as background work: Simon's priority", err.getvalue())
        self.assertFalse(gate.background_wait(self.root, "config suite", 3600, sample=(90, 0, 8, None)))

    def test_background_work_never_waits_on_cpu_load_alone(self):
        """CPU idle 5% at load 40 on 8 cores, no lease, no priority: the suite runs now at low QoS (2026-12-10:
        nine config branches queued 2+ h on load alone)."""
        self.assertIsNone(gate.background_defer_reason(self.root, sample=(5, 40, 8, None)))
        self.assertFalse(gate.background_wait(self.root, "config suite", 3600, sample=(5, 40, 8, None)))
        self.assertEqual(self.cli("background-wait", "--max-min", "0", load=40).returncode, 0)

    def test_state_lock_contention_is_retried_not_a_hold(self):
        """Two config landers check at the same moment: the state lock is busy for milliseconds, so background_hold
        retries it and runs, never a 3-minute "unreadable" hold (2026-12-11: parallel landers stalled 90 s+)."""
        import fcntl
        gate.secure_root(Path(self.root))
        fd = os.open(str(Path(self.root) / "lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        import threading
        threading.Timer(0.3, lambda: (fcntl.flock(fd, fcntl.LOCK_UN), os.close(fd))).start()
        self.assertEqual(gate.background_hold(self.root, sample=(90, 0, 8, None)), (None, False))
        calls = []
        def always_busy():
            calls.append(1)
            raise gate.StateLockBusy("busy")
        with self.assertRaises(gate.StateLockBusy):
            gate._past_busy(always_busy, budget_s=0.2, sleep=lambda s: None)
        self.assertGreater(len(calls), 1, "contention is retried before it is reported")

    def test_a_held_lease_holds_background_work_for_at_most_15_min_then_it_runs(self):
        gate.acquire(self.root, "walker", os.getpid(), None)
        reason, priority = gate.background_hold(self.root, sample=(90, 0, 8, None))
        self.assertIn("heavy slot 1 held by walker", reason)
        self.assertFalse(priority)
        self.assertIn("memory thrash", gate.background_defer_reason(self.root, sample=(90, 0, 8, 99.0)))
        waits = Path(self.tmp.name) / "waits"
        clock = [0.0]
        beacons = []

        def tick(seconds):
            beacons.append(json.loads(next(waits.glob("*.json")).read_text()))
            clock[0] += seconds

        with mock.patch.object(gate.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertTrue(gate.background_wait(self.root, "config suite", 240 * 60, recheck=180, sleep=tick,
                                                 sample=(90, 0, 8, None), waits_dir=waits))
        self.assertEqual(clock[0], 15 * 60, "a lease hold ends at the 15 min cap, not at --max-min")
        self.assertIn("runs at low priority", err.getvalue())
        self.assertEqual(beacons[0]["what"], "config suite")
        self.assertEqual(beacons[0]["state"], "queued")
        self.assertIn("heavy slot 1 held by walker", beacons[0]["reason"])
        self.assertEqual(beacons[0]["pid"], os.getpid())
        self.assertEqual(list(waits.glob("*.json")), [], "the beacon is removed when the wait ends")

    def test_on_a_mac_swap_paging_does_not_hold_background_work_and_critical_does(self):
        """30 Dec 2026: paging still held a config suite 15 min on the Mac, where macOS pages by itself and only
        the kernel's critical level says the machine has no room."""
        with mock.patch.object(gate, "load_counts_io", return_value=True):
            with mock.patch.object(gate.host_platform, "memory_capacity", return_value={"memory_pressure_level": 2}):
                self.assertIsNone(gate.background_defer_reason(self.root, sample=(90, 0, 8, 99.0)))
            with mock.patch.object(gate.host_platform, "memory_capacity", return_value={"memory_pressure_level": 4}):
                self.assertIn("critical", gate.background_defer_reason(self.root, sample=(90, 0, 8, None)))
        self.assertIn("memory thrash", gate.background_defer_reason(self.root, sample=(90, 0, 8, 99.0)))  # Linux

    def test_a_priority_hold_still_gives_up_with_exit_75(self):
        with self.assertRaisesRegex(gate.Busy, "config suite deferred: Simon's priority .*gave up after 0 min"):
            gate.prioritize(self.root, "914113e1", 30, False, workspace="/")
            gate.background_wait(self.root, "config suite", 0, sleep=lambda _: None, sample=(90, 0, 8, None))
        result = self.cli("background-wait", "--what", "config suite", "--max-min", "0")
        self.assertEqual(result.returncode, gate.BUSY, result.stderr)
        self.assertIn("config suite deferred: Simon's priority 914113e1", result.stderr)
        self.cli("prioritize", "--owner", "914113e1", "--clear")
        self.assertEqual(self.cli("background-wait", "--max-min", "0").returncode, 0)

    def test_priority_owner_runs_beside_the_holder_and_nothing_is_stopped(self):
        holder = gate.acquire(self.root, "holder", os.getpid(), None)
        before = gate.read_state(self.root)
        gate.prioritize(self.root, "vip", 30, False)
        token = gate.acquire(self.root, "vip", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root), before)
        self.assertEqual(gate.read_state(self.root, slot=gate.SECOND_SLOT)["token"], token)
        with self.assertRaises(gate.Busy):
            gate.acquire(self.root, "vip", os.getpid(), None)
        gate.release(self.root, holder)
        self.assertEqual(gate.read_state(self.root, slot=gate.SECOND_SLOT)["token"], token)
        gate.release(self.root, token)
        self.assertIsNone(gate.read_state(self.root, slot=gate.SECOND_SLOT))

    def test_priority_owner_keeps_the_saturation_guards_but_load_alone_does_not_block_it(self):
        gate.prioritize(self.root, "vip", 30, False)
        saturated = (
            (("simulator_pressure", (52.5, 8)), ("cpu_idle_percent", 30)),  # load confirmed by a busy CPU
            (("cpu_idle_percent", 5),),
        )
        for probes in saturated:
            with contextlib.ExitStack() as stack:
                for probe, value in probes:
                    stack.enter_context(mock.patch.object(gate, probe, return_value=value))
                for simulator in (None, SIM):
                    with self.assertRaises(gate.Busy):
                        gate.acquire(self.root, "vip", os.getpid(), simulator)
        self.assertIsNone(gate.read_state(self.root))
        with mock.patch.object(gate, "simulator_pressure", return_value=(200, 8)), \
             mock.patch.object(gate, "cpu_idle_percent", return_value=57):
            with self.assertRaises(gate.Busy):
                gate.acquire(self.root, "vip", os.getpid(), None)

    def test_prioritize_does_not_bypass_the_simulator_cap(self):
        gate.acquire(self.root, "harbor", os.getpid(), SIM)
        gate.prioritize(self.root, "vip", 30, False)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy) as refused:
                gate.acquire(self.root, "vip", os.getpid(), SIM2)
        self.assertIn("holder=harbor", str(refused.exception))
        self.assertIsNone(gate.read_state(self.root, slot=gate.SECOND_SLOT))

    def test_other_owner_runs_in_spare_capacity_with_primary_reserved(self):
        self.assertEqual(self.cli("prioritize", "--owner", "vip", "--minutes", "30").returncode, 0)
        deferred = self.cli("run", "--owner", "other", "--", sys.executable, "-c", "pass")
        self.assertEqual(deferred.returncode, 0, deferred.stderr)
        self.assertIsNone(gate.read_state(self.root))
        self.assertEqual(self.cli("run", "--owner", "vip", "--", sys.executable, "-c", "pass").returncode, 0)

    def test_priority_owner_is_next_in_line_when_two_ordinary_owners_hold_both_slots(self):
        first = gate.acquire(self.root, "one", os.getpid(), None)
        gate.acquire(self.root, "two", os.getpid(), None)
        gate.acquire(self.root, "three", os.getpid(), None)
        gate.prioritize(self.root, "vip", 30, False)
        with self.assertRaises(gate.Busy) as refused:
            gate.acquire(self.root, "vip", os.getpid(), None)
        self.assertIn("all 3 heavy slots busy", str(refused.exception))
        gate.release(self.root, first)
        with self.assertRaises(gate.Busy) as deferred:
            gate.acquire(self.root, "other", os.getpid(), None)
        self.assertIn("priority owner is vip until", str(deferred.exception))
        token = gate.acquire(self.root, "vip", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root)["token"], token)

    def test_every_slot_busy_defers_even_the_priority_owner(self):
        gate.acquire(self.root, "holder", os.getpid(), None)
        gate.acquire(self.root, "middle", os.getpid(), None)
        gate.prioritize(self.root, "first", 30, False)
        gate.acquire(self.root, "first", os.getpid(), None)
        gate.prioritize(self.root, "second", 30, False, replace=True)
        with self.assertRaises(gate.Busy):
            gate.acquire(self.root, "second", os.getpid(), None)

    def test_expired_record_is_ignored_and_cleaned(self):
        gate.secure_root(self.root)
        gate.write_priority(self.root, {"owner": "vip", "expires": time.time() - 5, "workspaces": None})
        token = gate.acquire(self.root, "other", os.getpid(), None)
        self.assertEqual((self.root / "priority.json").read_text(), "")
        gate.release(self.root, token)

    def test_replace_and_clear(self):
        gate.prioritize(self.root, "first", 30, False)
        gate.prioritize(self.root, "second", 30, False, replace=True)
        gate.release(self.root, gate.acquire(self.root, "first", os.getpid(), None))
        self.assertEqual(self.cli("prioritize", "--clear", "--owner", "second").returncode, 0)
        gate.release(self.root, gate.acquire(self.root, "first", os.getpid(), None))

    def test_another_owners_live_grant_is_never_silently_replaced(self):
        gate.prioritize(self.root, "first", 120, False)
        with self.assertRaisesRegex(gate.GateError, r"held by first until .*nothing changed.*--replace"):
            gate.prioritize(self.root, "second", 30, False)
        result = self.cli("prioritize", "--owner", "second", "--minutes", "30")
        self.assertEqual(result.returncode, 1)
        self.assertIn("priority is held by first until", result.stderr)
        self.assertEqual(gate.read_priority(self.root)["owner"], "first")
        result = self.cli("prioritize", "--owner", "second", "--minutes", "30", "--replace")
        self.assertEqual(result.returncode, 0)
        self.assertIn("(replaced first)", result.stdout)
        self.assertEqual(gate.read_priority(self.root)["owner"], "second")

    def test_a_replaced_owner_is_told_on_its_next_attempt_until_its_grant_would_have_ended(self):
        # Another session's --replace took a twice-stated priority and the displaced session ran on
        # without noticing (the fix for that silent loss).
        gate.prioritize(self.root, "first", 120, False)
        gate.prioritize(self.root, "second", 30, False, replace=True)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            gate.release(self.root, gate.acquire(self.root, "first", os.getpid(), None))
        self.assertIn("capacity notice: priority replaced: your grant (first) was replaced by second", stderr.getvalue())
        self.assertIn("only his word restores it: local-capacity.py prioritize --owner first --replace", stderr.getvalue())
        with mock.patch.object(gate, "cpu_idle_percent", return_value=5):
            with self.assertRaisesRegex(gate.Busy, r"heavy work deferred.*priority replaced: your grant \(first\)"):
                gate.acquire(self.root, "first", os.getpid(), None)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            gate.release(self.root, gate.acquire(self.root, "second", os.getpid(), None))
            gate.release(self.root, gate.acquire(self.root, "third", os.getpid(), None))
        self.assertNotIn("priority replaced", stderr.getvalue())
        self.assertIn("displaced priority: first, replaced by second", self.cli("status").stdout)
        with gate.locked(self.root):
            self.assertTrue(gate.replaced_notice(self.root, "first"))
        gate.prioritize(self.root, "first", 30, False, replace=True)  # Simon gave it back
        with gate.locked(self.root):
            self.assertEqual(gate.replaced_notice(self.root, "first"), "")
            self.assertEqual(gate.replaced_notice(self.root, "second"), "priority replaced: your grant (second) "
                             "was replaced by first at %s via --replace, so this session no longer goes first. Tell "
                             "Simon; only his word restores it: local-capacity.py prioritize --owner second --replace"
                             % time.strftime("%H:%M:%S %Z", time.localtime(gate.read_replaced(self.root)["at"])))

    def test_the_displaced_notice_ends_with_the_original_grant_and_survives_no_corruption(self):
        gate.prioritize(self.root, "first", 30, False)
        gate.prioritize(self.root, "second", 30, False, replace=True)
        with gate.locked(self.root):
            record = gate.read_replaced(self.root)
            record["expires"] = time.time() - 1
            gate.write_state(self.root, record, gate.REPLACED_SLOT)
            self.assertIsNone(gate.read_replaced(self.root))
            self.assertEqual((self.root / gate.REPLACED_SLOT).read_text(), "")
            (self.root / gate.REPLACED_SLOT).write_text("{not json")
            self.assertIsNone(gate.read_replaced(self.root))
        gate.release(self.root, gate.acquire(self.root, "first", os.getpid(), None))

    def test_the_same_owner_renews_its_own_grant_without_replace(self):
        gate.prioritize(self.root, "first", 10, False)
        before = gate.read_priority(self.root)["expires"]
        self.assertIn("priority set: first", gate.prioritize(self.root, "first", 60, False))
        self.assertGreater(gate.read_priority(self.root)["expires"], before)

    def test_an_expired_grant_never_blocks_a_new_owner(self):
        gate.prioritize(self.root, "first", 30, False)
        record = gate.read_priority(self.root)
        record["expires"] = time.time() - 1
        gate.write_priority(self.root, record)
        gate.prioritize(self.root, "second", 30, False)
        self.assertEqual(gate.read_priority(self.root)["owner"], "second")

    def test_clear_takes_an_owner_and_refuses_another_owners_live_grant(self):
        gate.prioritize(self.root, "holder", 120, False)
        self.assertEqual(self.cli("prioritize", "--clear").returncode, 1)
        result = self.cli("prioritize", "--clear", "--owner", "mine")
        self.assertEqual(result.returncode, 1)
        self.assertIn("priority is held by holder until", result.stderr)
        self.assertIn("nothing cleared", result.stderr)
        self.assertEqual(gate.read_priority(self.root)["owner"], "holder")
        self.assertEqual(self.cli("prioritize", "--clear", "--owner", "holder").returncode, 0)
        self.assertIsNone(gate.read_priority(self.root))
        result = self.cli("prioritize", "--clear", "--owner", "holder")
        self.assertEqual(result.returncode, 0)
        self.assertIn("nothing to clear", result.stdout)

    def test_clear_recovers_a_corrupt_record_that_names_no_owner(self):
        gate.secure_root(self.root)
        (self.root / "priority.json").write_text("{not json")
        self.assertEqual(self.cli("prioritize", "--clear", "--owner", "mine").returncode, 0)
        self.assertIsNone(gate.read_priority(self.root))

    def test_minutes_above_the_maximum_or_not_positive_is_rejected(self):
        for minutes in ("181", "0", "-5", "nan"):
            result = self.cli("prioritize", "--owner", "vip", "--minutes", minutes)
            self.assertEqual(result.returncode, 1, minutes)
        self.assertEqual(self.cli("prioritize", "--owner", "vip", "--minutes", "180").returncode, 0)
        self.assertEqual(self.cli("prioritize", "--owner", "bad/owner").returncode, 1)
        self.assertEqual(self.cli("prioritize").returncode, 1)

    def test_cpu_check_prints_one_go_or_defer_line(self):
        go = self.cli("cpu")
        self.assertEqual(go.returncode, 0, go.stderr)
        self.assertEqual(len(go.stdout.splitlines()), 1)
        self.assertTrue(go.stdout.startswith("GO idle=100%"), go.stdout)
        (self.root / "pressure.json").write_text(json.dumps({"load": 200, "cores": 8, "idle": 57}))
        env = dict(os.environ, LOCAL_CAPACITY_PRESSURE_JSON=str(self.root / "pressure.json"),
                   LOCAL_CAPACITY_SIMCTL_JSON=str(self.root / "booted.json"))
        io_wait = subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), "cpu"],
                                 env=env, capture_output=True, text=True, timeout=wait_s(20))
        self.assertEqual(io_wait.returncode, gate.BUSY, io_wait.stdout)
        self.assertIn("1-minute load 200.0 exceeds 1.5 x 8 logical cores", io_wait.stdout)
        (self.root / "pressure.json").write_text(json.dumps({"load": 200, "cores": 8, "idle": 57, "os": "macos"}))
        mac = subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), "cpu"],
                             env=env, capture_output=True, text=True, timeout=wait_s(20))
        self.assertEqual(mac.returncode, 0, mac.stdout)
        self.assertTrue(mac.stdout.startswith("idle=57% load=200.0 on 8 cores"), mac.stdout)
        (self.root / "pressure.json").write_text(json.dumps({"load": 200, "cores": 8, "idle": 8.5, "os": "macos"}))
        busy_mac = subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), "cpu"],
                                  env=env, capture_output=True, text=True, timeout=wait_s(20))
        self.assertEqual((busy_mac.returncode, len(busy_mac.stdout.splitlines())), (0, 1), busy_mac.stdout)
        self.assertNotRegex(busy_mac.stdout, r"\b(GO|DEFER)\b")   # a parallel dispatch reads DEFER as wait
        (self.root / "pressure.json").write_text(json.dumps({"load": 1, "cores": 8, "idle": 8.5}))
        env = dict(os.environ, LOCAL_CAPACITY_PRESSURE_JSON=str(self.root / "pressure.json"),
                   LOCAL_CAPACITY_SIMCTL_JSON=str(self.root / "booted.json"))
        defer = subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), "cpu"],
                               env=env, capture_output=True, text=True, timeout=wait_s(20))
        self.assertEqual(defer.returncode, gate.BUSY)
        self.assertTrue(defer.stdout.startswith("DEFER idle=8%"), defer.stdout)
        self.assertIn("CPU idle 8% is below 20%", defer.stdout)
        self.assertNotIn("memory", defer.stdout)

    def test_a_failed_host_probe_defers_with_exit_75_not_a_hard_failure(self):
        self.root.mkdir(mode=0o700, exist_ok=True)
        (self.root / "booted.json").write_text('{"devices":{}}')
        env = dict(os.environ, LOCAL_CAPACITY_PRESSURE_JSON=str(self.root / "pressure.json"),
                   LOCAL_CAPACITY_SIMCTL_JSON=str(self.root / "booted.json"))
        broken = (({"load": 0, "cores": 8, "idle": "unreadable"}, "CPU probe failed (invalid idle percent); defer heavy work"),
                  ({"load": 0, "idle": 90}, "host load probe failed; defer simulator work"))
        for fixture, message in broken:
            (self.root / "pressure.json").write_text(json.dumps(fixture))
            for args in (("run", "--owner", "prober", "--wait-min", "0", "--", sys.executable, "-c", "pass"), ("cpu",),
                         ("claim-sim", "--udid", SIM, "--owner", "prober")):
                result = subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), *args],
                                        env=env, capture_output=True, text=True, timeout=wait_s(20))
                self.assertEqual(result.returncode, gate.BUSY, (args, result.stderr))
                self.assertIn(message, result.stderr)
        self.assertIsNone(gate.read_state(self.root))
        self.assertEqual(gate.read_claims(self.root), {})

    def test_status_prints_every_slot_free_and_held(self):
        free = self.cli("status").stdout.splitlines()
        self.assertEqual(free[:3], ["heavy slot %d of 3: free" % number for number in (1, 2, 3)])
        gate.acquire(self.root, "alpha", os.getpid(), None)
        lines = self.cli("status").stdout.splitlines()
        self.assertTrue(lines[0].startswith("heavy slot 1 of 3: holder=alpha "), lines)
        self.assertEqual(lines[1], "heavy slot 2 of 3: free")
        gate.acquire(self.root, "beta", os.getpid(), None)
        gate.acquire(self.root, "gamma", os.getpid(), None)
        lines = self.cli("status").stdout.splitlines()
        self.assertTrue(lines[1].startswith("heavy slot 2 of 3: holder=beta "), lines)
        self.assertTrue(lines[2].startswith("heavy slot 3 of 3: holder=gamma "), lines)

    def test_status_prints_the_record_only_while_it_is_live(self):
        self.assertNotIn("priority", self.cli("status").stdout)
        self.cli("prioritize", "--owner", "vip", "--minutes", "30")
        lines = [line for line in self.cli("status").stdout.splitlines() if line.startswith("priority: ")]
        self.assertEqual(len(lines), 1)
        self.assertIn("vip until", lines[0])
        self.cli("prioritize", "--clear", "--owner", "vip")
        self.assertNotIn("priority", self.cli("status").stdout)

    def test_priority_owner_cannot_take_the_holders_simulator(self):
        gate.acquire(self.root, "harbor", os.getpid(), SIM)
        gate.prioritize(self.root, "vip", 30, False)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy):
                gate.acquire(self.root, "vip", os.getpid(), SIM)
            token = gate.acquire(self.root, "vip", os.getpid(), None)
            gate.release(self.root, token)

    def test_any_run_passes_a_legacy_lock_held_by_another_run_and_stages_work(self):
        self.hold_bridge()
        holder = gate.acquire(self.root, "holder", os.getpid(), None, allow_bridge=True)
        staged = [sys.executable, str(SCRIPT), "stage", "--timeout-seconds", "5", "--", sys.executable, "-c", "pass"]
        self.assertEqual(gate.run_command(self.root, "other", None, staged), 0)
        self.assertIsNone(gate.read_state(self.root, slot=gate.SECOND_SLOT))
        self.assertEqual(gate.read_state(self.root)["token"], holder)

    def test_a_bridged_run_takes_the_third_file_when_the_second_is_held(self):
        self.hold_bridge()
        gate.acquire(self.root, "holder", os.getpid(), None, allow_bridge=True)
        middle = gate.acquire(self.root, "middle", os.getpid(), None, allow_bridge=True)
        self.assertEqual(gate.read_state(self.root, slot=gate.SECOND_SLOT)["token"], middle)
        token = gate.acquire(self.root, "other", os.getpid(), None, allow_bridge=True, second_slot_only=True)
        self.assertEqual(gate.read_state(self.root, slot=gate.THIRD_SLOT)["token"], token)
        with self.assertRaises(gate.Busy):
            gate.acquire(self.root, "late", os.getpid(), None, allow_bridge=True, second_slot_only=True)

    def test_legacy_lock_without_a_capacity_holder_still_blocks_every_owner(self):
        self.hold_bridge()
        for owner in ("vip", "other"):
            if owner == "vip":
                gate.prioritize(self.root, "vip", 30, False)
            else:
                gate.prioritize(self.root, "vip", 0, True)
            with self.assertRaises(gate.Busy):
                gate.run_command(self.root, owner, None, [sys.executable, "-c", "pass"], wait_seconds=0)
            self.assertIsNone(gate.read_state(self.root))

    def test_a_waiter_never_holds_the_legacy_lock_while_probing_the_host(self):
        lock_path = str(Path(self.tmp.name).resolve() / "old.lock")
        self.root.mkdir(mode=0o700, exist_ok=True)
        (self.root / "bridge.json").write_text(json.dumps({"lockPaths": [lock_path]}))
        os.close(os.open(lock_path, os.O_RDONLY | os.O_CREAT, 0o600))
        held_during_probe = []

        def probe():
            fd = os.open(lock_path, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held_during_probe.append(False)
            except BlockingIOError:
                held_during_probe.append(True)
            finally:
                os.close(fd)
            return 5, 0, 8  # CPU contention defers this non-priority waiter

        with mock.patch.object(gate, "sample_host", side_effect=probe):
            with self.assertRaisesRegex(gate.Busy, "no session is prioritised"):
                gate.run_command(self.root, "other", None, ["unused"], wait_seconds=0)
        self.assertEqual(held_during_probe, [False])

    def test_a_briefly_held_legacy_lock_is_waited_out_and_a_lasting_one_names_its_holder(self):
        lock_path = Path(self.tmp.name).resolve() / "old.lock"
        self.root.mkdir(mode=0o700, exist_ok=True)
        (self.root / "bridge.json").write_text(json.dumps({"lockPaths": [str(lock_path)]}))
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import fcntl,os,sys,time; fd=os.open(sys.argv[1],os.O_RDONLY|os.O_CREAT,0o600); "
                                   "fcntl.flock(fd,fcntl.LOCK_EX); print('held',flush=True); time.sleep(float(sys.argv[2]))",
                                   str(lock_path), "0.5"], stdout=subprocess.PIPE, text=True)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        self.assertEqual(gate.run_command(self.root, "other", None, [sys.executable, "-c", "pass"], wait_seconds=0), 0)
        holder.wait(5)
        holder.stdout.close()
        lasting = subprocess.Popen([sys.executable, "-c",
                                    "import fcntl,os,sys,time; fd=os.open(sys.argv[1],os.O_RDONLY|os.O_CREAT,0o600); "
                                    "fcntl.flock(fd,fcntl.LOCK_EX); print('held',flush=True); time.sleep(30)",
                                    str(lock_path)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (lasting.kill(), lasting.wait(5), lasting.stdout.close()))
        self.assertEqual(lasting.stdout.readline().strip(), "held")
        # The suite runs on a loaded Mac, where lsof took over 5 s twice on 23 Dec 2026.
        with mock.patch.object(gate, "LEGACY_LOCK_GRACE_SECONDS", 0.2), mock.patch.object(gate, "LSOF_SECONDS", 90):
            with self.assertRaisesRegex(gate.Busy, r"held for over 0.2s by pid %d \(" % lasting.pid):
                gate.run_command(self.root, "other", None, ["unused"], wait_seconds=0)
        with mock.patch.object(gate.subprocess, "run", side_effect=subprocess.TimeoutExpired("lsof", 5)):
            self.assertIn("by a process not named yet (lsof gave no answer within 5 s)", gate.legacy_holder_text(str(lock_path)))
        self.assertIsNone(gate.read_state(self.root))

    def test_the_holders_own_second_run_never_passes_the_legacy_lock(self):
        self.hold_bridge()
        gate.acquire(self.root, "holder", os.getpid(), None, allow_bridge=True)
        with self.assertRaises(gate.Busy):
            gate.run_command(self.root, "holder", None, [sys.executable, "-c", "pass"], wait_seconds=0)

    def test_the_holders_own_second_run_gets_the_own_lease_message_not_the_legacy_one(self):
        self.hold_bridge()
        gate.acquire(self.root, "holder", os.getpid(), None, allow_bridge=True)
        with self.assertRaises(gate.Busy) as refused:
            gate.run_command(self.root, "holder", None, [sys.executable, "-c", "pass"], wait_seconds=0)
        self.assertIn("This is your own owner's lease", str(refused.exception))
        self.assertIn("holder=holder", str(refused.exception))
        self.assertNotIn("older engine", str(refused.exception))

    def test_a_legacy_lock_held_with_no_lease_of_this_owner_keeps_the_legacy_message(self):
        self.hold_bridge()
        gate.acquire(self.root, "holder", os.getpid(), None, allow_bridge=True)
        with mock.patch.object(gate, "other_owner_holds_first_slot", return_value=False):
            with self.assertRaises(gate.Busy) as refused:
                gate.run_command(self.root, "stranger", None, [sys.executable, "-c", "pass"], wait_seconds=0)
        self.assertIn("older engine", str(refused.exception))
        self.assertNotIn("own owner's lease", str(refused.exception))


LAUNCHD = "launchd_sim /Users/x/Library/Developer/CoreSimulator/Devices/%s/data/var/run/launchd_bootstrap.plist"
RUNTIME = ("/Library/Developer/CoreSimulator/Volumes/iOS_X/Library/Developer/CoreSimulator/Profiles/Runtimes/"
           "iOS 27.0.simruntime/Contents/Resources/RuntimeRoot/System/Library/CoreServices/SpringBoard.app/SpringBoard")
BROWSER = "/Users/x/Library/Caches/ms-playwright/chromium-1200/chrome-mac/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing --remote-debugging-port=%d"
HELPER = ("/Users/x/Library/Caches/ms-playwright/chromium-1200/chrome-mac/Google Chrome for Testing.app/Contents/Frameworks/"
          "Google Chrome for Testing Framework.framework/Helpers/Google Chrome for Testing Helper (Renderer).app/Contents/MacOS/"
          "Google Chrome for Testing Helper (Renderer) --type=renderer")


def ps_text(*rows):
    return "\n".join("%d %d %s %s %s" % row for row in rows) + "\n"


class CooperativeTests(unittest.TestCase):
    setUp = PriorityTests.setUp

    def controller(self):
        token = gate.acquire(self.root, "secondary", os.getpid(), None, child_pending=True)
        gate.record_child(self.root, token, 43210, "child-start")
        parent_start = gate.pid_start(os.getpid())
        self.child = mock.Mock(pid=43210)
        self.child.returncode = None
        self.child.poll.return_value = None
        self.child.wait.return_value = 0
        self.now = 0
        patches = (
            mock.patch.object(gate.time, "monotonic", side_effect=lambda: self.now),
            mock.patch.object(gate, "pid_start", side_effect=lambda pid: parent_start if pid == os.getpid() else "child-start"),
            mock.patch.object(gate.CooperativeRun, "child_identity",
                              return_value=(43210, os.getpid(), 43210, ["child-start"], "T")),
            mock.patch.object(gate.CooperativeRun, "group_running", return_value=False),
            mock.patch.object(gate.os, "killpg"),
        )
        results = [patch.start() for patch in patches]
        for patch in patches:
            self.addCleanup(patch.stop)
        self.signals = results[-1]
        return gate.CooperativeRun(self.root, "secondary", token, self.child, "child-start")

    def tick(self, controller):
        self.now += gate.RETRY_SECONDS
        controller.tick()

    def test_two_secondaries_leave_one_slot_and_primary_uses_it(self):
        gate.prioritize(self.root, "primary", 30, False)
        for owner in ("one", "two"):
            gate.acquire(self.root, owner, os.getpid(), None)
        with self.assertRaisesRegex(gate.Busy, "last heavy slot reserved"):
            gate.acquire(self.root, "three", os.getpid(), None)
        gate.acquire(self.root, "primary", os.getpid(), None)
        self.assertEqual(sum(bool(gate.read_state(self.root, slot=s)) for s in gate.SLOTS), gate.HEAVY_SLOTS)

    def test_primary_already_holds_a_slot_so_all_spare_slots_are_available(self):
        gate.prioritize(self.root, "primary", 30, False)
        for owner in ("primary", "one", "two"):
            gate.acquire(self.root, owner, os.getpid(), None)
        with self.assertRaises(gate.Busy):
            gate.acquire(self.root, "three", os.getpid(), None)

    def test_a_step_that_ends_while_its_stop_waits_reports_its_own_end(self):
        """The identity is read before the lock, so the step can finish while the stop waits for it. macOS then
        refuses the signal to what is only a zombie: that is the end of the step, not a lease to inspect."""
        done = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"], start_new_session=True)
        self.addCleanup(done.wait)
        owned = gate.OwnedGroup(done, gate.pid_start(done.pid))
        deadline = time.monotonic() + wait_s(10)
        while not owned.child_identity()[4].startswith("Z") and time.monotonic() < deadline:
            time.sleep(0.02)
        read_while_running = owned.child_identity()[:4] + ("S",)
        with mock.patch.object(gate.os, "killpg", side_effect=PermissionError):
            self.assertFalse(owned.signal(signal.SIGSTOP, read_while_running))
        self.assertEqual(done.wait(), 3)
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        still = gate.OwnedGroup(live, gate.pid_start(live.pid))
        with mock.patch.object(gate.os, "killpg", side_effect=PermissionError), \
                self.assertRaisesRegex(gate.GateError, "signal refused; retain its lease"):
            still.signal(signal.SIGSTOP)

    def test_pause_and_stable_resume_retain_lease_and_its_memory(self):
        c = self.controller()
        before = gate.read_state(self.root)
        gate.prioritize(self.root, "primary", 30, False)
        with mock.patch.object(gate, "host_reading", side_effect=[("DEFER", "CPU idle 5% is below 20%"), ("GO", None),
                                                                ("DEFER", "CPU busy"), ("GO", None), ("GO", None)]):
            for _ in range(4):
                self.tick(c)
                self.assertTrue(c.paused)
            self.tick(c)
        self.assertFalse(c.paused)
        self.assertEqual(gate.read_state(self.root), before)
        self.assertEqual(self.signals.call_args_list, [mock.call(43210, signal.SIGSTOP), mock.call(43210, signal.SIGCONT)])

    def test_no_primary_does_not_pause_a_busy_cpu(self):
        c = self.controller()
        with mock.patch.object(gate, "host_reading", side_effect=AssertionError("unneeded probe")):
            self.tick(c)
        self.signals.assert_not_called()

    def test_failed_probe_pauses_and_never_counts_as_recovery(self):
        c = self.controller()
        gate.prioritize(self.root, "primary", 30, False)
        with mock.patch.object(gate, "host_reading", side_effect=gate.ProbeFailed("unknown")):
            self.tick(c)
            self.tick(c)
        self.assertTrue(c.paused)
        self.assertEqual(c.healthy, 0)
        self.signals.assert_called_once_with(43210, signal.SIGSTOP)

    def test_pause_deadline_bounds_memory_retention(self):
        c = self.controller()
        gate.prioritize(self.root, "primary", 30, False)
        with mock.patch.object(gate, "host_reading", return_value=("DEFER", "CPU idle 5% is below 20%")):
            self.tick(c)
            self.now += gate.PAUSE_MAX_SECONDS
            with self.assertRaisesRegex(gate.Busy, "pause exceeded"):
                c.tick()
        self.assertIsNotNone(gate.read_state(self.root))

    def test_cleanup_of_paused_child_continues_pending_term(self):
        c = self.controller()
        c.paused = True
        c.terminate()
        self.assertEqual(self.signals.call_args_list, [mock.call(43210, signal.SIGTERM), mock.call(43210, signal.SIGCONT)])

    def test_each_signal_rechecks_identity_including_cleanup(self):
        c = self.controller()
        for sig in (signal.SIGSTOP, signal.SIGCONT, signal.SIGTERM, signal.SIGKILL):
            with mock.patch.object(gate, "pid_start", return_value="reused"):
                with self.assertRaises(gate.GateError):
                    c.signal(sig)
        with mock.patch.object(c, "child_identity", return_value=(43210, os.getpid(), 999, ["child-start"], "T")):
            with self.assertRaises(gate.GateError):
                c.signal(signal.SIGSTOP)
        self.signals.assert_not_called()

    def test_reaped_leader_cannot_authorize_a_signal(self):
        c = self.controller()
        with mock.patch.object(c, "child_identity", side_effect=gate.GateError("identity unavailable")):
            with self.assertRaisesRegex(gate.GateError, "identity unavailable"):
                c.signal(signal.SIGCONT)
        self.signals.assert_not_called()

    def test_unreaped_exited_leader_keeps_descendant_group_identity(self):
        c = self.controller()
        with mock.patch.object(c, "child_identity", return_value=(43210, os.getpid(), 43210, ["child-start"], "Z")):
            self.assertTrue(c.signal(signal.SIGCONT))
        self.child.poll.assert_not_called()
        self.signals.assert_called_once_with(43210, signal.SIGCONT)

    def test_foreign_receipt_or_stage_cannot_be_paused(self):
        c = self.controller()
        lease = gate.read_state(self.root)
        lease["stages"] = [{"pid": 999, "pgid": 999, "pid_start": "other"}]
        gate.write_state(self.root, lease)
        with self.assertRaises(gate.GateError):
            c.signal(signal.SIGSTOP)
        self.signals.assert_not_called()

    def test_default_admission_retries_then_runs_without_manual_resume(self):
        now = [0]
        with mock.patch.object(gate.time, "monotonic", side_effect=lambda: now[0]), \
             mock.patch.object(gate.time, "sleep", side_effect=lambda n: now.__setitem__(0, now[0] + n)) as sleep, \
             mock.patch.object(gate, "_run_command", side_effect=[gate.Busy("full"), gate.ProbeFailed("unknown"), 0]) as run:
            self.assertEqual(gate.run_command(self.root, "secondary", None, ["unused"]), 0)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_args_list, [mock.call(10), mock.call(10)])

    def test_admission_wait_is_bounded_and_never_restarts_a_started_job(self):
        now = [0]
        with mock.patch.object(gate.time, "monotonic", side_effect=lambda: now[0]), \
             mock.patch.object(gate.time, "sleep", side_effect=lambda n: now.__setitem__(0, now[0] + n)), \
             mock.patch.object(gate, "_run_command", side_effect=gate.Busy("full")) as run:
            with self.assertRaises(gate.Busy):
                gate.run_command(self.root, "secondary", None, ["unused"], wait_seconds=25)
        self.assertEqual(now[0], 25)
        self.assertEqual(run.call_count, 4)

    def test_pause_safe_rejects_simulator_bridge_and_separate_stages(self):
        with self.assertRaises(gate.GateError):
            gate.run_command(self.root, "secondary", SIM, ["unused"], pause_safe=True)
        with mock.patch.object(gate, "bridge_paths", return_value=["/some/lock"]):
            with self.assertRaises(gate.GateError):
                gate.run_command(self.root, "secondary", None, ["unused"], pause_safe=True)
        with mock.patch.dict(os.environ, LOCAL_CAPACITY_PAUSE_SAFE="1", LOCAL_CAPACITY_RUN_ROOT=str(self.root)):
            with self.assertRaisesRegex(gate.GateError, "separate stage groups"):
                gate.stage_command(self.root, 5, ["unused"])

    @staticmethod
    def limit_runs_from(ready):
        """The command's clock stands still until ready(). Its limit then times the stop of a paused command, not how long a busy
        machine takes to start one (25 Dec 2026: at a load of 18 the start alone used up the 0.8 seconds, on main too)."""
        real, begin, since = time.monotonic, time.monotonic(), []

        def clock():
            if not since and ready():
                since.append(real())
            return begin + (real() - since[0] if since else 0)
        return mock.patch.object(gate.time, "monotonic", side_effect=clock)

    def test_real_paused_command_timeout_cleans_owned_group_and_lease(self):
        gate.prioritize(self.root, "primary", 30, False)
        with mock.patch.object(gate, "RETRY_SECONDS", 0), \
             mock.patch.object(gate, "host_reading", side_effect=[("GO", None)] + [("DEFER", "CPU busy")] * 10), \
             mock.patch.object(gate.os, "killpg", wraps=os.killpg) as signals, \
             self.limit_runs_from(lambda: signals.called):
            result = gate.run_command(self.root, "secondary", None, [sys.executable, "-c", "import time; time.sleep(30)"],
                                      max_seconds=0.6, pause_safe=True)
        self.assertEqual(result, gate.TIMEOUT)
        self.assertIsNone(gate.read_state(self.root))
        sent = [c.args[1] for c in signals.call_args_list]
        self.assertIn(signal.SIGSTOP, sent)
        # macOS may deliver TERM to a stopped process immediately; otherwise CONT drains it.
        self.assertIn(signal.SIGTERM, sent)

    def test_real_paused_descendant_gets_cont_after_leader_dies(self):
        gate.prioritize(self.root, "primary", 30, False)
        marker = Path(self.tmp.name) / "descendant-cleaned"
        ready = Path(self.tmp.name) / "descendant-ready"
        code = ("import os,signal,time\nfrom pathlib import Path\n"
                "if os.fork() == 0:\n"
                " def stop(sig, frame):\n"
                "  Path(%r).touch()\n  os._exit(0)\n"
                " signal.signal(signal.SIGTERM,stop)\n"
                " Path(%r).write_text(str(os.getpid()))\n"
                "time.sleep(30)\n" % (str(marker), str(ready)))
        # Pause only after the descendant exists; a fixed poll count races interpreter startup.
        def pressure_after_ready(**_kwargs):
            return ("DEFER", "CPU busy") if ready.exists() else ("GO", None)

        with mock.patch.object(gate, "RETRY_SECONDS", 0), \
             mock.patch.object(gate, "host_reading", side_effect=pressure_after_ready), \
             mock.patch.object(gate.os, "killpg", wraps=os.killpg) as signals, \
             self.limit_runs_from(lambda: signals.called):
            result = gate.run_command(self.root, "secondary", None, [sys.executable, "-c", code],
                                      max_seconds=0.8, pause_safe=True)
        self.assertEqual(result, gate.TIMEOUT)
        self.assertTrue(ready.exists(), "descendant never started")
        self.assertIn(signal.SIGSTOP, [call.args[1] for call in signals.call_args_list])
        self.assertTrue(marker.exists(), "stopped descendant never handled TERM")
        self.assertIsNone(gate.pid_start(int(ready.read_text())))
        self.assertIsNone(gate.read_state(self.root))

    def test_compute_runs_beside_unknown_legacy_holder_reserving_native_lane(self):
        PriorityTests.hold_bridge(self)
        with mock.patch.object(gate, "legacy_bridge", side_effect=AssertionError("compute must not touch mutex")):
            self.assertEqual(gate.run_command(self.root, "compute", None, [sys.executable, "-c", "pass"],
                                             resource="compute", pause_safe=True), 0)
        for owner in ("one", "two"):
            gate.acquire(self.root, owner, os.getpid(), None, allow_bridge=True, compute_only=True)
        self.assertIsNone(gate.read_state(self.root))
        with self.assertRaises(gate.Busy):
            gate.acquire(self.root, "three", os.getpid(), None, allow_bridge=True, compute_only=True)
        with self.assertRaises(gate.Busy):
            gate.run_command(self.root, "native", None, ["unused"], wait_seconds=0)

    def test_registered_native_counts_once_and_compute_primary_can_enter(self):
        PriorityTests.hold_bridge(self)
        gate.acquire(self.root, "native", os.getpid(), None, allow_bridge=True)
        gate.prioritize(self.root, "primary", 30, False)
        gate.acquire(self.root, "secondary", os.getpid(), None, allow_bridge=True, compute_only=True)
        gate.acquire(self.root, "primary", os.getpid(), None, allow_bridge=True, compute_only=True)
        self.assertEqual(sum(bool(gate.read_state(self.root, slot=s)) for s in gate.SLOTS), 3)

    def test_compute_keeps_pressure_and_simulator_guards(self):
        PriorityTests.hold_bridge(self)
        with mock.patch.object(gate, "cpu_idle_percent", return_value=1):
            with self.assertRaises(gate.Busy):
                gate.run_command(self.root, "compute", None, ["unused"], resource="compute", wait_seconds=0)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):  # it holds back only another simulator
            self.assertEqual(gate.run_command(self.root, "compute", None, [sys.executable, "-c", "pass"],
                                              resource="compute", wait_seconds=0), 0)
        with self.assertRaises(gate.GateError):
            gate.run_command(self.root, "compute", SIM, ["unused"], resource="compute")

    def test_legacy_directory_reserves_a_lane_without_bridge_and_ambiguity_defers(self):
        legacy = Path(self.tmp.name) / "legacy"
        (legacy / "slot.d").mkdir(parents=True)
        with mock.patch.object(gate, "legacy_slot_dir", return_value=legacy):
            for owner in ("one", "two"):
                gate.acquire(self.root, owner, os.getpid(), None, compute_only=True)
            self.assertIsNone(gate.read_state(self.root))
            with self.assertRaises(gate.Busy):
                gate.acquire(self.root, "three", os.getpid(), None, compute_only=True)
            with mock.patch.object(gate, "bridge_paths", return_value=["/one"]):
                with self.assertRaisesRegex(gate.Busy, "multiple legacy lanes"):
                    gate.acquire(self.root, "three", os.getpid(), None, compute_only=True, allow_bridge=True)
        with mock.patch.object(gate, "bridge_paths", return_value=["/one", "/two"]):
            with self.assertRaisesRegex(gate.Busy, "multiple legacy lanes"):
                gate.acquire(self.root, "three", os.getpid(), None, compute_only=True, allow_bridge=True)


class MacLoadTests(unittest.TestCase):
    """macOS load counts disk wait: idle and memory pressure decide there (Simon 2026-12-18, 'not so anal').
    Tonight's numbers: load 33-53 on 8 cores at 53% idle, the priority stack for PR #2408 refused 25 minutes."""
    setUp = PriorityTests.setUp

    def under(self, load, idle, memory=None):
        stack = contextlib.ExitStack()
        for patch in (mock.patch.object(gate, "load_counts_io", return_value=True),
                      mock.patch.object(gate, "simulator_pressure", return_value=(load, 8)),
                      mock.patch.object(gate, "cpu_idle_percent", return_value=idle),
                      mock.patch.object(gate.host_platform, "memory_capacity",
                                        return_value=memory or {"memory_pressure_level": 1, "mem_available_gib": 6.5})):
            stack.enter_context(patch)
        return stack

    def test_tonights_load_at_53_percent_idle_admits_ordinary_work(self):
        for load in (33, 53):
            with self.under(load, 53):
                line, reason = gate.host_reading()
                self.assertIsNone(reason, line)
                self.assertIn("idle decides", line)
                gate.release(self.root, gate.acquire(self.root, "ordinary", os.getpid(), None))

    def test_low_idle_refuses_no_ordinary_work_on_macos(self):
        with self.under(200, 10):
            self.assertIsNone(gate.host_reading()[1])
            gate.release(self.root, gate.acquire(self.root, "ordinary", os.getpid(), None))

    def test_linux_keeps_the_load_ceiling(self):
        with mock.patch.object(gate, "simulator_pressure", return_value=(33, 8)), \
             mock.patch.object(gate, "cpu_idle_percent", return_value=53):
            self.assertIn("1-minute load 33.0 exceeds", gate.host_reading()[1])

    def test_a_priority_run_admits_at_once_unless_memory_is_critical(self):
        gate.prioritize(self.root, "primary", 30, False)  # Simon's grant, as `prioritize --pr 2408` records it
        payload = [sys.executable, "-c", "pass"]
        for memory in ({"memory_pressure_level": 2, "mem_available_gib": 0.5}, None):  # warn and low RAM: admit
            with self.under(300, 2, memory):
                self.assertEqual(gate.run_command(self.root, "primary", None, payload, wait_seconds=0), 0)
        with self.under(53, 53, {"memory_pressure_level": 4}):
            with self.assertRaises(gate.Busy) as refused:
                gate.run_command(self.root, "primary", None, payload, wait_seconds=0)
        self.assertIn("memory pressure critical", str(refused.exception))
        self.assertIn("allowance is free", str(refused.exception))
        self.assertNotIn("ended run", str(refused.exception))


class MacHeavyCapTests(unittest.TestCase):
    """One heavy step on the Mac, a second once the first is seen at work and the level is not critical (30 Dec 2026)."""
    setUp = PriorityTests.setUp
    under = MacLoadTests.under
    FREE = {"memory_pressure_level": 1, "mem_available_gib": 9.0}
    def first(self, age):
        token = gate.acquire(self.root, "alpha", os.getpid(), None)
        lease = gate.read_state(self.root)
        gate.write_state(self.root, dict(lease, created=time.time() - age))
        return token

    def second(self, memory, pending=False):
        with self.under(1, 90, self.FREE):
            token = gate.acquire(self.root, "alpha", os.getpid(), None, child_pending=pending)
        try:
            with self.under(1, 90, memory):
                gate.release(self.root, gate.acquire(self.root, "beta", os.getpid(), None))
        finally:
            gate.release(self.root, token, orphan_inspected=pending) if not pending else self.drop()

    def drop(self):
        gate.write_state(self.root, None)

    def test_a_second_step_starts_once_the_first_is_seen_at_work_and_never_at_critical(self):
        for memory in (self.FREE, dict(self.FREE, memory_pressure_level=2), dict(self.FREE, mem_available_gib=5.0),
                       {"memory_pressure_level": 1}):
            with self.subTest(memory=memory):
                self.second(memory)
        for memory, pending, why in ((self.FREE, True, "1 of 1 heavy steps .*not seen at work"),
                                     ({"mem_available_gib": 9.0}, False, "1 of 1 heavy steps .*unread"),
                                     (dict(self.FREE, memory_pressure_level=4), False, "critical")):
            with self.subTest(memory=memory, pending=pending), self.assertRaisesRegex(gate.Busy, why):
                self.second(memory, pending)

    def test_a_third_step_never_starts(self):
        with self.under(1, 90, self.FREE):
            gate.acquire(self.root, "alpha", os.getpid(), None)
            gate.acquire(self.root, "beta", os.getpid(), None)
            with self.assertRaisesRegex(gate.Busy, "2 of 2 heavy steps"):
                gate.acquire(self.root, "gamma", os.getpid(), None)

    def test_a_refused_step_is_one_log_row(self):
        log = Path(os.environ["AGENT_ORCHESTRATOR_LOG"])
        log.unlink(missing_ok=True)
        with self.under(1, 90, self.FREE):
            gate.acquire(self.root, "alpha", os.getpid(), None, child_pending=True)
            with mock.patch.object(gate, "RETRY_SECONDS", 0.01), self.assertRaises(gate.Busy):
                gate.run_command(self.root, "beta", None, [sys.executable, "-c", "pass"], wait_seconds=0.2)
        rows = [r for r in map(json.loads, log.read_text().splitlines()) if r["t"] == "start-refused"]
        self.assertEqual([(r["kind"], r["path"]) for r in rows], [("heavy-cap", "local-capacity")], rows)
        self.assertIn("not seen at work", rows[0]["reason"])
        self.assertIn("alpha", rows[0]["first"])

    def test_status_names_the_heavy_steps_allowed_now(self):
        self.assertEqual(gate.heavy_cap(8, self.FREE, [])[0], 3)   # Linux with 8 cores keeps the ceiling
        with self.under(1, 90, self.FREE):
            self.assertEqual(gate.heavy_cap(8, self.FREE, [])[0], 2)
            self.assertEqual(gate.heavy_cap(8, {}, [])[0], 1)


class MachineSaysNoTests(unittest.TestCase):
    """A simulator is held only by what the machine says is wrong now; a running step ends only at critical."""
    under = MacLoadTests.under
    # The Mac's own refusal rows of 30 Dec 2026, about 03:09 and 03:49, then the 24 Dec 23:53 readings that made the
    # old line, and a warn level with little memory available. No kill, no full disk: each has to start.
    NIGHT = [{"memory_pressure_level": 2, "mem_available_gib": available, "swap_total_gib": total,
              "swap_free_gib": total * free}
             for available, total, free in ((5.4, 17.0, 0.08), (4.6, 17.0, 0.09), (9.0, 9.0, 0.03), (3.0, 10.0, 0.1),
                                            (None, 10.0, 0.1), (1.0, 17.0, 0.09))]
    CRITICAL = {"memory_pressure_level": 4, "mem_available_gib": 9.0}
    FREE = {"memory_pressure_level": 1, "mem_available_gib": 9.0}

    def setUp(self):
        PriorityTests.setUp(self)
        self.reports = Path(self.tmp.name) / "reports"
        self.reports.mkdir()
        for name, value in (("KILL_REPORTS", self.reports),
                            ("CRITICAL_CHECK_S", 0.1), ("CRITICAL_HOLD_S", 0.3)):
            patch = mock.patch.object(gate, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def walk(self, owner="walk"):
        gate.release(self.root, gate.acquire(self.root, owner, os.getpid(), SIM))

    def test_the_nights_readings_start_a_simulator(self):
        for memory in self.NIGHT:
            with self.subTest(memory=memory), self.under(1, 90, memory):
                self.walk()
                gate.claim_sim(self.root, SIM, "walk")
                gate.release_sim(self.root, SIM, "walk")

    def test_critical_keeps_a_simulator_off_the_priority_owner_too(self):
        gate.prioritize(self.root, "primary", 30, False)
        with self.under(1, 90, self.CRITICAL):
            for owner in ("walk", "primary"):
                with self.subTest(owner=owner), self.assertRaisesRegex(gate.Busy, "critical"):
                    self.walk(owner)
            with self.assertRaisesRegex(gate.Busy, "critical"):
                gate.claim_sim(self.root, SIM, "walk")

    def test_a_nearly_full_disk_keeps_a_simulator_off(self):
        def disk(free):
            return mock.patch.object(gate.shutil, "disk_usage",
                                     return_value=mock.Mock(free=free * 1024 ** 3))
        with self.under(1, 90, self.FREE):
            with disk(6), self.assertRaisesRegex(gate.Busy, "disk is nearly full: 6.0 GiB free"):
                self.walk()
            with disk(11):
                self.walk()

    def report(self, coalition=7, reason="vm-pageshortage", age=0):
        path = self.reports / "JetsamEvent-2026-12-30-000000.ips"
        rows = [{"pid": os.getpid(), "name": "python", "coalition": 7},
                {"pid": 99998, "name": "launchd_sim", "coalition": 9},
                {"pid": 99999, "name": "node", "coalition": coalition, "reason": reason}]
        path.write_text(json.dumps({"bug_type": "298"}) + "\n" + json.dumps({"processes": rows}))
        os.utime(path, (time.time() - age, time.time() - age))

    def test_a_kernel_kill_of_ours_in_the_last_minutes_keeps_a_simulator_off(self):
        with self.under(1, 90, self.FREE):
            for coalition in (7, 9):  # this program's own tree, a simulator
                self.report(coalition)
                with self.subTest(coalition=coalition), self.assertRaisesRegex(gate.Busy, "kernel killed node"):
                    self.walk()
            for change in ({"reason": "per-process-limit"}, {"reason": "highwater"}, {"coalition": 8}, {"age": 1200}):
                self.report(**change)
                with self.subTest(change=change):
                    self.walk()
            (self.reports / "JetsamEvent-2026-12-30-000000.ips").write_text("not a report")
            self.walk()

    def test_an_unread_level_holds_only_with_little_or_unread_memory(self):
        for available in (0.4, None):
            unread = {"memory_pressure_level": None, "mem_available_gib": available}
            with self.subTest(available=available), self.under(1, 90, unread), \
                    self.assertRaisesRegex(gate.Busy, "pressure level cannot be read"):
                self.walk()
        with self.under(1, 90, {"memory_pressure_level": None, "mem_available_gib": 9.0}):
            self.walk()
        with self.under(1, 90, self.FREE):  # one more read answers
            self.assertIsNone(gate.machine_reason({"mem_available_gib": 0.4}))

    def test_warn_and_little_memory_refuse_no_heavy_step_and_no_stack(self):
        for memory in self.NIGHT:
            with self.subTest(memory=memory), self.under(1, 90, memory):
                gate.release(self.root, gate.acquire(self.root, "suite", os.getpid(), None))
                gate.stack_memory_guard()
        with self.under(1, 90, self.CRITICAL):
            with self.assertRaisesRegex(gate.Busy, "critical"):
                gate.stack_memory_guard()

    def test_an_unreadable_memory_probe_holds_no_heavy_step_and_no_stack(self):
        unread = {"memory_pressure_level": None, "mem_available_gib": None}
        with self.under(1, 90, unread):
            gate.release(self.root, gate.acquire(self.root, "suite", os.getpid(), None))
            gate.stack_memory_guard()
            with self.assertRaisesRegex(gate.Busy, "cannot be read"):
                self.walk()

    def test_a_full_disk_or_a_kernel_kill_holds_every_heavy_step_on_a_mac(self):
        with self.under(1, 90, self.FREE):
            with mock.patch.object(gate.shutil, "disk_usage", return_value=mock.Mock(free=6 * 1024 ** 3)):
                for held in (lambda: gate.acquire(self.root, "suite", os.getpid(), None), gate.stack_memory_guard):
                    with self.assertRaisesRegex(gate.Busy, "disk is nearly full"):
                        held()
            self.report()
            with self.assertRaisesRegex(gate.Busy, "kernel killed node"):
                gate.acquire(self.root, "suite", os.getpid(), None)

    def test_on_a_mac_a_busy_processor_never_keeps_the_one_simulator_off(self):
        with self.under(97, 5, self.FREE):
            self.walk()

    def test_on_a_mac_a_busy_processor_refuses_no_heavy_step(self):
        with self.under(97, 5, self.FREE):
            gate.release(self.root, gate.acquire(self.root, "suite", os.getpid(), None))
            # still read where a lower step beside the priority is paused: that is his order, not a refusal
            self.assertIn("CPU idle 5% is below", gate.host_reading(processor=True)[1])
        token = gate.acquire(self.root, "suite", os.getpid(), None)
        self.addCleanup(gate.release, self.root, token)
        with self.under(97, 5, self.FREE), self.assertRaisesRegex(gate.Busy, "other heavy work runs here"):
            self.walk()

    # --- a running step at critical ---

    def process(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child

    def other(self, age, child, owner="other", runner=None):
        """A second run's lease; its runner (this process unless named) has said it is ordinary, as a watching run does."""
        runner = runner or os.getpid()
        lease = {"owner": owner, "pid": runner, "pid_start": gate.pid_start(runner) or "gone", "simulator": None,
                 "token": os.urandom(32).hex(), "created": time.time() - age,
                 "child": {"pid": child.pid, "pgid": child.pid, "pid_start": "child start"}, "stages": []}
        gate.secure_root(self.root)
        gate.write_state(self.root, lease, gate.SECOND_SLOT)
        gate.write_hold(self.root, lease["token"], held=False)
        gate.write_rank(self.root, lease["token"], False)
        return lease

    def run_into_critical(self, owner, seconds, command=None):
        """One real run whose command turns the machine critical; (exit, what it said, memory reader)."""
        flag = Path(self.tmp.name) / "critical"
        said = io.StringIO()
        with self.under(1, 90, self.FREE), \
                mock.patch.object(gate.host_platform, "memory_capacity",
                                  side_effect=lambda: dict(self.CRITICAL if flag.exists() else self.FREE)), \
                contextlib.redirect_stderr(said):
            code = gate.run_command(self.root, owner, None, command(flag) if command else [sys.executable, "-c",
                "import time,sys; open(sys.argv[1],'w').close(); time.sleep(float(sys.argv[2]))", str(flag),
                str(seconds)], wait_seconds=0)
        return code, said.getvalue()

    def test_critical_ends_our_newest_step_and_nothing_else(self):
        theirs, unleased = self.process(), self.process()
        lease = self.other(120, theirs)
        began = time.monotonic()
        code, said = self.run_into_critical("walk", 20)
        self.assertEqual(code, self.ENDED, said)
        self.assertLess(time.monotonic() - began, wait_s(15))
        self.assertIn("kern.memorystatus_vm_pressure_level 4 (critical)", said)
        self.assertEqual((theirs.poll(), unleased.poll()), (None, None))
        self.assertEqual(gate.read_state(self.root, slot=gate.SECOND_SLOT), lease)
        self.assertIsNone(gate.read_state(self.root))

    def test_critical_leaves_an_older_step_and_the_priority_step_while_another_is_next(self):
        theirs = self.process()
        self.other(-120, theirs)  # newer than the run under test: it is next, its own runner ends it
        code, said = self.run_into_critical("walk", 1.5)
        self.assertEqual(code, 0, said)
        gate.prioritize(self.root, "primary", 30, False)
        self.other(120, theirs)  # older, but ordinary: it goes before the priority owner's step
        (Path(self.tmp.name) / "critical").unlink()
        code, said = self.run_into_critical("primary", 1.5)
        self.assertEqual(code, 0, said)
        self.assertIsNone(theirs.poll())


    ENDED = 76  # its own code: 75 says the step never started

    def test_an_ended_step_has_its_own_code(self):
        code, said = self.run_into_critical("walk", 20)
        self.assertEqual(code, self.ENDED, said)

    def test_the_priority_sessions_worker_goes_after_every_ordinary_step(self):
        session, agent = "0a1b2c3d-1111-2222-3333-444455556666", "a1b2c3d4e5f60718"
        projects = Path(self.tmp.name) / "projects"
        workspace = gate.checkout_path(Path.cwd())
        transcript = projects / re.sub(r"[^A-Za-z0-9]", "-", workspace) / session / "subagents"
        transcript.mkdir(parents=True)
        (transcript / ("agent-%s.jsonl" % agent)).write_text("{}\n")
        patch = mock.patch.object(gate, "claude_projects_dir", return_value=projects)
        patch.start()
        self.addCleanup(patch.stop)
        gate.prioritize(self.root, session + "-main", 30, False, workspace)
        theirs = self.process()
        self.other(300, theirs, owner="zeta")
        code, said = self.run_into_critical(agent, 1.5)
        self.assertEqual(code, 0, said)
        self.assertIsNone(theirs.poll())

    def lose_once_after_the_verdict(self, name, error):
        """`gate.<name>` fails once, at its first call after a run was told to end."""
        lose = []
        real_end, real = gate.critical_end, getattr(gate, name)

        def verdict(*args):
            since, line = real_end(*args)
            if line:
                lose.append(1)
            return since, line

        def lost(*args, **kwargs):
            if lose:
                lose.pop()
                raise error
            return real(*args, **kwargs)

        for patch in (mock.patch.object(gate, "critical_end", verdict), mock.patch.object(gate, name, lost)):
            patch.start()
            self.addCleanup(patch.stop)

    def no_survivor(self, code, said):
        self.assertEqual(code, self.ENDED, said)
        self.assertIsNone(gate.read_state(self.root), said)

    def test_one_lost_process_reading_still_ends_the_step(self):
        self.lose_once_after_the_verdict("capacity_probe", subprocess.TimeoutExpired("ps", 3))
        self.no_survivor(*self.run_into_critical("walk", 20))

    def test_a_busy_state_lock_still_ends_a_pause_safe_step(self):
        self.lose_once_after_the_verdict("locked", gate.StateLockBusy("state lock is busy"))
        run = gate.run_command
        with mock.patch.object(gate, "run_command", lambda *a, **k: run(*a, **dict(k, pause_safe=True))):
            self.no_survivor(*self.run_into_critical("walk", 20))

    def test_one_lost_process_reading_still_ends_a_pause_safe_step(self):
        self.lose_once_after_the_verdict("capacity_probe", subprocess.TimeoutExpired("ps", 3))
        run = gate.run_command
        with mock.patch.object(gate, "run_command", lambda *a, **k: run(*a, **dict(k, pause_safe=True))):
            self.no_survivor(*self.run_into_critical("walk", 20))

    def test_a_stage_that_ignores_the_stop_is_ended_with_its_run_and_the_simulator_shut(self):
        pid_file = Path(self.tmp.name) / "stage-pid"
        stubborn = ("import os,signal,sys,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    "open(sys.argv[2],'w').write(str(os.getpid())); open(sys.argv[1],'w').close(); time.sleep(30)")
        code, said = self.run_into_critical("walk", 0, command=lambda flag: [
            sys.executable, str(SCRIPT), "--root", str(self.root), "stage", "--timeout-seconds", str(wait_s(30)), "--",
            sys.executable, "-c", stubborn, str(flag), str(pid_file)])
        stage = int(pid_file.read_text())
        self.addCleanup(lambda: gate.group_alive(stage) and os.killpg(stage, signal.SIGKILL))
        self.assertFalse(gate.group_alive(stage), said)
        self.no_survivor(code, said)

    def test_an_ended_run_shuts_its_simulator_though_a_group_still_runs(self):
        token = gate.acquire(self.root, "walk", os.getpid(), SIM)
        with mock.patch.object(gate, "require_groups_stopped", side_effect=gate.Busy("stage group 1 still runs")), \
                mock.patch.object(gate, "shutdown_owned") as shut, \
                mock.patch.object(gate, "CLEANUP_WAIT_SECONDS", 0):
            with self.assertRaises(gate.Busy):
                gate.cleanup_run(self.root, token, SIM, ended=True)
        shut.assert_called_once_with(SIM)

    def test_an_ended_run_leaves_a_simulator_its_lease_no_longer_names(self):
        token = gate.acquire(self.root, "walk", os.getpid(), SIM)
        gate.release(self.root, token)
        gate.acquire(self.root, "next", os.getpid(), SIM)  # another run has the same device now
        with mock.patch.object(gate, "shutdown_owned") as shut, self.assertRaises(gate.GateError):
            gate.cleanup_run(self.root, token, SIM, ended=True)
        shut.assert_not_called()

    def test_no_process_reading_runs_while_a_signal_holds_the_state_lock(self):
        token = gate.acquire(self.root, "walk", os.getpid(), None, child_pending=True)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        start = gate.pid_start(child.pid)
        gate.record_child(self.root, token, child.pid, start)
        held, under_lock = [], []
        real_locked, real_probe = gate.locked, gate.capacity_probe

        @contextlib.contextmanager
        def locked(root):
            with real_locked(root):
                held.append(1)
                try:
                    yield
                finally:
                    held.pop()

        def probe(args, **kwargs):
            if held:
                under_lock.append(args[-1])
            return real_probe(args, **kwargs)

        with mock.patch.object(gate, "locked", locked), mock.patch.object(gate, "capacity_probe", probe):
            self.assertTrue(gate.CooperativeRun(self.root, "walk", token, child, start).signal(signal.SIGTERM))
        self.assertEqual(under_lock, [])

    def test_nobody_is_ended_while_a_lost_runners_step_still_runs(self):
        theirs = self.process()
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        self.other(120, theirs, runner=gone.pid)
        code, said = self.run_into_critical("walk", 1.5)
        self.assertEqual(code, 0, said)
        self.assertIsNone(theirs.poll())

    def test_a_step_that_finished_during_the_reading_reports_its_own_result(self):
        real = gate.critical_end

        def slow(*args):
            since, line = real(*args)
            if line:
                time.sleep(2)
            return since, line

        with mock.patch.object(gate, "critical_end", slow):
            code, said = self.run_into_critical("walk", 1.0)
        self.assertEqual(code, 0, said)

    def test_the_probe_bridge_serves_the_process_tree_reading(self):
        self.assertTrue(sys.modules["capacity_probes"].allowed(["/bin/ps", "-axo", "pid=,ppid="]))


class PriorityAllowanceTests(unittest.TestCase):
    setUp = PriorityTests.setUp

    def test_a_replaced_allowance_names_who_replaced_it(self):
        gate.prioritize(self.root, "primary", 30, False)
        with gate.locked(self.root):
            binding = gate.priority_binding(gate.read_priority(self.root))
        gate.prioritize(self.root, "other", 30, False, replace=True)
        with self.assertRaisesRegex(gate.Busy, r"priority allowance ended: priority replaced: your grant "
                                               r"\(primary\) was replaced by other"):
            gate.check_priority_allowance(self.root, "primary", binding)

    def run_payload(self, code="pass", **kwargs):
        return gate.run_command(self.root, "primary", None, [sys.executable, "-c", code],
                                wait_seconds=0, **kwargs)

    def test_priority_progresses_under_cpu_contention(self):
        gate.prioritize(self.root, "primary", 30, False)
        for idle, load in ((5, 0), (2, 12)):
            marker = Path(self.tmp.name) / "completed"
            with mock.patch.object(gate, "cpu_idle_percent", return_value=idle), \
                 mock.patch.object(gate, "simulator_pressure", return_value=(load, 8)):
                self.assertEqual(self.run_payload("from pathlib import Path; Path(%r).touch()" % str(marker)), 0)
            self.assertTrue(marker.exists())
            marker.unlink()
            self.assertFalse(any(gate.read_state(self.root, slot=s) for s in gate.SLOTS))

        with mock.patch.object(gate, "cpu_idle_percent", return_value=2), \
             mock.patch.object(gate, "simulator_pressure", return_value=(300, 8)), \
             mock.patch.object(gate, "launch_granted") as launch:
            with self.assertRaisesRegex(gate.Busy, "1-minute load 300.0 exceeds"):
                self.run_payload()
            launch.assert_not_called()

    def test_allowed_live_payload_survives_transient_priority_state_lock(self):
        gate.prioritize(self.root, "primary", 30, False)
        marker = Path(self.tmp.name) / "completed"
        original = gate.check_priority_allowance
        ready = threading.Event()
        workers = []
        checks = []

        def hold():
            with gate.locked(self.root):
                ready.set()
                time.sleep(0.08)

        def check(root, owner, binding):
            checks.append(owner)
            if len(checks) == 1:
                worker = threading.Thread(target=hold)
                workers.append(worker)
                worker.start()
                self.assertTrue(ready.wait(1))
            return original(root, owner, binding)

        try:
            with mock.patch.object(gate, "cpu_idle_percent", return_value=5), \
                 mock.patch.object(gate, "RETRY_SECONDS", 1), \
                 mock.patch.object(gate, "CLEANUP_RETRY_SECONDS", 0.01), \
                 mock.patch.object(gate, "check_priority_allowance", side_effect=check):
                code = "from pathlib import Path; import time; time.sleep(0.3); Path(%r).touch()" % str(marker)
                self.assertEqual(self.run_payload(code), 0)
        finally:
            for worker in workers:
                worker.join(1)
        self.assertGreater(len(checks), 1)
        self.assertTrue(marker.exists())
        self.assertIsNone(gate.read_state(self.root))

    def test_allowance_uses_admission_proof_without_repeating_ownership_probe(self):
        gate.prioritize(self.root, "primary", 30, False)
        with mock.patch.object(gate, "cpu_idle_percent", return_value=5), \
             mock.patch.object(gate, "RETRY_SECONDS", 0.05), \
             mock.patch.object(gate, "priority_scope", side_effect=[True, gate.GateError("ownership timeout")]) as match:
            self.assertEqual(self.run_payload("import time; time.sleep(0.25)"), 0)
        match.assert_called_once()

    def test_binding_allows_renewal_but_rejects_changed_or_unknown_scope(self):
        record = {"owner": "primary", "workspaces": ["/workspace"], "expires": time.time() + 60}
        binding = gate.priority_binding(record)
        self.assertTrue(gate.bound_priority_matches(dict(record, expires=time.time() + 3600), binding))
        for replacement in (None, dict(record, owner="other"), dict(record, workspaces=["/other"])):
            self.assertFalse(gate.bound_priority_matches(replacement, binding))
        with mock.patch.object(gate.Path, "cwd", side_effect=OSError("inaccessible")):
            with self.assertRaises(gate.GateError):
                gate.bound_priority_matches(record, binding)

    def test_contention_requires_supervision_and_one_machine_wide_allowance(self):
        gate.prioritize(self.root, "primary", 30, False)
        holder = gate.acquire(self.root, "secondary", os.getpid(), None)
        with mock.patch.object(gate, "cpu_idle_percent", return_value=5):
            self.assertEqual(self.run_payload(), 0)
            self.assertEqual(gate.read_state(self.root)["token"], holder)
            gate.release(self.root, holder)
            for owner, pending, says in (("primary", False, "needs a supervised foreground run"),
                                         ("secondary", True, "only the priority session")):
                with self.assertRaisesRegex(gate.Busy, says):
                    gate.acquire(self.root, owner, os.getpid(), None, child_pending=pending)
            first = gate.acquire(self.root, "primary", os.getpid(), None, child_pending=True)
            gate.prioritize(self.root, "replacement", 30, False, replace=True)
            with self.assertRaises(gate.Busy):
                gate.acquire(self.root, "replacement", os.getpid(), None, child_pending=True)
            self.assertEqual(gate.read_state(self.root)["token"], first)
            self.assertEqual(gate.allowance_token(self.root), first)
            gate.prioritize(self.root, "primary", 30, False, replace=True)
            with self.assertRaisesRegex(gate.Busy, "priority allowance is held by holder=primary"):
                gate.acquire(self.root, "primary", os.getpid(), None, child_pending=True)

    def test_prioritized_simulator_run_with_stages_is_admitted_under_cpu_contention(self):
        gate.prioritize(self.root, "primary", 30, False)
        staged = [sys.executable, str(SCRIPT), "stage", "--timeout-seconds", "5", "--", sys.executable, "-c", "pass"]
        with mock.patch.object(gate, "cpu_idle_percent", return_value=5), \
             mock.patch.object(gate, "shutdown_owned") as shutdown:
            self.assertEqual(gate.run_command(self.root, "primary", SIM, staged, wait_seconds=0), 0)
        shutdown.assert_called_once_with(SIM)
        self.assertIsNone(gate.read_state(self.root))
        self.assertIsNone(gate.allowance_token(self.root))

    def test_non_priority_simulator_run_still_defers_under_cpu_contention(self):
        gate.prioritize(self.root, "primary", 30, False)
        with mock.patch.object(gate, "cpu_idle_percent", return_value=5), \
             mock.patch.object(gate, "launch_granted") as launch:
            with self.assertRaisesRegex(gate.Busy, "only the priority session"):
                gate.run_command(self.root, "secondary", SIM, ["unused"], wait_seconds=0)
            launch.assert_not_called()
        self.assertIsNone(gate.read_state(self.root))

    def test_compute_allowance_runs_beside_native_simulator_and_releases_only_itself(self):
        PriorityTests.hold_bridge(self)
        native = gate.acquire(self.root, "native", os.getpid(), SIM, allow_bridge=True)
        before = gate.read_state(self.root)
        gate.prioritize(self.root, "primary", 30, False)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]), \
             mock.patch.object(gate, "cpu_idle_percent", return_value=2):
            self.assertEqual(self.run_payload(resource="compute"), 0)
            self.assertEqual(gate.read_state(self.root), before)
            self.assertEqual(gate.read_state(self.root)["token"], native)
            self.assertIsNone(gate.allowance_token(self.root))

    def test_contention_never_exceeds_slot_cap(self):
        for owner in ("one", "two", "three"):
            gate.acquire(self.root, owner, os.getpid(), None)
        gate.prioritize(self.root, "primary", 30, False)
        with mock.patch.object(gate, "cpu_idle_percent", return_value=5):
            with self.assertRaisesRegex(gate.Busy, "all 3 heavy slots busy"):
                self.run_payload()
        self.assertIsNone(gate.allowance_token(self.root))

    def test_unknown_cpu_or_load_never_launches_payload(self):
        gate.prioritize(self.root, "primary", 30, False)
        for probe in ("cpu_idle_percent", "simulator_pressure"):
            with mock.patch.object(gate, probe, side_effect=gate.ProbeFailed("unknown")), \
                 mock.patch.object(gate, "launch_granted") as launch:
                with self.assertRaises(gate.Busy):
                    self.run_payload()
                launch.assert_not_called()

    def test_allowance_honours_max_min_and_releases_owned_group_at_it(self):
        gate.prioritize(self.root, "primary", 30, False)
        for resource in ("native", "compute"):
            err = io.StringIO()
            with mock.patch.object(gate, "cpu_idle_percent", return_value=5), \
                 contextlib.redirect_stderr(err):
                self.assertEqual(self.run_payload(max_seconds=7200, resource=resource), 0)
            self.assertIn("runs up to --max-min (7200 seconds)", err.getvalue())
            err = io.StringIO()
            with mock.patch.object(gate, "cpu_idle_percent", return_value=5), \
                 contextlib.redirect_stderr(err):
                self.assertEqual(self.run_payload("import time; time.sleep(30)", max_seconds=1, resource=resource),
                                 gate.TIMEOUT)
            self.assertIn("exceeded its --max-min limit of 1 seconds", err.getvalue())
            self.assertIsNone(gate.read_state(self.root))

    def test_expiry_during_allowance_stops_and_cleans_record(self):
        # Expire only after the payload has started: a wall-clock expiry raced a loaded host's admission.
        gate.prioritize(self.root, "primary", 30, False)
        marker = Path(self.tmp.name) / "started"
        original = gate.check_priority_allowance

        def check(root, owner, binding):
            if marker.exists():
                with gate.locked(root):
                    record = gate.read_priority(root)
                    if record:
                        record["expires"] = time.time() - 1
                        gate.write_priority(root, record)
            return original(root, owner, binding)
        with mock.patch.object(gate, "cpu_idle_percent", return_value=5), \
             mock.patch.object(gate, "RETRY_SECONDS", 0.05), \
             mock.patch.object(gate, "check_priority_allowance", side_effect=check):
            code = "from pathlib import Path; import time; Path(%r).touch(); time.sleep(30)" % str(marker)
            self.assertEqual(self.run_payload(code, max_seconds=20), gate.BUSY)
        self.assertTrue(marker.exists())
        self.assertIsNone(gate.read_priority(self.root))
        self.assertIsNone(gate.read_state(self.root))

    def test_expired_or_cleared_priority_has_no_allowance(self):
        for clear in (False, True):
            gate.prioritize(self.root, "primary", 30, False)
            if clear:
                gate.prioritize(self.root, "primary", 30, True)
            else:
                record = gate.read_priority(self.root)
                record["expires"] = time.time() - 1
                gate.write_priority(self.root, record)
            with mock.patch.object(gate, "cpu_idle_percent", return_value=5):
                with self.assertRaises(gate.Busy):
                    self.run_payload()
            self.assertIsNone(gate.read_priority(self.root))

    def test_wait_limit_error_names_minutes(self):
        with self.assertRaisesRegex(gate.GateError, r"--wait-min must be 0..60 minutes \(got 90\)"):
            gate.run_command(self.root, "primary", None, ["unused"], wait_seconds=90 * 60)

    def test_explicit_migration_preserves_priority_owner_and_expiry(self):
        gate.secure_root(self.root)
        old = {"owner": "primary", "expires": time.time() + 120}
        (self.root / "priority.json").write_text(json.dumps(old))
        self.assertIsNone(gate.read_priority(self.root)["workspaces"])
        gate.migrate(self.root, self.tmp.name)
        self.assertEqual(gate.read_priority(self.root), dict(old, workspaces=[str(Path(self.tmp.name).resolve())]))
        self.assertEqual(json.loads((self.root / "priority.json").read_text()), old)

    def test_single_workspace_scope_preserves_live_grant_without_rewriting(self):
        gate.prioritize(self.root, "primary", 30, False, self.tmp.name)
        record = gate.read_priority(self.root)
        path = self.root / "priority-session.json"
        path.write_text(json.dumps({"grant": gate.priority_grant(record), "workspace": self.tmp.name}))
        before = {name: (self.root / name).read_bytes()
                  for name in ("priority.json", "priority-session.json")}
        self.assertEqual(gate.read_priority(self.root), dict(record, workspaces=[self.tmp.name]))
        for name, content in before.items():
            self.assertEqual((self.root / name).read_bytes(), content)

    def test_single_workspace_scope_rejects_malformed_records(self):
        gate.prioritize(self.root, "primary", 30, False, self.tmp.name)
        grant = gate.priority_grant(gate.read_priority(self.root))
        path = self.root / "priority-session.json"
        scopes = [{"grant": grant, "workspace": value}
                  for value in (None, [], {}, 1, "", "relative", "/a/../b", "/a\nb", "/a\rb", "/a\tb")]
        scopes += [{"grant": grant, "workspace": self.tmp.name, "workspaces": [self.tmp.name]},
                   {"grant": "invalid", "workspace": self.tmp.name},
                   {"grant": grant, "workspace": self.tmp.name, "extra": True}]
        for scope in scopes:
            with self.subTest(scope=scope):
                raw = json.dumps(scope)
                path.write_text(raw)
                with self.assertRaisesRegex(gate.GateError, "scope is corrupt"):
                    gate.read_priority(self.root)
                self.assertEqual(path.read_text(), raw)

    def test_single_workspace_scope_never_transfers_to_a_replacement_grant(self):
        gate.prioritize(self.root, "primary", 30, False, self.tmp.name)
        record = gate.read_priority(self.root)
        path = self.root / "priority-session.json"
        path.write_text(json.dumps({"grant": gate.priority_grant(record), "workspace": self.tmp.name}))
        replacement = {"owner": "other", "expires": time.time() + 60}
        (self.root / "priority.json").write_text(json.dumps(replacement))
        self.assertEqual(gate.read_priority(self.root), dict(replacement, workspaces=None))
        self.assertEqual(path.read_text(), "")

    def test_old_supervisor_replacement_cannot_transfer_session_scope(self):
        gate.prioritize(self.root, "primary", 30, False, self.tmp.name)
        self.assertEqual(set(json.loads((self.root / "priority.json").read_text())), {"owner", "expires"})
        replacement = {"owner": "other", "expires": time.time() + 60}
        (self.root / "priority.json").write_text(json.dumps(replacement))
        self.assertIsNone(gate.read_priority(self.root)["workspaces"])
        self.assertEqual((self.root / "priority-session.json").read_text(), "")

    def test_clear_and_expiry_remove_session_scope(self):
        for clear in (False, True):
            gate.prioritize(self.root, "primary", 30, False, self.tmp.name)
            if clear:
                gate.prioritize(self.root, "primary", 30, True)
            else:
                record = gate.read_priority(self.root)
                record["expires"] = time.time() - 1
                gate.write_priority(self.root, record)
            self.assertIsNone(gate.read_priority(self.root))
            self.assertEqual((self.root / "priority-session.json").read_text(), "")


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "capacity"
        gate.secure_root(self.root)
        for name, value in (("observe_booted", []), ("simulator_pressure", (0, 8)), ("cpu_idle_percent", 90), ("live_session_cwds", ["/w/alpha", "/w/beta"])):
            patch = mock.patch.object(gate, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def lines(self, text):
        with mock.patch.object(gate, "host_fixture", side_effect=lambda key, default: text if key == "ps" else default):
            return gate.watchdog_lines(self.root)

    def test_hot_simulator_process_is_flagged_with_its_owner(self):
        gate.claim_sim(self.root, SIM, "alpha")
        text = ps_text((500, 1, "3.7", "05:00", LAUNCHD % SIM),
                       (501, 500, "312.0", "04:58", RUNTIME),
                       (502, 500, "20.0", "04:58", "/x/RuntimeRoot/usr/libexec/backboardd"))
        hot = [line for line in self.lines(text) if "HOT" in line]
        self.assertEqual(len(hot), 1, hot)
        self.assertIn("pid=501 SpringBoard cpu=312%", hot[0])
        self.assertIn("simulator=%s owner=alpha" % SIM, hot[0])
        self.assertIn("xcrun simctl shutdown %s" % SIM, hot[0])

    def test_young_or_cool_processes_are_not_flagged(self):
        text = ps_text((600, 1, "3.0", "00:30", LAUNCHD % SIM2),
                       (601, 600, "480.0", "00:29", RUNTIME),
                       (700, 1, "199.0", "01-02:00:00", "/usr/bin/some-daemon"))
        self.assertFalse([line for line in self.lines(text) if "HOT" in line])

    def test_any_hot_process_is_flagged_not_only_simulators(self):
        text = ps_text((800, 1, "250.0", "10:00", "/usr/local/bin/node vitest"))
        hot = [line for line in self.lines(text) if "HOT" in line]
        self.assertEqual(len(hot), 1)
        self.assertIn("pid=800 node", hot[0])
        self.assertNotIn("simulator=", hot[0])

    def test_booted_simulator_without_a_lease_and_an_idle_claim_are_flagged(self):
        gate.claim_sim(self.root, SIM2, "beta")
        lines = self.lines(ps_text((900, 1, "1.0", "10:00", LAUNCHD % SIM)))
        self.assertTrue(any("simulator %s is booted with no lease" % SIM in line for line in lines), lines)
        self.assertTrue(any("simulator claim %s owner=beta is idle" % SIM2 in line for line in lines), lines)

    def test_a_leased_booted_simulator_is_not_flagged_as_unleased(self):
        gate.acquire(self.root, "alpha", os.getpid(), SIM)
        lines = self.lines(ps_text((900, 1, "1.0", "10:00", LAUNCHD % SIM)))
        self.assertEqual(lines, ["watchdog: clear"])

    def test_more_than_one_test_browser_is_flagged_and_helpers_do_not_count(self):
        one = ps_text((1000, 1, "5.0", "10:00", BROWSER % 9222), (1001, 1000, "5.0", "10:00", HELPER))
        self.assertEqual(self.lines(one), ["watchdog: clear"])
        two = ps_text((1000, 1, "5.0", "10:00", BROWSER % 9222), (1002, 1, "5.0", "10:00", BROWSER % 9223))
        self.assertTrue(any("2 Chrome for Testing instances (pids 1000,1002)" in line for line in self.lines(two)))

    def test_status_and_watchdog_cli_print_the_flag(self):
        env_host = {"ps": ps_text((500, 1, "3.7", "05:00", LAUNCHD % SIM), (501, 500, "400.0", "03:00", RUNTIME))}
        runner = PriorityTests("cli")
        runner.tmp, runner.root = self.tmp, self.root
        status = runner.cli("status", host=env_host)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("watchdog: HOT pid=501 SpringBoard", status.stdout)
        self.assertIn("simulators in use: 0 of 1", status.stdout)
        watchdog = runner.cli("watchdog", host=env_host)
        self.assertIn("watchdog: HOT pid=501", watchdog.stdout)
        self.assertNotIn("heavy slot", watchdog.stdout)

    def test_elapsed_parses_every_ps_shape(self):
        self.assertEqual(gate.parse_elapsed("01:05"), 65)
        self.assertEqual(gate.parse_elapsed("02:00:01"), 7201)
        self.assertEqual(gate.parse_elapsed("3-00:00:00"), 3 * 86400)


class ReclaimTests(unittest.TestCase):
    """reclaim-sim acts only on an unleased simulator whose claim owner has no live session."""

    RECLAIM = "reclaim-sim --udid %s"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "capacity"
        gate.secure_root(self.root)
        self.sessions = ["/w/alpha/apps/ios"]
        self.devices = {SIM: "Booted"}
        for name, value in (("simulator_pressure", (0, 8)), ("cpu_idle_percent", 90)):
            patch = mock.patch.object(gate, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(gate, "live_session_cwds", side_effect=lambda: list(self.sessions))
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(gate, "probe_devices", side_effect=lambda: dict(self.devices))
        patch.start()
        self.addCleanup(patch.stop)
        self.real_run = subprocess.run
        self.xcrun = mock.patch.object(gate.subprocess, "run", side_effect=self.fake_xcrun)
        self.calls = self.xcrun.start()
        self.addCleanup(self.xcrun.stop)
        self.claim(SIM, "harbor")

    def fake_xcrun(self, command, **kwargs):
        if command[0] != "/usr/bin/xcrun":
            return self.real_run(command, **kwargs)  # only xcrun is stubbed; no real simulator is touched
        self.assertEqual(command[:3], ["/usr/bin/xcrun", "simctl", "shutdown"], command)
        self.devices[command[3]] = "Shutdown"
        return mock.Mock(returncode=0)

    def assert_no_xcrun(self):
        self.assertEqual([call for call in self.calls.call_args_list if call.args[0][0] == "/usr/bin/xcrun"], [])

    def claim(self, udid, owner):
        gate.write_claims(self.root, dict(gate.read_claims(self.root), **{udid: owner}),
                          {udid: "/w/" + owner})

    def test_old_label_only_claim_is_unknown_with_live_sessions_and_reclaimable_without_them(self):
        (self.root / "claims.json").write_text(json.dumps({SIM: "harbor"}))
        with self.assertRaisesRegex(gate.GateError, "workspace is unknown"):
            gate.reclaim_sim(self.root, SIM)
        self.assertEqual(gate.reclaim_hint(self.root, [None] * gate.HEAVY_SLOTS, SIM), "")
        self.assert_no_xcrun()
        self.assertEqual(gate.read_claims(self.root), {SIM: "harbor"})
        self.sessions = []
        gate.reclaim_sim(self.root, SIM)
        self.assertEqual(gate.read_claims(self.root), {})

    def test_claim_workspace_receipt_survives_other_claim_writes_and_cannot_be_rehomed(self):
        gate.write_claims(self.root, {SIM: "harbor"})
        self.assertEqual(gate.claim_workspace(self.root, SIM), "/w/harbor")
        with mock.patch.object(gate, "observe_booted", return_value=[]):
            gate.claim_sim(self.root, SIM, "harbor")
        self.assertEqual(gate.claim_workspace(self.root, SIM), "/w/harbor")
        gate.write_claims(self.root, {})
        self.assertIsNone(gate.claim_workspace(self.root, SIM))

    def test_new_claim_records_workspace_without_changing_owner_label_api(self):
        gate.write_claims(self.root, {})
        with mock.patch.object(gate, "observe_booted", return_value=[]):
            gate.claim_sim(self.root, SIM, "custom-owner")
        self.assertEqual(gate.read_claims(self.root), {SIM: "custom-owner"})
        workspace = gate.claim_workspace(self.root, SIM)
        self.assertTrue(Path(workspace).is_absolute())
        self.sessions = [workspace]
        with self.assertRaisesRegex(gate.GateError, "live session"):
            gate.reclaim_sim(self.root, SIM)
        self.assert_no_xcrun()

    def test_malformed_workspace_receipts_block_reclamation(self):
        for workspace in ("relative", "/w/../other", "/w/one\n/w/two", None):
            with self.subTest(workspace=workspace):
                (self.root / "claims.json").write_text(json.dumps({SIM: {"owner": "harbor", "workspace": workspace}}))
                with self.assertRaisesRegex(gate.GateError, "claims are corrupt"):
                    gate.reclaim_sim(self.root, SIM)
                self.assert_no_xcrun()

    def test_claim_without_git_workspace_keeps_unknown_provenance(self):
        gate.write_claims(self.root, {})
        with mock.patch.object(gate, "observe_booted", return_value=[]), \
             mock.patch.object(gate.subprocess, "run", return_value=mock.Mock(returncode=128)):
            gate.claim_sim(self.root, SIM, "harbor")
        self.assertIsNone(gate.claim_workspace(self.root, SIM))
        with self.assertRaisesRegex(gate.GateError, "workspace is unknown"):
            gate.reclaim_sim(self.root, SIM)
        self.assert_no_xcrun()

    def test_refuses_while_the_claim_owner_has_a_live_session(self):
        self.sessions = ["/w/harbor/apps/ios"]
        with self.assertRaises(gate.GateError) as refused:
            gate.reclaim_sim(self.root, SIM)
        self.assertIn("claimed by harbor, which has a live session", str(refused.exception))
        self.assertEqual(gate.read_claims(self.root), {SIM: "harbor"})
        self.assert_no_xcrun()

    def test_refuses_while_a_lease_holds_the_simulator(self):
        token = None
        with mock.patch.object(gate, "observe_booted", return_value=[]):
            token = gate.acquire(self.root, "harbor", os.getpid(), SIM)
        with self.assertRaises(gate.GateError) as refused:
            gate.reclaim_sim(self.root, SIM)
        self.assertIn("holds a lease", str(refused.exception))
        self.assertIn("holder=harbor", str(refused.exception))
        self.assertEqual(gate.read_claims(self.root), {SIM: "harbor"})
        self.assertEqual(gate.read_state(self.root)["token"], token)
        self.assert_no_xcrun()

    def test_refuses_an_unclaimed_or_legacy_claimed_simulator(self):
        with self.assertRaises(gate.GateError) as refused:
            gate.reclaim_sim(self.root, SIM2)
        self.assertIn("has no claim", str(refused.exception))
        with mock.patch.object(gate, "legacy_claims", return_value={SIM: "old"}):
            with self.assertRaises(gate.GateError) as refused:
                gate.reclaim_sim(self.root, SIM)
        self.assertIn("legacy claim", str(refused.exception))
        self.assert_no_xcrun()

    def test_a_failed_session_probe_is_never_read_as_an_ended_owner(self):
        with mock.patch.object(gate, "live_session_cwds", side_effect=gate.GateError("live-session probe failed")):
            with self.assertRaises(gate.GateError):
                gate.reclaim_sim(self.root, SIM)
            self.assertEqual(gate.reclaim_hint(self.root, [None] * gate.HEAVY_SLOTS, SIM), "")
        self.assertEqual(gate.read_claims(self.root), {SIM: "harbor"})
        self.assert_no_xcrun()

    def test_succeeds_for_an_ended_owner_without_a_lease_and_never_deletes(self):
        message = gate.reclaim_sim(self.root, SIM.lower())
        self.assertEqual([call.args[0] for call in self.calls.call_args_list if call.args[0][0] == "/usr/bin/xcrun"],
                         [["/usr/bin/xcrun", "simctl", "shutdown", SIM]])
        self.assertEqual(self.devices, {SIM: "Shutdown"})  # shut down, still present: never deleted or erased
        self.assertEqual(gate.read_claims(self.root), {})
        self.assertIn("claim by harbor dropped", message)
        record = json.loads((self.root / "telemetry.jsonl").read_text().splitlines()[-1])
        self.assertEqual((record["event"], record["udid"], record["owner"]), ("reclaim-sim", SIM, "harbor"))

    def test_an_ended_owner_with_an_already_shut_down_simulator_only_drops_the_claim(self):
        self.devices = {SIM: "Shutdown"}
        gate.reclaim_sim(self.root, SIM)
        self.assert_no_xcrun()
        self.assertEqual(gate.read_claims(self.root), {})

    def test_a_shutdown_that_does_not_confirm_keeps_the_claim(self):
        self.calls.side_effect = lambda command, **kw: (mock.Mock(returncode=1) if command[0] == "/usr/bin/xcrun"
                                                        else self.real_run(command, **kw))
        with self.assertRaises(gate.GateError):
            gate.reclaim_sim(self.root, SIM)
        self.assertEqual(gate.read_claims(self.root), {SIM: "harbor"})

    def test_run_refusal_and_watchdog_print_the_command_only_for_an_ended_owner(self):
        command = self.RECLAIM % SIM
        ps = ps_text((900, 1, "1.0", "10:00", LAUNCHD % SIM))
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy) as ended:
                gate.acquire(self.root, "beta", os.getpid(), SIM2)
            self.assertIn(SIM, str(ended.exception))
            self.assertIn("claim owner harbor has no live session; reclaim it: python3 ~/.agents/bin/local-capacity.py " + command,
                          str(ended.exception))
            with self.assertRaises(gate.Busy) as capped:
                gate.claim_sim(self.root, SIM2, "beta")
            self.assertIn(command, str(capped.exception))
            with mock.patch.object(gate, "host_fixture", side_effect=lambda key, default: ps if key == "ps" else default):
                lines = gate.watchdog_lines(self.root)
        self.assertTrue(any("booted with no lease (claim owner=harbor); claim owner harbor has no live session; reclaim it:" in line
                            and command in line for line in lines), lines)
        self.sessions = ["/w/harbor"]
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy) as live:
                gate.acquire(self.root, "beta", os.getpid(), SIM2)
            with mock.patch.object(gate, "host_fixture", side_effect=lambda key, default: ps if key == "ps" else default):
                lines = gate.watchdog_lines(self.root)
        self.assertNotIn("reclaim-sim", str(live.exception))
        self.assertTrue(any("that owner runs xcrun simctl shutdown %s then release-sim" % SIM in line for line in lines), lines)
        self.assertFalse(any("reclaim-sim" in line for line in lines), lines)

    def test_hot_process_and_idle_claim_lines_print_the_command_for_an_ended_owner_only(self):
        command = self.RECLAIM % SIM
        hot = ps_text((500, 1, "3.7", "05:00", LAUNCHD % SIM), (501, 500, "312.0", "04:58", RUNTIME))
        idle = ps_text()
        with mock.patch.object(gate, "host_fixture", side_effect=lambda key, default: hot if key == "ps" else default):
            lines = gate.watchdog_lines(self.root)
        self.assertTrue(any("HOT pid=501" in line and command in line for line in lines), lines)
        with mock.patch.object(gate, "host_fixture", side_effect=lambda key, default: idle if key == "ps" else default):
            lines = gate.watchdog_lines(self.root)
        self.assertTrue(any("simulator claim %s owner=harbor is idle" % SIM in line and command in line for line in lines), lines)
        self.sessions = ["/w/harbor"]
        with mock.patch.object(gate, "host_fixture", side_effect=lambda key, default: idle if key == "ps" else default):
            lines = gate.watchdog_lines(self.root)
        self.assertTrue(any("release it: local-capacity.py release-sim" in line for line in lines), lines)
        self.assertFalse(any("reclaim-sim" in line for line in lines), lines)

    def test_cli_refuses_a_live_owner_and_reclaims_an_ended_one(self):
        runner = PriorityTests("cli")
        runner.tmp, runner.root = self.tmp, self.root
        shutdown = {"devices": {"iOS": [{"udid": SIM, "state": "Shutdown"}]}}

        def cli(host):
            (self.root / "booted.json").write_text(json.dumps(shutdown))
            return runner.cli("reclaim-sim", "--udid", SIM, host=host)
        self.xcrun.stop()
        try:
            refused = cli({"sessions": ["/w/harbor"]})
            self.assertEqual(refused.returncode, 1, refused.stderr)
            self.assertIn("live session", refused.stderr)
            self.assertEqual(gate.read_claims(self.root), {SIM: "harbor"})
            done = cli({"sessions": []})
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("claim by harbor dropped", done.stdout)
            self.assertEqual(gate.read_claims(self.root), {})
        finally:
            self.xcrun.start()


class StackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "capacity"
        self.host = {"stacks": [], "vm_gib": 7.75, "sessions": [], "activity": {}}
        # vm_gib is a Docker VM of its own; on Linux Docker shares the host's memory, and the cap with it (test_cap_derives...).
        for name, value in (("simulator_pressure", (0, 8)), ("cpu_idle_percent", 90), ("docker_shares_host", False)):
            patch = mock.patch.object(gate, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(gate, "host_fixture", side_effect=lambda key, default: self.host.get(key, default))
        patch.start()
        self.addCleanup(patch.stop)
        self.docker = mock.patch.object(gate, "docker_json_lines", return_value="")
        self.calls = self.docker.start()
        self.addCleanup(self.docker.stop)
        refusal = mock.patch.object(gate, "stop_refusal", return_value=None)  # docker is the mock above
        refusal.start()
        self.addCleanup(refusal.stop)

    def running(self, *workspaces, supabase=True):
        self.host["stacks"] = [{"project": Path(ws).name, "workdir": ws, "supabase": supabase} for ws in workspaces]

    def test_past_the_unmeasured_count_a_mac_starts_one_stack_at_a_time(self):
        self.running("/w/a", "/w/b")
        self.host["sessions"] = ["/w/a", "/w/b", "/w/c", "/w/d"]
        gate.stack_acquire(self.root, "alpha", "/w/a")
        gate.stack_acquire(self.root, "beta", "/w/b")
        with self.assertRaisesRegex(gate.Busy, "2 of 2 local dev stacks"):  # Linux keeps the count
            gate.stack_acquire(self.root, "gamma", "/w/c")
        normal = {"memory_pressure_level": 1, "mem_available_gib": 9.0}
        with mock.patch.object(gate, "load_counts_io", return_value=True), \
                mock.patch.object(gate.host_platform, "memory_capacity", return_value=normal):
            gate.stack_acquire(self.root, "gamma", "/w/c")
            with self.assertRaisesRegex(gate.Busy, "not seen at work"):  # /w/c is not up yet
                gate.stack_acquire(self.root, "delta", "/w/d")
            self.running("/w/a", "/w/b", "/w/c")
            gate.stack_acquire(self.root, "delta", "/w/d")

    def test_an_owner_starting_its_next_stack_stops_the_previous_one(self):
        """stack-acquire for a new workspace stops the same owner's other leased stack (volumes kept), unless it
        carries a keep marker or --keep-previous; another owner's stack is never stopped."""
        self.running("/w/a", "/w/b")
        self.host["sessions"] = ["/w/b", "/w/d", "/w/e"]  # live, so only the hand-off can stop anything
        gate.stack_acquire(self.root, "alpha", "/w/a")
        gate.stack_acquire(self.root, "beta", "/w/b")

        def stopped(project):  # the containers go, as docker stop + prune would leave them
            self.host["stacks"] = [st for st in self.host["stacks"] if st["project"] != project]
        with mock.patch.object(gate, "stop_stack", side_effect=stopped) as stop:
            lines = gate.stack_acquire(self.root, "alpha", "/w/c")
        stop.assert_called_once_with("a")
        self.assertTrue(any("handed off" in line for line in lines))
        self.assertEqual(sorted(gate.read_stack_leases(self.root)), ["/w/b", "/w/c"])
        gate.stack_release(self.root, "/w/b")
        self.running("/w/c")
        gate.stack_keep(self.root, "/w/c", 2)
        with mock.patch.object(gate, "stop_stack", side_effect=stopped) as stop:
            gate.stack_acquire(self.root, "alpha", "/w/d")  # /w/c carries a keep marker
            stop.assert_not_called()
            gate.stack_release(self.root, "/w/c")
            self.running("/w/d")  # released after its stop, as the protocol orders
            gate.stack_acquire(self.root, "alpha", "/w/e", keep_previous=True)
            stop.assert_not_called()
        self.assertEqual(sorted(gate.read_stack_leases(self.root)), ["/w/d", "/w/e"])

    def test_cap_derives_from_the_docker_vm(self):
        self.assertEqual(gate.max_stacks(7.75), 2)
        rest = {"total": 0.6, "stacks": {"/w/a": 0.6}}
        for ram, shared, want in ((7.1, True, 1), (15.6, True, 3), (7.1, False, 6)):
            with mock.patch.object(gate, "docker_vm_gib", return_value=ram), \
                    mock.patch.object(gate, "stack_usage", return_value=rest), \
                    mock.patch.object(gate, "docker_shares_host", return_value=shared):
                self.assertEqual(gate.stack_ceiling({"/w/a": {}}, {"/w/a": "x"})[0], want, (ram, shared))
        self.assertEqual(gate.max_stacks(4), 1)
        self.assertEqual(gate.max_stacks(64), gate.STACK_CEILING)
        self.assertEqual(gate.max_stacks(None), 1)
        self.assertEqual(gate.max_stacks(None, {"total": 1, "stacks": {"/w/a": 1}}), 1)

    def test_measured_cap_follows_docker_memory_with_one_stack_in_reserve(self):
        # Two stacks using 2.9 of a 7.75 GiB VM leave room for three more at 1.45 GiB; one stays in reserve.
        two = {"total": 2.9, "stacks": {"/w/a": 1.45, "/w/b": 1.45}}
        self.assertEqual(gate.max_stacks(7.75, two), 4)
        self.assertEqual(gate.max_stacks(7.75, two, starting=1), 4)
        # Any container's memory counts, stack or not, and the largest stack sets the size of the next one.
        self.assertEqual(gate.max_stacks(7.75, {"total": 5.0, "stacks": {"/w/a": 1.45, "/w/b": 1.45}}), 2)
        self.assertEqual(gate.max_stacks(7.75, {"total": 6.5, "stacks": {"/w/a": 3.0, "/w/b": 3.5}}), 2)
        # A stack still booting never claims less than STACK_MIN_GIB, and the cap is never below 1.
        self.assertEqual(gate.max_stacks(4, {"total": 0.2, "stacks": {"/w/a": 0.2}}), 3)
        self.assertEqual(gate.max_stacks(2, {"total": 1.9, "stacks": {"/w/a": 1.9}}), 1)
        # No running stack measured: the budgeted rule.
        self.assertEqual(gate.max_stacks(7.75, {"total": 2.1, "stacks": {}}), 2)

    def test_third_stack_is_admitted_when_measured_memory_has_room(self):
        now = time.time()
        self.host["activity"] = {"/w/a": now, "/w/b": now}
        self.running("/w/a", "/w/b")
        self.host["stack_usage"] = {"total": 2.9, "stacks": {"/w/a": 1.45, "/w/b": 1.45}}
        gate.stack_acquire(self.root, "gamma", "/w/c")
        self.assertEqual(gate.read_stack_leases(self.root)["/w/c"]["owner"], "gamma")
        self.host["stack_usage"] = {"total": 6.4, "stacks": {"/w/a": 3.2, "/w/b": 3.2}}
        with self.assertRaises(gate.Busy) as refused:
            gate.stack_acquire(self.root, "delta", "/w/d")
        self.assertIn("3 of 3 local dev stacks in use", str(refused.exception))

    def test_stack_usage_sums_each_stacks_containers_and_falls_back_on_a_gap(self):
        rows = [{"ID": "aaaaaaaaaaaa", "Labels": "com.supabase.cli.project=a,com.supabase.cli.workdir=/w/a"},
                {"ID": "bbbbbbbbbbbb", "Labels": "com.supabase.cli.project=a,com.supabase.cli.workdir=/w/a"},
                {"ID": "cccccccccccc", "Labels": "com.docker.compose.project=b,com.docker.compose.project.working_dir=/w/b"},
                {"ID": "dddddddddddd", "Labels": ""}]
        stats = [{"ID": "aaaaaaaaaaaa", "MemUsage": "1GiB / 7.75GiB"},
                 {"ID": "bbbbbbbbbbbb", "MemUsage": "512MiB / 7.75GiB"},
                 {"ID": "cccccccccccc", "MemUsage": "256MiB / 7.75GiB"},
                 {"ID": "dddddddddddd", "MemUsage": "2.12GiB / 7.75GiB"}]
        lines = lambda items: "\n".join(json.dumps(item) for item in items) + "\n"
        self.host["stacks"] = None  # read docker, not the fixture
        self.docker.stop()
        with mock.patch.object(gate, "docker_json_lines",
                               side_effect=lambda args: lines(rows if args[0] == "ps" else stats)):
            running = gate.observe_stacks()
            self.assertEqual(running["/w/a"]["ids"], ["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
            usage = gate.stack_usage(running)
        self.assertAlmostEqual(usage["total"], 3.87, places=2)
        self.assertEqual(usage["stacks"], {"/w/a": 1.5, "/w/b": 0.25})
        with mock.patch.object(gate, "docker_json_lines",
                               side_effect=lambda args: lines(rows if args[0] == "ps" else stats[:2])):
            self.assertIsNone(gate.stack_usage(gate.observe_stacks()))
        with mock.patch.object(gate, "docker_json_lines", side_effect=ValueError("docker stats failed")):
            self.assertIsNone(gate.stack_usage({"/w/a": {"project": "a", "supabase": True, "ids": ["aaaaaaaaaaaa"]}}))
        self.docker.start()

    def test_third_stack_is_refused_naming_the_two_and_a_running_one_is_readmitted(self):
        now = time.time()
        self.host["activity"] = {"/w/a": now, "/w/b": now}
        self.running("/w/a", "/w/b")
        with self.assertRaises(gate.Busy) as refused:
            gate.stack_acquire(self.root, "gamma", "/w/c")
        self.assertIn("2 of 2 local dev stacks in use", str(refused.exception))
        self.assertIn("/w/a", str(refused.exception))
        gate.stack_acquire(self.root, "alpha", "/w/a")

    def test_fresh_leases_count_before_containers_appear(self):
        gate.stack_acquire(self.root, "alpha", "/w/a")
        gate.stack_acquire(self.root, "beta", "/w/b")
        with self.assertRaises(gate.Busy):
            gate.stack_acquire(self.root, "gamma", "/w/c")
        leases = gate.read_stack_leases(self.root)
        for workspace in leases:
            leases[workspace]["created"] -= (gate.STACK_START_GRACE_MIN + 1) * 60
        gate.write_stack_leases(self.root, leases)
        gate.stack_acquire(self.root, "gamma", "/w/c")
        self.assertEqual(set(gate.read_stack_leases(self.root)), {"/w/c"})

    def test_prioritize_does_not_bypass_the_stack_cap(self):
        gate.prioritize(self.root, "vip", 30, False)
        now = time.time()
        self.host["activity"] = {"/w/a": now, "/w/b": now}
        self.running("/w/a", "/w/b")
        with self.assertRaises(gate.Busy) as refused:
            gate.stack_acquire(self.root, "vip", "/w/c")
        self.assertIn("2 of 2 local dev stacks in use", str(refused.exception))
        self.assertNotIn("/w/c", gate.read_stack_leases(self.root))

    def test_stack_start_takes_the_stack_cap_and_memory_guard_never_the_cpu_gate(self):
        # 2026-12-18: Simon's priority stack waited 25 minutes on CPU contention; a stack is mostly idle containers.
        with mock.patch.object(gate, "cpu_idle_percent", return_value=10), \
             mock.patch.object(gate, "simulator_pressure", return_value=(53, 8)):
            gate.stack_acquire(self.root, "vip", "/w/c")
        gate.stack_release(self.root, "/w/c")
        with mock.patch.object(gate.host_platform, "memory_capacity", return_value={"memory_pressure_level": 4}):
            with self.assertRaises(gate.Busy) as refused:
                gate.stack_acquire(self.root, "other", "/w/c")
        self.assertIn("stack start deferred: macOS memory pressure critical", str(refused.exception))
        self.assertEqual(gate.read_stack_leases(self.root), {})
        gate.stack_acquire(self.root, "other", "/w/c")
        self.assertEqual(gate.read_stack_leases(self.root)["/w/c"]["owner"], "other")

    def test_sweep_stops_only_idle_supabase_stacks_and_keeps_volumes(self):
        old = time.time() - (gate.STACK_IDLE_MIN + 1) * 60
        self.running("/w/idle", "/w/live", "/w/busy", "/w/mine")
        self.host["sessions"] = ["/w/live/apps/api"]
        self.host["activity"] = {"/w/idle": old, "/w/live": old, "/w/busy": time.time(), "/w/mine": old}
        self.calls.return_value = "abc123\n"
        lines = gate.stack_sweep(True, exclude="/w/mine")
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("stopped idle stack idle", lines[0])
        commands = [call.args[0] for call in self.calls.call_args_list]
        label = "label=com.supabase.cli.project=idle"
        self.assertEqual(commands, [["ps", "-q", "--filter", label], ["stop", "abc123"],
                                    ["container", "prune", "-f", "--filter", label],
                                    ["network", "prune", "-f", "--filter", label]])
        self.assertFalse(any("volume" in command for command in commands))

    def idle_with_lease(self, lease):
        self.running("/w/held")
        self.host["activity"] = {"/w/held": time.time() - (gate.STACK_IDLE_MIN + 1) * 60}
        self.host["sessions"] = ["/elsewhere/other-session"]
        return gate.stack_sweep(True, leases={"/w/held": lease} if lease else {})

    def test_a_stack_a_chat_works_on_from_another_folder_is_not_idle(self):
        """24 and 25 Dec 2026: "no live session, quiet 1298 min" stopped two stacks while a chat in the main checkout tested on them."""
        self.host["commands"] = {"/w/held": time.time() - 16 * 60}
        self.assertEqual(self.idle_with_lease(None), [])
        self.host["commands"] = {"/w/held": time.time() - (gate.STACK_IDLE_MIN + 1) * 60, "/w/other": time.time()}
        log = Path(self.tmp.name, "events.jsonl")
        with mock.patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": str(log)}):
            with mock.patch.dict(os.environ, {"LOCAL_CAPACITY_OFFLINE": "1"}):
                self.assertIn("stopped idle stack held", self.idle_with_lease(None)[0])
            self.assertFalse(log.exists(), "a test run writes no row")
            with mock.patch.dict(os.environ, {"LOCAL_CAPACITY_OFFLINE": ""}):
                self.idle_with_lease(None)
        self.assertEqual([(r["t"], r["project"], r["quiet_min"]) for r in map(json.loads, log.read_text().splitlines())],
                         [("stack-stopped", "held", gate.STACK_IDLE_MIN + 1)])

    def test_the_last_command_that_names_the_folder_is_read_from_every_kind_of_chat(self):
        now = time.time()
        stamp = lambda minutes: datetime.datetime.fromtimestamp(now - minutes * 60, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        claude = lambda minutes, command: json.dumps({"timestamp": stamp(minutes), "message": {"content": [{"type": "tool_use", "input": {"command": command}}]}})
        said = json.dumps({"timestamp": stamp(1), "message": {"content": [{"type": "text", "text": "tool_use in work/shop-12"}]}})
        codex = json.dumps({"timestamp": stamp(20), "payload": {"type": "function_call", "arguments": '{"cmd": "cd /w/work/shop-13 && npm test"}'}})
        chats = {".claude/projects/a/one.jsonl": [claude(90, "cd ~/work/shop-12"), claude(30, "W=/w/work/shop-12; ls $W/out"), said, claude(5, "cd /w/work/shop-12-b"), "torn {"],
                 ".claude-two/projects/a/one/subagents/x.jsonl": [claude(10, "git -C /w/work/shop-14 log")], ".codex/sessions/2027/01/02/r.jsonl": [codex]}
        self.host["commands"] = None  # the real reader
        with tempfile.TemporaryDirectory() as home:
            for name, rows in chats.items():
                path = Path(home, name)
                path.parent.mkdir(parents=True)
                path.write_text("\n".join(rows) + "\n")
            ago = lambda folder: round((now - gate.last_command_in(folder, now, home)) / 60)
            self.assertEqual([ago("/w/work/shop-12"), ago("/w/work/shop-13"), ago("/w/work/shop-14")], [30, 20, 10])
            self.assertEqual(gate.last_command_in("/w/work/shop", now, home), 0)
            # A command without its result still runs: a test of 80 minutes keeps its stack.
            runs = lambda minutes, folder, call: json.dumps({"timestamp": stamp(minutes), "message": {"content": [{"type": "tool_use", "id": call, "input": {"command": "cd " + folder}}]}})
            done = lambda minutes, call: json.dumps({"timestamp": stamp(minutes), "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": "ok"}]}})
            cx = lambda minutes, kind, **row: json.dumps({"timestamp": stamp(minutes), "payload": dict(type=kind, call_id="c9", **row)})
            Path(home, ".claude/projects/a/two.jsonl").write_text("\n".join([runs(80, "/w/work/shop-20", "a1"), runs(70, "/w/work/shop-21", "a2"), done(65, "a2")]) + "\n")
            Path(home, ".codex/sessions/2027/01/02/s.jsonl").write_text("\n".join([cx(50, "function_call", arguments="cd /w/work/shop-22"), cx(40, "function_call_output", output="ok")]) + "\n")
            self.assertEqual([ago("/w/work/shop-20"), ago("/w/work/shop-21"), ago("/w/work/shop-22")], [0, 70, 50])
            # In the background the result comes at once; only the completion notice ends the command, and two hours end the wait.
            went = lambda minutes, call: json.dumps({"timestamp": stamp(minutes), "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": "Command running in background with ID: b1"}]},
                                                     "toolUseResult": {"stdout": "", "backgroundTaskId": "b1"}})
            notice = lambda minutes, call: json.dumps({"timestamp": stamp(minutes), "type": "attachment", "attachment": {"type": "queued_command", "prompt":
                                                       "<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>%s</tool-use-id>\n<status>completed</status>" % call}})
            quoted = json.dumps({"timestamp": stamp(85), "message": {"content": [{"type": "tool_result", "tool_use_id": "a6", "content": '{"backgroundTaskId": "b7"}'}]}})
            Path(home, ".claude/projects/a/three.jsonl").write_text("\n".join([
                runs(130, "/w/work/shop-33", "a7"), went(130, "a7"), runs(90, "/w/work/shop-32", "a6"), quoted, runs(80, "/w/work/shop-30", "a4"), went(80, "a4"),
                runs(75, "/w/work/shop-31", "a5"), went(75, "a5"), notice(5, "a5")]) + "\n")
            self.assertEqual([ago("/w/work/shop-%d" % n) for n in (30, 31, 32)], [0, 75, 90])
            self.assertEqual(gate.last_command_in("/w/work/shop-33", now, home), 0, "a lost notice holds a stack for two hours, not for ever")
            os.utime(Path(home, ".codex/sessions/2027/01/02/r.jsonl"), (now - 3 * 3600,) * 2)
            self.assertEqual(gate.last_command_in("/w/work/shop-13", now, home), 0, "a chat that wrote nothing for hours is not read")

    def test_at_the_cap_a_kept_preview_of_an_ended_owner_gives_its_slot_back(self):
        """2026-12-09: 2 of 2 stacks, one a preview kept for hours by an owner that had ended; a new preview was
        refused. At the cap the keep marker protects only a live owner: an owner ended for STACK_HELD_QUIET_MIN with
        a quiet workspace is stopped (volumes kept) and the new stack starts. Below the cap, or with a live owner,
        the kept stack stays."""
        quiet = time.time() - (gate.STACK_HELD_QUIET_MIN + 1) * 60
        self.running("/w/preview", "/w/live")
        self.host["activity"] = {"/w/preview": quiet, "/w/live": time.time()}
        self.host["sessions"] = ["/w/live", "/w/new"]
        gate.secure_root(self.root)
        gate.write_stack_leases(self.root, {"/w/preview": {"owner": "gone0001", "created": quiet,
                                                            "keep_until": time.time() + 6 * 3600}})
        def docker(args):
            if args[:2] == ["container", "prune"]:
                project = args[-1].split("=")[-1]
                self.host["stacks"] = [st for st in self.host["stacks"] if st["project"] != project]
            return ""
        self.calls.side_effect = docker
        self.host["transcripts"] = {"gone0001": 30}  # owner still live: the kept preview holds, the cap refuses
        with self.assertRaises(gate.Busy):
            gate.stack_acquire(self.root, "new-owner", "/w/new")
        self.assertEqual(len(self.host["stacks"]), 2)
        self.host["transcripts"] = {"gone0001": (gate.STACK_HELD_QUIET_MIN + 1) * 60}  # ended
        lines = gate.stack_acquire(self.root, "new-owner", "/w/new")
        self.assertTrue(any("stopped idle stack preview" in line for line in lines), lines)
        self.assertEqual([st["project"] for st in self.host["stacks"]], ["live"])
        self.assertIn("/w/new", gate.read_stack_leases(self.root))

    def test_below_the_cap_a_kept_stack_of_an_ended_owner_stays(self):
        quiet = time.time() - (gate.STACK_HELD_QUIET_MIN + 1) * 60
        self.running("/w/preview")
        self.host["activity"] = {"/w/preview": quiet}
        self.host["sessions"] = ["/w/new"]
        self.host["transcripts"] = {"gone0001": (gate.STACK_HELD_QUIET_MIN + 1) * 60}
        gate.secure_root(self.root)
        gate.write_stack_leases(self.root, {"/w/preview": {"owner": "gone0001", "created": quiet,
                                                            "keep_until": time.time() + 6 * 3600}})
        gate.stack_acquire(self.root, "new-owner", "/w/new")
        self.calls.assert_not_called()

    def test_watchdog_names_a_quiet_stack_a_live_session_still_holds(self):
        """The sweep keeps a live owner's stack; the watchdog still names it once its workspace is quiet past
        STACK_HELD_QUIET_MIN, with the owner and stop command, and stops nothing (a done session's stack)."""
        self.running("/w/done", "/w/busy", "/w/kept")
        quiet = time.time() - (gate.STACK_HELD_QUIET_MIN + 1) * 60
        self.host["activity"] = {"/w/done": quiet, "/w/busy": time.time(), "/w/kept": quiet}
        self.host["sessions"] = ["/w/done", "/w/busy", "/w/kept"]
        gate.stack_acquire(self.root, "done-owner", "/w/done", keep_previous=True)
        gate.stack_acquire(self.root, "kept-owner", "/w/kept", keep_hours=2, keep_previous=True)
        self.calls.reset_mock()
        lines = gate.held_quiet_stack_lines(self.root)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("done", lines[0])
        self.assertIn("owner=done-owner", lines[0])
        self.assertIn("stack-release --workspace /w/done", lines[0])
        self.calls.assert_not_called()

    def test_a_sweep_under_another_root_never_stops_a_machine_leased_stack(self):
        """Only the holder stops a leased stack: a sweep whose own leases lack the machine's lease (a test
        root, a --root override) keeps it even when every session probe says nobody is there."""
        self.running("/w/held")
        self.host["activity"] = {"/w/held": time.time() - (gate.STACK_IDLE_MIN + 1) * 60}
        self.host["sessions"] = ["/w/alpha"]
        lease = {"owner": "t3c", "created": time.time()}
        self.host["transcripts"] = {"t3c": (gate.STACK_IDLE_MIN + 1) * 60}  # holder proven ended
        with mock.patch.object(gate, "machine_stack_leases", return_value={"/w/held": lease}):
            lines = gate.stack_sweep(True, leases={})
            self.assertEqual(len(lines), 1, lines)
            self.assertIn("kept stack held (/w/held): leased by t3c", lines[0])
            self.assertFalse([c for c in self.calls.call_args_list if c.args[0][0] in ("stop", "container")])
            # The machine's own engine, holding the same lease and proving its owner ended, still reclaims it.
            self.assertIn("stopped idle stack", gate.stack_sweep(True, leases={"/w/held": lease})[0])
        with mock.patch.object(gate, "machine_stack_leases", side_effect=gate.GateError("corrupt")):
            self.calls.reset_mock()
            self.assertIn("nothing stopped", gate.stack_sweep(True, leases={})[0])
            self.calls.assert_not_called()

    def test_sweep_keeps_a_stack_leased_by_a_live_owner(self):
        self.host["sessions"] = []
        self.running("/w/held")
        self.host["activity"] = {"/w/held": time.time() - (gate.STACK_IDLE_MIN + 1) * 60}
        self.host["sessions"] = ["/w/owner-live/apps"]
        lease = {"owner": "owner-live", "created": time.time() - 7200}
        self.assertEqual(gate.stack_sweep(True, leases={"/w/held": lease}), [])
        self.calls.assert_not_called()

    def test_sweep_keeps_a_stack_with_a_future_keep_until_marker(self):
        lease = {"owner": "gone-owner", "created": time.time() - 7200, "keep_until": time.time() + 3600}
        self.assertEqual(self.idle_with_lease(lease), [])
        self.calls.assert_not_called()

    def test_sweep_stops_an_unleased_stack_and_one_with_an_expired_marker_and_dead_owner(self):
        self.assertIn("stopped idle stack held", self.idle_with_lease(None)[0])
        lease = {"owner": "gone-owner", "created": time.time() - 7200, "keep_until": time.time() - 60}
        self.host["transcripts"] = {"gone-owner": (gate.STACK_IDLE_MIN + 1) * 60}
        self.assertIn("stopped idle stack held", self.idle_with_lease(lease)[0])

    def test_a_live_lease_holds_whatever_cwd_its_session_runs_from(self):
        """Ownership comes from the lease record: a holder whose session runs from another cwd (a worker
        launched in the main checkout, a scratchpad, another repo) keeps its stack while its transcript is
        fresh, and an owner with no transcript found is never proven ended. Only a stale transcript plus no
        live session in the workspace lets the sweep reclaim it."""
        lease = {"owner": "2982a4bc", "created": time.time() - 7200}
        self.host["transcripts"] = {"2982a4bc": 30}  # live worker, cwd /elsewhere/other-session (idle_with_lease)
        self.assertEqual(self.idle_with_lease(lease), [])
        self.host["transcripts"] = {}  # no transcript names the owner: unknown, so held
        self.assertEqual(self.idle_with_lease(lease), [])
        self.calls.assert_not_called()
        self.host["transcripts"] = {"2982a4bc": (gate.STACK_IDLE_MIN + 1) * 60}
        self.assertIn("stopped idle stack held", self.idle_with_lease(lease)[0])

    def test_a_lease_through_a_symlinked_path_protects_the_stack_docker_reports_by_real_path(self):
        # macOS /tmp is a symlink to /private/tmp: the lease and Docker's workdir label spell one stack two ways.
        real = Path(self.tmp.name).resolve() / "private-tmp" / "stack"
        real.mkdir(parents=True)
        link = Path(self.tmp.name).resolve() / "tmp"
        link.symlink_to(real.parent)
        spelled = str(link / "stack")
        old = time.time() - (gate.STACK_IDLE_MIN + 1) * 60
        gate.stack_acquire(self.root, "gone-owner", spelled, keep_hours=1)
        self.assertEqual(set(gate.read_stack_leases(self.root)), {str(real)})
        self.running(str(real))
        self.host["activity"] = {str(real): old}
        self.host["sessions"] = ["/elsewhere/other-session"]
        self.calls.reset_mock()
        self.assertEqual(gate.stack_sweep(True, leases=gate.read_stack_leases(self.root)), [])
        self.assertEqual(gate.stack_sweep(True, leases={spelled: gate.read_stack_leases(self.root)[str(real)]}), [])
        self.running(spelled)
        self.assertEqual(gate.stack_sweep(True, leases=gate.read_stack_leases(self.root)), [])
        self.assertEqual(gate.stack_sweep(True, exclude=str(real)), [])
        self.calls.assert_not_called()
        gate.stack_keep(self.root, str(real), 2)
        gate.stack_release(self.root, spelled)
        self.assertEqual(gate.read_stack_leases(self.root), {})

    def test_leases_stored_under_two_spellings_read_as_one_keeping_the_latest_marker(self):
        real = Path(self.tmp.name).resolve() / "real"
        real.mkdir()
        link = Path(self.tmp.name).resolve() / "link"
        link.symlink_to(real)
        now = time.time()
        gate.secure_root(self.root)
        gate.write_stack_leases(self.root, {
            str(link): {"owner": "older", "created": now - 60, "keep_until": now + 3600},
            str(real): {"owner": "newer", "created": now}})
        self.assertEqual(gate.read_stack_leases(self.root),
                         {str(real): {"owner": "newer", "created": now, "keep_until": now + 3600}})

    def test_the_leased_only_sweep_never_stops_an_unleased_stack(self):
        """The reaper's every-tick sweep stops only a leased stack whose holder is proven ended; an unleased stack may
        serve a live worker working from another cwd (2026-12-21: two unleased stacks of live work read idle)."""
        old = time.time() - (gate.STACK_IDLE_MIN + 5) * 60
        self.running("/w/a", "/w/b")
        self.host["activity"] = {"/w/a": old, "/w/b": old}
        gate.stack_acquire(self.root, "11111111", "/w/a")
        with mock.patch.object(gate, "owner_transcript_age", return_value=(gate.STACK_IDLE_MIN + 5) * 60), \
                mock.patch.object(gate, "owner_session_live", return_value=False), \
                mock.patch.object(gate, "machine_stack_leases", side_effect=lambda: gate.read_stack_leases(self.root)), \
                mock.patch.object(gate, "stop_stack") as stop:
            lines = gate.stack_sweep(True, leases=gate.read_stack_leases(self.root), leased_only=True)
        stop.assert_called_once_with("a")
        self.assertFalse(any("/w/b" in line for line in lines))

    def test_a_full_session_id_owner_has_a_transcript_age(self):
        """`--owner <session-id>` records the full id; its transcript must be found, or an ended owner's stack reads
        as held forever (2026-12-21: a preview stack held 4 days after its owner ended)."""
        sid = "5c353338-eca8-496b-b1ea-ef7d67667e91"
        with tempfile.TemporaryDirectory() as home:
            project = Path(home) / ".claude" / "projects" / "-repo"
            project.mkdir(parents=True)
            transcript = project / (sid + ".jsonl")
            transcript.write_text("{}\n")
            old = time.time() - 7200
            os.utime(transcript, (old, old))
            with mock.patch.object(gate.Path, "home", return_value=Path(home)), \
                    mock.patch.object(gate, "host_fixture", side_effect=lambda key, default: default):
                for owner in (sid, sid[:8]):
                    self.assertAlmostEqual(gate.owner_transcript_age(owner), 7200, delta=60)
                self.assertIsNone(gate.owner_transcript_age("reviewer-t34"))

    def test_stack_stop_runs_only_for_its_lease_owner_and_never_a_kept_stack(self):
        """stack-stop is the owner's stop, run for a parked or ended owner by the reaper: a wrong owner or a keep
        marker stops nothing; the owner's stop stops the stack (volumes kept) and drops the lease."""
        self.running("/w/a")
        gate.stack_acquire(self.root, "alpha", "/w/a")
        with mock.patch.object(gate, "stop_stack") as stop:
            with self.assertRaises(gate.GateError):
                gate.stack_stop_owned(self.root, "/w/a", "beta")
            gate.stack_keep(self.root, "/w/a", 2)
            with self.assertRaises(gate.GateError):
                gate.stack_stop_owned(self.root, "/w/a", "alpha")
            stop.assert_not_called()
            leases = gate.read_stack_leases(self.root)
            leases["/w/a"].pop("keep_until")
            gate.write_stack_leases(self.root, leases)
            line = gate.stack_stop_owned(self.root, "/w/a", "alpha")
        stop.assert_called_once_with("a")
        self.assertIn("stopped stack a", line)
        self.assertEqual(gate.read_stack_leases(self.root), {})

    def test_stack_keep_sets_the_marker_and_acquire_can_set_it(self):
        gate.stack_acquire(self.root, "alpha", "/w/a")
        gate.stack_keep(self.root, "/w/a", 2)
        self.assertGreater(gate.read_stack_leases(self.root)["/w/a"]["keep_until"], time.time() + 3000)
        gate.stack_acquire(self.root, "beta", "/w/b", keep_hours=1)
        self.assertIn("keep_until", gate.read_stack_leases(self.root)["/w/b"])
        with self.assertRaises(gate.GateError):
            gate.stack_keep(self.root, "/w/none", 1)
        with self.assertRaises(gate.GateError):
            gate.stack_keep(self.root, "/w/a", gate.STACK_KEEP_MAX_HOURS + 1)

    def test_a_stack_that_started_minutes_ago_is_not_idle(self):
        """2026-12-24: a test stack with no lease was swept 10 minutes after its start; nobody had edited its checkout."""
        self.running("/w/held")
        self.host["activity"] = {"/w/held": time.time() - 5 * 3600}
        self.host["sessions"] = ["/elsewhere/other-session"]
        self.host["stacks"][0]["started"] = time.time() - 600
        self.assertEqual(gate.stack_sweep(True, leases={}), [])
        self.host["stacks"][0]["started"] = time.time() - (gate.STACK_IDLE_MIN + 1) * 60
        self.assertIn("stopped idle stack held", gate.stack_sweep(True, leases={})[0])

    def test_the_start_time_is_read_from_the_newest_container(self):
        rows = [{"ID": "a", "Labels": "com.supabase.cli.project=a,com.supabase.cli.workdir=/w/a", "CreatedAt": when}
                for when in ("2026-01-31 21:35:10 +0700 +07", "2026-01-31 15:00:00 +0000 UTC", "unknown")]
        self.host["stacks"] = None  # read docker, not the fixture
        self.calls.return_value = "\n".join(json.dumps(row) for row in rows)
        self.assertEqual(gate.observe_stacks()["/w/a"]["started"], 1769871600)

    def test_a_handed_test_step_counts_as_use_of_its_stack(self):
        checkout = Path(self.tmp.name).resolve() / "checkout"
        walks = checkout / ".context/scenario-walks"
        walks.mkdir(parents=True)
        with mock.patch.object(gate, "host_fixture", return_value=None):
            self.assertEqual(gate.workspace_activity(str(checkout)), 0)
            (walks / "one.json").write_text("{}")
            self.assertGreater(gate.workspace_activity(str(checkout)), time.time() - 60)

    def test_stack_start_keeps_the_stack_before_its_start_command_runs(self):
        checkout = str(Path(self.tmp.name).resolve())
        seen = []
        def start(command, cwd, check):
            seen.append((command, cwd, gate.read_stack_leases(self.root)[checkout]["keep_until"]))
            gate.stack_acquire(self.root, "alpha", checkout)  # a project's own script that acquires without a marker
            return subprocess.CompletedProcess(command, 0)
        with mock.patch.object(gate.subprocess, "run", side_effect=start), mock.patch("builtins.print"):
            self.assertEqual(gate.stack_start(self.root, "alpha", checkout, gate.STACK_TEST_KEEP_HOURS, False,
                                              ["--", "start-it", "now"]), 0)
        self.assertEqual(seen[0][:2], (["start-it", "now"], checkout))
        kept = gate.read_stack_leases(self.root)[checkout]["keep_until"]
        self.assertAlmostEqual(kept, time.time() + gate.STACK_TEST_KEEP_HOURS * 3600, delta=60)
        gate.stack_acquire(self.root, "beta", checkout)  # another owner takes the stack over: its own marker, or none
        self.assertNotIn("keep_until", gate.read_stack_leases(self.root)[checkout])

    def test_a_failed_stack_start_gives_only_its_own_new_lease_back(self):
        checkout = str(Path(self.tmp.name).resolve())
        with mock.patch("builtins.print"):
            self.assertEqual(gate.stack_start(self.root, "alpha", checkout, 4, False, [sys.executable, "-c", "raise SystemExit(3)"]), 3)
            self.assertEqual(gate.read_stack_leases(self.root), {})
            gate.stack_acquire(self.root, "alpha", checkout, keep_hours=2)
            self.assertEqual(gate.stack_start(self.root, "alpha", checkout, 4, False, ["/nonexistent/start"]), 127)
            self.assertIn("keep_until", gate.read_stack_leases(self.root)[checkout])
            with self.assertRaises(gate.GateError):
                gate.stack_start(self.root, "alpha", checkout, 4, False, ["--"])

    def test_sweep_without_apply_only_reports_and_compose_stacks_are_never_stopped(self):
        old = time.time() - (gate.STACK_IDLE_MIN + 1) * 60
        self.running("/w/idle")
        self.host["activity"] = {"/w/idle": old}
        self.assertIn("stack-sweep --apply", gate.stack_sweep(False)[0])
        self.running("/w/compose", supabase=False)
        self.host["activity"] = {"/w/compose": old}
        self.assertEqual(gate.stack_sweep(True), [])
        self.calls.assert_not_called()


class SessionOwnershipTests(unittest.TestCase):
    """Real Git topology, fake host processes and Docker: never touch a live stack."""

    def setUp(self):
        StackTests.setUp(self)
        self.base = Path(self.tmp.name).resolve()
        self.checkout = self.base / "parent checkout"
        self.nested = self.checkout / ".context/wt/child"
        self.sibling = self.base / "sibling"
        self.unrelated = self.checkout / ".context/wt/unrelated"
        self.git("init", "-q", str(self.checkout))
        message = self.base / "commit-message"
        message.write_text("fixture\n")
        self.git("-C", str(self.checkout), "-c", "user.name=Fixture",
                 "-c", "user.email=fixture@example.invalid", "commit", "-q", "--allow-empty", "-F", str(message))
        for target in (self.nested, self.sibling):
            self.git("-C", str(self.checkout), "worktree", "add", "-q", "--detach", str(target))
        self.git("init", "-q", str(self.unrelated))
        (self.checkout / "apps/api").mkdir(parents=True)

    running = StackTests.running

    def git(self, *args):
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args],
                              capture_output=True, text=True, check=True, timeout=wait_s(10))

    def test_parent_protects_nested_stack_but_not_sibling_or_unrelated_repository(self):
        workspaces = [str(path) for path in (self.nested, self.sibling, self.unrelated)]
        self.running(*workspaces)
        self.host["activity"] = dict.fromkeys(workspaces, 0)
        self.host["sessions"] = [str(self.checkout / "apps/api")]
        lines = gate.stack_sweep(True)
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(all("stopped idle stack " in line for line in lines))
        self.assertFalse(any(str(self.nested) in line for line in lines))
        commands = [call.args[0] for call in self.calls.call_args_list]
        self.assertFalse(any("label=com.supabase.cli.project=child" in command for command in commands))
        self.host["sessions"] = []
        self.assertEqual(len(gate.stack_sweep(False)), 3)

    def test_priority_covers_its_owner_in_nested_worktrees_and_session_labels_not_siblings(self):
        probe = mock.patch.object(gate, "observe_booted", return_value=[])
        probe.start()
        self.addCleanup(probe.stop)
        gate.prioritize(self.root, "914113e1", 30, False, str(self.checkout))
        record = gate.read_priority(self.root)
        for workspace in (self.checkout, self.checkout / "apps/api", self.nested):
            with mock.patch.object(gate.Path, "cwd", return_value=workspace):
                self.assertTrue(gate.priority_matches(record, "914113e1"))
        with mock.patch.object(gate.Path, "cwd", return_value=self.checkout):
            self.assertTrue(gate.priority_matches(record, "914113e1-review"), "the session's own slice label")
            token = gate.acquire(self.root, "914113e1-review", os.getpid(), None)
            self.assertEqual(gate.read_state(self.root)["owner"], "914113e1-review", "an explicit owner keeps its lease")
            gate.release(self.root, token)
        for workspace in (self.sibling, self.unrelated):
            with mock.patch.object(gate.Path, "cwd", return_value=workspace):
                self.assertFalse(gate.priority_matches(record, "914113e1"), "a copied label cannot grant session priority")

    def test_explicit_owner_beats_the_priority_checkout_in_two_nested_worktrees(self):
        """Another session's --owner, run in the prioritized checkout or a worktree nested in it, keeps its own
        lease and never queues the priority owner behind its own name (the fix for #1979's proof taking the
        #1938 priority owner's lease twice)."""
        probe = mock.patch.object(gate, "observe_booted", return_value=[])
        probe.start()
        self.addCleanup(probe.stop)
        second = self.checkout / ".context/wt/second"
        self.git("-C", str(self.checkout), "worktree", "add", "-q", "--detach", str(second))
        gate.prioritize(self.root, "914113e1", 30, False, str(self.checkout))
        record = gate.read_priority(self.root)
        with mock.patch.object(gate, "host_reading", return_value=(None, None)):
            for workspace in (self.checkout, self.nested, second):
                with mock.patch.object(gate.Path, "cwd", return_value=workspace):
                    for owner in ("e9268729-pr1979", "plain-label"):
                        self.assertFalse(gate.priority_matches(record, owner), (workspace, owner))
                        other = gate.acquire(self.root, owner, os.getpid(), None)
                        self.assertEqual(gate.read_state(self.root)["owner"], owner)
                        mine = gate.acquire(self.root, "914113e1", os.getpid(), None)
                        gate.release(self.root, mine)
                        gate.release(self.root, other)
        for workspace in (self.sibling, self.unrelated):
            with mock.patch.object(gate.Path, "cwd", return_value=workspace):
                self.assertFalse(gate.priority_matches(record, "session"), "a copied label cannot grant session priority")

    def test_copied_owner_id_warns_outside_its_registered_checkout_and_never_refuses(self):
        gate.prioritize(self.root, "session", 30, False, str(self.checkout))
        for workspace in (self.checkout, self.nested):
            with mock.patch.object(gate.Path, "cwd", return_value=workspace):
                self.assertEqual(gate.copied_owner_warning(self.root, "session"), "")
        with mock.patch.object(gate.Path, "cwd", return_value=self.sibling):
            self.assertEqual(gate.copied_owner_warning(self.root, "own-agent"), "")
            warning = gate.copied_owner_warning(self.root, "session")
            self.assertIn("--owner session is registered to " + str(self.checkout), warning)
            self.assertIn("pass your own agent id", warning)
            with mock.patch.object(gate, "observe_booted", return_value=[]), \
                    mock.patch.object(gate, "host_reading", return_value=(None, "")), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                token = gate.acquire(self.root, "session", os.getpid(), None)
                gate.release(self.root, token)
            self.assertIn("capacity warning: --owner session is registered to", err.getvalue())
        with mock.patch.object(gate, "read_priority", side_effect=gate.GateError("corrupt")):
            self.assertEqual(gate.copied_owner_warning(self.root, "session"), "")

    def test_priority_multiple_workspaces_and_mismatch_hint(self):
        gate.prioritize(self.root, "session", 30, False, [str(self.checkout), str(self.sibling)])
        record = gate.read_priority(self.root)
        self.assertEqual(record["workspaces"], [str(self.checkout), str(self.sibling)])
        for workspace in (self.checkout, self.sibling):
            with mock.patch.object(gate.Path, "cwd", return_value=workspace):
                self.assertTrue(gate.priority_matches(record, "session"))
                self.assertFalse(gate.priority_matches(record, "worker"), "an explicit other owner wins")
        with mock.patch.object(gate.Path, "cwd", return_value=self.unrelated):
            self.assertFalse(gate.priority_matches(record, "session"))
            text = gate.deferral_text("CPU idle 5% is below 20%", record, False, True, None, "session")
        self.assertIn("this checkout is outside the prioritized workspaces", text)
        for workspace in (self.checkout, self.sibling, self.unrelated):
            self.assertIn("--workspace " + shlex.quote(str(workspace)), text)
        self.assertNotIn("only the priority session", text)

    def agent_worktree(self, agent_id):
        path = self.checkout / ".claude/worktrees" / ("agent-" + agent_id)
        self.git("-C", str(self.checkout), "worktree", "add", "-q", "--detach", str(path))
        (path / "apps/api").mkdir(parents=True)
        return path

    def transcript(self, workspace, agent_id, session="11111111-2222-3333-4444-555555555555"):
        slug = re.sub(r"[^A-Za-z0-9]", "-", str(workspace))
        path = self.base / "projects" / slug / session / "subagents" / ("agent-%s.jsonl" % agent_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")

    def test_priority_covers_its_own_agent_worktrees_by_transcript_not_siblings(self):
        self.host["projects"] = str(self.base / "projects")
        other = self.base / "other session"
        self.git("-C", str(self.checkout), "worktree", "add", "-q", "--detach", str(other))
        mine, foreign, unknown = (self.agent_worktree(agent) for agent in ("a5267979a3a79ae5", "b5267979a3a79ae5",
                                                                            "c5267979a3a79ae5"))
        self.transcript(self.sibling, "a5267979a3a79ae5")
        self.transcript(other, "b5267979a3a79ae5")
        gate.prioritize(self.root, "session", 30, False, str(self.sibling))
        record = gate.read_priority(self.root)
        with mock.patch.object(gate.Path, "cwd", return_value=self.sibling):
            self.assertTrue(gate.priority_matches(record, "session"))
            self.assertFalse(gate.priority_matches(record, "worker"), "a plain label in the checkout is not a worker")
        for workspace in (mine, mine / "apps/api"):
            with mock.patch.object(gate.Path, "cwd", return_value=workspace):
                self.assertTrue(gate.priority_matches(record, "worker"), workspace)
        for workspace in (foreign, unknown, other, self.checkout / "apps/api"):
            with mock.patch.object(gate.Path, "cwd", return_value=workspace):
                self.assertFalse(gate.priority_matches(record, "session"), workspace)
        for projects in (self.base / "absent", None):
            self.host["projects"] = str(projects) if projects else str(self.base / "unreadable")
            if projects is None:
                (self.base / "unreadable").mkdir(mode=0)
                self.addCleanup((self.base / "unreadable").chmod, 0o755)
            with mock.patch.object(gate.Path, "cwd", return_value=mine):
                self.assertFalse(gate.priority_matches(record, "session"))

    def test_only_the_priority_sessions_own_agents_count_when_two_sessions_share_a_checkout(self):
        self.host["projects"] = str(self.base / "projects")
        ours, theirs = self.agent_worktree("a1111111aaaaaaaa"), self.agent_worktree("b2222222bbbbbbbb")
        self.transcript(self.checkout, "a1111111aaaaaaaa", session="914113e1-0000-0000-0000-000000000000")
        self.transcript(self.checkout, "b2222222bbbbbbbb", session="e9268729-0000-0000-0000-000000000000")
        self.transcript(self.checkout, "c3333333cccccccc", session="914113e1-0000-0000-0000-000000000000")
        gate.prioritize(self.root, "914113e1", 30, False, str(self.checkout))
        record = gate.read_priority(self.root)
        with mock.patch.object(gate.Path, "cwd", return_value=ours):
            self.assertTrue(gate.priority_matches(record, "a1111111aaaaaaaa"))
        with mock.patch.object(gate.Path, "cwd", return_value=theirs):
            self.assertFalse(gate.priority_matches(record, "b2222222bbbbbbbb"))
        with mock.patch.object(gate.Path, "cwd", return_value=self.checkout):
            self.assertTrue(gate.priority_matches(record, "c3333333cccccccc"), "its recorded agent id in the checkout")
            self.assertFalse(gate.priority_matches(record, "b2222222bbbbbbbb"), "another session's agent id")

    def test_unknown_ownership_or_sessions_stop_no_stack_and_never_raise(self):
        self.running(str(self.nested))
        self.host["sessions"] = [str(self.checkout)]
        for patch in (mock.patch.object(gate, "session_owns_workspace",
                                        side_effect=gate.GateError("workspace ownership probe failed; idle stacks are unknown")),
                      mock.patch.object(gate, "live_session_cwds",
                                        side_effect=gate.GateError("live-session probe failed; idle stacks are unknown"))):
            with patch:
                lines = gate.stack_sweep(True)
                self.assertTrue(lines and all("unknown" in line and "nothing stopped" in line for line in lines), lines)
                self.assertEqual(gate.stack_acquire(self.root, "new-task", str(self.base / "new-task")), lines)
        self.calls.assert_not_called()

    def test_parent_session_protects_nested_simulator_and_independent_owner_can_be_reclaimed(self):
        gate.secure_root(self.root)
        self.host["sessions"] = [str(self.checkout / "apps/api")]
        for workspace, retained in ((self.nested, True), (self.sibling, False), (self.unrelated, False)):
            with self.subTest(workspace=workspace):
                gate.write_claims(self.root, {SIM: workspace.name}, {SIM: str(workspace)})
                with mock.patch.object(gate, "probe_devices", return_value={SIM: "Booted"}), \
                     mock.patch.object(gate, "shutdown_owned") as shutdown:
                    if retained:
                        with self.assertRaisesRegex(gate.GateError, "live session"):
                            gate.reclaim_sim(self.root, SIM)
                        shutdown.assert_not_called()
                        self.assertEqual(gate.reclaim_hint(self.root, [None] * gate.HEAVY_SLOTS, SIM), "")
                    else:
                        gate.reclaim_sim(self.root, SIM)
                        shutdown.assert_called_once_with(SIM)

    def test_missing_nested_workspace_keeps_simulator_and_port_ownership_unknown(self):
        gate.secure_root(self.root)
        gate.write_claims(self.root, {SIM: "child"}, {SIM: str(self.nested)})
        self.host["sessions"] = [str(self.checkout)]
        self.git("-C", str(self.checkout), "worktree", "remove", str(self.nested))
        with mock.patch.object(gate, "shutdown_owned") as shutdown:
            with self.assertRaisesRegex(gate.GateError, "ownership probe failed"):
                gate.reclaim_sim(self.root, SIM)
            shutdown.assert_not_called()
        env = self.fake_host()
        retained = subprocess.run(["bash", str(gate.PORT_REGISTRY), "can-reap-workspace", str(self.nested)],
                                  env=env, capture_output=True, text=True, timeout=wait_s(10))
        self.assertEqual(retained.returncode, 2, retained.stderr)

    def test_reap_requires_confirmed_absence_and_known_session_snapshot(self):
        env = self.fake_host()
        missing = self.base / "ended"
        broken = self.base / "broken"
        broken.symlink_to(self.base / "absent-target")
        for path, expected in ((missing, 0), (self.nested, 1), (broken, 2)):
            result = subprocess.run(["bash", str(gate.PORT_REGISTRY), "can-reap-workspace", str(path)],
                                    env=env, capture_output=True, text=True, timeout=wait_s(10))
            self.assertEqual(result.returncode, expected, (path, result.stderr))
        (self.base / "fake-bin/ps").write_text("#!/bin/sh\nexit 1\n")
        result = subprocess.run(["bash", str(gate.PORT_REGISTRY), "can-reap-workspace", str(missing)],
                                env=env, capture_output=True, text=True, timeout=wait_s(10))
        self.assertEqual(result.returncode, 2)

    @unittest.skipIf(os.getuid() == 0, "root bypasses directory permissions")
    def test_reap_retains_an_inaccessible_workspace(self):
        env = self.fake_host()
        self.checkout.chmod(0)
        try:
            result = subprocess.run(["bash", str(gate.PORT_REGISTRY), "can-reap-workspace", str(self.nested)],
                                    env=env, capture_output=True, text=True, timeout=wait_s(10))
            self.assertEqual(result.returncode, 2, result.stderr)
        finally:
            self.checkout.chmod(0o755)

    def test_port_sweep_rechecks_every_row_and_never_signals_live_or_unknown_owners(self):
        env = self.fake_host()
        missing = self.base / "ended"
        broken = self.base / "broken"
        broken.symlink_to(self.base / "absent-target")
        self.git("-C", str(self.checkout), "worktree", "remove", str(self.nested))
        signals = self.base / "signals"
        env.update({"SIGNALS": str(signals), "TMP": str(self.base), "REGISTRY_SH": str(gate.PORT_REGISTRY)})
        (self.base / "fake-bin/lsof").write_text("""#!/bin/sh
case "$*" in
  *-iTCP:*)
    case "$*" in
      *-iTCP:39001*) [ ! -f "$SIGNALS" ] || exit 1; printf '990001\\n' ;;
      *) printf '990002\\n' ;;
    esac ;;
  *) cat "$FIXTURE_CWDS" ;;
esac
""")
        pgrep = self.base / "fake-bin/pgrep"
        pgrep.write_text("#!/bin/sh\nexit 1\n")
        pgrep.chmod(0o755)
        registry = Path(env["PORT_REGISTRY_FILE"])
        registry.write_text("## Held\n\n" + "".join(
            "| %s | %s | %s | fixture | 2000-01-01T00:00:00Z | - |\n" % (port, path.name, path)
            for port, path in ((39001, missing), (39002, self.nested), (39003, broken))) + "\n## Waiting\n")
        # Evaluate the real sweep functions only: all signals are intercepted, and unrelated
        # lane discovery and runtime logging cannot touch this machine's config.
        source = SCRIPT.with_name("port-slot.sh").read_text()
        sweep = source.split("# --- the sweep ", 1)[1].split("# --- logging ", 1)[0]
        sweep = sweep[sweep.index("\n") + 1:]
        program = """set -u
TAB="$(printf '\\t')"
QUIET=1
say() { :; }
kill() { printf '%s\\n' "$*" >> "$SIGNALS"; }
sleep() { :; }
""" + sweep + "\nsweep\n"
        result = subprocess.run(["bash"], input=program, env=env, capture_output=True, text=True, timeout=wait_s(15))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(signals.read_text().splitlines(), ["-TERM 990001"])
        self.assertIn(str(self.nested), registry.read_text())
        self.assertIn(str(broken), registry.read_text())

    def test_port_sweep_retains_a_claim_when_owner_probe_becomes_unknown_before_signalling(self):
        fake = self.base / "registry"
        fake.write_text("""#!/bin/sh
case "$1" in
  reap) exit 5 ;;
  list) printf '39001\\tended\\t/absent/ended\\tfixture\\t2000-01-01T00:00:00Z\\t990001\\n' ;;
  can-reap-workspace) exit 2 ;;
  *) exit 91 ;;
esac
""")
        fake.chmod(0o755)
        source = SCRIPT.with_name("port-slot.sh").read_text()
        sweep = source.split("# --- the sweep ", 1)[1].split("# --- logging ", 1)[0]
        sweep = sweep[sweep.index("\n") + 1:]
        # A regression reaching kill_orphan_on_port is observed before any host probe or signal.
        program = "TAB=\"$(printf '\\t')\"\nQUIET=1\nsay() { :; }\n" + sweep
        program += '\nkill_orphan_on_port() { printf "UNSAFE\\n"; }\nsweep\n'
        result = subprocess.run(["bash"], input=program, env={**os.environ, "REGISTRY_SH": str(fake),
                                "TMP": str(self.base)}, capture_output=True, text=True, timeout=wait_s(10))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("UNSAFE", result.stdout)

    def test_nested_session_does_not_protect_a_sibling_nested_worktree(self):
        other = self.checkout / ".context/wt/other"
        self.git("-C", str(self.checkout), "worktree", "add", "-q", "--detach", str(other))
        self.assertFalse(gate.session_owns_workspace(str(other), [str(self.nested)]))
        self.assertTrue(gate.session_owns_workspace(str(self.nested), [str(self.nested)]))

    def test_acquire_keeps_live_parent_stacks_and_still_enforces_the_cap(self):
        other = self.checkout / ".context/wt/other"
        self.git("-C", str(self.checkout), "worktree", "add", "-q", "--detach", str(other))
        self.running(str(self.nested), str(other))
        self.host["sessions"] = [str(self.checkout)]
        with self.assertRaisesRegex(gate.Busy, "2 of 2 local dev stacks in use"):
            gate.stack_acquire(self.root, "new-task", str(self.base / "new-task"))
        self.calls.assert_not_called()

    def test_parent_directory_and_prefix_neighbor_do_not_own_nested_worktree(self):
        neighbor = self.base / "parent checkout-extra"
        neighbor.mkdir()
        for cwd in (self.base, neighbor):
            self.assertFalse(gate.session_owns_workspace(str(self.nested), [str(cwd)]))
        (self.base / ".git").mkdir()  # empty, as one that was left in /tmp: Git sees no repository there
        for cwd in (self.base, neighbor):
            self.assertFalse(gate.session_owns_workspace(str(self.nested), [str(cwd)]))
        (self.base / ".git/HEAD").write_text("damaged")  # a repository that cannot be read stays unknown, never unowned
        with self.assertRaisesRegex(gate.GateError, "ownership probe failed"):
            gate.session_owns_workspace(str(self.nested), [str(self.base)])

    def test_symlinked_parent_resolves_to_the_same_nested_ownership(self):
        alias = self.base / "alias"
        alias.symlink_to(self.checkout, target_is_directory=True)
        self.assertTrue(gate.session_owns_workspace(str(self.nested), [str(alias / "apps/api")]))

    @unittest.skipIf(os.getuid() == 0, "root bypasses directory permissions")
    def test_unreadable_workspace_is_unknown_instead_of_unowned(self):
        self.nested.chmod(0)
        try:
            with self.assertRaisesRegex(gate.GateError, "ownership probe failed"):
                gate.session_owns_workspace(str(self.nested), [str(self.checkout)])
        finally:
            self.nested.chmod(0o755)

    def fake_host(self):
        binaries = self.base / "fake-bin"
        binaries.mkdir()
        ps = binaries / "ps"
        ps.write_text("""#!/bin/sh
[ "$*" = '-axo pid=,comm=' ] || exit 91
cat <<'ROWS'
101 /Applications/Agent Host/bin/claude
102 claude
103 /Applications/Agent Host/bin/codex
104 codex
105 /Applications/Claude.app/Claude Helper
106 /bin/zsh
107 codex-helper
ROWS
""")
        lsof = binaries / "lsof"
        lsof.write_text("""#!/bin/sh
case "$*" in
  '-a -p 101,102,103,104 -d cwd -Fn') cat "$FIXTURE_CWDS" ;;
  *-iTCP:*) exit 0 ;;
  *) exit 92 ;;
esac
""")
        for binary in (ps, lsof):
            binary.chmod(0o755)
        cwds = self.base / "cwds"
        cwds.write_text("p101\nn%s\np102\nn%s\np103\nn%s\np104\nn%s\n" % (
            self.checkout, self.checkout, self.checkout / "apps/api", self.checkout / "apps/api"))
        return {**os.environ, "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
                "FIXTURE_CWDS": str(cwds), "PORT_REGISTRY_FILE": str(self.base / "ports.md")}

    def test_detector_recognizes_native_hosts_without_arguments_and_reconcile_retains_child_lane(self):
        env = self.fake_host()
        sessions = subprocess.run(["bash", str(gate.PORT_REGISTRY), "sessions"],
                                  env=env, capture_output=True, text=True, check=True, timeout=wait_s(10))
        self.assertEqual(set(sessions.stdout.splitlines()), {str(self.checkout), str(self.checkout / "apps/api")})
        # Use only the Codex cwd to prove that host alone protects the nested lane.
        (self.base / "fake-bin/ps").write_text("#!/bin/sh\nprintf '103 codex\\n'\n")
        (self.base / "fake-bin/lsof").write_text("#!/bin/sh\ncase \"$*\" in\n"
                                              "  *-iTCP:*) exit 0 ;;\n"
                                              "  *) cat \"$FIXTURE_CWDS\" ;;\nesac\n")
        Path(env["FIXTURE_CWDS"]).write_text("p103\nn%s\n" % self.checkout)
        registry = Path(env["PORT_REGISTRY_FILE"])
        registry.write_text("## Held\n\n" + "".join(
            "| %s | %s | %s | fixture | 2000-01-01T00:00:00Z | - |\n" % (port, path.name, path)
            for port, path in ((39001, self.nested), (39002, self.sibling), (39003, self.unrelated))) + "\n## Waiting\n")
        rows = subprocess.run(["bash", str(gate.PORT_REGISTRY), "list", "--tsv"],
                              env=env, capture_output=True, text=True, check=True, timeout=wait_s(10))
        self.assertEqual(len(rows.stdout.splitlines()), 1, rows.stdout)
        self.assertIn(str(self.nested), rows.stdout)
        self.assertNotIn(str(self.sibling), registry.read_text())

    def test_failed_ownership_probe_prevents_reclamation(self):
        self.running(str(self.nested))
        self.host["sessions"] = [str(self.checkout)]
        with mock.patch.object(gate.subprocess, "run", return_value=mock.Mock(returncode=2, stderr="no registry\n")):
            self.assertIn("ownership probe failed", "".join(gate.stack_sweep(True)))
            with self.assertRaises(gate.GateError) as failed:
                gate.session_owns_workspace(str(self.nested), [str(self.checkout)])
        self.assertIn("exit 2: no registry", str(failed.exception.__cause__))
        self.calls.assert_not_called()

    def test_failed_process_probes_and_missing_cwds_are_unknown_and_keep_claims(self):
        env = self.fake_host()
        ps = self.base / "fake-bin/ps"
        lsof = self.base / "fake-bin/lsof"
        original_ps, original_lsof = ps.read_text(), lsof.read_text()
        cases = (("ps failure", "#!/bin/sh\nexit 1\n", original_lsof),
                 ("lsof failure", original_ps, "#!/bin/sh\nexit 1\n"),
                 ("empty lsof", original_ps, "#!/bin/sh\nexit 0\n"),
                 ("missing cwd", original_ps, "#!/bin/sh\nprintf 'p101\\nn/tmp\\np102\\n'\n"))
        for label, ps_text, lsof_text in cases:
            with self.subTest(label=label):
                ps.write_text(ps_text)
                lsof.write_text(lsof_text.replace("#!/bin/sh\n", "#!/bin/sh\ncase \"$*\" in *-iTCP:*) exit 0 ;; esac\n", 1))
                result = subprocess.run(["bash", str(gate.PORT_REGISTRY), "sessions"],
                                        env=env, capture_output=True, text=True, timeout=wait_s(10))
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                registry = Path(env["PORT_REGISTRY_FILE"])
                registry.write_text("## Held\n| 39001 | child | %s | fixture | 2000-01-01T00:00:00Z | - |\n" % self.nested)
                rows = subprocess.run(["bash", str(gate.PORT_REGISTRY), "list", "--tsv"],
                                      env=env, capture_output=True, text=True, check=True, timeout=wait_s(10))
                self.assertIn(str(self.nested), rows.stdout)
                self.assertIn("ownership unknown", rows.stderr)
        ps.write_text("#!/bin/sh\nprintf '101 codex-helper\\n102 /bin/zsh\\n'\n")
        result = subprocess.run(["bash", str(gate.PORT_REGISTRY), "sessions"],
                                env=env, capture_output=True, text=True, check=True, timeout=wait_s(10))
        self.assertEqual(result.stdout, "")  # A successful empty snapshot is genuinely unowned.

    def test_failed_git_probe_for_nested_candidate_prevents_sweep_and_keeps_port(self):
        env = self.fake_host()
        real_git = shutil.which("git")
        fake_git = self.base / "fake-bin/git"
        fake_git.write_text("#!/usr/bin/env python3\nimport os, sys\n"
                            "if '--git-common-dir' in sys.argv: sys.exit(1)\n"
                            "os.execv(%r, [%r, *sys.argv[1:]])\n" % (real_git, real_git))
        fake_git.chmod(0o755)
        self.running(str(self.nested))
        self.host["sessions"] = [str(self.checkout)]
        with mock.patch.dict(os.environ, env):
            self.assertIn("ownership probe failed", "".join(gate.stack_sweep(True)))
        self.calls.assert_not_called()
        registry = Path(env["PORT_REGISTRY_FILE"])
        registry.write_text("## Held\n| 39001 | child | %s | fixture | 2000-01-01T00:00:00Z | - |\n" % self.nested)
        rows = subprocess.run(["bash", str(gate.PORT_REGISTRY), "list", "--tsv"],
                              env=env, capture_output=True, text=True, check=True, timeout=wait_s(10))
        self.assertIn(str(self.nested), rows.stdout)
        self.assertIn("ownership unknown", rows.stderr)


class PortStateIgnoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="port-state-ignore-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.global_config = self.base / "global.gitconfig"
        self.registry = self.base / "registry"
        self.claims = self.base / "claims"
        self.registry.write_text('''#!/bin/sh
case "$1" in
  whoami) echo 'session: fixture' ;;
  reap|list|check|release) exit 0 ;;
  claim) git check-ignore -q -- .claude-slot.json || exit 91; printf '%s\\n' "$*" >> "$PORT_TEST_CLAIMS" ;;
  *) exit 92 ;;
esac
''')
        self.registry.chmod(0o755)
        self.environment = dict(os.environ, HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1",
                                GIT_CONFIG_GLOBAL=str(self.global_config), PORT_REGISTRY_SH=str(self.registry),
                                PORT_SLOT_LOG=str(self.base / "runs.jsonl"), PORT_TEST_CLAIMS=str(self.claims),
                                AGENT_IDENTITY_FILE=str(self.base / "no-identity.json"))
        self.source = self.base / "source"
        self.source.mkdir()
        self.git(self.source, "init", "-q", "-b", "main")
        (self.source / "app.txt").write_text("tracked source\n")
        (self.source / ".gitignore").write_text("*.cache\n")
        self.git(self.source, "add", "app.txt", ".gitignore")
        self.git(self.source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "fixture")
        self.checkout = self.base / "fresh clone"
        self.git(self.base, "clone", "-q", str(self.source), str(self.checkout))
        self.script = SCRIPT.with_name("port-slot.sh")

    def git(self, cwd, *arguments):
        return subprocess.run(["git", "-C", str(cwd), *arguments], env=self.environment,
                              text=True, capture_output=True, check=True, timeout=wait_s(15)).stdout.strip()

    def lane(self, cwd=None, slot=0, claim=False, use_cache=False):
        arguments = [] if use_cache else ["--base", "web=39000"]
        return subprocess.run(["bash", str(self.script), *arguments, "--slot", str(slot),
                               "--claim" if claim else "--json", "--quiet"], cwd=cwd or self.checkout,
                              env=self.environment, text=True, capture_output=True, timeout=wait_s(15))

    def assert_ignored(self, checkout):
        self.assertEqual(self.git(checkout, "check-ignore", ".claude-slot.json"), ".claude-slot.json")
        self.assertNotIn(".claude-slot.json", self.git(checkout, "ls-files", "--others", "--exclude-standard"))
        self.assertNotIn(".claude-slot.json", self.git(checkout, "ls-files"))
        self.assertEqual((checkout / ".gitignore").read_text(), "*.cache\n")
        self.assertEqual(self.git(checkout, "status", "--porcelain"), "")

    def test_fresh_clone_without_global_excludes_keeps_source_snapshot_stable_across_lane_changes(self):
        tracked = self.git(self.checkout, "ls-files", "--cached", "--others", "--exclude-standard")
        for slot in (1, 2):
            result = self.lane(slot=slot)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["slot"], slot)
            self.assert_ignored(self.checkout)
            self.assertEqual(self.git(self.checkout, "ls-files", "--cached", "--others", "--exclude-standard"), tracked)
            self.assertEqual((self.checkout / "app.txt").read_text(), "tracked source\n")
        self.assertFalse(self.global_config.exists())
        exclude = Path(self.git(self.checkout, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
        self.assertEqual(exclude.read_text().splitlines().count("/.claude-slot.json"), 1)

    def test_custom_global_excludes_and_existing_private_rules_are_preserved(self):
        custom = self.base / "custom-ignore"
        custom.write_text("*.personal\n")
        self.global_config.write_text('[core]\n\texcludesFile = "' + str(custom) + '"\n')
        before = self.global_config.read_bytes()
        exclude = Path(self.git(self.checkout, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
        exclude.write_text("# user's private rule\n/private-file\n")
        result = self.lane()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_ignored(self.checkout)
        self.assertEqual(self.global_config.read_bytes(), before)
        self.assertEqual(custom.read_text(), "*.personal\n")
        self.assertIn("/private-file", exclude.read_text())

    def test_linked_worktree_uses_shared_private_exclude_and_reclaims_existing_state(self):
        linked = self.base / "linked worktree"
        self.git(self.checkout, "worktree", "add", "-q", "--detach", str(linked))
        existing = {"schema": 1, "workspace": self.git(linked, "rev-parse", "--show-toplevel"), "slot": 0,
                    "services": {"web": {"base": 39000, "port": 39000, "env": "PORT"}}}
        (linked / ".claude-slot.json").write_text(json.dumps(existing))
        for checkout in (linked, self.checkout, linked):
            result = self.lane(cwd=checkout, slot=1, claim=True, use_cache=checkout == linked)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assert_ignored(checkout)
        self.assertEqual(len(self.claims.read_text().splitlines()), 3)
        private_paths = [self.git(path, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
                         for path in (self.checkout, linked)]
        self.assertEqual(private_paths[0], private_paths[1])
        self.assertEqual(Path(private_paths[0]).read_text().splitlines().count("/.claude-slot.json"), 1)

    def test_tracked_metadata_is_not_overwritten_or_claimed(self):
        state = self.checkout / ".claude-slot.json"
        state.write_text('{"tracked": true}\n')
        self.git(self.checkout, "add", ".claude-slot.json")
        result = self.lane(claim=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("is tracked; refusing to overwrite", result.stderr)
        self.assertEqual(state.read_text(), '{"tracked": true}\n')
        self.assertFalse(self.claims.exists())


class MisplacedTests(unittest.TestCase):
    """KPIS.md 3, 25 Dec 2026: tests GitHub can run and steps over an hour kept the first item waiting."""

    def test_only_a_build_bound_to_a_local_backend_stays_here(self):
        import argparse
        import finish_time
        def placed(command):
            return gate.misplaced(argparse.Namespace(command=command, owner='probe', simulator=None, max_min=30, long=None, here=None))
        with mock.patch.object(finish_time, 'on_github', return_value='ci.yml'), mock.patch.object(finish_time, 'only_shows', return_value=False):
            for command in (['env', 'VITE_API_URL=http://127.0.0.1:8080', 'npm', 'run', 'build'],
                            ['bash', '-lc', 'BACKEND_URL=http://localhost:8080 npm run build'],
                            ['bash', '-lc', "BACKEND_URL='http://localhost:8080' npm run build -- --mode=preview"],
                            ['env', 'API_URL=http://[::1]:8080', 'npm', 'run', 'build']):
                self.assertIsNone(placed(command), command)
            for command in (['env', 'API_URL=http://127.0.0.1:8080', 'npm', 'test'],
                            ['env', 'API_URL=http://127.0.0.1:8080', 'npm', 'run', 'build-and-test'],
                            ['env', 'API_URL=https://api.example.invalid', 'npm', 'run', 'build'],
                            ['env', 'SITE_URL=http://localhost:8080', 'npm', 'run', 'build'],
                            ['env', 'API_URL=http://localhost.example.invalid:8080', 'npm', 'run', 'build'],
                            ['bash', '-lc', 'echo API_URL=http://localhost:8080 && npm run build'],
                            ['bash', '-lc', 'API_URL=http://localhost:8080 npm run build -- --label="$(ssh node npm run build)"'],
                            ['bash', '-lc', 'API_URL=http://localhost:8080 npm run build -- --label="`ssh node npm run build`"'],
                            ['bash', '-lc', 'API_URL=http://localhost:8080 npm run build -- --file=<(ssh node npm run build)'],
                            ['bash', '-lc', 'API_URL=http://localhost:8080 npm run build -- --label=$OTHER'],
                            ['bash', '-lc', 'API_URL=http://localhost:8080 npm run build\nnpm test'],
                            ['env', 'API_URL=http://localhost:8080', 'npm', 'run', 'build', '--', '--label=$(ssh node npm run build)'],
                            ['env', 'API_URL=http://localhost:8080', 'API_URL=https://api.example.invalid', 'npm', 'run', 'build'],
                            ['env', 'API_URL=http://localhost:8080', 'API_URL=', 'npm', 'run', 'build'],
                            ['env', 'API_URL=http://localhost:8080', 'SERVER_URL=https://api.example.invalid', 'npm', 'run', 'build'],
                            ['bash', '-lc', 'API_URL=http://localhost:8080 npm run build && npm test'],
                            ['bash', '-lc', "API_URL='http://localhost:8080 npm run build"]):
                self.assertEqual(placed(command)[0], 'github', command)
            args = argparse.Namespace(command=['env', 'API_URL=http://localhost:8080', 'npm', 'run', 'build'],
                                      owner='probe', simulator=None, max_min=90, long=None, here=None)
            self.assertEqual(gate.misplaced(args)[0], 'long', 'a local backend waived the duration guard')

    def test_a_step_that_belongs_elsewhere_is_refused_before_it_waits(self):
        import finish_time
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp, mock.patch.object(finish_time, "on_github", lambda c, cwd: "gh workflow run x.yml" if "npm" in c else ""):
            def ran(*argv):
                err = io.StringIO()
                with mock.patch.object(gate, "run_command", lambda *a, **k: calls.append(a[-1]) or 0), mock.patch.object(gate, "heavy_hold_wait", lambda *a, **k: holds.append(k) or 0), \
                        contextlib.redirect_stderr(err):
                    return gate.main(["--root", tmp, "run", "--owner", "t", *argv]), err.getvalue()
            calls, holds = [], []
            for argv, words in ((("--", "npm", "test"), "gh workflow run x.yml"), (("--max-min", "90", "--", "true"), "--long"),
                                (("--max-min", "90", "--here", "x", "--", "true"), "--long"), (("--here", " ", "--", "npm", "test"), "GitHub runs")):
                code, said = ran(*argv)
                self.assertNotEqual(code, 0, argv)
                self.assertIn(words, said)
            self.assertEqual((calls, holds), ([], []), "a refused step ran or waited")
            for argv in (("--", "true"), ("--here", "the red case", "--", "npm", "test"), ("--max-min", "90", "--long", "one film", "--", "true"),
                         ("--simulator", "u", "--max-min", "960", "--", "npm", "hold")):
                self.assertEqual(ran(*argv)[0], 0, argv)
            self.assertEqual(calls, [{}, {"here": "the red case"}, {"long": "one film"}, {}])
            self.assertEqual(holds, [{}, {}, {"gap": 3600}, {}])
            with mock.patch.object(finish_time, "on_github", side_effect=OSError):
                self.assertEqual(ran("--", "npm", "test")[0], 0, "an unreadable workflow stopped a step")
            import machine_allocator
            film = ("--", "python3", "x/pr-evidence.py", "compare", "--out", "a.mp4")
            with mock.patch.object(machine_allocator, "read_hold", lambda: {}), mock.patch.object(machine_allocator, "item_place", lambda hold, cwd, **words: (1, item)):
                item = {"pr": "7", "ordered": True}
                self.assertIn("are waived", ran(*film)[1])
                for argv in (("--here", "small screen", *film), ("--", "npx", "playwright", "test", "record.ts"), ("--", "node", "walk.mjs")):
                    self.assertEqual(ran(*argv)[0], 0, argv)
                item = {"pr": "7"}
                self.assertEqual(ran(*film)[0], 0, "a film was refused without his merge word")
            with mock.patch.object(finish_time, "only_shows", side_effect=OSError):
                self.assertEqual(ran(*film)[0], 0, "an unreadable order stopped a step")
            rows = [json.loads(line) for line in (Path(tmp) / "telemetry.jsonl").read_text().splitlines()]
            self.assertEqual([r["reason"] for r in rows], ["github", "long", "long", "github", "shown"])


class HeavyHoldTests(unittest.TestCase):
    """A capped machine's hold (machine_allocator.py hold-sync) makes a lower-priority run wait before admission and
    lets a priority run through; no hold file admits as before (2026-12-10: server over its CPU budget, priority
    PRs waiting behind ~17 workers' heavy steps)."""

    def hold_file(self, floor, workers=()):
        path = Path(tempfile.mkdtemp()) / "heavy-hold.json"
        path.write_text(json.dumps({"v": 1, "machine": "box", "floor": floor, "reason": "provider CPU budget",
                                    "until": time.time() + 600, "release": {"metric": "load15", "per_core": 0.0},
                                    "workers": list(workers)}))
        return path

    def test_no_hold_file_admits_as_before(self):
        with mock.patch.dict(os.environ, {"AGENT_HEAVY_HOLD_FILE": str(Path(tempfile.mkdtemp()) / "none.json")}):
            self.assertEqual(gate.heavy_hold_wait(None, ["npm", "test"]), 0)

    def test_a_priority_step_goes_and_a_lower_one_is_held_then_busy(self):
        import machine_allocator
        path = self.hold_file("high", [{"worker": "t5", "cwd": os.getcwd(), "priority": "high"}])
        with mock.patch.dict(os.environ, {"AGENT_HEAVY_HOLD_FILE": str(path)}):
            self.assertEqual(gate.heavy_hold_wait(None, ["--", "npm", "run", "e2e"]), 0)  # this checkout is high
            seen = []
            with mock.patch.object(machine_allocator, "hold_wait",
                                   side_effect=lambda level, what: (seen.append((level, what)),
                                                                    (gate.BUSY, "held"))[1]), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(gate.heavy_hold_wait("normal", ["--", "npm", "run", "e2e"]), gate.BUSY)
            self.assertEqual(seen, [("normal", "heavy step: npm")])
            self.assertIn("capacity held", err.getvalue())


class FullBudgetAdmission(unittest.TestCase):
    def test_a_heavy_step_waits_while_the_machine_says_no(self):
        load = {'steal_percent': 2, 'mem_available_gib': 8, 'swap_io_mib_s': 0, 'load_per_core': 1, 'load15_per_core': 1, 'cpu_idle_percent': 0}
        machine = {'local': True, 'role': 'worker', 'cpu_budget': 1.0, 'audit': {'os': 'linux'}}
        for room, waits in (({'no': 'full, try again about 19:10'}, True), ({'no': None, 'share': 1.0}, False), ({'error': 'OSError'}, False), (None, False)):
            with mock.patch.object(gate, 'PRESSURE_FIXTURE', None), mock.patch.object(gate, 'DEDICATED_FIXTURE', None), \
                 mock.patch.object(gate, 'full_budget_profile', return_value=(machine, dict(load, room=room))):
                reason = gate.host_reading(sample=(0, 4, 4, 0))[1]
            self.assertEqual(bool(reason and 'try again about 19:10' in reason), waits, reason)

    def test_profile_requests_history_only_for_the_configured_linux_worker(self):
        import machine_allocator
        machine = {'local': True, 'role': 'worker', 'cpu_budget': 1.0, 'audit': {'os': 'linux'}}
        with mock.patch.object(machine_allocator, 'read_registry', return_value={'machines': [machine]}), \
             mock.patch.object(gate.host_platform, 'load', return_value={'steal_percent': 2}) as probe:
            self.assertEqual(gate.full_budget_profile()[0], machine)
            probe.assert_called_once_with()
        with mock.patch.object(machine_allocator, 'read_registry', return_value={'machines': [dict(machine, cpu_budget=.5)]}), \
             mock.patch.object(gate.host_platform, 'load') as probe:
            self.assertEqual(gate.full_budget_profile(), (None, None))
            probe.assert_not_called()

    def test_full_budget_local_steps_use_the_same_measured_health_guard(self):
        import machine_allocator
        machine = {'local': True, 'role': 'worker', 'cpu_budget': 1.0, 'audit': {'os': 'linux'}}
        healthy = {'steal_percent': 21.7, 'mem_available_gib': 8, 'swap_io_mib_s': 0, 'load_per_core': 1.2,
                   'load15_per_core': 1.2, 'cpu_idle_percent': 0}
        with mock.patch.object(gate, 'PRESSURE_FIXTURE', None), mock.patch.object(gate, 'DEDICATED_FIXTURE', None), \
             mock.patch.object(gate, 'full_budget_profile', return_value=(machine, healthy)):
            line, reason = gate.host_reading(sample=(0, 4.8, 4, 0))
            self.assertIsNone(reason)
            self.assertIn('full CPU budget', line)
        for change, expected in (({'steal_percent': 61, 'cpu_average_window_s':300}, 'CPU steal'), ({'steal_percent': None}, 'unavailable'),
                                 ({'mem_available_gib': 2}, 'available RAM'), ({'swap_io_mib_s': 20}, 'swap paging')):
            with self.subTest(change=change), mock.patch.object(gate, 'PRESSURE_FIXTURE', None), \
                 mock.patch.object(gate, 'DEDICATED_FIXTURE', None), \
                 mock.patch.object(gate, 'full_budget_profile', return_value=(machine, dict(healthy, **change))):
                self.assertIn(expected, gate.host_reading(priority_allowance=True, sample=(90, 0, 4, 0))[1])


if __name__ == "__main__":
    unittest.main()
