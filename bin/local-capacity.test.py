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


REAL_OTHER_ACCOUNT_SIMULATOR = gate.other_account_simulator  # stubbed there too: who else uses this Mac decides no test
USED_BY, QUOTA_SHARE = gate.used_by, gate.quota_share
REAL_BACKGROUND_CPU_PERCENT = gate.background_cpu_percent  # setUpModule stubs it; its own test uses this


DOCKER_JSON_LINES = gate.docker_json_lines  # the real one: setUpModule puts a stand-in in its place


def setUpModule():
    # These offline fixtures own temporary leases, not the enclosing test runner's real lease.
    samples = tempfile.mkdtemp()  # child processes the tests spawn keep their CPU history away from the host's
    unittest.addModuleCleanup(lambda: shutil.rmtree(samples, ignore_errors=True))
    environment = mock.patch.dict(os.environ, dict({
        key: value for key, value in os.environ.items() if not key.startswith("LOCAL_CAPACITY_")
    }, AGENT_CPU_SAMPLES=os.path.join(samples, "cpu.json"), LOCAL_CAPACITY_OFFLINE="1",
       HERDR_WAITS_DIR=os.path.join(samples, "waits"), HC_TERMINAL_ID="",
       AGENT_ORCHESTRATOR_LOG=os.path.join(samples, "orchestrator-log.jsonl")), clear=True)
    environment.start()
    unittest.addModuleCleanup(environment.stop)
    import machine_allocator
    role = mock.patch.object(machine_allocator, "this_role", return_value="orchestrator")  # a Mac in these tests is the one he works at
    role.start()
    unittest.addModuleCleanup(role.stop)
    # Offline: the host's real swap paging never decides a fixture test (a thrashing test host would defer it).
    # ...and recorded CPU history never carries one test's idle into the next (the smoothing has its own test).
    smoothing = mock.patch.object(gate.host_platform, "smoothed_idle", side_effect=lambda idle, now=None: idle)
    smoothing.start()
    unittest.addModuleCleanup(smoothing.stop)
    # In-process samples default to the Linux load rule on any test host; MacLoadTests patch macOS in explicitly.
    accounts = mock.patch.object(gate, "other_account_simulator", return_value=False)
    accounts.start()
    unittest.addModuleCleanup(accounts.stop)
    linux = mock.patch.object(gate, "load_counts_io", return_value=False)
    linux.start()
    unittest.addModuleCleanup(linux.stop)
    paging = mock.patch.object(gate.host_platform, "swap_pages", return_value=None)
    paging.start()
    unittest.addModuleCleanup(paging.stop)
    memory = mock.patch.object(gate.host_platform, "memory_capacity", return_value={})
    memory.start()
    unittest.addModuleCleanup(memory.stop)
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


def available(*gib):
    """This Linux host's available memory, one reading per admission; the last one stays."""
    left = list(gib)
    return mock.patch.object(gate, "memory_now", side_effect=lambda: {"mem_available_gib": left.pop(0) if len(left) > 1 else left[0]})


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
            token = gate._acquire(self.root, "linux-web", os.getpid(), None)
            self.assertEqual(gate.read_state(self.root)["token"], token)
            self.assertEqual(gate.observe_booted(), [])
            gate.release(self.root, token)
        run.assert_not_called()
        self.assertIsNone(gate.read_state(self.root))

    def test_linux_native_admission_names_mac_handoff_without_a_probe(self):
        with mock.patch.object(gate.subprocess, "run", side_effect=AssertionError("unexpected subprocess")) as run:
            with self.assertRaisesRegex(gate.GateError, "not available on this host.*Mac host"):
                gate._acquire(self.root, "linux-native", os.getpid(), SIM)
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

    def test_competing_processes_each_get_their_own_lease(self):
        ctx = multiprocessing.get_context("fork")
        queue, event = ctx.Queue(), ctx.Event()
        children = [ctx.Process(target=competing, args=(str(self.root), queue, event, "competitor%d" % number))
                    for number in range(5)]
        for child in children:
            child.start()
        event.set()
        answers = [queue.get(timeout=wait_s(10)) for _ in children]
        for child in children:
            child.join(10)
            self.assertEqual(child.exitcode, 0)
        self.assertEqual(sorted(item[0] for item in answers), ["ok"] * 5)
        admitted = {value for kind, value in answers if kind == "ok"}
        self.assertEqual(len(admitted), 5)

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
        gate.release(self.root, gate.acquire(self.root, "fourth", os.getpid(), None))
        self.assertEqual(gate.read_state(self.root), lease)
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

    def test_a_sandbox_without_ps_is_named_and_not_called_a_dead_owner(self):
        for refused, says in ((PermissionError(1, "Operation not permitted"), "outside the sandbox"), (None, "not running")):
            with mock.patch.object(gate, "pid_start", return_value=None), mock.patch.object(gate.subprocess, "run", side_effect=refused), \
                    self.assertRaisesRegex(gate.GateError, says):
                gate.acquire(self.root, "mine", os.getpid(), None)
            self.assertIsNone(gate.read_state(self.root), "a refused start holds a lock")

    def test_pid_reuse_is_visible(self):
        gate.acquire(self.root, "mine", os.getpid(), None)
        lease = gate.read_state(self.root)
        lease["pid_start"] = "old process start"
        gate.write_state(self.root, lease)
        self.assertIn("PID reused", gate.holder_text(self.root, lease))
        gate.acquire(self.root, "other", os.getpid(), None)
        gate.acquire(self.root, "filler", os.getpid(), None)

    def test_foreign_booted_simulator_and_probe_failure_block(self):
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy):
                gate.acquire(self.root, "mine", os.getpid(), SIM)
        with mock.patch.object(gate, "observe_booted", side_effect=gate.GateError("probe failed")):
            with self.assertRaises(gate.GateError):
                gate.acquire(self.root, "mine", os.getpid(), None)
        self.assertIsNone(gate.read_state(self.root))

    def test_a_busy_processor_refuses_no_heavy_step_on_linux(self):
        """Other programs' processor use alone kept a worker's checks waiting while memory and every slot were free."""
        with mock.patch.object(gate, "simulator_pressure", return_value=(40, 4)), \
             mock.patch.object(gate, "cpu_idle_percent", return_value=3), \
             mock.patch.object(gate, "dedicated_profile", return_value=(False, {"mem_available_gib": 8.0, "ram_gib": 15.0})):
            gate.release(self.root, gate.acquire(self.root, "build", os.getpid(), None))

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

    def test_a_lease_already_in_the_second_file_still_counts_with_no_migration(self):
        gate.acquire(self.root, "alpha", os.getpid(), None)
        lease = gate.read_state(self.root)
        gate.write_state(self.root, lease, gate.SECOND_SLOT)
        gate.write_state(self.root, None)
        self.assertEqual((self.root / "priority-lease.json").read_text().count(lease["token"]), 1)
        beta = gate.acquire(self.root, "beta", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root)["token"], beta)
        gamma = gate.acquire(self.root, "gamma", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root, slot="lease-3.json")["token"], gamma)

    def test_each_simulator_is_owned_by_one_lease(self):
        gate.acquire(self.root, "alpha", os.getpid(), SIM)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy):
                gate.acquire(self.root, "beta", os.getpid(), SIM)
            gate.release(self.root, gate.acquire(self.root, "beta", os.getpid(), None))  # other work runs beside it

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

    def test_a_simulator_waits_while_another_account_of_this_mac_runs_one(self):
        """31 Dec 2026: a Mac shared with a teammate. Their simulator is in no list of ours, so its process is read."""
        theirs, ours = os.getuid() + 1, os.getuid()
        host = self.root / "host.json"
        self.root.mkdir(mode=0o700, exist_ok=True)
        sim = "/Library/Developer/CoreSimulator/Volumes/iOS 27/launchd_sim"
        with mock.patch.object(gate, "HOST_FIXTURE", host), mock.patch.object(gate, "admission_guard"), \
                mock.patch.object(gate, "other_account_simulator", REAL_OTHER_ACCOUNT_SIMULATOR):
            host.write_text(json.dumps({"accounts": "%d %s\n%d /sbin/launchd\n" % (theirs, sim, theirs)}))
            for start in (lambda: gate.acquire(self.root, "alpha", os.getpid(), SIM), lambda: gate.claim_sim(self.root, SIM, "alpha")):
                with self.assertRaisesRegex(gate.Busy, "another account on this Mac") as refused:
                    start()
                self.assertEqual(refused.exception.kind, "simulator")
            self.assertEqual(gate.read_claims(self.root), {})
            gate.release(self.root, gate.acquire(self.root, "web", os.getpid(), None))  # other work starts beside it
            host.write_text(json.dumps({"accounts": "unreadable"}))
            with self.assertRaisesRegex(gate.ProbeFailed, "process probe failed"):
                gate.claim_sim(self.root, SIM, "alpha")
            host.write_text(json.dumps({"accounts": "%d %s\n%d /usr/bin/zsh\n" % (ours, sim, theirs)}))
            gate.release(self.root, gate.acquire(self.root, "alpha", os.getpid(), SIM))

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
        with self.assertRaises(gate.Busy) as kept:  # the owner kept its first device on purpose
            gate.claim_sim(self.root, SIM2, "alpha", keep_previous=True)
        self.assertIsNone(kept.exception.kind, "it stood in the line and waited for itself")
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
        self.assertEqual(gate.memory_status_line(dict(today, memory_pressure_level=4)),
                         "memory: pressure critical, available 6.5 GiB, swap 9.6/11.0 GiB: GO")
        linux = {"psi_memory_some10": 30.0, "mem_available_gib": 6, "swap_total_gib": 0, "swap_free_gib": 0}
        self.assertEqual(gate.memory_status_line(linux), "memory: pressure PSI some 30%, available 6.0 GiB, swap none: GO")
        self.assertIn("DEFER heavy work (available memory 0.6 GiB, under 1", gate.memory_status_line(dict(linux, mem_available_gib=0.6)))

    def test_a_linux_heavy_job_runs_in_its_own_memory_scope(self):
        # 2026-12-11: three suites on asus (7.1 GiB, 2 heavy slots) OOM-killed npm ci; each job gets its own cgroup
        with mock.patch.object(gate, "SCOPE_PROBE", True):
            wrapped = gate.memory_scope(["npm", "ci"], ram_gib=7.1)
        self.assertEqual(wrapped[:5], ["systemd-run", "--user", "--scope", "-q", "--collect"])
        self.assertIn("MemoryMax=6246M", wrapped)    # 7.1 - 1.0 reserve
        self.assertIn("MemoryHigh=5324M", wrapped)   # 85% of it (5.2 GiB): throttle first, kill last
        self.assertIn("MemorySwapMax=1024M", wrapped)
        self.assertEqual(wrapped[-3:], ["--", "npm", "ci"])
        with mock.patch.object(gate, "SCOPE_PROBE", False):  # macOS, or no user manager: unchanged
            self.assertEqual(gate.memory_scope(["npm", "ci"], ram_gib=7.1), ["npm", "ci"])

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
             mock.patch.object(gate, 'admission_guard') as probe, \
             mock.patch.object(gate, '_run_command', side_effect=run), \
             mock.patch.object(gate, 'run_estimate', return_value={'place': 0}) as estimate, \
             contextlib.redirect_stdout(io.StringIO()) as answer:
            self.assertEqual(gate.run_command(self.root, 'first', None, ['unused']), 0)
        self.assertEqual(answer.getvalue(), '', 'out=$(gate run -- step) reads only what the step says')
        rows = [json.loads(line) for line in (self.root/'telemetry.jsonl').read_text().splitlines()]
        self.assertEqual(len(rows), 1, 'the existing result row is the only telemetry write')
        self.assertEqual(probe.call_count, attempts[0], 'one question to the machine per attempt')
        estimate.assert_called_once()
        split = rows[0]['wait_breakdown']
        self.assertEqual(split, dict(attempts=5, host_seconds=10.0,
                                    slot_seconds=10.0, own_step_seconds=10.0, other_seconds=10.0,
                                    startup_seconds=1.25))
        self.assertEqual(rows[0]['wait_seconds'], 41.25)
        self.assertEqual(rows[0]['refused_seconds'], 0, 'the existing host-refusal field keeps its original rule')

    def test_held_slot_and_own_step_keep_the_existing_lease_format(self):
        with mock.patch.object(gate, 'simulator_pressure', return_value=(0, 4)):
            first = gate.acquire(self.root, 'earlier', os.getpid(), None)
            with self.assertRaises(gate.Busy) as own:
                gate.acquire(self.root, 'earlier', os.getpid(), None)
            self.assertEqual(own.exception.wait_kind, 'own')
            gate.release(self.root, first)

    def test_a_new_lease_carries_only_the_fields_every_older_copy_accepts(self):
        token = gate.acquire(self.root, 'writer', os.getpid(), None)
        self.assertEqual(set(json.loads((self.root/gate.LEASE_SLOT).read_text())),
                         {'owner', 'pid', 'pid_start', 'simulator', 'token', 'created', 'child', 'stages'})
        hold, _ = gate.read_hold(self.root, token)
        self.assertEqual(set(hold), {'pid_ns', 'held'})
        gate.release(self.root, token)

    def test_a_pressure_defer_reclaims_an_abandoned_stack_once(self):
        with available(0.5, 0.5, 4), \
             mock.patch.object(gate, "RETRY_SECONDS", 0.05), \
             mock.patch.object(gate, "stack_sweep", return_value=["stopped idle stack done (/w/done)"]) as sweep:
            self.assertEqual(gate.run_command(self.root, "build", None, [sys.executable, "-c", "pass"],
                                              wait_seconds=5), 0)
        sweep.assert_called_once()
        self.assertTrue(sweep.call_args.args[0])  # apply=True: the done session's stack is stopped

    def test_a_deferral_in_tests_reaches_no_host_docker_or_park(self):
        with available(0.5, 4), \
             mock.patch.object(gate, "RETRY_SECONDS", 0.05), \
             mock.patch.object(gate.subprocess, "run", wraps=gate.subprocess.run) as run:
            self.assertEqual(gate.run_command(self.root, "build", None, [sys.executable, "-c", "pass"],
                                              wait_seconds=5), 0)
        self.assertFalse(gate.PARK.exists())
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

    def test_a_memory_defer_runs_the_session_park_once_and_a_cpu_defer_does_not(self):
        with mock.patch.object(gate, "stack_sweep", return_value=[]), \
             mock.patch.object(gate, "PARK", Path(__file__).resolve()), \
             mock.patch.object(gate, "read_stack_leases", return_value={}), \
             mock.patch.object(gate, "sandboxed", return_value=False), \
             mock.patch.object(gate.subprocess, "Popen") as run:
            self.assertEqual(gate.reclaim_under_pressure(self.root, memory=True), [])
            self.assertEqual(run.call_args.args[0][-4:], ["auto", "--room", "--for", "low"])
            self.assertTrue(run.call_args.kwargs["start_new_session"], "a wait that ends would cut it between a chat's end and its note")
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

    def test_admission_reads_no_processor(self):
        """A failed iostat once kept a step out; a start no longer asks for the processor at all."""
        with mock.patch.object(gate, "sample_host", side_effect=AssertionError("load refuses nothing")):
            gate.release(self.root, gate.acquire(self.root, "sample", os.getpid(), None))
            with available(0.5), self.assertRaisesRegex(gate.Busy, "heavy step deferred: available memory 0.5 GiB, under 1"):
                gate.acquire(self.root, "sample", os.getpid(), None)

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
        lock_path, begun = Path(self.tmp.name).resolve() / "old.lock", self.root / "begun"
        self.root.mkdir()
        (self.root / "bridge.json").write_text(json.dumps({"lockPaths": [str(lock_path)]}))
        sim_fixture = self.root / "booted.json"
        sim_fixture.write_text('{"devices":{}}')
        pressure_fixture = self.root / "pressure.json"
        pressure_fixture.write_text('{"load":0,"cores":8}')
        env = dict(os.environ, LOCAL_CAPACITY_SIMCTL_JSON=str(sim_fixture),
                   LOCAL_CAPACITY_PRESSURE_JSON=str(pressure_fixture))
        runner = subprocess.Popen([sys.executable, str(SCRIPT), "--root", str(self.root),
                                   "run", "--owner", "runner", "--", "sh", "-c", 'echo > "$0"; exec sleep 30', str(begun)],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        group = None
        try:
            deadline = time.monotonic() + wait_s(8)
            while time.monotonic() < deadline:
                lease = gate.read_state(self.root)
                if begun.exists() and lease and lease["child"] and "pgid" in lease["child"]:  # before that the step only waits for its start, and ends with the run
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
        self.assertEqual(checked, ["simctl", "stacks", "holder", "processes"])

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
        for slot in (gate.LEASE_SLOT, gate.SECOND_SLOT):
            self.hold(slot, "live-" + slot, os.getpid(), gate.pid_start(os.getpid()), self.live_group())

    def telemetry(self):
        path = self.root / "telemetry.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_dead_owner_with_exited_group_and_no_simulator_is_released_on_admission(self):
        self.fill_other_slots()
        dead = self.exited_group()
        self.hold("lease-3.json", "pending-prod-replay", dead, "old start", dead)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            token = gate.acquire(self.root, "newcomer", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root, slot="lease-3.json")["token"], token)
        self.assertIn("auto-released heavy slot 3: holder=pending-prod-replay (owner pid %d not running" % dead,
                      stderr.getvalue())
        event = self.telemetry()[-1]
        self.assertEqual((event["event"], event["owner"], event["slot"], event["pgid"]),
                         ("auto-release", "pending-prod-replay", 3, dead))
        self.assertIn("not running", event["reason"])

    def test_reused_owner_pid_with_exited_group_is_released(self):
        self.fill_other_slots()
        dead = self.exited_group()
        self.hold("lease-3.json", "reused", os.getpid(), "old process start", dead)
        with contextlib.redirect_stderr(io.StringIO()):
            gate.acquire(self.root, "newcomer", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root, slot="lease-3.json")["owner"], "newcomer")
        self.assertIn("reused", self.telemetry()[-1]["reason"])

    def test_live_process_in_the_recorded_group_keeps_the_lease(self):
        self.fill_other_slots()
        dead = self.exited_group()
        lease = self.hold("lease-3.json", "still-building", dead, "old start", self.live_group())
        gate.acquire(self.root, "newcomer", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root, slot="lease-3.json"), lease)
        self.assertEqual(self.telemetry(), [])

    def test_live_stage_group_keeps_the_lease(self):
        dead = self.exited_group()
        lease = self.hold("lease-3.json", "staged", dead, "old start", dead)
        stage = self.live_group()
        lease["stages"] = [{"pid": stage, "pgid": stage, "pid_start": "stage start"}]
        gate.write_state(self.root, lease, "lease-3.json")
        self.assertEqual(gate.reap_dead_leases(self.root), [])
        self.assertEqual(gate.read_state(self.root, slot="lease-3.json"), lease)

    def test_simulator_lease_is_kept_while_its_device_is_booted_or_unread(self):
        dead = self.exited_group()
        lease = self.hold("lease-3.json", "sim-holder", dead, "old start", dead, simulator=SIM)
        for booted, claims in (([SIM], {}), ([SIM2], {SIM2: "sim-holder"})):
            with self.subTest(booted=booted, claims=claims), \
                 mock.patch.object(gate, "observe_booted", return_value=booted):
                gate.write_claims(self.root, claims)
                self.assertEqual(gate.reap_dead_leases(self.root), [])
                self.assertEqual(gate.read_state(self.root, slot="lease-3.json"), lease)
        gate.write_claims(self.root, {})
        with mock.patch.object(gate, "observe_booted", side_effect=gate.ProbeFailed("simulator probe failed")):
            self.assertEqual(gate.reap_dead_leases(self.root), [])
        self.assertEqual(gate.read_state(self.root, slot="lease-3.json"), lease)

    def test_dead_simulator_lease_with_its_device_shut_down_self_reaps(self):
        # A runner killed by the background tool's time limit left a simulator lease that blocked its own
        # owner's later native runs until a manual inspected release (the fix for that session).
        self.fill_other_slots()
        dead = self.exited_group()
        self.hold("lease-3.json", "killed-runner", dead, "old start", dead, simulator=SIM)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            token = gate.acquire(self.root, "killed-runner", os.getpid(), None)
        self.assertEqual(gate.read_state(self.root, slot="lease-3.json")["token"], token)
        self.assertIn("holder=killed-runner (owner pid %d not running; command group %d exited; simulator %s shut down"
                      % (dead, dead, SIM), stderr.getvalue())

    def test_own_booted_orphan_names_its_inspected_release_in_the_wait_line(self):
        dead = self.exited_group()
        lease = self.hold("lease-3.json", "killed-runner", dead, "old start", dead, simulator=SIM)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            with self.assertRaises(gate.Busy) as own:
                gate.acquire(self.root, "killed-runner", os.getpid(), None)
        for message in (str(own.exception),):
            self.assertIn("shut down %s if it is booted, then release it" % SIM, message)
            self.assertIn("release --orphan-inspected --token", message)
            self.assertIn(str(self.root / "lease-3.json"), message)
            self.assertNotIn(lease["token"], message)

    def test_dead_simulator_lease_names_its_inspected_release_without_the_token(self):
        # A hold killed by the tool's background cap leaves a simulator lease that is never auto-released;
        # status, release-sim and reclaim-sim must all point at the inspected token release (the fix for a
        # session that had to read the slot file by hand after both sim commands refused).
        dead = self.exited_group()
        lease = self.hold("lease-3.json", "sim-holder", dead, "old start", dead, simulator=SIM)
        hint = gate.orphan_release_hint(self.root, "lease-3.json", lease)
        self.assertIn("release --orphan-inspected --token", hint)
        self.assertIn(str(self.root / "lease-3.json"), hint)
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
        self.assertIsNone(gate.read_state(self.root, slot="lease-3.json"))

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
        unknown = self.hold("lease-3.json", "unknown", os.getpid(), "old start", dead)
        with mock.patch.object(gate, "pid_start", return_value=None):
            self.assertEqual(gate.reap_dead_leases(self.root), [])
        self.assertEqual([gate.read_state(self.root, slot=name) for name in gate.slots(self.root)[1:3]], [bare, unknown])

    def pending(self, slot, owner, pid, start, simulator=None):
        lease = self.hold(slot, owner, pid, start, self.exited_group(), simulator=simulator)
        lease["child"] = {"state": "pending"}
        gate.write_state(self.root, lease, slot)
        return lease

    def test_a_pending_lease_is_freed_once_its_runner_is_dead(self):
        """The command waits on its runner's pipe for the grant, so a dead runner's pending command never ran."""
        live = self.pending(gate.LEASE_SLOT, "starting", os.getpid(), gate.pid_start(os.getpid()))
        self.pending(gate.SECOND_SLOT, "lost-start", self.exited_group(), "old start")
        booted = self.pending("lease-3.json", "lost-sim-start", self.exited_group(), "old start", simulator=SIM)
        stderr = io.StringIO()
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]), contextlib.redirect_stderr(stderr):
            self.assertEqual(len(gate.reap_dead_leases(self.root)), 1)
        self.assertIn("holder=lost-start", stderr.getvalue())
        self.assertIn("its command never started", stderr.getvalue())
        self.assertEqual([gate.read_state(self.root, slot=name) for name in gate.slots(self.root)[:3]], [live, None, booted])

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

    def test_live_priority_sessions_dead_lease_is_released(self):
        # A live priority session keeps its live leases; a dead one only blocked its own owner.
        gate.prioritize(self.root, "vip", 30, False, workspace=None)
        live = self.hold(gate.LEASE_SLOT, "vip-live", os.getpid(), gate.pid_start(os.getpid()), self.live_group())
        dead = self.exited_group()
        self.hold("lease-3.json", "vip", dead, "old start", dead)
        stderr = io.StringIO()
        with mock.patch.object(gate, "owner_session_live", return_value=True), contextlib.redirect_stderr(stderr):
            self.assertEqual(len(gate.reap_dead_leases(self.root)), 1)
        self.assertIn("holder=vip (owner pid %d not running" % dead, stderr.getvalue())
        self.assertIsNone(gate.read_state(self.root, slot="lease-3.json"))
        self.assertEqual(gate.read_state(self.root, slot=gate.LEASE_SLOT), live)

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
        gate.write_state(self.root, None, gate.LEASE_SLOT)
        del token

    def test_a_lease_replaced_after_the_probe_is_not_released(self):
        dead = self.exited_group()
        self.hold("lease-3.json", "gone", dead, "old start", dead)
        original = gate.provably_dead

        def replace_then_judge(lease, *args):
            verdict = original(lease, *args)
            self.hold("lease-3.json", "replacement", dead, "old start", dead)
            return verdict

        with mock.patch.object(gate, "provably_dead", side_effect=replace_then_judge):
            self.assertEqual(gate.reap_dead_leases(self.root), [])
        self.assertEqual(gate.read_state(self.root, slot="lease-3.json")["owner"], "replacement")

    def test_status_and_watchdog_release_and_print_the_owner_and_slot(self):
        for action in ("status", "watchdog"):
            dead = self.exited_group()
            self.hold("lease-3.json", "ended-" + action, dead, "old start", dead)
            stderr = io.StringIO()
            with mock.patch.object(gate, "process_table", return_value=[]), \
                 mock.patch.object(gate, "stack_sweep", return_value=[]), \
                 mock.patch.object(gate, "print_stacks"), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                self.assertEqual(gate.main(["--root", str(self.root), action]), 0)
            self.assertIn("auto-released heavy slot 3: holder=ended-" + action, stderr.getvalue())
            self.assertIsNone(gate.read_state(self.root, slot="lease-3.json"))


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
             mock.patch.object(gate.subprocess, "run", return_value=empty) as run, mock.patch.object(gate.subprocess, "Popen", run):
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

    def test_a_wait_becomes_the_new_program_and_keeps_its_place(self):
        """31 Dec 2026: the line was repaired at 07:59, and the two who stood in it went on by the old rule."""
        self.cli("cpu")
        (self.root / "pressure.json").write_text(json.dumps({"load": 0, "cores": 8}))
        folder = self.root / "bin"
        folder.mkdir()
        for path in SCRIPT.parent.iterdir():
            if path.name != SCRIPT.name:
                (folder / path.name).symlink_to(path)
        program = folder / SCRIPT.name
        old = SCRIPT.read_text().replace("RETRY_SECONDS = 10\n", "RETRY_SECONDS = .3\n")
        program.write_text(old.replace("def take_room(root, room, reading):\n", "def take_room(root, room, reading):\n    write_room(room)\n    raise cap_busy('room', 'the old rule').waiting('slot')\n"))
        env = dict(os.environ, LOCAL_CAPACITY_SIMCTL_JSON=str(self.root / "booted.json"), LOCAL_CAPACITY_PRESSURE_JSON=str(self.root / "pressure.json"),
                   LOCAL_CAPACITY_HOST_JSON=str(self.root / "host.json"), LOCAL_CAPACITY_OFFLINE="1")
        run = subprocess.Popen([sys.executable, str(program), "--root", str(self.root), "run", "--owner", "me", "--wait-min", "5", "--", "echo", "it ran"],
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(run.kill)
        until = time.time() + wait_s(20)
        while not list(self.root.glob("room-*")) and time.time() < until:
            time.sleep(.1)
        asked = json.loads(next(self.root.glob("room-*")).read_text())["asked"]
        program.write_text("def half written(")
        time.sleep(1)
        self.assertIsNone(run.poll(), "a file that is being written ended the wait")
        program.write_text(old.replace('def write_room(room):\n', 'def write_room(room):\n    print("asked %r" % room["row"]["asked"], file=sys.stderr)\n'))
        out, err = run.communicate(timeout=wait_s(30))
        self.assertEqual((run.returncode, out), (0, "it ran\n"), err)
        self.assertIn("goes on in the new one", err)
        self.assertIn("asked %r" % asked, err, "it lost its place")
        row = json.loads((self.root / "telemetry.jsonl").read_text().splitlines()[-1])
        self.assertGreater(row["wait_seconds"], 1, "the wait before it was forgotten")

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

    def test_background_work_waits_only_for_his_sleep_order(self):
        """A named priority, a held lease and a short memory keep no config suite: it runs at low QoS beside them."""
        import machine_allocator
        gate.prioritize(self.root, "914113e1", 30, False, workspace="/")
        gate.acquire(self.root, "walker", os.getpid(), None)
        with available(0.1):
            self.assertFalse(gate.background_wait("config suite", 3600))
        self.assertEqual(self.cli("background-wait", "--max-min", "0", load=40).returncode, 0)
        waits, seen, asleep = Path(self.tmp.name) / "waits", [], [True]

        def tick(seconds):
            seen.append((seconds, json.loads(next(waits.glob("*.json")).read_text())["reason"]))
            asleep[0] = len(seen) < 2

        with mock.patch.object(machine_allocator, "quiet_active", side_effect=lambda hold: asleep[0]), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertTrue(gate.background_wait("config suite", 3600, recheck=180, sleep=tick, waits_dir=waits))
            asleep[0] = True
            with self.assertRaisesRegex(gate.Busy, "sleep order; gave up after 0 min"):
                gate.background_wait("config suite", 0, waits_dir=waits)
        self.assertEqual(seen, [(180, "machine quiet by verified sleep order")] * 2)
        self.assertEqual(err.getvalue().count("\n"), 2, "one status line per wait, not one per re-check")
        self.assertEqual(list(waits.glob("*.json")), [], "the beacon is removed when the wait ends")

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

    def test_priority_owner_keeps_the_memory_guard(self):
        gate.prioritize(self.root, "vip", 30, False)
        with available(0.5), self.assertRaisesRegex(gate.Busy, "available memory"):
            gate.acquire(self.root, "vip", os.getpid(), None)
        self.assertIsNone(gate.read_state(self.root))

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

    def test_a_priority_owner_starts_beside_any_number(self):
        gate.acquire(self.root, "holder", os.getpid(), None)
        gate.acquire(self.root, "middle", os.getpid(), None)
        gate.prioritize(self.root, "first", 30, False)
        gate.acquire(self.root, "first", os.getpid(), None)
        gate.prioritize(self.root, "second", 30, False, replace=True)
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
        self.assertEqual((io_wait.returncode, io_wait.stdout[:12]), (0, "GO idle=57% "), io_wait.stdout)

    def test_a_failed_host_probe_holds_nothing(self):
        self.root.mkdir(mode=0o700, exist_ok=True)
        (self.root / "booted.json").write_text('{"devices":{}}')
        env = dict(os.environ, LOCAL_CAPACITY_PRESSURE_JSON=str(self.root / "pressure.json"),
                   LOCAL_CAPACITY_SIMCTL_JSON=str(self.root / "booted.json"))
        for fixture, message in (({"load": 0, "cores": 8, "idle": "unreadable"}, "CPU probe failed"), ({"load": 0, "idle": 90}, "host load probe failed")):
            (self.root / "pressure.json").write_text(json.dumps(fixture))
            for args in (("run", "--owner", "prober", "--wait-min", "0", "--", sys.executable, "-c", "pass"), ("cpu",)):
                result = subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), *args],
                                        env=env, capture_output=True, text=True, timeout=wait_s(20))
                self.assertEqual(result.returncode, 0, (args, result.stderr))
            self.assertIn("GO " + message, result.stdout)
        self.assertIsNone(gate.read_state(self.root))
        self.assertEqual(gate.read_claims(self.root), {})

    def test_status_prints_every_slot_free_and_held(self):
        free = self.cli("status").stdout.splitlines()
        self.assertEqual(free[0], "heavy slot 1: free")
        gate.acquire(self.root, "alpha", os.getpid(), None)
        lines = self.cli("status").stdout.splitlines()
        self.assertTrue(lines[0].startswith("heavy slot 1: holder=alpha "), lines)
        self.assertEqual(lines[1], "heavy slot 2: free")
        gate.acquire(self.root, "beta", os.getpid(), None)
        gate.acquire(self.root, "gamma", os.getpid(), None)
        lines = self.cli("status").stdout.splitlines()
        self.assertTrue(lines[1].startswith("heavy slot 2: holder=beta "), lines)
        self.assertTrue(lines[2].startswith("heavy slot 3: holder=gamma "), lines)

    def test_status_says_the_measured_room_and_never_free_on_a_full_machine(self):
        """31 Dec 2026, 09:49: "heavy slot 2: free" at a load of 381, and three workers started their browser suites past the counter."""
        run = dict(asked=1, gib=2.5, cores=2.0, rank=2, pid=1, what="unit-test by other", sim=False, waits="")
        def line(idle, memory, *others):
            with mock.patch.object(gate, "rooms", return_value=list(others)), mock.patch.object(gate, "sample_host", return_value=(idle, 0, 8, 0)), \
                    mock.patch.object(gate, "memory_now", return_value=memory), mock.patch.object(gate, "used_by", return_value={1: (.5, .5)}), \
                    mock.patch("machine_allocator.his_mac", return_value=False), mock.patch.object(gate.os, "cpu_count", return_value=10):
                return gate.room_now(self.root)
        self.assertEqual(line(80, {"mem_available_gib": 0.3}), "free")
        self.assertEqual(line(10, {}), "no room now: the processor is full: 9.0 of 10.0 cores are in use, the line is 9.0; `run` waits for its turn by itself")
        self.assertEqual(line(20, {}, dict(run, runs=True, since=time.time())), "no room now: the processor is full: 8.0 of 10.0 cores are in use and "
                         "1.5 are promised, the line is 9.0; `run` waits for its turn by itself", "what a new run has still to take is not free")
        self.assertEqual(line(20, {}, dict(run, runs=True, since=1)), "free")
        self.assertEqual(line(20, {}, dict(run, runs=False)), "free, 1 waiting")
        with mock.patch("machine_allocator.stall_reason", return_value="it swaps 40% of the time"):
            self.assertEqual(line(80, {}), "no room now: it swaps 40% of the time; `run` waits for its turn by itself")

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
        self.assertEqual(gate.read_state(self.root, slot="lease-3.json")["token"], token)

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
            return {"mem_available_gib": 0.5}

        with mock.patch.object(gate, "memory_now", side_effect=probe):
            with self.assertRaisesRegex(gate.Busy, "available memory"):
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
        """(an owned group on a mocked child, the signals it sent)."""
        child = mock.Mock(pid=43210, returncode=None)
        owned = gate.OwnedGroup(child, "child-start")
        patches = (mock.patch.object(owned, "child_identity", return_value=(43210, os.getpid(), 43210, ["child-start"], "T")),
                   mock.patch.object(owned, "group_running", return_value=False), mock.patch.object(gate.os, "killpg"))
        self.signals = [patch.start() for patch in patches][-1]
        for patch in patches:
            self.addCleanup(patch.stop)
        return owned

    def test_a_named_priority_keeps_no_other_step_out(self):
        gate.prioritize(self.root, "primary", 30, False)
        for owner in ("one", "two", "three"):
            gate.acquire(self.root, owner, os.getpid(), None)
        self.assertEqual([gate.step_share(self.root, [], owner)[1] for owner in ("one", "primary")], [gate.LOW_NICE, gate.HEAVY_NICE])
        gate.acquire(self.root, "primary", os.getpid(), None)
        self.assertEqual(sum(bool(gate.read_state(self.root, slot=s)) for s in gate.slots(self.root)), 4)

    def test_others_start_beside_a_primary_that_runs(self):
        gate.prioritize(self.root, "primary", 30, False)
        for owner in ("primary", "one", "two", "three"):
            gate.acquire(self.root, owner, os.getpid(), None)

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
            self.assertFalse(owned.signal(signal.SIGTERM, read_while_running))
        self.assertEqual(done.wait(), 3)
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        still = gate.OwnedGroup(live, gate.pid_start(live.pid))
        with mock.patch.object(gate.os, "killpg", side_effect=PermissionError), \
                self.assertRaisesRegex(gate.GateError, "signal refused; retain its lease"):
            still.signal(signal.SIGTERM)

    def test_each_signal_rechecks_the_identity(self):
        c = self.controller()
        for pid, group, start in ((1, 43210, "child-start"), (43210, 999, "child-start"), (43210, 43210, "reused")):
            with mock.patch.object(c, "child_identity", return_value=(pid, os.getpid(), group, [start], "T")):
                with self.assertRaises(gate.GateError):
                    c.signal(signal.SIGTERM)
        with mock.patch.object(c, "child_identity", side_effect=gate.GateError("identity unavailable")):
            with self.assertRaisesRegex(gate.GateError, "identity unavailable"):
                c.signal(signal.SIGTERM)
        self.signals.assert_not_called()

    def test_unreaped_exited_leader_keeps_descendant_group_identity(self):
        c = self.controller()
        with mock.patch.object(c, "child_identity", return_value=(43210, os.getpid(), 43210, ["child-start"], "Z")):
            self.assertTrue(c.signal(signal.SIGTERM))
        self.signals.assert_called_once_with(43210, signal.SIGTERM)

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

    def test_compute_runs_beside_unknown_legacy_holder_reserving_native_lane(self):
        PriorityTests.hold_bridge(self)
        with mock.patch.object(gate, "legacy_bridge", side_effect=AssertionError("compute must not touch mutex")):
            self.assertEqual(gate.run_command(self.root, "compute", None, [sys.executable, "-c", "pass"],
                                             resource="compute"), 0)
        for owner in ("one", "two"):
            gate.acquire(self.root, owner, os.getpid(), None, allow_bridge=True, compute_only=True)
        self.assertIsNone(gate.read_state(self.root))
        with self.assertRaises(gate.Busy):
            gate.run_command(self.root, "native", None, ["unused"], wait_seconds=0)

    def test_registered_native_counts_once_and_compute_primary_can_enter(self):
        PriorityTests.hold_bridge(self)
        gate.acquire(self.root, "native", os.getpid(), None, allow_bridge=True)
        gate.prioritize(self.root, "primary", 30, False)
        gate.acquire(self.root, "secondary", os.getpid(), None, allow_bridge=True, compute_only=True)
        gate.acquire(self.root, "primary", os.getpid(), None, allow_bridge=True, compute_only=True)
        self.assertEqual(sum(bool(gate.read_state(self.root, slot=s)) for s in gate.slots(self.root)), 3)

    def test_compute_keeps_pressure_and_simulator_guards(self):
        PriorityTests.hold_bridge(self)
        with available(0.5):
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
                gate.release(self.root, gate.acquire(self.root, "ordinary", os.getpid(), None))

    def test_low_idle_refuses_no_ordinary_work_on_macos(self):
        with self.under(200, 10):
            gate.release(self.root, gate.acquire(self.root, "ordinary", os.getpid(), None))


class RefusedStepTests(unittest.TestCase):
    setUp = PriorityTests.setUp
    under = MacLoadTests.under
    FREE = {"memory_pressure_level": 1, "mem_available_gib": 9.0}

    def test_no_count_of_heavy_steps_holds_one_back(self):
        """30 Dec 2026: two workers stood behind "one at a time on a machine with up to 4 cores" while it had room."""
        for mac in (True, False):
            with self.under(200, 0, self.FREE), mock.patch.object(gate, "load_counts_io", return_value=mac):
                tokens = [gate.acquire(self.root, "step%d" % n, os.getpid(), None, child_pending=not n % 2) for n in range(8)]
                self.assertEqual(len(set(tokens)), 8)
                self.assertEqual(len(gate.slots(self.root)), 9, "one free name stays")
            for slot in gate.slots(self.root):
                gate.write_state(self.root, None, slot)

    def test_a_refused_step_is_one_log_row(self):
        log = Path(os.environ["AGENT_ORCHESTRATOR_LOG"])
        log.unlink(missing_ok=True)
        gate.acquire(self.root, "alpha", os.getpid(), None)
        with available(0.6):
            with mock.patch.object(gate, "RETRY_SECONDS", 0.01), self.assertRaises(gate.Busy):
                gate.run_command(self.root, "beta", SIM, [sys.executable, "-c", "pass"], wait_seconds=0.2)
        rows = [r for r in map(json.loads, log.read_text().splitlines()) if r["t"] == "start-refused"]
        self.assertEqual([r["path"] for r in rows], ["local-capacity"], rows)
        self.assertIn("available memory 0.6 GiB", rows[0]["reason"])


class MachineSaysNoTests(unittest.TestCase):
    """What still holds a start: the kernel's edge on Linux and a nearly full disk on a Mac. Nothing ends a step that runs."""
    under = MacLoadTests.under
    setUp = PriorityTests.setUp

    def walk(self, owner="walk", simulator=SIM):
        gate.release(self.root, gate.acquire(self.root, owner, os.getpid(), simulator))

    def test_no_memory_reading_holds_anything_on_a_mac(self):
        """Simon, 30 Dec 2026: "even when it's full, it will automatically prioritize and make room for what you start"."""
        for memory in ({"memory_pressure_level": 4, "mem_available_gib": 0.2}, {"memory_pressure_level": 2, "mem_available_gib": 5.4,
                       "swap_total_gib": 17.0, "swap_free_gib": 0.1}, {"memory_pressure_level": None, "mem_available_gib": None}):
            with self.subTest(memory=memory), self.under(97, 5, memory):
                self.walk()
                self.walk(simulator=None)
                gate.claim_sim(self.root, SIM, "walk")
                gate.release_sim(self.root, SIM, "walk")
                gate.admission_guard("stack start")

    def test_only_the_kernels_edge_holds_a_step_on_linux(self):
        busy = {"psi_memory_some10": 90.0, "swap_io_mib_s": 99, "mem_available_gib": 1.1}
        for memory in (busy, {"psi_memory_some10": 90.0}, {}):
            with self.subTest(memory=memory), mock.patch.object(gate, "memory_now", return_value=memory):
                self.walk()
        gate.prioritize(self.root, "primary", 30, False)
        for owner in ("walk", "primary"):
            with available(0.9), self.assertRaisesRegex(gate.Busy, "available memory 0.9 GiB, under 1"):
                self.walk(owner)

    def test_a_nearly_full_disk_holds_every_start_on_a_mac(self):
        for free, held in ((6, True), (11, False)):
            with self.under(1, 90), mock.patch.object(gate.shutil, "disk_usage", return_value=mock.Mock(free=free * 1024 ** 3)):
                for start in (self.walk, lambda: self.walk(simulator=None), lambda: gate.admission_guard("stack start")):
                    with self.assertRaisesRegex(gate.Busy, "disk is nearly full: 6.0 GiB free") if held else contextlib.nullcontext():
                        start()


class PriorityRunTests(unittest.TestCase):
    setUp = PriorityTests.setUp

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
            self.assertFalse(any(gate.read_state(self.root, slot=s) for s in gate.slots(self.root)))

    def test_prioritized_simulator_run_with_stages_is_admitted_under_cpu_contention(self):
        gate.prioritize(self.root, "primary", 30, False)
        staged = [sys.executable, str(SCRIPT), "stage", "--timeout-seconds", "5", "--", sys.executable, "-c", "pass"]
        with mock.patch.object(gate, "shutdown_owned") as shutdown:
            self.assertEqual(gate.run_command(self.root, "primary", SIM, staged, wait_seconds=0), 0)
        shutdown.assert_called_once_with(SIM)
        self.assertIsNone(gate.read_state(self.root))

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
        self.assertEqual(gate.reclaim_hint(self.root, [], SIM), "")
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
            self.assertEqual(gate.reclaim_hint(self.root, [], SIM), "")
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
        for name, value in (("simulator_pressure", (0, 8)), ("cpu_idle_percent", 90),
                            ("load_counts_io", True)):  # a Mac: Docker has a VM of its own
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

    def full(self, *workspaces):
        """The Docker VM as measured with these stacks in it: no room for one more."""
        self.host["stack_usage"] = {"total": 7.0, "stacks": {ws: 7.0 / len(workspaces) for ws in workspaces}}

    def running(self, *workspaces, supabase=True):
        self.host["stacks"] = [{"project": Path(ws).name, "workdir": ws, "supabase": supabase} for ws in workspaces]

    def test_only_a_measured_full_docker_vm_refuses_a_stack(self):
        self.running("/w/a", "/w/b")
        self.host["sessions"] = ["/w/a", "/w/b", "/w/c", "/w/d"]
        for owner, workspace in (("alpha", "/w/a"), ("beta", "/w/b"), ("gamma", "/w/c")):  # a count nothing measured
            gate.stack_acquire(self.root, owner, workspace)
        self.full("/w/a", "/w/b")
        with mock.patch.object(gate, "load_counts_io", return_value=False):  # Linux: the containers share the host's memory
            gate.stack_acquire(self.root, "delta", "/w/d")
        with self.assertRaisesRegex(gate.Busy, "local dev stacks in use"):
            gate.stack_acquire(self.root, "epsilon", "/w/e")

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

    def test_a_virtual_machine_counts_a_stack_as_it_grows_not_as_it_rests(self):
        rest = {"total": 0.6, "stacks": {"/w/a": 0.6}}
        with mock.patch.object(gate, "stack_usage", return_value=rest), mock.patch.object(gate, "docker_vm_gib", return_value=5.8):
            for colima, stacks in ((None, 5), ("/x/colima", 1)):
                with mock.patch.object(gate.shutil, "which", return_value=colima):
                    self.assertEqual(gate.stack_ceiling({"/w/a": {}}, ["/w/a"])[0], stacks)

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
        self.full("/w/a", "/w/b")
        with self.assertRaises(gate.Busy) as refused:
            gate.stack_acquire(self.root, "gamma", "/w/c")
        self.assertIn("2 of 2 local dev stacks in use", str(refused.exception))
        self.assertIn("/w/a", str(refused.exception))
        gate.stack_acquire(self.root, "alpha", "/w/a")

    def test_fresh_leases_count_before_containers_appear(self):
        self.running("/w/a")
        self.host["activity"] = {"/w/a": time.time()}
        self.host["stack_usage"] = {"total": 2.0, "stacks": {"/w/a": 2.0}}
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
        self.full("/w/a", "/w/b")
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
        with available(0.5), mock.patch.object(gate, "load_counts_io", return_value=False):
            with self.assertRaises(gate.Busy) as refused:
                gate.stack_acquire(self.root, "other", "/w/c")
        self.assertIn("stack start deferred: available memory 0.5 GiB", str(refused.exception))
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
        self.full("/w/preview", "/w/live")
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
        with mock.patch.object(gate.subprocess, "run", side_effect=start), mock.patch.object(gate, "used_by", return_value={}), mock.patch("builtins.print"):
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

    def test_a_mac_without_docker_desktop_runs_its_virtual_machine_only_while_a_stack_needs_it(self):
        fake, up = Path(self.tmp.name) / "bin", Path(self.tmp.name) / "up"
        fake.mkdir()
        for name, text in (("colima", f'case $1 in start) for size; do :; done; echo "$size" > {up};; stop) rm {up};; esac'),
                           ("docker", f"[ -e {up} ] || {{ echo 'failed to connect: check if the daemon is running' >&2; exit 1; }}; case $1 in info) echo 29;; events) echo $STARTED;; esac")):
            (fake / name).write_text(f"#!/bin/sh\n{text}\n")
            (fake / name).chmod(0o755)
        with mock.patch.dict(os.environ, {"LOCAL_CAPACITY_OFFLINE": "", "PATH": f"{fake}:{os.environ['PATH']}"}), \
                mock.patch.object(gate, "HOST_FIXTURE", None), mock.patch.object(gate, "admission_guard"), mock.patch.object(gate, "sample_host", return_value=(90, 0)), \
                mock.patch.object(gate, "MACHINE_ROOT", True), mock.patch.object(gate, "docker_json_lines", DOCKER_JSON_LINES):
            self.assertEqual(gate.observe_stacks(), {}, "a stopped engine runs no stack")
            for workspace in ("/w/one", "/w/two"):
                gate.stack_acquire(self.root, "alpha" + workspace[3:], workspace)
            self.assertTrue(up.exists())
            self.assertGreaterEqual(int(up.read_text()), 4, "its memory comes from this machine's")
            self.assertEqual([gate.docker_vm_size(ram) for ram in (None, 8, 16, 32, 64)], [6, 4, 6, 12, 12])
            gate.stack_release(self.root, "/w/one")
            self.assertTrue(up.exists(), "the other stack is starting in it")
            gate.stack_release(self.root, "/w/two")
            self.assertFalse(up.exists(), "nothing keeps running after the last one")
            sock = Path(self.tmp.name) / ".colima/default/docker.sock"  # as old as the machine's start
            sock.parent.mkdir(parents=True)
            sock.touch(), up.touch()  # another job's container outlived the last stack in it: a sweep that finds it long quiet stops it
            for age, events, stays in ((60, "", True), (3600, "abc", True), (3600, "", False)):
                os.utime(sock, (time.time() - age,) * 2)
                with mock.patch.dict(os.environ, {"STARTED": events, "HOME": self.tmp.name}):
                    gate.stack_sweep(True, leases={})
                self.assertEqual(up.exists(), stays, (age, events))
            (fake / "colima").write_text("#!/bin/sh\necho no room >&2; exit 1\n")
            with self.assertRaisesRegex(gate.GateError, "no room"):
                gate.stack_acquire(self.root, "alpha", "/w/one")
            self.assertEqual(gate.read_stack_leases(self.root), {}, "a machine that did not start holds no place")

    def test_on_such_a_mac_a_command_that_needs_docker_starts_it_and_a_look_does_not(self):
        home, setup = Path(self.tmp.name), (Path(__file__).resolve().parents[1] / "dotfiles/mac-worker-userspace.sh").read_text()
        client, engine, mine = home / ".local/opt/docker/docker", home / ".agents/bin/local-capacity.py", home / "docker"
        for file, text in ((client, f'#!/bin/sh\n[ -e {home}/up ] && echo "$DOCKER_HOST $*"\n'),
                           (engine, "import pathlib, sys; (pathlib.Path.home() / 'up').write_text(sys.argv[1])\n"),
                           (mine, f'#!/bin/sh\nH="{home}"\n' + setup.split("cat <<'EOF'\n# Docker's own client.")[1].split("\nEOF\n")[0].partition("\n")[2])):
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
            file.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k not in ("AGENT_HOME", "DOCKER_HOST")} | {"HOME": "/nonexistent"}  # a test's own HOME
        for ask, starts in ((["ps", "-q"], False), (["info", "--format", "x"], False), (["info"], True), (["run", "--rm", "x"], True)):
            (home / "up").unlink(missing_ok=True)
            done = subprocess.run([str(mine), *ask], env=env, capture_output=True, text=True)
            self.assertEqual((done.returncode == 0, (home / "up").exists()), (starts, starts), (ask, done.stderr))
            self.assertEqual(done.stdout, f"unix://{home}/.colima/default/docker.sock {' '.join(ask)}\n" if starts else "")
        self.assertEqual((home / "up").read_text(), "docker-up")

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
                        self.assertEqual(gate.reclaim_hint(self.root, [], SIM), "")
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
        self.host["stack_usage"] = {"total": 7.0, "stacks": {str(self.nested): 3.5, str(other): 3.5}}
        with mock.patch.object(gate, "load_counts_io", return_value=True), \
                self.assertRaisesRegex(gate.Busy, "2 of 2 local dev stacks in use"):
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


class AdviceTests(unittest.TestCase):
    """30 Dec 2026: a type check ordered because GitHub's was red was refused on an idle server, so it ran from inside a script."""

    def test_a_step_github_runs_or_nobody_needs_or_a_long_one_gets_a_line_and_runs(self):
        import finish_time
        import machine_allocator
        film = ("--", "python3", "x/pr-evidence.py", "compare", "--out", "a.mp4")
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp, \
                mock.patch.object(finish_time, "on_github", lambda c, cwd: "ci.yml runs them" if "npm" in c else ""), \
                mock.patch.object(machine_allocator, "read_hold", lambda: {}), \
                mock.patch.object(machine_allocator, "item_place", lambda hold, cwd, **words: (1, item)):
            def ran(*argv):
                err, calls, holds = io.StringIO(), [], []
                with mock.patch.object(gate, "run_command", lambda *a, **k: calls.append(a[-2]) or 0), \
                        mock.patch.object(gate, "heavy_hold_wait", lambda *a, **k: holds.append(k) or 0), contextlib.redirect_stderr(err):
                    self.assertEqual(gate.main(["--root", tmp, "run", "--owner", "t", *argv]), 0, argv)
                return err.getvalue(), calls, holds
            item = {"pr": "7", "ordered": True}
            for argv, words, row in (
                    (("--", "npm", "test"), "GitHub runs these too: ci.yml", {"here": "advised"}),
                    (("--here", "the red case", "--", "npm", "test"), "GitHub runs these too", {"here": "the red case"}),
                    (("--max-min", "90", "--", "true"), "over 60 minutes", {"long": "advised"}),
                    (("--max-min", "90", "--long", "one film", "--", "true"), "over 60 minutes", {"long": "one film"}),
                    (film, "Simon ordered this merge", {"here": "advised"}),
                    (("--", "true"), "", {}), (("--", "node", "walk.mjs"), "", {}),
                    (("--simulator", "u", "--max-min", "960", "--", "npm", "hold"), "", {})):
                said, calls, holds = ran(*argv)
                self.assertEqual((calls, holds), ([row], [{}]), "a long step waits like any other: %s" % (argv,))
                self.assertIn(words, said)
                self.assertEqual(said.count("\n"), int(bool(words)), said)
            item = {"pr": "7"}
            self.assertEqual(ran(*film)[0], "", "advice about a film without his merge word")
            for name in ("on_github", "only_shows"):
                with mock.patch.object(finish_time, name, side_effect=OSError):
                    self.assertEqual(ran("--", "npm", "test")[0], "", "an unreadable workflow or order stopped a step")


class RoomTests(unittest.TestCase):
    """31 Dec 2026, 03:01: a site build, a stack and a simulator started within ten seconds on the Mac, since the load of a start shows only
    later: load 718, 4.1 GiB available, swap 23.6 of 24 GiB and moving. Each now keeps what it needs free before it starts."""
    CHOKED = {"memory_pressure_level": 2, "swap_io_mib_s": 60.0}

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        for name, value in (("load_counts_io", True), ("used_by", {}), ("quota_share", 1.0)):
            patch = mock.patch.object(gate, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        cores = mock.patch.object(gate.os, "cpu_count", return_value=8)  # his line: 4.8 of them, a worker's: 7.2
        cores.start()
        self.addCleanup(cores.stop)

    def worker(self):
        return mock.patch("machine_allocator.this_role", return_value="worker")

    def ask(self, what, gib, cores=1, level="normal", waited=0):
        room = gate.ask_room(self.root, what, what, gib, cores)
        room["row"].update(rank=gate.ROOM_RANK[level], asked=time.time() - waited)
        return room

    def starts(self, room, taken=0.0, available=20.0, **memory):
        try:
            with gate.locked(self.root):
                gate.take_room(self.root, room, ({"mem_available_gib": available, **memory}, taken))
            return True
        except gate.Busy as busy:
            self.said, self.busy = str(busy), busy
            return False

    def settle(self, *rooms):
        """What a step takes shows now."""
        for room in rooms:
            room["row"]["since"] -= gate.SETTLES_S
            with gate.locked(self.root):
                gate.write_room(room)

    def test_three_heavy_starts_within_seconds_run_one_after_the_other(self):
        build, stack, simulator = (self.ask(*a) for a in (("build", 2.5, 3, "normal", 9), ("stack", 3, 2, "normal", 5), ("simulator", 6, 3, "normal", 1)))
        self.assertEqual([self.starts(r) for r in (build, stack, simulator)], [True, False, False])
        self.assertIn("the processor is full: 0.0 of 8.0 cores are in use and 8.0 are promised, the line is 4.8; before it: stack by stack; running: build by build", self.said)
        self.settle(build)
        self.assertEqual([self.starts(r, 1.0) for r in (simulator, stack)], [False, True], "the last one passed the one before it")
        self.settle(stack)
        self.assertEqual([self.starts(simulator, 2.0), self.starts(simulator, 1.7)], [False, True])

    def test_the_processor_decides_and_free_memory_does_not(self):
        """31 Dec 2026, 16:02: the strongest machine had 43 % idle and normal pressure with four steps running, and refused a fifth with "0.0 GiB and 0.0
        cores": what the running ones had asked for and what those before it needed had been taken off twice."""
        running = [self.ask("step %d" % n, 2.5, 2) for n in range(4)]
        with self.worker():
            for step in running:
                self.assertTrue(self.starts(step), getattr(self, "said", ""))
                self.settle(step)
            fifth = self.ask("fifth", 2.5, 2)
            self.assertFalse(self.starts(fifth, 7.2, 5.3), "at its line it is full")
            self.assertIn("the processor is full: 7.2 of 8.0 cores are in use, the line is 7.2; running: ", self.said)
            self.assertTrue(self.starts(fifth, 7.1, 0.2, memory_pressure_level=1, swap_total_gib=4.0, swap_free_gib=0.1))
        his = self.ask("on his Mac", 2.5, 2)
        self.settle(fifth)
        self.assertFalse(self.starts(his, 2.8), "his Mac stays under its line with the new step too")
        self.assertTrue(self.starts(his, 2.7))

    def test_a_running_step_counts_as_much_as_it_takes(self):
        first, second = self.ask("one", 2.5, 3), self.ask("two", 2.5)
        self.assertTrue(self.starts(first))
        with self.worker(), mock.patch.object(gate, "used_by", return_value={os.getpid(): (2.5, 2.5)}):
            self.assertFalse(self.starts(second, 6.8), "it has just started and may take half a core more")
            self.assertTrue(self.starts(second, 6.6), "the cores it takes already were counted twice")
            gate.leave_room(second)
            self.settle(first)
            self.assertTrue(self.starts(self.ask("three", 2.5), 7.1), "after 30 seconds only what it really takes counts")

    def test_a_full_processor_holds_a_step_back_and_missing_memory_by_our_count_does_not(self):
        """31 Dec 2026, 16:11, the strongest machine: one step ran, seven waited, load 29 on 10 cores, 56 to 65 % of the memory free, and the answer
        was "only 0.0 GiB and 0.0 cores". Waiting was right, its reason was not."""
        running, step = self.ask("running", 2.5, 2), self.ask("step", 2.5, 2)
        with self.worker(), mock.patch.object(gate.os, "cpu_count", return_value=10):
            self.assertTrue(self.starts(running))
            self.settle(running)
            self.assertFalse(self.starts(step, 10.0, 9.6, memory_pressure_level=1))
            self.assertIn("the processor is full: 10.0 of 10.0 cores are in use, the line is 9.0", self.said)
            self.assertNotIn("GiB", self.said)
            running["row"]["since"] = time.time()  # with one that has only just started, too
            with gate.locked(self.root):
                gate.write_room(running)
            self.assertTrue(self.starts(step, 5.0, 0.0, memory_pressure_level=1, ram_gib=16.0), "0 GiB by our count at normal pressure")
            self.assertFalse(self.starts(step, 5.0, 9.6, memory_pressure_level=2, swap_io_mib_s=60.0), "the system's own word")

    def test_big_steps_that_start_together_wait_until_their_memory_shows(self):
        """Kernel kills on the small Linux machine: each step's memory grows after its start, so no reading shows it in time."""
        with mock.patch.object(gate, "load_counts_io", return_value=False):
            one, two = self.ask("database", 4.5, 1), self.ask("another", 4.5, 1)
            self.assertTrue(self.starts(one, ram_gib=7.1))
            self.assertFalse(self.starts(two, ram_gib=7.1))
            self.assertIn("with this one, what started in the last 30 s may take 9.0 GiB, more memory than the whole machine has", self.said)
            self.assertTrue(self.starts(two, ram_gib=16.0))
            gate.leave_room(two)
            self.settle(one)
            self.assertTrue(self.starts(two := self.ask("another", 4.5, 1), available=1.5, ram_gib=7.1), "then the machine's own word decides")
            self.settle(two)
            self.assertFalse(self.starts(self.ask("third", 1), available=5.0, psi_memory_full10=25.0))
            self.assertIn("all programs waited for memory", self.said)

    def test_a_quota_and_our_own_background_work(self):
        step, running = self.ask("step", 1), self.ask("running", 1)
        self.assertTrue(self.starts(running))
        self.settle(running)
        with mock.patch.object(gate, "load_counts_io", return_value=False):
            with mock.patch.object(gate, "quota_share", return_value=.5):
                self.assertFalse(self.starts(step, 3.6), "half the machine is ours")
                self.assertTrue(self.starts(step, 3.5))
            gate.leave_room(step)
            with mock.patch.object(gate, "used_by", return_value={gate.BEHIND: (0, 2.0)}):
                self.assertTrue(self.starts(self.ask("beside checks", 1), 8.0), "our checks at nice 19 give way")

    def test_the_kernels_quota_is_read(self):
        with mock.patch.object(gate.os, "cpu_count", return_value=4):
            for said, share in (("200000 100000\n", .5), ("max 100000\n", 1.0), ("800000 100000\n", 1.0)):
                with mock.patch.object(gate.Path, "read_text", return_value=said):
                    self.assertEqual(QUOTA_SHARE(), share)
            with mock.patch.object(gate.Path, "read_text", side_effect=OSError):
                self.assertEqual(QUOTA_SHARE(), 1.0)

    def test_background_cpu_counts_toward_his_share_before_a_normal_or_low_start(self):
        with mock.patch.object(gate, "used_by", return_value={gate.BEHIND: (0, 2.0)}):
            for level in ("normal", "low"):
                step = self.ask("checks " + level, 1, 1, level)
                self.assertFalse(self.starts(step, 5.2), "real background use must not turn a full Mac into a free one")
                self.assertIn("5.2 of 8.0 cores are in use", self.said)
                self.assertTrue(self.starts(step, 3.7), "it starts when measured use plus its reservation fits")
                gate.leave_room(step)

    def test_managed_lower_handoff_keeps_unmanaged_background_and_foreground_cpu_counted(self):
        lower = {"pid": 123, "rank": gate.ROOM_RANK["low"], "yields": True, "since": 0}
        with mock.patch.object(gate, "used_by", return_value={gate.BEHIND: (0, 2), 123: (1, 4)}):
            self.assertIsNone(gate.no_room(({}, 7), [lower], rank=2, own=1), "the managed lower step still yields")
            self.assertIsNotNone(gate.no_room(({}, 8), [lower], rank=2, own=1), "the remaining real consumption still fills his share")
            self.assertIsNotNone(gate.no_room(({}, 7), [lower], rank=3, own=1), "equal priority gives no credit")
            self.assertIsNotNone(gate.no_room(({}, 7), [dict(lower, yields=False)], rank=2, own=1), "foreground lower work has not yielded")

    def test_background_cpu_does_not_hold_live_or_high_steps(self):
        with mock.patch.object(gate, "used_by", return_value={gate.BEHIND: (0, 7)}):
            for level in ("live", "high"):
                step = self.ask("urgent " + level, 1, 1, level)
                self.assertTrue(self.starts(step, 8, **self.CHOKED))
                gate.leave_room(step)

    def test_what_gives_way_is_counted_apart_from_the_steps(self):
        listed = "\n".join(("10 1 1048576 100.0 31 10", "11 10 1048576 50.0 12 19", "20 1 1024 70.0 12 19", "21 1 1024 30.0 4 0", "22 1 1024 90.0 31 0", "23 2 0 0.0 139 -"))
        with mock.patch.object(gate, "capacity_probe", return_value=mock.Mock(stdout=listed)), mock.patch.object(gate, "cores_now", return_value={}):
            self.assertEqual(USED_BY([10]), {gate.BEHIND: (0, 1.0), 10: (2.0, 1.5)})
        with mock.patch.object(gate, "capacity_probe", return_value=mock.Mock(stdout=listed)), mock.patch.object(gate, "cores_now", return_value={10: .4, 11: .1, 20: 0.0, 21: .2}):
            self.assertEqual(USED_BY([10]), {gate.BEHIND: (0, .2), 10: (2.0, .5)}, "a nice program that rests now, busy as it was, takes nothing")

    def test_a_real_answer_of_ps_on_linux_is_read(self):
        """Its realtime threads have "-" for their nice value: one such line and every program there counted as nothing (31 Dec 2026)."""
        listed = """     18       2     0  0.0 139   -
     20       2     0  0.0  90   -
      1       0 10768  0.1  19   0
     53       2     0  0.0  14   5
4067917       1 58760 19.6  11   8
4082990 4067917 45144  0.6  11   8
4042269       1 101032 12.8  9  10
    453       1 93748  0.0  20  -1
     54       2     0  0.0   0  19
3791876    1017 147516 2.4   0  19
3886395       1 36800  0.0   0  19
      4       2     0  0.0  39 -20
"""
        with mock.patch.object(gate, "capacity_probe", return_value=mock.Mock(stdout=listed)), mock.patch.object(gate, "cores_now", return_value={}):
            use = USED_BY([4067917])
        self.assertEqual([round(n, 3) for n in use[4067917]], [.099, .202], "the step with what it started")
        self.assertEqual(round(use[gate.BEHIND][1], 3), .024, "nice 19 gives way, a heavy step's 8 to 10 don't")

    def test_who_stands_in_the_line_is_said_without_a_change(self):
        for name, more in (("waits", {}), ("runs", {"runs": True}), ("own", {"waits": "its own step"}), ("young", {"asked": time.time()}), ("ended", {"pid": 2 ** 30})):
            row = dict(dict(asked=time.time() - 90, runs=False, pid=os.getpid(), what="%s by me" % name, waits=""), **more)
            (self.root / (gate.ROOM_PREFIX + name)).write_text(json.dumps(row))
        before = sorted(os.listdir(self.root))
        self.assertEqual([(kind, end - began) for kind, began, end in gate.waited(self.root, 60)], [("waits", 90)])
        self.assertEqual(sorted(os.listdir(self.root)), before)

    def test_a_long_step_nobody_could_read_teaches_nothing(self):
        for took, samples, known in ((5, 0, True), (60, 0, False), (60, 3, True)):
            metrics = dict(start=time.monotonic() - took, **({"samples": samples, "gib": 1.0} if samples else {}))
            use = gate.step_use(metrics)
            self.assertEqual((use["samples"], "gib" in use), (samples, known))

    def test_on_linux_a_program_counts_with_what_it_takes_now(self):
        """ps there says a program's mean since it began: 0.52 cores for the nice ones on 31 Dec 2026, 0.25 in truth."""
        readings = [(100.0, {1: 3600.0, 2: 10.0}), (102.0, {1: 3600.0, 2: 13.0, 3: 1.0})]
        with mock.patch.object(gate, "PROC_STAT", Path("/")), mock.patch.object(gate, "TICKS", [0.0, {}]), mock.patch.object(gate, "spent", side_effect=readings), \
                mock.patch.object(gate, "time", mock.Mock(monotonic=lambda: 90.0)) as clock:
            self.assertEqual(gate.cores_now(), {1: 0.0, 2: 1.5, 3: .5})
            clock.sleep.assert_called_once_with(.5)
        with mock.patch.object(gate, "PROC_STAT", Path("/")), mock.patch.object(gate, "TICKS", [100.0, {2: 10.0}]), mock.patch.object(gate, "spent", return_value=(102.0, {2: 13.0})), \
                mock.patch.object(gate, "time", mock.Mock(monotonic=lambda: 101.0)) as clock:
            self.assertEqual(gate.cores_now(), {2: 1.5})
            clock.sleep.assert_not_called()

    def test_the_programs_of_a_running_simulator_count_for_its_run(self):
        """Its programs are no children of the run that holds it, so nothing else started on the Mac until it was over."""
        listed = "%d 1 1048576 10.0 31 0\n70 1 4194304 150.0 31 0\n71 70 1048576 50.0 31 0\n" % os.getpid()
        with mock.patch.object(gate, "capacity_probe", return_value=mock.Mock(stdout=listed)), mock.patch.object(gate, "used_by", USED_BY), mock.patch.object(gate, "cores_now", return_value={}), \
                mock.patch.object(gate, "process_table", return_value=[(70, 1, 0, 0, "/x/launchd_sim /y/CoreSimulator/Devices/%s/data/x" % SIM), (71, 70, 0, 0, "app")]):
            self.assertEqual([round(n, 1) for n in gate.used_now([{"pid": os.getpid(), "sim": SIM}])[os.getpid()]], [6.0, 2.1])

    def test_number_one_starts_at_once_and_a_low_one_passes_nobody(self):
        low, normal, first = self.ask("low", 1, 1, "low", 600), self.ask("normal", 6, 2), self.ask("first", 6, 3, "high")
        self.assertFalse(self.starts(normal, 5))
        self.assertFalse(self.starts(low, 3), "a small low step slipped past the one before it")
        self.assertIn("before it: normal by normal", self.said)
        self.assertTrue(self.starts(first, 8, 0.1, **self.CHOKED))
        self.settle(first)
        self.assertTrue(self.starts(normal, 1))
        self.assertTrue(self.starts(low, 0), "nobody is before it any more")

    def test_this_first_moves_a_waiting_run_up(self):
        one, two = self.ask("one", 4, 3, "normal", 60), self.ask("two", 4)
        self.assertEqual([self.starts(one, 5), self.starts(two, 2)], [False, False])
        two["row"]["rank"] = gate.ROOM_RANK["live"]
        self.assertTrue(self.starts(two, 5))

    def test_a_choked_machine_holds_all_but_number_one_and_every_run_starts_in_the_end(self):
        early, late = self.ask("early", 6), self.ask("late", 6, waited=gate.FIRST_STARTS_S + 1)
        self.assertFalse(self.starts(early, **self.CHOKED))
        self.assertIn("chokes", self.said)
        self.assertFalse(self.starts(late, **self.CHOKED), "on his Mac time alone starts nothing")
        gate.leave_room(early)
        early["path"].unlink()
        with mock.patch.object(gate, "load_counts_io", return_value=False):
            self.assertFalse(self.starts(self.ask("alone", 1), psi_memory_full10=25.0), "a server that chokes starts nothing new")
            for path in set(self.root.glob(gate.ROOM_PREFIX + "*")) - {late["path"]}:
                path.unlink()
            self.assertTrue(self.starts(late, psi_memory_full10=25.0), "the first of the line on a server waited for ever")
        gate.leave_room(late)
        self.assertTrue(self.starts(self.ask("free", 1), memory_pressure_level=2, swap_io_mib_s=0.0))
        old, new = self.ask("old", 20, 5, "low", 2 * gate.AGE_S), self.ask("new", 1)
        with self.worker():
            self.assertFalse(self.starts(old, 7.5))
            self.assertFalse(self.starts(new, 5), "a run that waited for hours was passed by a newer one of a higher level")

    def test_a_simulator_that_waited_long_starts_on_his_mac_only_with_room(self):
        """31 Dec 2026: at 04:52 a simulator started since fifteen minutes were over: 178 programs, load 130 to 576 while he sat there."""
        for level in ("normal", "low"):
            simulator = self.ask("simulator", 2.5, 2, level, 18 * 60)
            self.assertFalse(self.starts(simulator, 8.0))
            for role in ("worker", ""):  # "": it is not registered on itself
                with mock.patch("machine_allocator.this_role", return_value=role):
                    self.assertTrue(self.starts(simulator, 7.0), "a Mac nobody works at is filled further")
            self.assertFalse(self.starts(simulator, 7.0))
            self.assertTrue(self.starts(simulator, 2.7), "the room is there")
            gate.leave_room(simulator)
        self.assertTrue(self.starts(self.ask("first", 6, 3, "high"), 8.0), "number one waits for nobody")

    def test_one_that_waits_long_on_his_mac_stops_nobody_behind_it(self):
        """A simulator run that waited for room beside his share kept every small step behind it out for good."""
        simulator, step = self.ask("simulator", 6, 4, "normal", 60), self.ask("step", 1, 1, "low")
        self.assertEqual([self.starts(simulator, 2.0), self.starts(step, 2.0)], [False, False], "for its first 15 minutes nobody slips past it")
        simulator["row"]["asked"] -= gate.FIRST_STARTS_S
        self.assertFalse(self.starts(simulator, 2.0))
        with self.worker():
            self.assertFalse(self.starts(step, 4.0), "on another machine it needs no room of its own, so it goes first")
        self.assertTrue(self.starts(step, 2.0))

    def test_on_his_mac_a_step_asks_for_half_the_cores_at_most(self):
        self.assertEqual(self.ask("build", 1, 6.8)["row"]["cores"], 4)
        with mock.patch.object(gate, "load_counts_io", return_value=False):
            self.assertEqual(self.ask("server", 1, 6.8)["row"]["cores"], 6.8)

    def test_the_cores_of_a_lower_step_in_the_background_class_are_free_for_a_higher_one(self):
        low, normal = self.ask("low", 1, 4, "low"), self.ask("normal", 1, 3)
        self.assertTrue(self.starts(low))
        with mock.patch.object(gate, "used_by", return_value={os.getpid(): (1, 6.0)}):
            self.settle(low)
            self.assertFalse(self.starts(normal, 7))
            low["row"]["yields"] = True
            self.settle(low)
            self.assertTrue(self.starts(normal, 7))
            gate.leave_room(normal)
            self.assertFalse(self.starts(self.ask("low too", 1, 3, "low"), 7), "it yields to higher work only")

    def test_while_a_run_waits_on_his_mac_room_is_made_every_ten_minutes_and_its_lead_is_told_once(self):
        clock, made, told = [1000.0], [], []

        def run(root, owner, simulator, command, max_seconds, metrics, *rest):
            if "room" not in metrics:
                metrics["room"] = self.ask("simulator", 2.5, 2)
                metrics["room"]["row"]["asked"] = clock[0]
            with gate.locked(root):
                gate.take_room(root, metrics["room"], (self.CHOKED if clock[0] < 1000 + 45 * 60 else {}, 1.0))
            return 0
        with mock.patch.object(gate, "_run_command", run), mock.patch.object(gate.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(gate.time, "time", lambda: clock[0]), mock.patch.object(gate.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + 10)), \
                mock.patch.object(gate, "admission_guard"), mock.patch.object(gate, "log_refusal"), mock.patch.object(gate, "legacy_bridge", lambda *a: gate.nullcontext(((), False))), \
                mock.patch.object(gate, "reclaim_under_pressure", lambda root, memory, level, ask: made.append((clock[0], memory, level, ask)) or []), \
                mock.patch.object(gate, "tell_lead", lambda text: told.append((clock[0], text)) or True), mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(gate.run_command(self.root, "me", None, ["true"]), 0)
        self.assertEqual([round((at - 1000) / 600) for at, *_ in made], [0, 1, 2, 3, 4])
        self.assertEqual({tuple(rest) for _, *rest in made}, {(True, "normal", True)})
        self.assertEqual([at for at, _ in told], [1000 + gate.FIRST_STARTS_S])
        self.assertIn("waited on the Mac for 15 minutes: simulator by simulator: simulator by simulator deferred: the machine chokes", told[0][1])

    def test_a_lead_that_could_not_be_told_is_told_ten_minutes_later(self):
        clock, answers, told = [1000.0], [False, False, True], []
        room = self.ask("simulator", 2.5, 2)
        room["row"]["asked"] = clock[0]
        with mock.patch.object(gate, "time", mock.Mock(time=lambda: clock[0], monotonic=lambda: clock[0])), \
                mock.patch.object(gate, "tell_lead", lambda text: told.append((clock[0] - 1000, text)) or answers[len(told) - 1]):
            for _ in range(300):
                gate.tell_waiting(room, "it needs 2.5 GiB")
                clock[0] += 10
        self.assertEqual([at for at, _ in told], [900, 1500, 2100], "one failed send and the lead never heard of it")
        self.assertIn("for 35 minutes", told[-1][1])

    def test_the_lead_of_the_area_is_told_and_else_who_started_the_chat(self):
        import agent_roles
        sent = []
        live = {"subs": {"t2": {}}, "terms": {"t2": {"parent": "t1"}, "t5": {"parent": "t2"}, "t9": {"parent": "t1"}}}
        with mock.patch.object(gate, "tell", side_effect=lambda chat, text: sent.append(chat) or True), mock.patch.object(agent_roles, "seats", return_value=live):
            for me in ("t5", "t2", "t9"):
                with mock.patch.dict(os.environ, HC_TERMINAL_ID=me):
                    self.assertTrue(gate.tell_lead("x"))
        self.assertEqual(sent, ["t2", "t1", "t1"])
        with mock.patch.object(agent_roles, "seats", return_value=None):
            self.assertFalse(gate.tell_lead("x"))

    def test_a_server_alone_starts_at_once_and_a_record_ends_with_its_program(self):
        with mock.patch.object(gate, "load_counts_io", return_value=False):
            big = self.ask("big", 60, 40)
            self.assertTrue(self.starts(big, 8.0))
            self.assertFalse(self.starts(self.ask("next", 2.5), 1.0))
            os.close(big["fd"])  # its program was killed
            with gate.locked(self.root):
                self.assertEqual([r["what"] for r in gate.rooms(self.root) if r["runs"]], [])

    def test_a_place_in_the_line_outlives_the_run_that_gave_up_or_was_killed_for_five_minutes(self):
        for ended in (gate.leave_room, lambda room: os.close(room["fd"])):
            old = self.ask("build", 6, waited=700)
            self.assertFalse(self.starts(old, 5))
            other = gate.ask_room(self.root, "build", "someone else")
            self.assertEqual(self.ask_again("build") > old["row"]["asked"] + 600, True, "a live run's place was taken")
            ended(old)
            self.assertFalse(self.starts(other, 5), "it waits like the first")  # reads all records, and keeps this one
            self.assertEqual(self.ask_again("build"), old["row"]["asked"])
            self.assertEqual(self.ask_again("build") > old["row"]["asked"] + 600, True, "one place served two runs")
            gate.leave_room(other)
        late = self.ask("late", 6)
        self.starts(late, 5)
        os.close(late["fd"])
        os.utime(late["path"], (time.time() - 400,) * 2)
        with gate.locked(self.root):
            gate.rooms(self.root)
        self.assertFalse(late["path"].exists())

    def ask_again(self, what):
        return gate.ask_room(self.root, what, what, 6, 1)["row"]["asked"]

    def test_a_run_in_the_line_waits_out_a_lock_past_its_first_five_minutes_and_parks_only_for_memory(self):
        clock, tries, parked = [1000.0], [], []

        def run(root, owner, simulator, command, max_seconds, metrics, *rest):
            tries.append(clock[0])
            metrics["room"] = metrics.get("room") or self.ask("build", 6)
            if len(tries) == 1:
                cores = gate.cap_busy("room", "build deferred: cores")
                self.starts(metrics["room"], 7.5)
                raise cores
            if clock[0] < 1900:
                raise gate.StateLockBusy("another reads the state")
            if len(parked) < 2:
                self.starts(metrics["room"], **self.CHOKED)
                busy = gate.cap_busy("room", "build deferred: memory")
                busy.memory = True
                raise busy
            return 0
        with mock.patch.object(gate, "_run_command", run), mock.patch.object(gate.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(gate.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)), \
                mock.patch.object(gate, "admission_guard"), mock.patch.object(gate, "legacy_bridge", lambda *a: gate.nullcontext(((), False))), \
                mock.patch.object(gate, "reclaim_under_pressure", lambda root, memory=False, level="low", ask=False: parked.append(memory) or []):
            self.assertEqual(gate.run_command(self.root, "me", None, ["true"]), 0)
        self.assertEqual(parked, [False, True], "idle chats are closed for memory only")

    def test_what_is_missing_is_named_as_memory_or_not(self):
        self.assertTrue(self.starts(self.ask("first", 1)))
        for taken, memory, names in ((7.5, {}, False), (1, self.CHOKED, True), (7.5, self.CHOKED, True)):
            room = self.ask("next", 3, 2)
            self.assertFalse(self.starts(room, taken, **memory))
            self.assertEqual(self.busy.memory, names)
            room["path"].unlink()
            os.close(room["fd"])

    def test_what_a_command_needs_is_learned_from_its_own_runs(self):
        import finish_time
        log, step = self.root / "telemetry.jsonl", finish_time.step_of(["npm", "run", "build"], "/w/one")
        self.assertEqual(finish_time.need("build", log, step), finish_time.FIRST_NEED["other"])
        rows = [{"event": "result", "result": 0, "kind": "build", "step": step, "gib": gib, "cores": 1.5, "time": time.time(), "samples": 2} for gib in (1.0, 1.2, 1.1)]
        log.write_text("".join(json.dumps({k: v for k, v in r.items() if k != "samples"}) + "\n" for r in rows))
        for system, learned in (("linux", finish_time.FIRST_NEED["other"]), ("darwin", (1.2, 1.5))):
            with mock.patch.object(finish_time.sys, "platform", system):
                self.assertEqual(finish_time.need("build", log, step), learned, "on Linux a run that doesn't say how often it was read teaches nothing")
        log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.assertEqual(finish_time.need("build", log, finish_time.step_of(["--", "npm", "run", "build"], "/w/one")), (1.2, 1.5))
        for other in (finish_time.step_of(["npm", "run", "build"], "/w/two"), finish_time.step_of(["npm", "run", "build", "--all"], "/w/one"), None):
            self.assertEqual(finish_time.need("build", log, other), finish_time.FIRST_NEED["other"], "another command's runs set what it reserves")
        shared, tree = self.root / "repo", self.root / "worktree"
        (shared / ".git/worktrees/one").mkdir(parents=True), (shared / "web").mkdir(), (tree / "web").mkdir(parents=True)
        (tree / ".git").write_text(f"gitdir: {shared}/.git/worktrees/one\n")
        self.assertEqual(finish_time.step_of(["npm"], tree / "web"), finish_time.step_of(["npm"], shared / "web"), "a new worktree starts from nothing")
        self.assertNotEqual(finish_time.step_of(["npm"], tree), finish_time.step_of(["npm"], tree / "web"))

    def test_three_builds_within_seconds_after_three_tiny_runs_start_one_after_the_other(self):
        """31 Dec 2026: three steps that only waited had taught the Mac that a step needs 0.16 GiB, so three heavy ones would have started together."""
        builds, started, waited, real = [["sh", "-c", "sleep .%d" % n] for n in (1, 2, 3)], [], [], gate.launch_granted

        def launch(command, *rest):
            started.append(command)
            for other in builds[1:] if command == builds[0] else ():  # they ask while the first one runs
                try:
                    gate.run_command(self.root, "build%s" % other[2][-1], None, other, wait_seconds=0)
                except gate.Busy as busy:
                    waited.append(str(busy))
            return real(command, *rest)
        with mock.patch.object(gate, "launch_granted", launch), mock.patch.object(gate, "admission_guard"), \
                mock.patch.object(gate, "room_reading", return_value=({"mem_available_gib": 8.0}, .9)), mock.patch.object(gate.os, "cpu_count", return_value=8), \
                mock.patch.object(gate, "observe_booted", return_value=[]), mock.patch.object(gate, "log_refusal"), \
                mock.patch.object(gate, "reclaim_under_pressure", return_value=[]), mock.patch("sys.stderr", new_callable=io.StringIO):
            with mock.patch.object(gate, "step_use", return_value={"gib": .16, "cores": .02}):
                self.assertEqual([gate.run_command(self.root, "tiny", None, ["true"]) for _ in range(3)], [0, 0, 0])
            self.assertEqual(gate.run_command(self.root, "build1", None, builds[0]), 0)
            self.assertEqual(started[3:], builds[:1], "heavy steps started together")
            self.assertEqual(len(waited), 2)
            self.assertIn("0.9 of 8.0 cores are in use and 4.0 are promised, the line is 4.8", waited[0])
            self.assertEqual(gate.run_command(self.root, "build2", None, builds[1]), 0)


class MakingRoomTests(unittest.TestCase):
    """His order, 31 Dec 2026: "Instead of denying stuff. Make room for it instead and pause other tasks [...] it still has to be in priority order"."""

    guard = staticmethod(gate.admission_guard)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        for patched in (mock.patch.object(gate, "RETRY_SECONDS", .2), mock.patch.object(gate, "SCOPE_PROBE", False),  # low work has weight 1 on a full server
                        mock.patch.object(gate, "observe_booted", return_value=[]),
                        mock.patch.object(gate, "admission_guard"), mock.patch.object(gate, "require_simulator_host"),
                        mock.patch.object(gate, "room_reading", return_value=({}, None)), mock.patch.object(gate, "used_by", return_value={}), mock.patch.object(gate, "log_refusal"), mock.patch.object(gate, "reclaim_under_pressure", return_value=[])):
            patched.start()
            self.addCleanup(patched.stop)

    def beside(self, level, start, end, done=None):
        """Another run of this level, from `start` to `end` seconds after now, or until `done`."""
        def run():
            time.sleep(start)
            room = gate.ask_room(self.root, "simulator", level, 1, 1)
            room["row"].update(rank=gate.ROOM_RANK[level], runs=True)

            def write():
                with gate.locked(self.root):
                    gate.write_room(room)
            gate.retry_state_lock(write, time.monotonic() + 10)  # the run beside it reads the state at the same moment
            (done or threading.Event()).wait(end - start)
            gate.leave_room(room)
        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join)
        return thread

    def steps(self, level, other, **options):
        """A run that takes 3 s or more, beside another one from its start to its end: all of its steps are done."""
        log = self.root / "steps"
        log.unlink(missing_ok=True)
        code = "import sys,time\nfor n in range(20):\n    open(sys.argv[1],'a').write('%d\\n' % n); time.sleep(.15)"
        done = threading.Event()
        higher = self.beside(other, 0, 60, done)
        with mock.patch("sys.stderr", new_callable=io.StringIO), mock.patch.object(gate.host_platform, "background"):  # a full Mac gives that class no turn
            result = gate.run_command(self.root, "lower", None, [sys.executable, "-c", code, str(log)], level=level, **options)
        done.set()
        higher.join()
        self.assertEqual((result, len(log.read_text().splitlines())), (0, 20), "work was lost")

    def test_a_lower_step_yields_to_higher_work_only_and_that_time_is_no_part_of_its_limit(self):
        for level, other in (("low", "high"), ("normal", "high"), ("low", "normal")):
            self.steps(level, other, max_seconds=2)
        for level, other in (("normal", "low"), ("normal", "normal"), ("high", "live")):
            with self.assertRaises(AssertionError, msg="only the time beside higher work is given back"):
                self.steps(level, other, max_seconds=2)

    def lower_step(self, level="low"):
        """(record, GivesWay, the calls that set the background class) of a running step whose programs are 7 and 8."""
        moved = []
        for patched in (mock.patch.object(gate.sys, "platform", "darwin"), mock.patch("sys.stderr", new_callable=io.StringIO),
                        mock.patch.object(gate.host_platform, "background", side_effect=lambda pid, on: moved.append((pid, on)))):
            patched.start()
            self.addCleanup(patched.stop)
        room = gate.ask_room(self.root, "build", "me", 1, 1)
        room["row"].update(rank=gate.ROOM_RANK[level], runs=True)
        return room, gate.GivesWay(self.root, room, mock.Mock(pid=7)), moved

    def higher(self, runs=True, level="high", kind="build", **more):
        room = gate.ask_room(self.root, kind, level + "er", 1, 1)
        room["row"].update(rank=gate.ROOM_RANK[level], runs=runs, pid=1, **more)
        with gate.locked(self.root):
            gate.write_room(room)
        return room

    def test_on_a_mac_a_lower_step_goes_into_the_background_class_and_comes_back(self):
        room, way, moved = self.lower_step()
        with mock.patch.object(gate, "tree_of", return_value=[7, 8]):
            def look():
                way.next = 0
                way.tick()
                calls = moved[:]
                moved.clear()
                return calls
            self.assertEqual(look(), [])
            runs = self.higher()
            self.assertEqual((look(), room["row"]["yields"]), ([(7, True), (8, True)], True))
            gate.leave_room(runs)
            self.assertEqual((look(), look(), room["row"]["yields"]), ([(7, False), (8, False)], [], False))
            waits = self.higher(runs=False)
            with mock.patch.object(gate, "load_counts_io", return_value=False):
                self.assertEqual(look(), [], "elsewhere a waiting one takes nothing yet")
            with mock.patch.object(gate, "load_counts_io", return_value=True):
                self.assertEqual(look(), [(7, True), (8, True)], "on a Mac it makes room before the higher one starts")
                gate.leave_room(waits)
                with mock.patch.object(gate, "tree_of", return_value=[]):
                    self.assertEqual(look(), [], "the list of programs could not be read")
                self.assertEqual(look(), [(7, False), (8, False)], "it stayed in the background class for good")
                waits = self.higher(runs=False, waits="simulator")
                self.assertEqual(look(), [], "one that waits for a simulator needs no room yet")
                gate.leave_room(waits)

    def test_a_failed_list_of_programs_costs_a_simulator_run_nothing(self):
        log = self.root / "log"
        with mock.patch.object(gate.sys, "platform", "darwin"), mock.patch.object(gate, "process_table", side_effect=gate.GateError("process probe failed")), \
                mock.patch.object(gate, "tree_of", return_value=[]), mock.patch.object(gate, "shutdown_owned"), mock.patch("sys.stderr", new_callable=io.StringIO):
            code = gate.run_command(self.root, "me", SIM, ["sh", "-c", "sleep .6; echo finished > %s" % log], level="normal")
        self.assertEqual((code, log.exists()), (0, True), "the run ended while its command went on unwatched")

    def test_room_is_made_before_a_high_simulator_starts_on_his_mac(self):
        import machine_allocator
        order = []
        with mock.patch.object(machine_allocator, "share_short", return_value="1.1 GiB of memory are free"), mock.patch("sys.stderr", new_callable=io.StringIO), \
                mock.patch.object(gate, "reclaim_under_pressure", side_effect=lambda *a: order.append((a[1:], [r["runs"] for r in gate.rooms(self.root)])) or []), \
                mock.patch.object(gate, "acquire", side_effect=lambda *a, **k: order.append(k["admission"]["room"]["row"]["what"]) or (_ for _ in ()).throw(gate.GateError("enough"))):
            for level in ("high", "normal"):
                with self.assertRaisesRegex(gate.GateError, "enough"):
                    gate.run_command(self.root, "me", SIM, ["sh", "walk.sh"], level=level)
        self.assertEqual(order, [((True, "high", True), [False]), "simulator by me", "simulator by me"], "lower steps see it wait, idle chats go, then it starts")

    def test_the_programs_of_its_own_simulator_go_behind_his(self):
        rows = [(50, 1, 0, 9, "/x/launchd_sim /y/CoreSimulator/Devices/%s/data" % SIM), (51, 50, 90, 9, "SpringBoard"),
                (60, 1, 0, 9, "/x/launchd_sim /y/CoreSimulator/Devices/%s/data" % SIM2), (61, 60, 90, 9, "SpringBoard")]
        way = gate.GivesWay(self.root, gate.ask_room(self.root, "simulator", "me", 1, 1), mock.Mock(pid=7), SIM)
        with mock.patch.object(gate, "process_table", side_effect=[[], rows]), mock.patch.object(gate.os, "setpriority") as nice:
            way.calm_simulator(way.began)
            self.assertEqual(way.boot, way.began + 1, "it looks each second until the boot shows")
            way.calm_simulator(way.began + 1)
        self.assertEqual([c.args for c in nice.call_args_list], [(os.PRIO_PROCESS, 50, 10), (os.PRIO_PROCESS, 51, 10)])

    def claim(self, udid, owner, level, room, chat=None, **options):
        """Whether this claim got it; `chat` is the terminal it is made from."""
        with mock.patch.object(gate, "host_reading", return_value=({"mem_available_gib": 9.0}, 0.0 if room else os.cpu_count())), mock.patch.object(gate, "load_counts_io", return_value=True), mock.patch.dict(os.environ, HC_TERMINAL_ID=chat or "chat-" + owner), \
                mock.patch.object(gate, "tell", side_effect=lambda to, text: self.told.append((to, text)) or True), mock.patch("sys.stderr", new_callable=io.StringIO):
            try:
                gate.claim_sim_wait(self.root, udid, owner, level=level, **options)
                return True
            except gate.Busy as busy:
                self.said = str(busy)
                return False

    def test_number_one_gets_a_second_simulator_where_it_fits_and_else_the_lower_one_is_asked_for_its_own(self):
        import machine_allocator
        self.told = []
        self.assertTrue(self.claim(SIM, "low", "low", True))
        self.assertFalse(self.claim(SIM2, "other", "normal", True, wait_seconds=0), "one simulator for all work that is not first")
        self.assertEqual(self.told, [], "work of no higher level asks nobody")
        self.assertTrue(self.claim(SIM2, "first", "high", True), "the processor has room for it")
        gate.release_sim(self.root, SIM2, "first")
        self.assertFalse(self.claim(SIM2, "first", "high", False, wait_seconds=.5))
        with mock.patch.object(machine_allocator, "this_role", return_value=""), mock.patch.object(gate, "host_reading", return_value=({"mem_available_gib": 6}, .8 * os.cpu_count())), \
                mock.patch.object(gate, "load_counts_io", return_value=True):
            self.assertTrue(gate.second_simulator_fits(self.root, "high"), "a worker Mac is filled further here too")
        self.assertEqual([chat for chat, _ in self.told], ["chat-low"], "asked once, not at each look, and nobody else in that folder")
        self.assertIn("release-sim --udid %s --owner low " % SIM, self.told[0][1])
        self.assertEqual(gate.read_claims(self.root), {SIM: "low"}, "nobody takes it away")
        gate.release_sim(self.root, SIM, "low")
        waiting = self.higher(runs=False, kind="simulator", waits="simulator")
        self.assertFalse(self.claim(SIM, "low", "low", True, wait_seconds=0), "the lower one took it back before number 1 had it")
        self.assertIn("before it in the line: simulator by higher", self.said)
        gate.leave_room(waiting)
        self.assertTrue(self.claim(SIM2, "first", "high", False))
        gate.release_sim(self.root, SIM2, "first")
        self.assertTrue(self.claim(SIM, "low", "low", False), "the lower one has it back afterwards")
        self.assertFalse(self.claim(SIM2, "first", "high", False, wait_seconds=.1))
        self.assertEqual([chat for chat, _ in self.told], ["chat-low"] * 2, "a new claim is asked anew")

    def test_only_lower_work_is_asked_for_its_simulator(self):
        self.told = []
        for holder, asks, asked in (("high", "high", False), ("live", "high", False), ("high", "live", True), ("normal", "high", True), ("low", "normal", False)):
            self.assertTrue(self.claim(SIM, "holder", holder, False))
            self.assertFalse(self.claim(SIM2, "other", asks, False, wait_seconds=.1))
            self.assertEqual(bool(self.told), asked, (holder, asks))
            self.told.clear()
            gate.release_sim(self.root, SIM, "holder")
        self.assertTrue(self.claim(SIM, "holder", "low", False))
        with mock.patch.object(gate, "my_level", return_value="live"):  # "this first" came after its claim
            self.assertFalse(self.claim(SIM2, "other", "high", False, wait_seconds=.1))
        self.assertEqual(self.told, [])

    def test_the_one_warmed_simulator_that_another_has_is_waited_for_in_the_order_of_the_line(self):
        self.told = []
        self.assertTrue(self.claim(SIM, "low", "low", True))
        self.assertFalse(self.claim(SIM, "other", "normal", True, wait_seconds=.1), "said to wait no longer")
        self.assertIn("claimed by low", self.said)
        self.assertEqual(self.told, [], "one that is not live or high asks nobody for it")
        waiting = self.higher(runs=False, kind="simulator", waits="simulator")
        self.assertFalse(self.claim(SIM, "first", "high", False, wait_seconds=.1))
        self.assertEqual([chat for chat, _ in self.told], ["chat-low"], "number 1 got a no for the very simulator all work shares")
        self.assertTrue(self.claim(SIM, "low", "low", False), "its holder's next step runs: else the two wait for each other")
        gate.release_sim(self.root, SIM, "low")
        self.assertFalse(self.claim(SIM, "other", "normal", False, wait_seconds=0))
        gate.leave_room(waiting)

        def ask(level, asked):  # it has the simulator, or it is not its turn
            try:
                gate.claim_sim(self.root, SIM, "asks", level=level, asked=time.time() - asked)
                gate.release_sim(self.root, SIM, "asks")
                return True
            except gate.Busy:
                return False
        for waits in ("simulator", ""):  # "": its run has passed that line and waits for room now
            waiting = self.higher(runs=False, level="normal", kind="simulator", waits=waits, asked=time.time() - 600)
            self.assertEqual([ask(*a) for a in (("low", 700), ("normal", 500), ("normal", 700), ("high", 0), ("low", 3700))], [False, False, True, True, True], waits)
            gate.leave_room(waiting)

    def run_beside(self, owner, udid, level, room=True, **options):
        with mock.patch.object(gate, "host_reading", return_value=({"mem_available_gib": 9.0}, 0.0 if room else os.cpu_count())), mock.patch.object(gate, "load_counts_io", return_value=True), mock.patch.object(gate, "tell"), mock.patch.object(gate, "shutdown_owned"), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            try:
                return gate.run_command(self.root, owner, udid, ["true"], level=level, **options)
            except gate.Busy as busy:
                return str(busy)

    def test_two_claims_never_wait_for_each_other(self):
        self.told = []
        self.assertTrue(self.claim(SIM, "low", "low", True))
        self.assertTrue(self.claim(SIM2, "first", "high", True))
        for owner, udid, level in (("low", SIM, "low"), ("first", SIM2, "normal"), ("first", SIM2, "high")):  # its claim was high, its run may not be
            gate.write_claims(self.root, {SIM: "low", SIM2: "first"})
            self.assertEqual(self.run_beside(owner, udid, level, wait_seconds=1), 0, "memory is the line's to guard (take_room)")

    def test_a_simulator_whose_chat_has_ended_is_freed_for_the_one_that_waits(self):
        self.told, shut = [], []
        workspace = str(self.root / "gone")

        def waits(chat, ended, sessions=(), wait=1, **claim):
            gate.write_claims(self.root, {})
            self.assertTrue(self.claim(SIM, "holder", "low", True, chat=chat))
            if not chat:
                with gate.locked(self.root):
                    gate.holder_note(self.root, SIM, "holder", chat="")
            gate.write_claims(self.root, {SIM: "holder"}, {SIM: workspace})
            with mock.patch.object(gate, "live_session_cwds", return_value=list(sessions)), mock.patch.object(gate, "shutdown_owned", shut.append), \
                    mock.patch.object(gate, "probe_devices", return_value={SIM: "Booted"}), \
                    mock.patch.object(gate, "chat_ended", lambda other=None: bool(other) and ended):
                return self.claim(SIM, "other", "normal", True, wait_seconds=wait, **claim)
        self.assertTrue(waits("t5", True), "nobody ran the printed reclaim-sim, and the wait had no end")
        self.assertEqual((shut, gate.read_claims(self.root)), ([SIM], {SIM: "other"}))
        shut.clear()
        for why, chat, ended, sessions in (("its chat lives, in another folder than its checkout", "t5", False, ()), ("a session is there", "t5", True, (workspace,)),
                                           ("no chat is known for it", "", True, ())):
            self.assertFalse(waits(chat, ended, sessions), why)
            self.assertEqual((shut, gate.read_claims(self.root)), ([], {SIM: "holder"}), why)
        with mock.patch.object(gate, "live_session_cwds", side_effect=gate.GateError("the list could not be read")), mock.patch.object(gate, "chat_ended", lambda other=None: bool(other)):
            self.assertFalse(self.claim(SIM, "other", "normal", True, wait_seconds=.5))
        self.assertEqual(gate.read_claims(self.root), {SIM: "holder"})

    def test_reclaim_sim_refuses_while_the_chat_of_the_claim_lives(self):
        self.told = []
        self.assertTrue(self.claim(SIM, "holder", "low", True, chat="t5"))
        with mock.patch.object(gate, "owner_session_live", return_value=False), mock.patch.object(gate, "probe_devices", return_value={}), \
                mock.patch.object(gate, "chat_ended", side_effect=lambda chat: chat == "t6"):
            with self.assertRaisesRegex(gate.GateError, "whose chat t5 has not ended"):
                gate.reclaim_sim(self.root, SIM)
            self.assertTrue(self.claim(SIM, "holder", "low", True, chat="t6"))  # after a restart, from another terminal
            self.assertIn("dropped", gate.reclaim_sim(self.root, SIM))

    def test_a_short_failure_ends_no_wait_for_a_simulator(self):
        self.told, real = [], gate.claim_sim
        self.assertTrue(self.claim(SIM, "low", "low", True))
        for error in (gate.StateLockBusy("another reads the state"), gate.ProbeFailed("the list of devices failed")):
            tries = []

            def look(*a, **k):
                tries.append(1)
                if len(tries) == 2:
                    raise error
                if len(tries) == 3:
                    gate.release_sim(self.root, SIM, "low")
                return real(*a, **k)
            with mock.patch.object(gate, "claim_sim", look):
                self.assertTrue(self.claim(SIM, "other", "normal", True, wait_seconds=20), error)
            gate.release_sim(self.root, SIM, "other")
            self.assertTrue(self.claim(SIM, "low", "low", True))
        waits, tries, me = gate.locked, [], threading.current_thread()

        def locked(root):
            tries.append(threading.current_thread() is me)
            if tries[-1] and sum(tries) in (6, 7, 8, 9):
                raise gate.StateLockBusy("another reads the state")
            return waits(root)
        timer = threading.Timer(1.2, lambda: gate.retry_state_lock(lambda: gate.release_sim(self.root, SIM, "low"), time.monotonic() + 10))
        timer.start()
        with mock.patch.object(gate, "locked", locked):
            self.assertEqual(self.run_beside("other", SIM, "normal", wait_seconds=20), 0)
        timer.join()

    def test_who_would_wait_for_itself_is_told_at_once(self):
        self.told = []
        self.assertTrue(self.claim(SIM, "me", "high", True))
        began = time.monotonic()
        self.assertIn("claimed by me itself", str(self.run_beside("me", SIM2, "high", room=False)))
        self.assertLess(time.monotonic() - began, 5)
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]), mock.patch.object(gate, "WAIT_SECONDS", .5):
            self.assertIn("booted with no lease", str(self.run_beside("me", SIM, "high")), "it booted that one by hand, so it waits for its own hand")

    def test_a_simulator_that_is_booted_with_no_lease_is_waited_for(self):
        looks = []
        with mock.patch.object(gate, "observe_booted", side_effect=lambda: looks.append(1) or ([SIM] if len(looks) < 4 else [])), mock.patch.object(gate, "WAIT_SECONDS", .1):
            self.assertEqual(self.run_beside("me", SIM, "normal"), 0)

    def clock(self, *patches):
        """Time that passes only while the gate itself sleeps, ten seconds each: a real program it asks takes none."""
        clock = [100000.0]
        now = {"monotonic": lambda: clock[0], "time": lambda: clock[0], "sleep": lambda s: clock.__setitem__(0, clock[0] + 10)}
        for patched in (mock.patch.object(gate, "time", mock.Mock(**{**vars(time), **now})), mock.patch("sys.stderr", new_callable=io.StringIO), *patches):
            patched.start()
            self.addCleanup(patched.stop)
        return clock

    def test_a_claim_waits_out_his_sleep_and_a_full_disk_is_said_at_once(self):
        asleep = gate.cap_busy("machine", "simulator claim deferred: machine quiet by verified sleep order")
        asleep.passes = True
        clock = self.clock()
        with mock.patch.object(gate, "admission_guard", side_effect=lambda what: clock[0] < 100000 + 3 * 3600 and (_ for _ in ()).throw(asleep)), mock.patch.object(gate, "chat_ended", return_value=False):
            gate.claim_sim_wait(self.root, SIM, "me", level="normal")
        self.assertGreaterEqual(clock[0], 100000 + 3 * 3600)
        with mock.patch.object(gate, "start_reason", return_value="the disk is nearly full: 1.0 GiB free, under 10"):
            with self.assertRaisesRegex(gate.Busy, "nearly full") as full:
                self.guard("simulator claim")
        self.assertFalse(full.exception.passes)
        with mock.patch.object(gate, "start_reason", return_value="machine quiet by verified sleep order"):
            with self.assertRaises(gate.Busy) as quiet:
                self.guard("simulator claim")
        self.assertTrue(quiet.exception.passes)

    def test_a_stack_that_waits_makes_room_and_its_lead_is_told(self):
        import machine_allocator
        made, told, looks = [], [], []
        clock = self.clock(mock.patch.object(gate, "reclaim_under_pressure", lambda *a: made.append(a[1:]) or []), mock.patch.object(gate, "tell_lead", lambda text: told.append(text) or True),
                           mock.patch.object(machine_allocator, "his_mac", return_value=True), mock.patch.object(gate, "chat_ended", return_value=False), mock.patch("builtins.print"))

        def acquire(*a):
            looks.append(1)
            if clock[0] > 100000 + 5 * 3600:
                return []
            busy = gate.cap_busy("room", "stack deferred: it needs 3 GiB")
            busy.heads = busy.memory = True
            raise busy
        with mock.patch.object(gate, "stack_acquire", side_effect=acquire), mock.patch.object(gate, "observe_stacks", return_value={}):
            self.assertEqual(gate.stack_start(self.root, "me", str(self.root), 1, False, ["true"]), 0)
        self.assertEqual((len(made), set(made), len(told)), (30, {(True, "normal", True)}, 1))

    def test_a_waiting_stack_start_sweeps_every_five_minutes_and_not_at_each_look(self):
        up = {str(self.root / "one"): {"project": "one"}}
        room = gate.ask_room(self.root, "stack", "me", 1, 1)
        self.addCleanup(gate.leave_room, room)
        with mock.patch.object(gate, "observe_stacks", side_effect=lambda: up), mock.patch.object(gate, "load_counts_io", return_value=True), \
                mock.patch.object(gate, "stack_sweep", return_value=[]) as sweep, \
                mock.patch.multiple(gate, handoff_stacks=lambda *a: [], canonical_workspace=str, stack_ceiling=lambda *a: (1, None, {"stacks": 1})):
            def look():
                with self.assertRaises(gate.Busy):
                    gate.stack_acquire(self.root, "me", str(self.root), 1, False, room)
                return sweep.call_count
            self.assertEqual([look() for _ in range(5)], [2] * 5)
            room["swept"] -= gate.WAIT_SECONDS
            self.assertEqual(look(), 4)

    def test_a_stack_waits_for_a_place_in_the_order_of_the_line(self):
        up = {str(self.root / name): {"project": name} for name in ("one", "two")}

        def start(level="normal", waited=0, owner="me"):
            room = gate.ask_room(self.root, "stack", owner, 1, 1)
            room["row"].update(rank=gate.ROOM_RANK[level], asked=time.time() - waited)
            self.addCleanup(gate.leave_room, room)
            try:
                gate.stack_acquire(self.root, owner, str(self.root), 1, False, room)
                return room, None
            except gate.Busy as busy:
                return room, busy
        with mock.patch.object(gate, "observe_stacks", side_effect=lambda: up), mock.patch.object(gate, "load_counts_io", return_value=True), \
                mock.patch.multiple(gate, handoff_stacks=lambda *a: [], stack_sweep=lambda *a, **k: [], canonical_workspace=str, stack_ceiling=lambda *a: (2, None, {"stacks": 1})):
            first, busy = start()
            self.assertEqual((busy.passes, first["row"]["waits"]), (True, "stack"), "75 at once, and nobody tried again")
            del up[str(self.root / "two")]
            self.assertIn("before it: stack by me", str(start("low", 60, "you")[1]), "a later low one slipped past it")
            self.assertIsNone(start("high", 0, "urgent")[1])
            up[str(self.root / "two")] = {"project": "two"}
            gate.write_stack_leases(self.root, {ws: {"owner": "both", "created": time.time()} for ws in up})
            first["path"].unlink()  # it gave up
            self.assertFalse(start("normal", 0, "both")[1].passes, "it would wait for itself")

    def test_a_wait_ends_when_its_chat_has_ended(self):
        ended = lambda: clock[0] > 100000 + 3600  # noqa: E731
        clock = self.clock(mock.patch.object(gate, "chat_ended", side_effect=ended), mock.patch.object(gate, "tell_lead"), mock.patch.object(gate, "reclaim_hint", return_value=""))
        room = gate.cap_busy("room", "build deferred: it needs 3 GiB")
        gate.claim_sim(self.root, SIM, "low", level="low")
        for wait in (lambda: gate.claim_sim_wait(self.root, SIM2, "me", level="normal"),
                     lambda: gate.run_command(self.root, "me", SIM2, ["true"], level="normal"),
                     lambda: gate.stack_start(self.root, "me", str(self.root), 1, False, ["true"])):
            clock[0] = 100000.0
            with mock.patch.object(gate, "stack_acquire", side_effect=room), self.assertRaises(gate.Busy):
                wait()
            self.assertLessEqual(clock[0], 100000 + 3600 + gate.WAIT_SECONDS + 20)

    def test_whether_a_chat_has_ended_is_read_from_herdr(self):
        import machine_allocator
        for said, ended in (('{"state": "finished"}', True), ('{"error": {"kind": "not_found"}}', True), ('{"state": "live"}', False), ("", False),
                            ('{"error": {"kind": "unavailable"}}', False)):
            with mock.patch.object(machine_allocator, "run_hc", return_value=mock.Mock(stdout=said)) as asked:
                for terminal in ("t5", ""):
                    with mock.patch.dict(os.environ, HC_TERMINAL_ID=terminal):
                        self.assertEqual(gate.chat_ended(), ended and bool(terminal), said)
                self.assertEqual(asked.call_args.args[0][:3], ["hc", "get", "t5"])

    def test_what_needs_a_hand_ends_a_wait_in_the_line_after_five_minutes(self):
        clock = self.clock(mock.patch.object(gate, "chat_ended", return_value=False))

        def run(root, owner, simulator, command, max_seconds, metrics, *rest):
            metrics["room"] = metrics.get("room") or gate.ask_room(self.root, "build", "me", 1, 1)
            gate.write_room(metrics["room"])
            raise gate.cap_busy("room", "build deferred: it needs 3") if clock[0] < 100000 + 7200 else gate.Busy("its own lease is still held").waiting("own")
        with mock.patch.object(gate, "_run_command", run), mock.patch.object(gate, "legacy_bridge", lambda *a: gate.nullcontext(((), False))):
            with self.assertRaisesRegex(gate.Busy, "own lease"):
                gate.run_command(self.root, "me", None, ["true"])
        self.assertAlmostEqual(clock[0], 100000 + 7200 + gate.WAIT_SECONDS, delta=20)

    def test_a_replaced_priority_keeps_what_a_refusal_carries(self):
        busy = gate.cap_busy("simulator", "taken")
        busy.heads, busy.memory, busy.lower = True, True, [SIM]
        with mock.patch.object(gate, "_acquire", side_effect=busy), mock.patch.object(gate, "displaced_priority_notice", return_value="replaced"):
            with self.assertRaisesRegex(gate.Busy, "taken; replaced") as said:
                gate.acquire(self.root, "me", 1, None)
        self.assertEqual({k: v for k, v in said.exception.__dict__.items()}, busy.__dict__)

    def test_a_simulator_nobody_names_is_left_alone(self):
        self.told = []
        with mock.patch.object(gate, "observe_booted", return_value=[SIM]):
            self.assertFalse(self.claim(SIM2, "first", "high", False, wait_seconds=0))
        self.assertEqual(self.told, [], "it may be his own")

    def test_a_run_in_the_line_has_no_end_to_its_wait(self):
        clock, tries = [1000.0], []

        def run(root, owner, simulator, command, max_seconds, metrics, *rest):
            tries.append(1)
            metrics["room"] = metrics.get("room") or gate.ask_room(self.root, "build", "me", 1, 1)
            if clock[0] < 1000 + 9 * 3600:
                gate.write_room(metrics["room"])
                raise gate.cap_busy("room", "build deferred: it needs %d" % len(tries))
            return 0
        with mock.patch.object(gate, "_run_command", run), mock.patch.object(gate.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(gate.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + 10)), \
                mock.patch.object(gate, "legacy_bridge", lambda *a: gate.nullcontext(((), False))), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as said:
            self.assertEqual(gate.run_command(self.root, "me", None, ["true"]), 0)
            self.assertLess(said.getvalue().count("capacity waiting"), 120, "a line every five minutes, not every ten seconds")
            clock[0] = 1000.0
            with self.assertRaises(gate.Busy):
                gate.run_command(self.root, "me", None, ["true"], wait_seconds=600)

    def test_a_stack_waits_out_a_lock_that_another_one_reads(self):
        with mock.patch.object(gate, "stack_acquire", side_effect=[gate.StateLockBusy("another reads it"), ["held"]]), \
                mock.patch.object(gate, "read_stack_leases", return_value={}), mock.patch("sys.stderr", new_callable=io.StringIO), \
                mock.patch("sys.stdout", new_callable=io.StringIO), mock.patch.object(gate, "step_share", return_value=("normal", 10)):
            self.assertEqual(gate.stack_start(self.root, "me", str(self.root), 1, False, ["true"]), 0)


class HeavyHoldTests(unittest.TestCase):
    """His sleep order makes a step wait before admission; an item ordered first stops nobody and only gets more of a busy
    processor (30 Dec 2026: two workers stood behind an item whose heavy steps were over)."""

    def hold(self, **words):
        path = Path(tempfile.mkdtemp()) / "heavy-hold.json"
        path.write_text(json.dumps({"v": 1, "machine": "box", **words}))
        return mock.patch.dict(os.environ, {"AGENT_HEAVY_HOLD_FILE": str(path)})

    def test_only_his_sleep_order_holds_a_step(self):
        import machine_allocator
        first = {"first": [{"pr": "501", "branch": "x"}], "first_until": time.time() + 600}
        for words in ({}, first, {"floor": "high", "reason": "load 11 on 4 cores", "until": time.time() + 600}):
            with self.hold(**words):
                self.assertEqual(gate.heavy_hold_wait(["npm", "test"]), 0, words)
        with mock.patch.object(machine_allocator, "hold_wait", return_value=(gate.BUSY, "asleep")) as wait, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(gate.heavy_hold_wait(["--", "npm", "run", "e2e"]), gate.BUSY)
        wait.assert_called_once_with("heavy step: npm")
        self.assertIn("capacity held", err.getvalue())

    def test_what_goes_first_gets_more_of_a_busy_processor(self):
        root = Path(tempfile.mkdtemp()).resolve()
        nice = lambda *a: gate.step_share(root, ["npm", "test"], *a)[1]  # noqa: E731
        with mock.patch.dict(os.environ, {"AGENT_TASK_PRIORITY": "", "HC_TERMINAL_ID": ""}):
            with self.hold():
                self.assertEqual([nice("a"), nice("a", "low"), nice("a", "high")], [gate.HEAVY_NICE, gate.LOW_NICE, gate.HEAVY_NICE])
            with self.hold(first=[{"pr": "501", "branch": "x", "workers": ["mine"]}], first_until=time.time() + 600):
                self.assertEqual([nice("other"), nice("other", "high")], [gate.LOW_NICE, gate.HEAVY_NICE])
            with self.hold(first=[{"pr": "501", "branch": "x"}], first_until=time.time() - 1):
                self.assertEqual(nice("other"), gate.HEAVY_NICE, "an order that is over still slowed others")

    def test_the_level_is_the_steps_share_beside_other_groups_and_its_stages_keep_it(self):
        """nice orders nothing between two groups of Linux: on 31 Dec 2026 a job took 13.9 s beside 57 busy programs, 2.8 s with the
        weight and 2.2 s alone."""
        root = Path(tempfile.mkdtemp()).resolve()
        with self.hold(), mock.patch.object(gate, "SCOPE_PROBE", True), mock.patch.dict(os.environ, {"HC_TERMINAL_ID": ""}):
            for level, weight in (("live", ["CPUWeight=10000"]), ("high", ["CPUWeight=10000"]), ("normal", []), ("low", ["CPUWeight=1"])):
                os.environ["AGENT_TASK_PRIORITY"] = level
                share = gate.step_share(root, ["npm", "test"], None)
                self.assertEqual(share[0], level)
                self.assertEqual([w for w in gate.memory_scope(["npm", "test"], 7, share[0]) if w.startswith("CPUWeight")], weight)


class FullBudgetAdmission(unittest.TestCase):
    def test_a_heavy_step_waits_while_the_machine_says_no(self):
        load = {'steal_percent': 2, 'mem_available_gib': 8, 'swap_io_mib_s': 0, 'load_per_core': 1, 'load15_per_core': 1, 'cpu_idle_percent': 0}
        machine = {'local': True, 'role': 'worker', 'cpu_budget': 1.0, 'audit': {'os': 'linux'}}
        for room, waits in (({'no': 'full, try again about 19:10'}, True), ({'no': None, 'share': 1.0}, False), ({'error': 'OSError'}, False), (None, False)):
            with mock.patch.object(gate, 'PRESSURE_FIXTURE', None), mock.patch.object(gate, 'DEDICATED_FIXTURE', None), \
                 mock.patch.object(gate, 'full_budget_profile', return_value=(machine, dict(load, room=room))):
                reason = gate.start_reason()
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



if __name__ == "__main__":
    unittest.main()
