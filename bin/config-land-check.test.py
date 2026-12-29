#!/usr/bin/env python3
"""Offline tests for the landing lock in bin/config-land-check.py.

Standard library only. Each case builds a throwaway ~/.agents repo (HOME points at a temp dir) with
a bare origin, a stub contract suite and a stub secret scan, so nothing touches the real config, its
lock or the network. Covers: two landers validate in parallel and both land (merge queue); a waiter names the holder; the
bounded wait ends non-zero; a killed holder releases the lock; a suite pass recorded for the same tree
is reused and one for another or a stale tree is not; a suite timeout under load, or a suite exit 75,
gets one retry and a named failure gets one confirming rerun.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
import atexit
import shutil
_own = tempfile.mkdtemp(prefix='test-state-')  # never this machine's own records
os.environ.update(HERDR_WAITS_DIR=_own + '/herdr_waits_dir', AGENT_LAND_SUITE_GITHUB='off',  # no case reaches GitHub
                  AGENT_HOME=_own + '/agent_home',  # local-capacity.py, which a yielding case starts, samples the processor there
                  AGENT_LAND_CAPACITY_ROOT=_own + '/capacity')  # and keeps its leases and the priority there
atexit.register(shutil.rmtree, _own, True)

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "config-land-check.py"
spec = importlib.util.spec_from_file_location("config_land_check", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

FAILS = []
# Every landing commit carries a KPI line, an Evidence block and a Practice line (config-land-check.py validate).
FIXTURE_BODY = ("KPI: speed =, quality = (fixture)\n\nEvidence:\n- occurrences: none found: fixture\n"
                "- prior fixes: none found: fixture\n\nPractice: n/a: fixture commit\n\nOutcome: fixture is usable.\nObserve: next real use within 24 hours.")
# The changed landing guarantee requires the capability inventory, not just a URL marker.
from datetime import date
FIXTURE_MAINSTREAM = dict(capability='fixture',option='Git',selected='Git',
                         adoption=dict(kind='official',value='Git project',source='https://git-scm.com/docs'),
                         maintenance=dict(event='maintainer release event',at=date.today().isoformat(),source='https://git-scm.com/downloads'))
FIXTURE_BODY += '\nCapabilities: ["fixture"]\nmainstream: '+json.dumps(FIXTURE_MAINSTREAM)
FIXTURE_ACCEPTANCE = [dict(id='fixture',capability='fixture',catalog='stub-criterion',test='hooks/fixture-acceptance.test.py#test_fixture',
                          isolation_test='hooks/fixture-acceptance.test.py#test_isolation',signal='fixture real use',
                          source='orchestrator-log.jsonl',check=dict(where={'t':'acceptance'},field='ok',op='eq',value=True),
                          cadence_seconds=300,deadline_seconds=86400)]
FIXTURE_BODY += '\nAcceptance: '+json.dumps(FIXTURE_ACCEPTANCE)

STUB_SUITE = """import os, sys, time, subprocess
CRITERIA = [('stub-criterion','fixture acceptance')]
def run(argv):
    return subprocess.run(argv,check=True)
def check_stub_criterion():
    return run([sys.executable,'hooks/fixture-acceptance.test.py'])
check_stub_criterion()

log = os.environ.get("STUB_SUITE_LOG")
calls = os.environ.get("STUB_SUITE_CALLS")
if os.environ.get("STUB_SUITE_TMP"):
    import tempfile
    left = tempfile.mkdtemp()  # what a test forgets
    open(os.environ["STUB_SUITE_TMP"], "a").write(left + "\\n")
n = 0
if calls:
    n = len(open(calls).read().splitlines()) if os.path.exists(calls) else 0
    with open(calls, "a") as f:
        f.write(" ".join(sys.argv[1:]) + "\\n")
if log:
    with open(log, "a") as f:
        f.write(f"start {os.getcwd()} {time.time()}\\n")
sleeps = os.environ.get("STUB_SUITE_SLEEPS", "").split(",")
time.sleep(float(sleeps[n]) if n < len(sleeps) and sleeps[n] else float(os.environ.get("STUB_SUITE_SLEEP", "0")))
if log:
    with open(log, "a") as f:
        f.write(f"end {os.getcwd()} {time.time()}\\n")
exits = os.environ.get("STUB_SUITE_EXITS", "").split(",")
code = int(exits[n]) if n < len(exits) and exits[n] else 0
bad = os.environ.get("STUB_SUITE_FAIL_IF_FILE")  # a break the affected criteria miss: every other run fails on it
if bad and "--affected" not in sys.argv:
    code = 1 if os.path.exists(bad) else 0
if code == 1 and not os.environ.get("STUB_SUITE_SILENT"):
    print("FAIL  stub-criterion", file=sys.stderr)  # the real suite names each failing criterion
if code == 0:
    print("PASS  stub-criterion")
sys.exit(code)
"""


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


def git(cwd, *args):
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


class Repo:
    """A temp HOME whose ~/.agents is a git repo with a bare origin and stub checks."""

    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.home = self.tmp / "home"
        self.config = self.home / ".agents"
        self.origin = self.tmp / "origin.git"
        self.config.mkdir(parents=True)
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(self.config, "init", "-q", "-b", "main")
        for key, value in (("user.email", "t@example.invalid"), ("user.name", "t"),
                           ("commit.gpgsign", "false")):
            git(self.config, "config", key, value)
        (self.config / "hooks").mkdir()
        (self.config / "hooks" / "config-contract.test.py").write_text(STUB_SUITE)
        (self.config / 'hooks' / 'fixture-acceptance.test.py').write_text('def test_fixture(): pass\ndef test_isolation(): pass\ntest_fixture()\ntest_isolation()\n')
        (self.config / "dotfiles").mkdir()
        (self.config / "dotfiles" / "secret-scan.sh").write_text("exit 0\n")
        git(self.config, "add", "-A")
        git(self.config, "commit", "-q", "-m", "chore: seed", "-m", FIXTURE_BODY)
        git(self.config, "remote", "add", "origin", str(self.origin))
        git(self.config, "push", "-q", "origin", "main")
        self.lock = Path(git(self.config, "rev-parse", "--path-format=absolute", "--git-common-dir")) / mod.LOCK

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        # A fixture lander is independent of the marshal running this suite. Tests opt in via extra.
        env.pop("AGENT_LAND_BY_MARSHAL", None)
        home_id = self.home / "identity-home.json"  # this machine is the home lander unless a test says otherwise
        if not home_id.exists():
            import socket
            home_id.write_text(json.dumps({"configHomeHost": socket.gethostname().split(".")[0]}))
        capacity = self.tmp.resolve() / "capacity"  # an idle, priority-free fixture host unless a test says otherwise
        if not capacity.exists():
            capacity.mkdir(mode=0o700)
            (capacity / "pressure.json").write_text(json.dumps({"load": 0, "cores": 8, "idle": 100}))
        outcomes = self.tmp / 'observations' / 'outcomes.json'
        outcomes.parent.mkdir(exist_ok=True)
        (outcomes.parent/'orchestrator-log.jsonl').touch(exist_ok=True)
        env['AGENT_OUTCOME_STATE'] = str(outcomes)
        env.update(AGENT_LAND_CAPACITY_ROOT=str(capacity), LOCAL_CAPACITY_PRESSURE_JSON=str(capacity / "pressure.json"))
        env.update(HOME=str(self.home), AGENT_IDENTITY_FILE=str(home_id), AGENT_LAND_SKIP_REMOTES="1",
                   AGENT_LAND_POST_MERGE="off", AGENT_LAND_QOS="off", AGENT_LAND_SUITE_HOST="local",
                   AGENT_LAND_PRELAND="full")
        env.pop("HC_TERMINAL_ID", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"  # the detached observation outlives a case: its cache files met the clean-up of this home
        env.update(extra)
        return env

    def worktree(self, name, filename):
        path = self.tmp / name
        git(self.config, "fetch", "-q", "origin")
        git(self.config, "worktree", "add", "-q", "-b", f"config-update/{name}", str(path), "origin/main")
        (path / filename).parent.mkdir(parents=True, exist_ok=True)
        (path / filename).write_text(f"{name}\n")
        git(path, "add", filename)
        git(path, "commit", "-q", "-m", f"fix({name}): add {filename}", "-m", FIXTURE_BODY)
        return path

    def run(self, root, *extra, **env):
        return subprocess.run(self.command(root, *extra),
                              capture_output=True, text=True, env=self.env(**env))

    def popen(self, root, *extra, **env):
        return subprocess.Popen(self.command(root, *extra),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env(**env))

    def command(self, root, *extra):
        # These fixtures exercise Git, locks and gates. Their temporary HOME can
        # close immediately after the lander returns, before optional detached
        # telemetry finishes. Isolate only that producer; its failure isolation
        # and receipt publication have dedicated tests below and in the outcome suite.
        code = ("import importlib.util,sys\nfrom unittest.mock import patch\n"
                "path=sys.argv.pop(1)\nsys.argv[0]=path\n"
                "spec=importlib.util.spec_from_file_location('fixture_lander',path)\n"
                "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n"
                "with patch.object(m,'start_observation'):\n    raise SystemExit(m.run())\n")
        return [sys.executable, '-c', code, str(SCRIPT), '--root', str(root), *extra]

    def digest(self, root):
        shown = self.run(root, "--diff")
        line = [ln for ln in shown.stdout.splitlines() if ln.startswith("diff-sha256: ")]
        if shown.returncode or not line:
            raise RuntimeError(f"--diff failed: {shown.stderr}")
        return line[-1].split()[-1]

    def origin_main(self):
        return git(self.origin, "rev-parse", "main")

    def hold(self, seconds):
        """A separate process holding the lock through the module's own writer, as a lander would."""
        code = ("import importlib.util, sys, time\n"
                "spec = importlib.util.spec_from_file_location('m', sys.argv[1])\n"
                "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
                "with m.landing_lock(sys.argv[2], 5, {'root': '/held/root', 'branch': 'config-update/holder'}):\n"
                "    print('held', flush=True); time.sleep(float(sys.argv[3]))\n")
        p = subprocess.Popen([sys.executable, "-c", code, str(SCRIPT), str(self.lock), str(seconds)],
                             stdout=subprocess.PIPE, text=True)
        if p.stdout.readline().strip() != "held":
            raise RuntimeError("holder never took the lock")
        return p


def wait_for_holder(lock, pid, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if json.loads(lock.read_text() or "{}").get("pid") == pid:
                return True
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    return False


def test_a_landing_keeps_the_clauses_a_reader_must_see():
    """The lander reads them before its push, while the worktree is there; the row is checked once it is live (KPIS.md 4)."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("alpha", "a.txt")
        git(wt, "commit", "-q", "--allow-empty", "-m", "fix(alpha): the clause", "-m", "Clause: 43\n" + FIXTURE_BODY)
        landed = repo.run(wt, "--reviewed", repo.digest(wt))
        check(landed.returncode == 0, f"clauses: the landing failed: {landed.stderr}")
        rows = json.loads((Path(tmp) / "observations" / "outcomes.json").read_text()).values()
        plans = [r["real_use_plan"] for r in rows if r.get("sha") == repo.origin_main()]
        check(len(plans) == 1 and list(plans[0]["clauses"]) == ["43"] and "next real use" in plans[0]["clauses"]["43"],
              f"clauses: the landing's row lost them: {plans}")


def test_two_landers_validate_in_parallel_and_both_land():
    """Merge queue: landers validate without the landing lock, one suite at a time; the landing lock covers only
    the re-check and push.
    The later lander merges the earlier landing; disjoint files re-run only the cross-file criteria."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        a, b = repo.worktree("alpha", "a.txt"), repo.worktree("beta", "b.txt")
        da, db = repo.digest(a), repo.digest(b)
        log, calls = Path(tmp) / "suite.log", Path(tmp) / "calls"
        first = repo.popen(a, "--reviewed", da, "--lock-wait", "60", STUB_SUITE_SLEEP="2", STUB_SUITE_LOG=str(log),
                           STUB_SUITE_CALLS=str(calls))
        second = repo.popen(b, "--reviewed", db, "--lock-wait", "60", STUB_SUITE_SLEEP="2", STUB_SUITE_LOG=str(log),
                            STUB_SUITE_CALLS=str(calls))
        out_a, err_a = first.communicate(timeout=90)
        out_b, err_b = second.communicate(timeout=90)
        check(first.returncode == 0, f"parallel: first lander failed: {err_a}")
        check(second.returncode == 0, f"parallel: second lander failed: {err_b}")
        events = [ln.split()[0] for ln in log.read_text().splitlines()]
        # One suite at a time per machine (SUITE_LOCK): landers still validate without the landing lock, but their
        # suites never overlap (2026-12-03: parallel suites at load 235 made timing tests fail).
        check(all(events[i] == "start" and events[i + 1] == "end" for i in range(0, len(events), 2)),
              f"parallel: two suites overlapped: {events}")
        for wt in (a, b):
            check(git(repo.origin, "merge-base", "--is-ancestor", git(wt, "rev-parse", "HEAD"), "main") == "",
                  f"parallel: {wt.name}'s landing is missing from origin main")
        later = err_a if "main moved" in err_a else err_b
        check("re-running the cross-file criteria only" in later,
              f"parallel: the later lander did not take the cheap re-check for disjoint files: {err_a!r} {err_b!r}")
        cheap = [c for c in calls.read_text().splitlines() if "--only" in c]
        check(len(cheap) == 1 and all(f"--only {c}" in cheap[0] for c in mod.CROSS_FILE_CRITERIA),
              f"parallel: expected one cross-file re-run, got {cheap}")
        check(repo.lock.read_text() == "", "parallel: the released lock still names a holder")


def test_parallel_landers_on_one_file_rerun_the_full_suite_under_the_lock():
    """When main moved during validation in a file this diff also touches, the later lander re-runs the
    whole suite on the merged tree before it pushes, and both landings survive."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        seed = repo.worktree("omega", "doc.md")
        (seed / "doc.md").write_text("".join(f"rule {i}\n" for i in range(30)))
        git(seed, "commit", "-q", "-am", "fix(omega): seed", "-m", FIXTURE_BODY)
        check(repo.run(seed, "--reviewed", repo.digest(seed)).returncode == 0, "overlap: seed landing failed")
        a, b = repo.worktree("psi", "p.txt"), repo.worktree("rho", "r.txt")
        for wt, line in ((a, 3), (b, 25)):
            lines = (wt / "doc.md").read_text().splitlines(keepends=True)
            lines.insert(line, f"{wt.name} line\n")
            (wt / "doc.md").write_text("".join(lines))
            git(wt, "commit", "-q", "-am", f"fix({wt.name}): add a rule", "-m", FIXTURE_BODY)
        calls = Path(tmp) / "calls"
        procs = [repo.popen(wt, "--reviewed", repo.digest(wt), "--lock-wait", "60", STUB_SUITE_SLEEP="2",
                            STUB_SUITE_CALLS=str(calls)) for wt in (a, b)]
        errs = [p.communicate(timeout=90)[1] for p in procs]
        check(all(p.returncode == 0 for p in procs), f"overlap: a lander failed: {errs}")
        check(any("running the full suite on the merged tree" in e for e in errs),
              f"overlap: no lander re-ran the full suite after main touched its file: {errs}")
        final = git(repo.origin, "show", "main:doc.md")
        check("psi line" in final and "rho line" in final, "overlap: a landing's line is missing from main")


def test_finished_units_land_on_affected_criteria_only():
    """Trunk-based: each finished unit lands on its own pre-land run of only the criteria its files can break;
    the full suite is left for after the landing."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        calls = Path(tmp) / "calls"
        for name in ("unit-one", "unit-two"):
            wt = repo.worktree(name, f"{name}.txt")
            r = repo.run(wt, "--reviewed", repo.digest(wt), STUB_SUITE_CALLS=str(calls), AGENT_LAND_PRELAND="")
            check(r.returncode == 0, f"affected: {name} did not land: {r.stderr!r}")
            check(git(repo.origin, "merge-base", "--is-ancestor", git(wt, "rev-parse", "HEAD"), "main") == "",
                  f"affected: {name} is not on main")
        ran = calls_of(calls)
        check(len(ran) == 2 and all(c.startswith("--affected") for c in ran),
              f"affected: each landing must run only its affected criteria once, got {ran}")


def test_a_post_merge_failure_reverts_the_landing_and_reports():
    """The full suite runs on main after the landing; when it fails, the landing is reverted on main and the
    result is reported, so main stays green without holding units back."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("breaks-main", "z.txt")
        calls = Path(tmp) / "calls"
        r = repo.run(wt, "--reviewed", repo.digest(wt), STUB_SUITE_CALLS=str(calls), AGENT_LAND_PRELAND="",
                     AGENT_LAND_POST_MERGE="sync", STUB_SUITE_EXITS="0,1,1")
        landed = git(wt, "rev-parse", "HEAD")
        out = r.stdout + r.stderr
        check(r.returncode == 0, f"revert: the landing itself must succeed: {out!r}")
        ran = calls_of(calls)
        check(len(ran) == 4 and ran[0].startswith("--affected") and ran[1] == "" and ran[2] == "--only stub-criterion"
              and ran[3] == "--only stub-criterion",
              f"revert: expected an affected pre-land run, one full post-merge run, one rerun and one run of the "
              f"failing criterion on the base, got {ran}")
        tip = repo.origin_main()
        check(tip != landed and git(repo.origin, "merge-base", "--is-ancestor", landed, tip) == "",
              "revert: no revert commit on top of the landing")
        check("z.txt" not in git(repo.origin, "ls-tree", "--name-only", "main"), "revert: the landing's file is still on main")
        check("auto-revert" in git(repo.origin, "log", "-1", "--format=%s", "main"), "revert: the tip is not the auto-revert")
        check("post-merge suite FAILED" in out and "auto-reverted as" in out, f"revert: no report: {out!r}")
        common = Path(git(repo.config, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        rows = [json.loads(x) for x in (common / "agent-config-postmerge.jsonl").read_text().splitlines()]
        check(rows and rows[-1]["result"] == "fail" and rows[-1]["revert"], f"revert: no fail row: {rows}")


def test_a_criterion_the_host_fails_is_decided_here():
    """The host's FAIL and SKIP criteria re-run here; the run here decides (2026-12-03: another Ruby and no system
    fonts on the server failed two criteria that pass on the Mac)."""
    calls = []
    host_out = "PASS  a\nSKIP  sim: needs macos\n2 pass / 1 fail\n"
    host_err = "FAIL  fonts\n      -> system fonts missing\n"
    real_remote, real_local, real_host = mod.remote_suite, mod.local_suite, mod.suite_host
    try:
        mod.suite_host = lambda: "box"
        mod.remote_suite = lambda root, host, extra, timeout: subprocess.CompletedProcess(["ssh"], 1, host_out, host_err)
        def local(root, *extra, timeout):
            calls.append(extra)
            return subprocess.CompletedProcess(["here"], 0, "PASS  fonts\nPASS  sim\n2 pass / 0 fail\n", "")
        mod.local_suite = local
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(tmp)
            r = mod.run_suite(str(repo.config), "--affected", "x", timeout=60)
        check(r.returncode == 0, f"host-fail: a criterion passing here still failed the run: {r.stdout}")
        check(calls == [("--only", "sim", "--only", "fonts")], f"host-fail: wrong criteria re-run here: {calls}")
        check(not mod.failed_criteria(r) and "HOST-FAIL fonts" in r.stderr,
              f"host-fail: stderr still names a FAIL: {r.stderr}")
        mod.local_suite = lambda root, *e, timeout: subprocess.CompletedProcess(["here"], 1, "", "FAIL  fonts\n")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(tmp)
            failed = mod.run_suite(str(repo.config), timeout=60)
            check(failed.returncode == 1 and mod.failed_criteria(failed) == ["fonts"],
                  "host-fail: a local stderr failure must remain a named failure")
    finally:
        mod.remote_suite, mod.local_suite, mod.suite_host = real_remote, real_local, real_host


def test_the_suite_never_runs_on_a_ruled_out_machine():
    from unittest.mock import patch
    import machine_allocator
    box = {"name": "out", "ssh": "out", "audit": {"os": "linux"}, "runs": ["none"]}
    used = {"name": "box", "ssh": "box", "audit": {"os": "linux"}}
    for asked in ("", "out"):
        with patch.object(machine_allocator, "read_registry", return_value={"machines": [box, used]}), \
             patch.dict(os.environ, {"AGENT_LAND_SUITE_HOST": asked}):
            check(mod.suite_host() == "box", f"suite host with {asked!r} asked: {mod.suite_host()}")


def test_host_hand_backs_start_here_while_the_host_runs():
    """The actual selector drives immediate overlap and a newly reported remote failure still runs here."""
    from threading import Event
    ready = Event()
    first = "skills-frontmatter-is-portable"
    fresh = "repro-readme-counts-are-live"
    retired = "cap"
    unrelated = "session-performance-and-capacity"
    real_local = mod.local_suite
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        script = repo.config / "hooks/config-contract.test.py"
        script.write_bytes((HERE.parent / "hooks/config-contract.test.py").read_bytes())
        cache = repo.config / ".git" / mod.HOST_GAPS
        args = ["--only", "skills-frontmatter", "--only", "repro-readme"]
        cache.write_text(json.dumps({"criteria": [retired, first, unrelated, "unknown-old-id"]}))
        calls = []

        def local(root, *extra, timeout):
            if "--selection-json" in extra:
                return real_local(root, *extra, timeout=timeout)
            preview = real_local(root, *extra, "--selection-json", timeout=timeout)
            ids = json.loads(preview.stdout)["selected"]
            calls.append(ids)
            ready.set()
            return subprocess.CompletedProcess(extra, 0, "".join(f"PASS  {cid}\n" for cid in ids), "")

        def remote(root, host, extra, timeout):
            check(set(extra[1::2]) == {first, fresh} and set(extra[::2]) == {"--only-id"},
                  "the remote execution must use exactly the collected request")
            check(ready.wait(10), "the cached reference check did not overlap the remote run")
            return subprocess.CompletedProcess([], 1, f"SKIP  {first}: requires platform\n", f"FAIL  {fresh}\n")

        with patch.object(mod, "suite_host", return_value="fixture"), patch.object(mod, "remote_suite", remote), \
             patch.object(mod, "local_suite", local):
            result = mod._suite_under_lock(str(repo.config), args, 30)
        check(result.returncode == 0 and calls == [[first], [fresh]],
              f"retry scope or new remote-only failure lost: {calls}, {result.stderr}")
        kept = json.loads(cache.read_text())["criteria"]
        check(kept == [first, unrelated, fresh], f"obsolete IDs persisted or unrelated valid IDs were lost: {kept}")
        row = json.loads((repo.config / "state/orchestrator-log.jsonl").read_text())
        check(row["t"] == "landing_reference_criteria" and row["scope_difference"] == row["unresolved"] == 0
              and row["requested"] == row["observed"] == row["selected"] == row["required_here"] == 2
              and row["cached_requested"] == 1,
              "reference receipt did not measure both cached and fresh criterion output")


def test_cached_selection_is_read_only_and_empty_overlap_runs_no_checks():
    real_local = mod.local_suite
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        script = repo.config / "hooks/config-contract.test.py"
        script.write_bytes((HERE.parent / "hooks/config-contract.test.py").read_bytes())
        cache = repo.config / ".git" / mod.HOST_GAPS
        failed = repo.config / ".git" / "failure-fixture.json"
        cid = "repro-readme-counts-are-live"
        unrelated = "session-performance-and-capacity"
        failed.write_text(json.dumps({"failed": [cid]}))
        initial = failed.read_bytes()
        cache.write_text(json.dumps({"criteria": [unrelated, "cap"]}))

        def collect_only(root, *extra, timeout):
            assert "--selection-json" in extra, f"empty overlap started local checks: {extra}"
            return real_local(root, *extra, timeout=timeout)
        def remote_pass(root, host, extra, timeout):
            ids = extra[1::2] if extra else catalog
            return subprocess.CompletedProcess([], 0, "".join(f"PASS  {c}\n" for c in ids), "")

        with patch.dict(os.environ, AGENT_CONTRACT_CACHE=str(failed)), \
             patch.object(mod, "suite_host", return_value="fixture"), patch.object(mod, "local_suite", collect_only), \
             patch.object(mod, "remote_suite", side_effect=remote_pass) as remote:
            for args in (["--only", "repro-readme"], ["--affected", "unrelated-fixture-input.zzz"], ["--last-failed"]):
                result = mod._suite_under_lock(str(repo.config), args, 30)
                check(result.returncode == 0, f"valid selection failed: {result.stderr}")
            check(remote.call_args.args[2] == ["--only-id", cid], "remote retry lost this checkout's failure scope")
            check(failed.read_bytes() == initial, "read-only selection changed the caller's failure cache")
            rows = [json.loads(line) for line in (repo.config / "state/orchestrator-log.jsonl").read_text().splitlines()]
            check([r["t"] for r in rows] == ["landing_selection"], f"a collection-only run claimed real use: {rows}")
            check(0 < rows[0]["selected"] < rows[0]["of"] and rows[0]["all_for_a_part"] is False, f"the selection was not measured: {rows[0]}")
            with patch("builtins.print"), patch.object(mod, "common_dir", return_value="/dev/null/x"):
                mod.record_selection(str(repo.config), 187, 187, False)  # a log that cannot be written never stops a landing
            for selected, running, want in ((187, False, True), (187, True, False), (105, False, False)):
                mod.record_selection(str(repo.config), selected, 187, running)
                got = json.loads((repo.config / "state/orchestrator-log.jsonl").read_text().splitlines()[-1])
                check(got["all_for_a_part"] is want, f"all criteria for a change to one part: {got}")
            # An obsolete substring can match several public --only results and no exact cached ID.
            broad = real_local(str(repo.config), "--selection-json", "--only", "cap", timeout=30)
            narrow = real_local(str(repo.config), "--selection-json", "--only-id", "cap", timeout=30)
            check(len(json.loads(broad.stdout)["selected"]) > 1 and not json.loads(narrow.stdout)["selected"],
                  "collection confused public substring selection and stored criterion identity")
            catalog = json.loads(broad.stdout)["catalog"]
            cache.write_text(json.dumps({"criteria": catalog}))
            result = mod._suite_under_lock(str(repo.config), [], 30)
            check(result.returncode == 0 and remote.call_args.args[2] == [],
                  "a cache covering the entire catalog duplicated the full suite or changed its scope")
            check(cid not in json.loads(cache.read_text())["criteria"],
                  "a current criterion the remote now passes remained in the gap cache")
            timed_out = subprocess.CompletedProcess([], mod.EXIT_LOAD_TIMEOUT, "", f"FAIL  {cid}\n")
            with patch.object(mod, "run_suite", return_value=subprocess.CompletedProcess([], 0, f"PASS  {cid}\n", "")) as retry:
                recovered = mod.retry_load_timeout(str(repo.config), timed_out, 30)
                check(recovered.returncode == 0 and retry.call_args.args[1:] == ("--only-id", cid),
                      "a named timeout retry used stale failure-cache contents")


def test_protocol_attempts_require_complete_current_verdicts():
    """Exercise selection, distributed adjudication, retries and historical probes at their native boundaries."""
    import contextlib
    first, platform = "skills-frontmatter-is-portable", "session-performance-and-capacity"
    args = mod.criterion_args([first, platform], True)
    real_local = mod.local_suite

    def result(code, out="", err=""):
        return subprocess.CompletedProcess([], code, out, err)

    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        root = str(repo.config)
        script = repo.config / "hooks/config-contract.test.py"
        script.write_bytes((HERE.parent / "hooks/config-contract.test.py").read_bytes())
        receipt = repo.config / "state/orchestrator-log.jsonl"
        cache = repo.config / ".git" / mod.HOST_GAPS
        def collect(root, *extra, timeout):
            assert "--selection-json" in extra, f"unexpected local execution {extra}"
            return real_local(root, *extra, timeout=timeout)

        with patch.object(mod, "suite_host", return_value="box"), patch.object(mod, "local_suite", collect):
            for output in (result(0, f"PASS  {first}\n"), result(0, f"PASS  {first}\nPASS  {platform}\nPASS  retired\n"),
                           result(0, f"PASS  {first}\nPASS  {platform}\n", f"FAIL  {first}\n"),
                           result(1, f"PASS  {platform}\n", f"FAIL  {first}\nFAIL  {first}\n"),
                           result(75), result(0, f"PASS  {platform}\n", f"FAIL  {first}\n")):
                with patch.object(mod, "remote_suite", return_value=output):
                    run = mod._suite_under_lock(root, args, 10)
                check(run.returncode != 0 and not mod.failed_criteria(run, root),
                      f"invalid evidence passed or supplied rollback culprits: {output}")
                check(json.loads(receipt.read_text().splitlines()[-1])["scope_difference"] > 0,
                      "a malformed remote batch generated clean observation credit")
            with patch.object(mod, "run_suite", return_value=result(0, f"PASS  {first}\n")) as stale:
                run = mod.retry_load_timeout(root, result(75), 10)
                check(run.returncode != 0 and not stale.called, "unnamed protocol timeout trusted the stale cache")
            for output in (result(0, f"PASS  {first}\n"), result(1, "", f"FAIL  {first}\n"),
                           result(0, f"PASS  {first}\nSKIP  {platform}: unavailable\n")):
                with patch.object(mod, "_worktree_at", return_value=contextlib.nullcontext(root)), \
                     patch.object(mod, "run_suite", return_value=output):
                    try:
                        mod.failing_at(root, "revision", [first, platform])
                        check(False, "a historical probe cleared the revision using incomplete evidence")
                    except mod.Unattributed:
                        pass
        initial = result(75, f"SKIP  {platform}: requires macos\n", f"FAIL  {first}\n")
        def local(root, *extra, timeout):
            if "--selection-json" in extra:
                return collect(root, *extra, timeout=timeout)
            assert set(extra[1::2]) == {first, platform}, "a retry dropped the unresolved platform hand-back"
            return next(reference)
        asked = []
        def timed(root, *extra, timeout):
            if "--selection-json" in extra:
                return collect(root, *extra, timeout=timeout)
            asked.append(set(extra[1::2]))
            said = {first: f"PASS  {first}\n", platform: f"SKIP  {platform}: unavailable\n"}
            return initial if len(asked) == 1 else result(0, "".join(said[cid] for cid in sorted(asked[-1])))
        with patch.object(mod, "suite_host", return_value="box"), patch.object(mod, "local_suite", timed), \
             patch.object(mod, "remote_suite", return_value=initial), \
             patch.object(mod, "run_suite", side_effect=lambda r, *e, timeout: mod._suite_under_lock(r, e, timeout)):
            run = mod._suite_under_lock(root, args, 10)
            retried = mod.retry_load_timeout(root, run, 10)
            check(run.returncode == 75 and retried.returncode != 0 and not mod.failed_criteria(retried, root),
                  "a recovered timeout concealed an unverified platform obligation or assigned blame")
            check(set().union(*asked[1:]) == {first, platform}, f"a retry dropped the unresolved platform hand-back: {asked}")
        cache.unlink(missing_ok=True)
        both_fail = result(1, "", f"FAIL  {first}\nFAIL  {platform}\n")
        only_platform_fails = result(1, f"PASS  {first}\n", f"FAIL  {platform}\n")
        reference = iter([both_fail, only_platform_fails])
        with patch.object(mod, "suite_host", return_value="box"), patch.object(mod, "local_suite", local), \
             patch.object(mod, "remote_suite", return_value=both_fail), \
             patch.object(mod, "run_suite", side_effect=lambda r, *e, timeout: mod._suite_under_lock(r, e, timeout)):
            run = mod._suite_under_lock(root, args, 10)
            retried = mod.rerun_failed_once(root, run, "ordinary assertions", 10)
            check(retried.returncode == 1 and mod.failed_criteria(retried, root) == [platform]
                  and f"FAIL  {first}" in retried.stderr,
                  "the previous failure must survive as diagnostics only when attributing the retry")


def test_a_first_failure_keeps_what_it_said_when_the_rerun_passes():
    said = "FAIL  one-part\n      the promise\n      -> AssertionError: 3 != 4\n         line 12\nFAIL  other\n      its promise\n      -> not asked\n"
    suite = subprocess.CompletedProcess([], 1, "PASS  fine\n", said)
    check(mod.first_failure(suite, ["one-part"]) == ["one-part: -> AssertionError: 3 != 4", "one-part: line 12"],
          f"first failure text lost: {mod.first_failure(suite, ['one-part'])}")
    noise = "".join(f"         ...capacity waiting: full {n}\n" for n in range(40))
    said = ("FAIL  one-part\n      the promise\n      -> x.test.py: ...\n" + noise + "         ERROR: test_b (Cases)\n         Traceback (most recent call last):\n"
            "           File \"x.py\", line 3, in test_b\n         subprocess.TimeoutExpired: Command 'git' timed out after 5 seconds\n         FAILED (errors=1)\n")
    got = mod.first_failure(subprocess.CompletedProcess([], 1, "", said), ["one-part"])
    check(got == ["one-part: -> x.test.py: ...", "one-part: ERROR: test_b (Cases)",
                  "one-part: subprocess.TimeoutExpired: Command 'git' timed out after 5 seconds"], f"a long output hides its fault: {got}")
    plain = mod.first_failure(subprocess.CompletedProcess([], 1, "", "FAIL  one-part\n      the promise\n" + noise), ["one-part"])
    check(len(plain) == 12 and plain[0].endswith("full 0"), f"a long output without a named fault keeps its first lines: {plain[:2]}")


def test_the_follow_up_of_a_landing_outlives_its_worktree():
    """29 Dec 2026: the follow-up ran from the landed worktree, which the marshal had deleted: "No module named 'ask_audit'"."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        tree = Path(tmp) / "landed"
        git(repo.config, "worktree", "add", "-q", "--detach", tree)
        for live in (False, True):
            if live:
                (repo.config / "bin").mkdir(exist_ok=True)
                (repo.config / "bin" / SCRIPT.name).write_text("")
            common = mod.common_dir(str(tree))
            with patch.object(mod, "common_dir", return_value=common), patch.object(mod.subprocess, "Popen") as started:
                mod.start_observation(str(tree), "head", "before", 1)
            _, script, _, root, *_ = started.call_args.args[0]
            want = (str((repo.config / "bin" / SCRIPT.name).resolve()), str(repo.config.resolve())) if live else (str(SCRIPT.resolve()), str(tree))
            check((os.path.realpath(script), os.path.realpath(root) if live else root) == want, f"the follow-up starts from {script} in {root}")


def test_out_of_time_on_the_host_is_no_host_gap():
    """29 Dec 2026: a test that ran out of time on a loaded host ran on this machine at every later landing."""
    slow, needs_mac = "skills-frontmatter-is-portable", "repro-readme-counts-are-live"
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        script = repo.config / "hooks/config-contract.test.py"
        script.write_bytes((HERE.parent / "hooks/config-contract.test.py").read_bytes())
        real_local, calls = mod.local_suite, []

        def local(root, *extra, timeout):
            if "--selection-json" in extra:
                return real_local(root, *extra, timeout=timeout)
            calls.append(list(extra[1::2]))
            return subprocess.CompletedProcess([], 0, "".join(f"PASS  {cid}\n" for cid in extra[1::2]), "")
        host = subprocess.CompletedProcess([], mod.EXIT_LOAD_TIMEOUT, f"SKIP  {needs_mac}: needs macOS\n",
                                           f"FAIL  {slow}\nLOAD-TIMEOUT  {slow}\n")
        with patch.object(mod, "suite_host", return_value="box"), patch.object(mod, "remote_suite", return_value=host), \
             patch.object(mod, "local_suite", local):
            run = mod._suite_under_lock(str(repo.config), mod.criterion_args([slow, needs_mac], True), 30)
        check(run.returncode == 0 and set(sum(calls, [])) == {slow, needs_mac}, f"a test without a verdict was not run here: {calls}")
        kept = json.loads((repo.config / ".git" / mod.HOST_GAPS).read_text())["criteria"]
        check(kept == [needs_mac], f"out of time on the host was kept as a gap of the host: {kept}")


def test_reference_scope_fallback_and_foreign_outer_verdict():
    from threading import Event
    first, fresh = "skills-frontmatter-is-portable", "repro-readme-counts-are-live"
    args = mod.criterion_args([first, fresh], True)
    real_local = mod.local_suite
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        root = str(repo.config)
        script = repo.config / "hooks/config-contract.test.py"
        script.write_bytes((HERE.parent / "hooks/config-contract.test.py").read_bytes())
        cache = repo.config / ".git" / mod.HOST_GAPS
        receipt = repo.config / "state/orchestrator-log.jsonl"
        for remote_result, foreign in ((None, False), (subprocess.CompletedProcess([], 1, "", "transport broke"), False),
                                       (subprocess.CompletedProcess([], 1, "", f"FAIL  {first}\nFAIL  {fresh}\n"), True)):
            cache.write_text(json.dumps({"criteria": [first]}))
            started, remote_done, first_done = Event(), Event(), Event()
            calls = []
            def local(root, *extra, timeout):
                if "--selection-json" in extra:
                    return real_local(root, *extra, timeout=timeout)
                ids = list(extra[1::2])
                calls.append(ids)
                out = "".join(f"PASS  {cid}\n" for cid in ids)
                if ids == [first]:
                    started.set()
                    assert remote_done.wait(5)
                    if foreign:
                        out += "PASS  retired\n"
                    first_done.set()
                else:
                    assert first_done.is_set() and ids == [fresh], "overlapping fallback cache writers"
                    out += "      -> nested output\n         FAIL  nested-id\n"
                return subprocess.CompletedProcess([], 0, out, "")
            def remote(*unused):
                assert started.wait(5)
                remote_done.set()
                return remote_result
            with patch.object(mod, "suite_host", return_value="box"), patch.object(mod, "remote_suite", remote), \
                 patch.object(mod, "local_suite", local):
                run = mod._suite_under_lock(root, args, 10)
            row = json.loads(receipt.read_text().splitlines()[-1])
            check(calls == [[first], [fresh]], "fallback duplicated the speculative reference share")
            check(row["requested"] == 2 and row["observed"] == (3 if foreign else 2)
                  and (row["scope_difference"] > 0) == foreign, f"wrong observation for actual outer verdicts: {row}")
            check((run.returncode != 0) == foreign and not mod.failed_criteria(run, root),
                  "a foreign outer verdict cleared the run or supplied rollback blame")


def test_required_reference_expiry_retries_exact_scope_and_optional_expiry_is_observed():
    first, fresh = "skills-frontmatter-is-portable", "session-performance-and-capacity"
    selected = [first, fresh]
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        root = str(repo.config)
        (repo.config / "hooks/config-contract.test.py").write_text("\nCONTRACT_SELECTION_PROTOCOL = 1\n")
        cache = repo.config / ".git" / mod.HOST_GAPS
        receipt = repo.config / "state/orchestrator-log.jsonl"
        for mode in ("fallback", "hand-back", "optional", "twice"):
            cache.write_text(json.dumps({"criteria": [] if mode == "fallback" else [first]}))
            expired = selected if mode == "fallback" else [first if mode == "optional" else fresh]
            calls = []
            def local(r, *args, timeout):
                ids = [args[i + 1] for i, arg in enumerate(args) if arg == "--only-id"] or selected
                if "--selection-json" in args:
                    return subprocess.CompletedProcess([], 0, json.dumps({"catalog": selected, "selected": ids}), "")
                calls.append((ids, timeout))
                if ids == expired and (timeout == 10 or mode == "twice"):
                    raise subprocess.TimeoutExpired(["fixture"], timeout)
                return subprocess.CompletedProcess([], 0, "".join(f"PASS  {cid}\n" for cid in ids), "")
            def remote(r, host, args, timeout):
                if mode == "fallback":
                    return None
                ids = args[1::2] if args else selected
                red = mode != "optional" and fresh in ids
                return subprocess.CompletedProcess([], int(red),
                    "".join(f"PASS  {cid}\n" for cid in ids if cid != fresh or not red),
                    f"FAIL  {fresh}\n" if red else "")
            with patch.object(mod, "suite_host", return_value="box"), patch.object(mod, "remote_suite", remote), \
                 patch.object(mod, "local_suite", local), patch.object(mod, "suite_timeout", return_value=10), \
                 patch.object(mod, "run_suite", side_effect=lambda r, *e, timeout: mod._suite_under_lock(r, e, timeout)) as dispatched:
                try:
                    mod.contract_suite(root, "tree", affected=["fixture"])
                    passed = True
                except SystemExit:
                    passed = False
            row = json.loads(receipt.read_text().splitlines()[-1])
            check(passed == (mode != "twice"), f"{mode}: incorrect final verdict, calls {calls}")
            if mode == "optional":
                check(dispatched.call_count == 1 and row["observed"] == 0 and row["scope_difference"] > 0,
                      "a redundant expiry must stay observable without repeating the complete remote pass")
            else:
                check(dispatched.call_count == 2 and dispatched.call_args.args[1:] == tuple(mod.criterion_args(expired, True))
                      and [budget for ids, budget in calls if ids == expired] == [10, 20],
                      f"{mode}: expired reference did not retry its exact scope once at double budget: {calls}")


def test_a_quick_red_ends_the_check_before_the_long_run():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        root = str(repo.config)
        (repo.config / "hooks/config-contract.test.py").write_text("\nCONTRACT_SELECTION_PROTOCOL = 1\n")
        times = Path(mod.common_dir(root)) / "agent-config-contract-durations.json"
        for case, reds, stops in (("green", [[]], False), ("red", [["quick-one"]] * 2, True), ("flake", [["quick-one"], []], False),
                                  ("another", [["slow-one"]], False), ("slow", None, False), ("unread", [], False), ("full", [], False)):
            times.write_text("{" if case == "unread" else json.dumps({"quick-one": .4, "slow-one": 300}))
            calls, answers = [], iter(reds or [])
            def local(r, *args, timeout):
                calls.append(args)
                if reds is None:
                    raise subprocess.TimeoutExpired(["x"], timeout)
                red = next(answers)
                return subprocess.CompletedProcess([], int(bool(red)), "".join(f"FAIL  {c}\n" for c in red), "")
            passed = subprocess.CompletedProcess([], 0, "PASS  quick-one\n", "")
            with patch.object(mod, "local_suite", local), patch.object(mod, "run_suite", return_value=passed) as long, \
                 patch.object(mod, "suite_timeout", return_value=10), patch.object(mod, "recorded_suite_pass", return_value=None), \
                 patch.object(mod, "record_suite_pass"):
                try:
                    mod.contract_suite(root, "tree", affected=None if case == "full" else ["bin/a.py"])
                    stopped = False
                except SystemExit:
                    stopped = True
            check(stopped is stops and long.called is not stops, f"{case}: stopped {stopped}, long run {long.called}")
            if case in ("green", "red"):
                check(calls[0] == ("--affected", "bin/a.py", "--only-id", "quick-one"), f"{case}: ran {calls[:1]}")
            check(len(calls) == {"unread": 0, "full": 0, "red": 2, "flake": 2}.get(case, 1), f"{case}: {len(calls)} quick runs")


def test_mixed_reference_timeout_cannot_revert_a_landing():
    from contextlib import nullcontext
    first, fresh = "skills-frontmatter-is-portable", "session-performance-and-capacity"
    ids = [first, fresh]
    result = subprocess.CompletedProcess
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        root = str(repo.config)
        (repo.config / "hooks/config-contract.test.py").write_text("\nCONTRACT_SELECTION_PROTOCOL = 1\n")
        newest = git(root, "rev-parse", "HEAD")
        batch = [{"sha": newest, "before": "before"}]
        def local(r, *args, timeout):
            selected = [args[i+1] for i, arg in enumerate(args) if arg == "--only-id"] or ids
            if "--selection-json" in args:
                return result([], 0, json.dumps({"catalog": ids, "selected": selected}), "")
            if first in selected and fresh in selected:
                return result([], 1, "", f"FAIL  {first}\nLOAD-TIMEOUT  {first}\nFAIL  {fresh}\n")
            return result([], 75 if selected == [first] else 1, "", f"FAIL  {selected[0]}\n")
        def remote(r, host, args, timeout):
            return result([], 1, "", f"FAIL  {first}\nFAIL  {fresh}\n")
        def dispatch(r, *args, timeout):
            if r == "base-root":
                selected = args[1::2]
                return result([], 1, f"PASS  {first}\n" if first in selected else "", f"FAIL  {fresh}\n")
            return mod._suite_under_lock(r, args, timeout)
        # Repeat the same two partitions, then allow the native host-gap cache to combine them on retry.
        for stable_gaps in (True, False):
            (repo.config / ".git" / mod.HOST_GAPS).write_text(json.dumps({"criteria": [first]}))
            gaps = patch.object(mod, "host_gaps", return_value=[first]) if stable_gaps else nullcontext()
            with gaps, patch.object(mod, "suite_host", return_value="box"), patch.object(mod, "local_suite", local), \
                 patch.object(mod, "remote_suite", remote), patch.object(mod, "run_suite", side_effect=dispatch), \
                 patch.object(mod, "_worktree_at", side_effect=lambda r, sha: nullcontext(root if sha == newest else "base-root")), \
                 patch.object(mod, "supports_exact_ids", return_value=True), patch.object(mod, "auto_revert") as revert, \
                 patch.object(mod, "report") as report:
                code = mod.verify_landings(root, "fixture", batch, 1)
            check(code == 75 and not revert.called and report.call_args.args[1]["result"] == "unknown",
                  f"mixed timeout assigned rollback blame: stable_gaps={stable_gaps}, code={code}, revert={revert.call_args}")


def test_timeout_then_one_assertion_has_no_rollback_confirmation():
    from contextlib import nullcontext
    cid = "skills-frontmatter-is-portable"
    result = subprocess.CompletedProcess
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        root = str(repo.config)
        newest = git(root, "rev-parse", "HEAD")
        for timed_first in (True, False):
            first = result([], 75 if timed_first else 1, "", f"FAIL  {cid}\n" +
                           (f"LOAD-TIMEOUT  {cid}\n" if timed_first else ""))
            reference = iter([first, result([], 1, "", f"FAIL  {cid}\n")])
            def local(r, *args, timeout):
                if "--selection-json" in args:
                    return result([], 0, json.dumps({"catalog": [cid], "selected": [cid]}), "")
                return next(reference)
            def dispatch(r, *args, timeout):
                if r == "base-root":
                    return result([], 0, f"PASS  {cid}\n", "")
                return mod._suite_under_lock(r, args, timeout)
            with patch.object(mod, "suite_host", return_value="box"), \
                 patch.object(mod, "remote_suite", return_value=None), patch.object(mod, "local_suite", local), \
                 patch.object(mod, "run_suite", side_effect=dispatch), \
                 patch.object(mod, "_worktree_at", side_effect=lambda r, sha: nullcontext(root if sha == newest else "base-root")), \
                 patch.object(mod, "supports_exact_ids", return_value=True), \
                 patch.object(mod, "recorded_suite_pass", return_value=None), \
                 patch.object(mod, "auto_revert", return_value="revert-proof") as revert, \
                 patch.object(mod, "report") as report:
                code = mod.verify_landings(root, "fixture", [{"sha": newest, "before": "before"}], 1)
            check((code, revert.call_count, report.call_args.args[1]["result"]) ==
                  ((75, 0, "unknown") if timed_first else (1, 1, "fail")),
                  "one assertion after a timeout supplied rollback confirmation, or two assertions lost it")


def test_post_merge_expiry_retry_uses_original_budget():
    from contextlib import nullcontext
    cid = "skills-frontmatter-is-portable"
    expired = subprocess.CompletedProcess([], 75, "", "whole reference process expired")
    expired.criterion_verdicts = {cid: "EXPIRED"}
    passed = subprocess.CompletedProcess([], 0, f"PASS  {cid}\n", "")
    with patch.object(mod, "_worktree_at", return_value=nullcontext("fixture")), \
         patch.object(mod, "supports_exact_ids", return_value=True), \
         patch.object(mod, "suite_timeout", side_effect=[40, 20]) as budget, \
         patch.object(mod, "run_suite", side_effect=[expired, passed]) as run:
        output = mod.full_suite_at("fixture", "revision")
    check(output.returncode == 0 and budget.call_count == 1 and
          [call.kwargs["timeout"] for call in run.call_args_list] == [40, 80],
          "post-merge recomputed a lower budget instead of doubling the original expiry budget")


def test_native_runner_separates_diagnostics_and_platform_skips_from_full_passes():
    import contextlib
    import io
    from unittest.mock import Mock
    spec = importlib.util.spec_from_file_location("fixture_contract_suite", HERE.parent / "hooks/config-contract.test.py")
    native = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native)
    def check_reference():
        if fail_check:
            native.check(False, "child summary\nPASS  reference\nFAIL  foreign")
    host = Mock()
    host.has.return_value = False
    host.reason.return_value = "platform unavailable"
    criteria = [("reference", "fixture"), ("platform", "requires platform")]
    with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, fixture_contract_suite=native), \
         patch.object(sys, "argv", ["fixture"]), patch.object(native.inspect, "getmembers", return_value=[
             ("check_reference", check_reference), ("check_platform", lambda: None)]), \
         patch.multiple(native, CRITERIA=criteria, CRITERION_IDS=["reference", "platform"], REQUIRES={"platform": "macos"}), \
         patch.object(native, "host_platform", return_value=host), patch.object(native, "clean_tree", return_value="tree"), \
         patch.object(native, "record_clean_pass") as record, \
         patch.dict(os.environ, AGENT_CONTRACT_CACHE=str(Path(tmp) / "cache"), AGENT_CONFIG_SUITE_JOBS="1"):
        for fail_check in (False, True):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = native.main()
            check(code == int(fail_check) and not record.called, "a skipped obligation recorded a reusable full pass")
            result = subprocess.CompletedProcess([], code, out.getvalue(), err.getvalue())
            evidence = mod.CriterionRun(result, ["reference", "platform"])
            check(evidence.difference == 0 and evidence.verdicts == {
                "reference": "FAIL" if fail_check else "PASS", "platform": "SKIP"},
                  "the native runner leaked a nested verdict through its outer protocol")

        # A mixed native batch retains the timeout marker beside the ordinary FAIL for existing consumers.
        host.has.return_value = True
        mixed = [("reference", ["child expired"], True, 0.1), ("platform", ["assertion"], False, 0.1)]
        out, err = io.StringIO(), io.StringIO()
        with patch.object(native, "run_criteria", return_value=mixed), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = native.main()
        evidence = mod.CriterionRun(subprocess.CompletedProcess([], code, out.getvalue(), err.getvalue()),
                                    ["reference", "platform"])
        check(code == 1 and evidence.difference == 0 and evidence.verdicts == {"reference": "TIMEOUT", "platform": "FAIL"},
              f"mixed native output lost the timeout identity: {err.getvalue()}")


def test_a_server_that_gets_too_little_processor_time_hands_the_suite_to_the_next():
    lost = {}
    with patch.dict(os.environ), patch.object(mod, "stolen", side_effect=lambda ssh: lost[ssh]), patch.object(mod, "refuses", return_value=None), \
            patch.object(mod, "remote_machines", return_value=["a", "b"]), patch.object(mod, "note"):
        os.environ.pop("AGENT_LAND_SUITE_HOST", None)
        for a, b, want in ((5, 5, "a"), (70, 5, "b"), (None, 5, "b"), (70, 80, "a"), (70, None, "a")):
            lost.update(a=a, b=b)
            check(mod.calm_host("a") == want, f"stolen {a} and {b}: ran on {mod.calm_host('a')}, not {want}")
        check(mod.calm_host(None) is None, "a run here was sent away")
        os.environ["AGENT_LAND_SUITE_HOST"] = "a"
        lost.update(a=90, b=1)
        check(mod.calm_host("a") == "a", "a machine named by hand was changed")
    with patch.dict(os.environ), patch.object(mod, "stolen", return_value=5), patch.object(mod, "remote_machines", return_value=["a", "b"]), patch.object(mod, "note"):
        os.environ.pop("AGENT_LAND_SUITE_HOST", None)
        with patch.object(mod, "refuses", side_effect=lambda ssh: "full, try again about 19:10" if ssh == "a" else None):
            check(mod.calm_host("a") == "b", "a machine that said no got the suite")
        with patch.object(mod, "refuses", return_value="full, try again about 19:10"):
            check(mod.calm_host("a") == "a", "with every machine like that the suite ran nowhere")
        with patch.object(mod, "refuses", side_effect=lambda ssh: "full, try again about 19:10" if ssh == "a" else None), patch.object(mod, "stolen", return_value=45):
            check(mod.calm_host("a") == "b", "a slow machine is still before one that said no")
    import machine_allocator
    with patch.object(machine_allocator, "read_registry", return_value={"machines": [{"ssh": "a"}]}), \
            patch.object(machine_allocator, "probe_load", side_effect=OSError) as asked:
        check(not mod.refuses("a") and not mod.refuses("c") and asked.call_count == 1, "an unread or unknown machine refused a suite")
        for room, want in (({"share": .5, "no": None}, "50% of its speed"), ({"share": .3, "no": "full, try again"}, "full"), ({"share": 1.0, "no": None}, ""), ({}, ""), ({"error": "OSError"}, "gave no answer")):
            asked.side_effect, asked.return_value = None, {"room": room}
            check((mod.refuses("a") or "").count(want) and bool(mod.refuses("a")) == bool(want), f"{room}: {mod.refuses('a')}")
    said = lambda *lines: (lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "\n".join(lines), ""))  # noqa: E731
    check(mod.stolen("x", said("cpu 100 0 0 100 0 0 0 0 0 0", "cpu 130 0 0 130 0 0 0 40 0 0")) == 40, "stolen time is misread")
    check(mod.stolen("x", said("")) is None, "an empty answer counted as a reading")


def test_a_host_that_gives_no_result_hands_the_suite_to_the_next_one_not_to_this_machine():
    ran, answers = [], {}
    with patch.dict(os.environ), patch.object(mod, "remote_machines", return_value=["a", "b"]), patch.object(mod, "refuses", return_value=None), \
            patch.object(mod, "remote_suite", side_effect=lambda _root, ssh, *_: ran.append(ssh) or answers.get(ssh)):
        os.environ.pop("AGENT_LAND_SUITE_HOST", None)
        for answers, want, order in (({"a": "A"}, ("a", "A"), ["a"]), ({"b": "B"}, ("b", "B"), ["a", "b"]), ({}, ("a", None), ["a", "b"])):
            ran.clear()
            check(mod.remote_somewhere("/r", "a", [], 1) == want and ran == order, f"{answers}: asked {ran}")
        ran.clear()
        with patch.object(mod, "refuses", return_value="full, try again about 19:10"), patch.object(mod, "note"):
            answers = {"b": "B"}
            check(mod.remote_somewhere("/r", "a", [], 1) == ("b", "B") and ran == ["a", "b"], "the suite came to this machine while another one was left")
        ran.clear()
        with patch.object(mod, "remote_machines", return_value=["a", "b", "c"]), patch.object(mod, "note"), \
                patch.object(mod, "refuses", side_effect=lambda ssh: "full, try again about 19:10" if ssh == "b" else None):
            answers = {"b": "B", "c": "C"}
            check(mod.remote_somewhere("/r", "a", [], 1) == ("c", "C") and ran == ["a", "c"], "a machine that said no was asked before a willing one")
        answers = {}
        os.environ["AGENT_LAND_SUITE_HOST"] = "a"
        ran.clear()
        check(mod.remote_somewhere("/r", "a", [], 1) == ("a", None) and ran == ["a"], "a machine named by hand was left for another one")


def test_a_moved_line_needs_a_new_review_and_a_merge_elsewhere_does_not():
    with tempfile.TemporaryDirectory() as tmp:
        def git(*a):
            return subprocess.run(["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@example.com", *a], check=True, capture_output=True, text=True).stdout.strip()
        page, lines = Path(tmp) / "page.py", [f"line {n}" for n in range(30)]
        def commit(text, branch=None):
            if branch:
                git("checkout", "-q", *branch)
            page.write_text("\n".join(text) + "\n")
            git("add", "."), git("commit", "-qm", "x")
            return mod.review_digest(tmp, "main")
        git("init", "-q", "-b", "main")
        commit(lines)
        first = commit(lines[:5] + ["new"] + lines[5:], ["-b", "one"])
        moved = commit(lines[:20] + ["new"] + lines[20:], ["-b", "two", "main"])
        check(first != moved, "an added line that stands elsewhere kept its review")
        commit(lines[:-1] + ["main's own"], ["main"])
        git("checkout", "-q", "one"), git("merge", "-q", "--no-edit", "main")
        check(mod.review_digest(tmp, "main") == first, "a merge of work elsewhere in the file lost the review")


def test_suites_run_on_a_remote_linux_machine_unless_local():
    """suite_host: AGENT_LAND_SUITE_HOST=local runs here; a named host wins; otherwise the first registered remote
    Linux machine with ssh."""
    old = os.environ.get("AGENT_LAND_SUITE_HOST")
    try:
        os.environ["AGENT_LAND_SUITE_HOST"] = "local"
        check(mod.suite_host() is None, "suite_host: 'local' did not run here")
        import types
        import machine_allocator as actual
        machines = [
            {"name": "mac", "local": True, "ssh": None, "audit": {"os": "darwin"}},
            {"name": "srv", "ssh": "srv-ssh", "audit": {"os": "linux"}},
            {"name": "other", "ssh": "other-ssh", "audit": {"os": "linux"}}]
        fake = types.SimpleNamespace(read_registry=lambda: {"machines": machines},
                                     quiet_active=actual.quiet_active, is_ruled_out=actual.is_ruled_out, machine_alias=actual.machine_alias)
        sys.modules["machine_allocator"] = fake  # never the real registry: a real quiet order there holds unknown names
        os.environ["AGENT_LAND_SUITE_HOST"] = "box"
        check(mod.suite_host() == "box", "suite_host: a named host was not used")
        os.environ.pop("AGENT_LAND_SUITE_HOST")
        check(mod.suite_host() == "srv-ssh", f"suite_host: the remote Linux machine was not chosen: {mod.suite_host()}")
        machines[1]['_quiet_order'] = dict(quiet=True)
        check(mod.suite_host() == "other-ssh", "suite_host: quiet machine received default suite work")
        os.environ['AGENT_LAND_SUITE_HOST'] = 'srv-ssh'
        check(mod.suite_host() == 'other-ssh', "suite_host: explicit quiet alias received suite work")
        os.environ['AGENT_LAND_SUITE_HOST'] = 'unrecognized-alias'
        check(mod.suite_host() == 'other-ssh', "suite_host: an unproven alias bypassed an active quiet order")
        machines[1]['_quiet_order'] = dict(quiet=True, until=1)
        check(mod.suite_host() == 'unrecognized-alias', "suite_host: expired quiet order retained an alias hold")
    finally:
        sys.modules.pop("machine_allocator", None)
        if old is None:
            os.environ.pop("AGENT_LAND_SUITE_HOST", None)
        else:
            os.environ["AGENT_LAND_SUITE_HOST"] = old


def test_remote_reuses_present_head_and_transfers_only_missing_objects():
    """The supplied same-head repro: an empty 17-byte bundle cannot fetch HEAD; reuse the object instead."""
    from unittest.mock import patch
    import machine_allocator
    with tempfile.TemporaryDirectory() as raw:
        tmp=Path(raw)
        repo=Repo(raw)
        remote_home=tmp/'remote-home'
        remote_home.mkdir()
        remote=remote_home/'.agents'
        git(tmp,'clone','--quiet',str(repo.config),str(remote))
        target=git(repo.config,'rev-parse','HEAD')
        real_run=subprocess.run
        before=real_run(['git','-C',str(repo.config),'bundle','create','-',target+'..'+target],capture_output=True)
        check(before.returncode==128 and len(before.stdout)==17,'same-head control did not reproduce the supplied empty bundle')
        broken=tmp/'empty.bundle'
        broken.write_bytes(before.stdout)
        fetched=real_run(['git','-C',str(remote),'fetch',str(broken),'HEAD:refs/land/suite'],capture_output=True)
        check(fetched.returncode==128,'the empty-bundle control unexpectedly fetched HEAD')
        shim=tmp/'fixture-ssh'
        shim.write_text('#!'+sys.executable+'\nimport os,sys\n'
                        'os.execvpe("/bin/bash",["bash","-c",sys.argv[-1]],dict(os.environ,HOME=os.environ["FIXTURE_REMOTE_HOME"]))\n')
        shim.chmod(0o755)
        bundles=[]
        fail_bundle={'yes':False}
        def tracked(command,*args,**kwargs):
            if command[:5]==['git','-C',str(repo.config),'bundle','create']:
                bundles.append(command)
                if fail_bundle['yes']:
                    return subprocess.CompletedProcess(command,128,b'# v2 git bundle\n',b'fixture preparation failure')
            return real_run(command,*args,**kwargs)
        notes=[]
        with patch.dict(os.environ,FIXTURE_REMOTE_HOME=str(remote_home),STUB_SUITE_CALLS=str(tmp/'calls'),STUB_SUITE_PASS_ROWS='1',
                         STUB_SUITE_TMP=str(tmp/'temp')), \
                patch.object(machine_allocator,'ssh_argv',return_value=[str(shim)]), \
                patch.object(mod.subprocess,'run',side_effect=tracked),patch.object(mod,'note',side_effect=notes.append), \
                patch.object(mod,'suite_host',return_value='fixture'),patch.object(mod,'host_gaps',return_value=[]), \
                patch.object(mod,'local_suite',side_effect=AssertionError('unexpected local full suite')):
            result=mod._suite_under_lock(str(repo.config),['--only','stub-criterion'],30)
            check(result.returncode==0 and not bundles,'same-head suite bundled or fell back instead of running remotely')
            check(any('reuse existing head, no transfer' in n for n in notes),'same-head path was not logged')
            check(calls_of(tmp/'calls')==['--only stub-criterion'],'same-head remote did not actually run the suite')
            left=Path((tmp/'temp').read_text().split()[-1])
            check(str(left).startswith('/var/tmp/suite.'),'the remote suite writes to the memory-backed /tmp: '+str(left))
            check(not left.parent.exists(),'the remote suite left its temporary files behind')
            # A remote may be ahead of this head and still already contain its object.
            git(remote,'switch','-q','-c','future')
            (remote/'future.txt').write_text('future')
            git(remote,'add','future.txt')
            git(remote,'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','fixture future')
            ahead=git(remote,'rev-parse','HEAD')
            result=mod._suite_under_lock(str(repo.config),[],30)
            check(result.returncode==0 and not bundles,'an already-present non-HEAD object was transferred')
            check(git(remote,'rev-parse','HEAD')==ahead,'remote reuse changed the live checkout head')
            # A genuinely missing source commit still transfers and runs at the pinned head.
            (repo.config/'new.txt').write_text('new')
            git(repo.config,'add','new.txt')
            git(repo.config,'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','fixture new')
            result=mod._suite_under_lock(str(repo.config),[],30)
            check(result.returncode==0 and len(bundles)==1,'missing objects did not use the checked bundle path')
            check(any('transfer bundle' in n for n in notes),'bundle transfer path was not logged')
            check(git(remote,'rev-parse','HEAD')==ahead,'bundle suite changed the remote checkout head')
            check(len(git(remote,'worktree','list','--porcelain').split('worktree '))-1==1,
                  'remote suite left an owned worktree behind')
            (repo.config/'later.txt').write_text('later')
            git(repo.config,'add','later.txt')
            git(repo.config,'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','fixture later')
            fail_bundle['yes']=True
            result=mod._suite_under_lock(str(repo.config),[],30)
            check(result.returncode!=0 and getattr(result,'preparation_failure',False),
                  'a source bundle failure silently became a local full-suite fallback')
        # Actual SSH unavailability retains the explicit, logged local fallback.
        with patch.object(mod,'suite_host',return_value='fixture'),patch.object(mod,'host_gaps',return_value=[]), \
                patch.object(mod,'remote_suite',return_value=None),patch.object(mod,'note',side_effect=notes.append), \
                patch.object(mod,'local_suite',return_value=subprocess.CompletedProcess([],0,'PASS  local\n','')) as local:
            mod._suite_under_lock(str(repo.config),[],30)
        check(local.call_count==1 and any('local fallback' in n for n in notes),'real remote failure lost its logged fallback')


def test_the_post_merge_run_starts_from_the_main_checkout():
    """The detached run outlives the lander, whose worktree is removed after the landing: it runs from the
    main checkout, so it still finds the repo (2026-12-02: three runs started from removed worktrees crashed
    on `cannot change to`, with no verdict and no revert)."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("lander", "y.txt")
        seen = []
        class Shim:  # the real subprocess module, except the detached launch is recorded
            def __getattr__(self, name):
                return getattr(subprocess, name)

            def Popen(self, cmd, **kw):
                seen.append((cmd, kw))

        real = mod.subprocess
        mod.subprocess = Shim()
        try:
            with patch.dict(os.environ, repo.env(AGENT_LAND_POST_MERGE="async"), clear=True):
                mod.start_post_merge(str(wt), "origin", "a" * 40, "b" * 40)
        finally:
            mod.subprocess = real
        main = os.path.realpath(repo.config)
        check(len(seen) == 1, f"post-merge root: expected one detached run, got {seen}")
        cmd, kw = seen[0]
        root = cmd[cmd.index("--root") + 1]
        check(os.path.realpath(root) == main and os.path.realpath(kw.get("cwd") or "") == main,
              f"post-merge root: ran from {root} (cwd {kw.get('cwd')}), not the main checkout {main}")


def test_a_green_landing_starts_the_restarts_and_never_waits_or_fails_for_them():
    """Only after the full check passed, only from the real config repository, detached; an error in it is a line."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        home = Path(tmp) / "login"
        home.mkdir()
        (home / ".agents").symlink_to(repo.config)
        for name, verdict, here, breaks, started in (("green", 0, True, False, 1), ("red", 1, True, False, 0), ("no verdict", 75, True, False, 0),
                                                     ("another repository", 0, False, False, 0), ("it cannot start", 0, True, True, 1)):
            seen = []

            class Shim:
                def __getattr__(self, attr):
                    return getattr(subprocess, attr)

                def Popen(self, cmd, **kw):
                    seen.append((cmd, kw))
                    if breaks:
                        raise OSError("no more processes")
            env = repo.env(HOME=str(home if here else tmp))
            with patch.dict(os.environ, env, clear=True), patch.object(mod, "subprocess", Shim()), patch.object(mod, "verify_landings", return_value=verdict):
                code = mod.post_merge(str(repo.config), "origin", "a" * 40, "b" * 40, 5)
                (Path(mod.common_dir(str(repo.config))) / "agent-config-postmerge-pending.json").write_text(
                    json.dumps({"pending": [{"sha": "c" * 40, "before": "b" * 40}, {"sha": "d" * 40, "before": "c" * 40}]}))
                pending = mod.post_merge_pending(str(repo.config), "origin", 5, from_marshal=True)
            check((code, pending) == (verdict, verdict), f"restarts, {name}: the landing's own result changed: {code}, {pending}")
            check(len(seen) == 2 * started, f"restarts, {name}: started {len(seen)} times")
            for (cmd, kw), last in zip(seen, ("a" * 40, "d" * 40)):
                check(cmd[2:] == ["after-landing", "--before", "b" * 40, "--head", last] and kw.get("start_new_session"),
                      f"restarts, {name}: {cmd[2:]} {kw}")


def test_a_post_merge_failure_that_passes_its_rerun_is_kept():
    """A named failure gets one rerun of only the failed criteria; a pass there keeps the landing (2026-12-03:
    three landings were reverted on a capacity probe that fails only under memory thrash)."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("flaky-main", "w.txt")
        calls = Path(tmp) / "calls"
        r = repo.run(wt, "--reviewed", repo.digest(wt), STUB_SUITE_CALLS=str(calls), AGENT_LAND_PRELAND="",
                     AGENT_LAND_POST_MERGE="sync", STUB_SUITE_EXITS="0,1,0", STUB_SUITE_PASS_ROWS="1")
        landed = git(wt, "rev-parse", "HEAD")
        out = r.stdout + r.stderr
        ran = calls_of(calls)
        check(ran[-1:] == ["--only stub-criterion"] and len(ran) == 3, f"rerun: expected only the named criterion, got {ran}")
        check(repo.origin_main() == landed, f"rerun: a failure that passed its rerun was reverted: {out!r}")
        check("rerunning those once" in out and "post-merge suite passed" in out, f"rerun: no report: {out!r}")


def test_a_post_merge_exit_naming_no_criterion_is_never_reverted():
    """A suite that ends non-zero without naming a failing criterion (a crash, a kill, an empty selection) says
    nothing about the landing: report it unknown with the output, keep main as landed (2026-12-02: three
    landings, one a reference-only edit, were reverted on such exits)."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("crashes-suite", "x.txt")
        r = repo.run(wt, "--reviewed", repo.digest(wt), STUB_SUITE_CALLS=str(Path(tmp) / "calls"),
                     AGENT_LAND_PRELAND="", AGENT_LAND_POST_MERGE="sync", STUB_SUITE_EXITS="0,1",
                     STUB_SUITE_SILENT="1")
        landed = git(wt, "rev-parse", "HEAD")
        out = r.stdout + r.stderr
        check(repo.origin_main() == landed, f"no-criterion: main moved off the landing: {out!r}")
        check("auto-revert" not in git(repo.origin, "log", "-1", "--format=%s", "main"), "no-criterion: reverted")
        check("no failing criterion; not reverted" in out, f"no-criterion: no report: {out!r}")
        common = Path(git(repo.config, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        rows = [json.loads(x) for x in (common / "agent-config-postmerge.jsonl").read_text().splitlines()]
        check(rows and rows[-1]["result"] == "unknown" and rows[-1]["exit"] == 1, f"no-criterion: row {rows}")


def test_post_merge_checks_pass_with_a_marshal_parent():
    """Fixture landers are independent of the marshal running this suite; explicit opt-ins still work."""
    with patch.dict(os.environ, AGENT_LAND_BY_MARSHAL="1"):
        for test in (test_a_post_merge_failure_reverts_the_landing_and_reports,
                     test_a_post_merge_exit_naming_no_criterion_is_never_reverted,
                     test_a_post_merge_failure_that_passes_its_rerun_is_kept,
                     test_the_post_merge_run_starts_from_the_main_checkout,
                     test_three_landings_start_one_post_merge_not_three):
            try:
                test()
            except Exception as e:
                FAILS.append(f"marshal parent: {test.__name__} crashed: {e!r}")
        check(os.environ.get("AGENT_LAND_BY_MARSHAL") == "1", "fixture changed the marshal parent's flag")


def _land_three(repo, tmp, calls, names, files, **env):
    """Land one worktree per name through the marshal's path (AGENT_LAND_BY_MARSHAL=1): each records a pending
    post-merge and starts none. Returns the landed shas."""
    shas = []
    for name, filename in zip(names, files):
        wt = repo.worktree(name, filename)
        r = repo.run(wt, "--reviewed", repo.digest(wt), STUB_SUITE_CALLS=str(calls), AGENT_LAND_PRELAND="",
                     AGENT_LAND_POST_MERGE="async", AGENT_LAND_BY_MARSHAL="1", **env)
        check(r.returncode == 0, f"coalesce: {name} did not land: {r.stderr!r}")
        shas.append(git(wt, "rev-parse", "HEAD"))
    return shas


def _rows(repo):
    common = Path(git(repo.config, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    path = common / "agent-config-postmerge.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_three_landings_start_one_post_merge_not_three():
    """Coalesced post-merge: under the marshal each landing records its sha as pending and starts no full suite;
    one --post-merge-pending run covers all three on the newest sha and clears them (2026-12-12: each of 24
    landings waited 14.1 min on average for the previous landing's own full suite). A run the marshal did not
    start leaves the pending landings to it while it runs with entries queued."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        calls = Path(tmp) / "calls"
        shas = _land_three(repo, tmp, calls, ("one", "two", "three"), ("one.txt", "two.txt", "three.txt"))
        ran = calls_of(calls)
        check(len(ran) == 3 and all(c.startswith("--affected") for c in ran),
              f"coalesce: a landing under the marshal ran more than its affected criteria: {ran}")
        check([p["sha"] for p in mod.read_pending(str(repo.config))] == shas,
              f"coalesce: pending is not the three landings in order: {mod.read_pending(str(repo.config))}")
        common = Path(git(repo.config, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        import fcntl
        marshal = os.open(common / "agent-config-marshal.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(marshal, fcntl.LOCK_EX)
        (common / "agent-config-land-queue").mkdir()
        entry = common / "agent-config-land-queue" / "config-update__later.json"
        entry.write_text(json.dumps({"branch": "config-update/later", "head": "c" * 40, "finished_at": 0,
                                     "enqueued_at": 0, "attempts": 0}))
        try:
            held = repo.run(repo.config, "--post-merge-pending", STUB_SUITE_CALLS=str(calls))
        finally:
            os.close(marshal)
            entry.unlink()
        check(len(calls_of(calls)) == 3 and len(mod.read_pending(str(repo.config))) == 3
              and "the marshal runs one post-merge" in held.stdout,
              f"coalesce: a direct run did not leave the pending landings to the running marshal: {held.stdout!r}")
        r = repo.run(repo.config, "--post-merge-pending", "--from-marshal", STUB_SUITE_CALLS=str(calls))
        ran = calls_of(calls)
        check(r.returncode == 0 and ran[3:] == [""], f"coalesce: expected exactly one full suite, got {ran[3:]} {r.stderr!r}")
        check(mod.read_pending(str(repo.config)) == [], "coalesce: the covered landings are still pending")
        rows = _rows(repo)
        check(rows and rows[-1]["result"] == "pass" and rows[-1]["sha"] == shas[-1] and rows[-1]["range"] == shas,
              f"coalesce: no pass row covering all three on the newest sha: {rows}")
        check(repo.origin_main() == shas[-1], "coalesce: a passing run moved main")


def test_a_failing_range_reverts_only_the_landing_that_first_fails():
    """A full-suite failure on a coalesced range runs only the failing criteria on the range's base and at each
    landing, oldest first, confirms each failure once, and reverts only the landing that first fails."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        calls = Path(tmp) / "calls"
        shas = _land_three(repo, tmp, calls, ("one", "two", "three"), ("one.txt", "breaks.txt", "three.txt"),
                           STUB_SUITE_FAIL_IF_FILE="breaks.txt")
        r = repo.run(repo.config, "--post-merge-pending", "--from-marshal", STUB_SUITE_CALLS=str(calls),
                     STUB_SUITE_FAIL_IF_FILE="breaks.txt")
        out = r.stdout + r.stderr
        ran = calls_of(calls)[3:]
        check(ran == [""] + ["--only stub-criterion"] * 5,
              f"attribute: expected full, rerun, base, landing one, landing two twice; got {ran}")
        files = git(repo.origin, "ls-tree", "--name-only", "main").split()
        check("breaks.txt" not in files and "one.txt" in files and "three.txt" in files,
              f"attribute: main should keep one and three and lose only the breaking landing: {files}")
        check(f"auto-revert {shas[1][:12]}" in git(repo.origin, "log", "-1", "--format=%s", "main"),
              f"attribute: the tip is not the revert of the second landing: {out!r}")
        rows = _rows(repo)
        check(len(rows) == 1 and rows[0]["result"] == "fail" and rows[0]["sha"] == shas[1] and rows[0]["revert"]
              and rows[0]["range"] == shas, f"attribute: report row wrong: {rows}")
        check(mod.read_pending(str(repo.config)) == [], "attribute: the range is still pending")


def test_a_criterion_red_before_the_range_reverts_nothing():
    """A failing criterion that already fails on the range's base was not broken by any landing in it: report it,
    revert nothing (2026-12-12: nine landings were reverted one after another for one criterion that was red
    before all of them, until its test was made hermetic)."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        (repo.config / "breaks.txt").write_text("red before\n")
        git(repo.config, "add", "breaks.txt")
        git(repo.config, "commit", "-q", "-m", "chore: red main", "-m", FIXTURE_BODY)
        git(repo.config, "push", "-q", "origin", "main")
        calls = Path(tmp) / "calls"
        shas = _land_three(repo, tmp, calls, ("one", "two"), ("one.txt", "two.txt"))
        r = repo.run(repo.config, "--post-merge-pending", "--from-marshal", STUB_SUITE_CALLS=str(calls),
                     STUB_SUITE_FAIL_IF_FILE="breaks.txt")
        out = r.stdout + r.stderr
        check(repo.origin_main() == shas[-1], f"red-before: main moved off the landings: {out!r}")
        rows = _rows(repo)
        check(len(rows) == 1 and rows[0]["result"] == "red-before" and rows[0]["failing"] == ["stub-criterion"],
              f"red-before: expected one red-before row: {rows}")
        check("already fails on main before these landings" in out, f"red-before: no report: {out!r}")


def test_timeout_ends_non_zero_and_names_holder():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("gamma", "c.txt")
        digest, before = repo.digest(wt), repo.origin_main()
        holder = repo.hold(30)
        try:
            started = time.monotonic()
            result = repo.run(wt, "--reviewed", digest, "--lock-wait", "1.5")
            elapsed = time.monotonic() - started
        finally:
            holder.kill()
            holder.wait()
        check(result.returncode == mod.EXIT_LOCK_TIMEOUT,
              f"timeout: expected exit {mod.EXIT_LOCK_TIMEOUT}, got {result.returncode}: {result.stderr}")
        check(f"held by pid {holder.pid} (config-update/holder at /held/root)" in result.stderr
              and "TIMEOUT" in result.stderr, f"timeout: the message did not name the holder: {result.stderr!r}")
        check(f"waiting for the landing lock held by pid {holder.pid}" in result.stderr,
              f"timeout: no waiting line while queued: {result.stderr!r}")
        check(1.4 <= elapsed < 15, f"timeout: the bounded wait took {elapsed:.1f} s for a 1.5 s bound")
        check(repo.origin_main() == before, "timeout: a lander that never held the lock pushed")


def test_killed_holder_releases_the_lock():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("delta", "d.txt")
        digest = repo.digest(wt)
        holder = repo.hold(300)
        os.kill(holder.pid, signal.SIGKILL)
        holder.wait()
        started = time.monotonic()
        result = repo.run(wt, "--reviewed", digest, "--lock-wait", "30")
        elapsed = time.monotonic() - started
        check(result.returncode == 0, f"killed holder: the next lander failed: {result.stderr}")
        check("waiting for the landing lock" not in result.stderr,
              f"killed holder: the lock outlived its dead holder: {result.stderr!r}")
        check(elapsed < 15, f"killed holder: landing took {elapsed:.1f} s after the holder died")
        check(repo.origin_main() == git(wt, "rev-parse", "HEAD"), "killed holder: the head did not land")


def test_main_change_to_the_reviewed_lines_needs_a_new_review():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        a, b = repo.worktree("epsilon", "same.txt"), repo.worktree("zeta", "other.txt")
        (b / "same.txt").write_text("main side\n")
        git(b, "add", "same.txt")
        git(b, "commit", "-q", "-m", "fix(zeta): touch the same file", "-m", FIXTURE_BODY)
        check(repo.run(b, "--reviewed", repo.digest(b)).returncode == 0, "overlap: setup landing failed")
        digest, before = repo.digest(a), repo.origin_main()
        result = repo.run(a, "--reviewed", digest)
        check(result.returncode == 1 and "conflicts" in result.stderr,
              f"overlap: a conflicting main did not stop the landing: {result.stderr!r}")
        check(git(a, "status", "--porcelain") == "", "overlap: the aborted merge left the tree dirty")
        check(repo.origin_main() == before, "overlap: a conflicting head was pushed")


def test_main_change_elsewhere_in_a_touched_file_keeps_the_review():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        seed = repo.worktree("eta", "shared.txt")
        (seed / "shared.txt").write_text("".join(f"line {i}\n" for i in range(40)))
        git(seed, "commit", "-q", "-am", "fix(eta): seed shared lines", "-m", FIXTURE_BODY)
        check(repo.run(seed, "--reviewed", repo.digest(seed)).returncode == 0, "elsewhere: seed landing failed")
        mine, theirs = repo.worktree("theta", "t.txt"), repo.worktree("iota", "i.txt")
        for wt, index, text in ((mine, 2, "mine"), (theirs, 35, "theirs")):
            lines = (wt / "shared.txt").read_text().splitlines(keepends=True)
            lines[index] = f"{text}\n"
            (wt / "shared.txt").write_text("".join(lines))
            git(wt, "commit", "-q", "-am", f"fix({text}): edit one shared line", "-m", FIXTURE_BODY)
        digest = repo.digest(mine)
        check(repo.run(theirs, "--reviewed", repo.digest(theirs)).returncode == 0, "elsewhere: setup landing failed")
        result = repo.run(mine, "--reviewed", digest)
        check(result.returncode == 0, f"elsewhere: a main edit far from the reviewed lines forced a new review: "
                                      f"{result.stderr!r}")
        check(repo.origin_main() == git(mine, "rev-parse", "HEAD"), "elsewhere: the merged head did not land")
        (mine / "shared.txt").write_text((mine / "shared.txt").read_text().replace("line 5\n", "edited\n"))
        git(mine, "commit", "-q", "-am", "fix(theta): edit after review", "-m", FIXTURE_BODY)
        late = repo.run(mine, "--reviewed", digest)
        check(late.returncode == 1 and "does not match" in late.stderr,
              f"elsewhere: an edit after the review kept the old hash: {late.stderr!r}")


def test_two_branches_editing_one_file_both_survive_and_a_clash_stops():
    """The second lander's merge keeps the first lander's lines; a clash exits non-zero and pushes nothing."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        seed = repo.worktree("sigma", "doc.md")
        (seed / "doc.md").write_text("# Rules\n" + "".join(f"rule {i}\n" for i in range(30)) + "# End\n")
        git(seed, "commit", "-q", "-am", "fix(sigma): seed a shared doc", "-m", FIXTURE_BODY)
        check(repo.run(seed, "--reviewed", repo.digest(seed)).returncode == 0, "survive: seed landing failed")
        first, second = repo.worktree("tau", "t.txt"), repo.worktree("upsilon", "u.txt")
        for wt, line, text in ((first, 3, "FIRST LANDER LINE"), (second, 20, "SECOND LANDER LINE")):
            lines = (wt / "doc.md").read_text().splitlines(keepends=True)
            lines.insert(line, text + "\n")
            (wt / "doc.md").write_text("".join(lines))
            git(wt, "commit", "-q", "-am", f"fix({text.split()[0].lower()}): add a rule", "-m", FIXTURE_BODY)
        check(repo.run(first, "--reviewed", repo.digest(first)).returncode == 0, "survive: first landing failed")
        landed = repo.run(second, "--reviewed", repo.digest(second))
        check(landed.returncode == 0, f"survive: the second landing failed: {landed.stderr!r}")
        final = git(repo.origin, "show", "main:doc.md")
        check("FIRST LANDER LINE" in final and "SECOND LANDER LINE" in final,
              "survive: the second landing dropped one lander's lines")
        clash_a, clash_b = repo.worktree("phi", "p.txt"), repo.worktree("chi", "c.txt")
        for wt, text in ((clash_a, "phi wording"), (clash_b, "chi wording")):
            lines = (wt / "doc.md").read_text().splitlines(keepends=True)
            lines[10] = text + "\n"
            (wt / "doc.md").write_text("".join(lines))
            git(wt, "commit", "-q", "-am", f"fix({text.split()[0]}): reword rule 9", "-m", FIXTURE_BODY)
        check(repo.run(clash_a, "--reviewed", repo.digest(clash_a)).returncode == 0, "clash: first landing failed")
        before = repo.origin_main()
        result = repo.run(clash_b, "--reviewed", repo.digest(clash_b))
        check(result.returncode != 0 and "conflicts" in result.stderr, f"clash: a same-line clash did not stop: {result.stderr!r}")
        check(repo.origin_main() == before and "phi wording" in git(repo.origin, "show", "main:doc.md"),
              "clash: a clash pushed or overwrote the first lander's line")


def calls_of(path):
    return path.read_text().splitlines() if path.exists() else []


def test_a_land_check_defers_its_suite_while_a_priority_is_held():
    """Simon's priority is front of the line: with a live grant the land check starts no suite on this machine,
    posts one status line naming the priority, and exits 75 after its wait; once the grant clears it lands."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("prio", "q.txt")
        digest = repo.digest(wt)
        capacity = Path(repo.env()["AGENT_LAND_CAPACITY_ROOT"])
        lc = [sys.executable, str(HERE / "local-capacity.py"), "--root", str(capacity)]
        env = repo.env()
        subprocess.run([*lc, "prioritize", "--owner", "914113e1", "--minutes", "30", "--workspace", "/"],
                       env=env, check=True, capture_output=True, text=True)
        calls = Path(tmp) / "calls"
        before = repo.origin_main()
        held = repo.run(wt, "--reviewed", digest, STUB_SUITE_CALLS=str(calls), AGENT_LAND_YIELD_MAX_MIN="0")
        check(held.returncode == mod.EXIT_LOCK_TIMEOUT and not calls.exists(),
              f"priority: a suite started or the exit was not 75: {held.returncode} {held.stderr!r}")
        check(held.stderr.count("waits as background work: Simon's priority 914113e1") == 1
              and "DEFERRED" in held.stderr, f"priority: no single status line naming the priority: {held.stderr!r}")
        check(repo.origin_main() == before, "priority: a deferred landing still pushed")
        subprocess.run([*lc, "prioritize", "--owner", "914113e1", "--clear"], env=env, check=True,
                       capture_output=True, text=True)
        landed = repo.run(wt, "--reviewed", digest, STUB_SUITE_CALLS=str(calls), AGENT_LAND_YIELD_MAX_MIN="0")
        check(landed.returncode == 0 and calls.exists() and repo.origin_main() != before,
              f"priority: the landing did not run once the grant cleared: {landed.stderr!r}")


def test_a_landing_without_a_kpi_line_is_refused():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("omega", "o.txt")
        git(wt, "commit", "-q", "--amend", "-m", "fix(omega): add o.txt")  # no KPI: line
        before = repo.origin_main()
        result = repo.run(wt, "--reviewed", repo.digest(wt))
        check(result.returncode != 0 and "KPI:" in result.stderr,
              f"kpi: a landing with no KPI line was not refused: {result.stderr!r}")
        check(repo.origin_main() == before, "kpi: a refused landing still pushed")


def test_a_landing_without_evidence_or_practice_is_refused():
    """Local records and the online check are not skippable: the land check refuses a body missing either."""
    cases = [("KPI: speed =, quality = (fixture)", "Evidence:"),
             ("KPI: speed =, quality = (fixture)\n\nEvidence:\n- occurrences: 3 typed 2026-12-01\n"
              "- prior fix 06cc1b2e7faa 2026-12-04: RECURRED\n- root cause: a -> b -> c", "Practice:"),
             ("KPI: q\n\nEvidence:\n- root cause: guessed\n\nPractice: n/a: local preference", "Evidence:")]
    for body, want in cases:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(tmp)
            wt = repo.worktree("omega", "o.txt")
            git(wt, "commit", "-q", "--amend", "-m", "fix(omega): add o.txt", "-m", body)
            before = repo.origin_main()
            result = repo.run(wt, "--reviewed", repo.digest(wt))
            check(result.returncode != 0 and want in result.stderr,
                  f"evidence: a body missing {want} was not refused: {result.stderr!r}")
            check(repo.origin_main() == before, "evidence: a refused landing still pushed")
    good = ("KPI: q\n\nEvidence:\n- occurrences: 3 typed, 2026-11-20 to 2026-12-09\n"
            "- prior fix 06cc1b2e7faa 2026-12-04: RECURRED 6x\n- root cause: a -> b -> c\n\n"
            "Practice: https://sre.google/sre-book/postmortem-culture/")
    check(mod.evidence_missing(good) == "", f"evidence: a complete body was refused: {mod.evidence_missing(good)}")
    dated_no_sha = "Evidence:\n- occurrences: 2 typed 2026-12-01\n\nPractice: n/a: local"
    check("Evidence:" in mod.evidence_missing(dated_no_sha), "evidence: a block with no prior-fix SHA or none found passed")


def test_a_code_landing_without_a_reuse_table_is_refused():
    """A landing that changes bin/ or hooks/ code needs a Reuse: candidate table; docs-only and test-only landings
    do not (skills/sk/skills/agent-config-update § Search for reuse first)."""
    check(mod.reuse_missing("KPI: q", {"rules/x.md", "bin/x.test.py"}) == "", "reuse: a docs/test-only landing was asked for a table")
    check("Reuse:" in mod.reuse_missing("KPI: q", {"bin/obligations.py"}), "reuse: a bin/ code landing with no table passed")
    good = ("Reuse: deferred follow-up\n| Component | Upstream | Adoption | Source | Verdict |\n|---|---|---|---|---|\n"
            "| Trigger | Beads | 29.7k stars | https://github.com/gastownhall/beads | decide replaces the tracker |\n"
            "| Trigger | nothing upstream does a session-local PR wait | n/a | https://docs.temporal.io/ | custom |\n")
    check(mod.reuse_missing(good, {"hooks/x.py"}) == "", f"reuse: a valid table was refused: {mod.reuse_missing(good, {'hooks/x.py'})}")
    check(mod.reuse_decisions(good) and "Beads" in mod.reuse_decisions(good)[0], "reuse: a decide row was not surfaced")
    bad_second = good + "\nfix(b): c\n\nReuse: other\n| Component | Upstream | Adoption | Source | Verdict |\n|---|---|---|---|---|\n| X | nothing upstream does X | n/a | https://a.b | custom |\n"
    check("no candidate searched" in mod.reuse_missing(bad_second, {"hooks/x.py"}), "reuse: only the first block in the range was checked")
    problems = mod.receipt_problems("KPI: q", HERE.parent, {"bin/obligations.py"})
    check(any("Reuse:" in p for p in problems), "reuse: --diff preflight did not name the missing table")
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("rho", "bin/rho.py")
        body = git(wt, "log", "-1", "--format=%b")
        git(wt, "commit", "-q", "--amend", "-m", "fix(rho): add bin/rho.py", "-m", body)
        before = repo.origin_main()
        result = repo.run(wt, "--reviewed", repo.digest(wt))
        check(result.returncode != 0 and "Reuse:" in result.stderr,
              f"reuse: a bin/ code landing without a Reuse table was not refused: {result.stderr[-600:]!r}")
        check(repo.origin_main() == before, "reuse: a refused landing still pushed")


def glossary(*rows):
    return json.dumps({"terms": [dict(dict(means="m", source="https://example.invalid/term", names=[]), **row) for row in rows]})


def test_a_landing_that_adds_a_part_needs_a_glossary_row():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        before = repo.origin_main()
        wt = repo.worktree("unnamed", "references/dust-cart.md")
        result = repo.run(wt, "--reviewed", repo.digest(wt))
        check(result.returncode != 0 and "no glossary row for the new name(s) dust-cart" in result.stderr,
              f"glossary: a new part with no row was not refused: {result.stderr[-600:]!r}")
        check(repo.origin_main() == before, "glossary: a refused landing still pushed")
        (wt / "contracts").mkdir(exist_ok=True)
        (wt / "contracts" / "glossary.json").write_text(glossary(dict(term="garbage collector", names=["dust-cart"])))
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "chore: name it", "-m", FIXTURE_BODY)
        result = repo.run(wt, "--reviewed", repo.digest(wt))
        check(result.returncode == 0, f"glossary: a new part with its row did not land: {result.stderr[-600:]!r}")
        check(repo.origin_main() == git(wt, "rev-parse", "HEAD"), "glossary: the named part did not land")
        # A change to a part that is already there adds no name: no row is asked for, even with no glossary at all.
        later = repo.worktree("edit-only", "notes.txt")
        with (later / "references" / "dust-cart.md").open("a") as page:
            page.write("\nOne more line.\n")
        (later / "contracts" / "glossary.json").unlink()
        git(later, "commit", "-q", "-a", "-m", "chore: drop the list", "-m", FIXTURE_BODY)
        result = repo.run(later, "--reviewed", repo.digest(later))
        check(result.returncode == 0, f"glossary: a landing that adds no part was refused: {result.stderr[-600:]!r}")


def test_every_kind_of_new_name_is_judged_and_only_new_ones():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        root = str(repo.config)

        def commit(files):
            for name, text in files.items():
                path = repo.config / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", "chore: fixture")
            return git(root, "rev-parse", "HEAD")

        roles = lambda *names: json.dumps({"roles": [{"role": n} for n in names]})
        base = commit({"bin/old_part.py": "1\n", "contracts/agent_roles.json": roles("worker")})
        no_part = commit({"bin/old_part.py": "2\n", "bin/old_part.test.py": "", "bin/other_part.test.py": "",
                          "bin/page.html": "", "bin/data.json": "{}", "hooks/old_part.sh": "",
                          "references/nested/notes.md": "", "skills/sk/skills/old/references/more.md": ""})
        check(mod.glossary_missing(root, base, no_part) == "",
              f"glossary: a change with no new part was judged: {mod.glossary_missing(root, base, no_part)}")
        added = {"bin/dust-cart.py": "", "bin/port_map": "", "hooks/door-guard.sh": "", "references/street-map.md": "",
                 "skills/sk/skills/bin-day/SKILL.md": "", "contracts/agent_roles.json": roles("worker", "binman")}
        bare = commit(added)
        said = mod.glossary_missing(root, no_part, bare)
        check("new name(s) bin-day, binman, door-guard, dust-cart, port_map, street-map:" in said,
              f"glossary: the new names were not all named: {said}")
        rows = [dict(term="bin day", names=["binman", "port_map", "street-map"]), dict(term="guard", names=["door-guard"]),
                dict(term="garbage collector", names=["dust-cart"])]
        full = commit({"contracts/glossary.json": glossary(*rows)})
        check(mod.glossary_missing(root, no_part, full) == "",
              f"glossary: listed names and a term's own name were refused: {mod.glossary_missing(root, no_part, full)}")
        unsourced = commit({"contracts/glossary.json": glossary(*rows[:2], dict(rows[2], source=""))})
        check("new name(s) dust-cart:" in mod.glossary_missing(root, no_part, unsourced),
              "glossary: a row with no source covered a name")
        searched = commit({"contracts/glossary.json": glossary(*rows[:2], dict(rows[2], source="none found: fixture"))})
        check(mod.glossary_missing(root, no_part, searched) == "", "glossary: a recorded empty search did not count")
        broken = commit({"contracts/glossary.json": "not json"})
        check("dust-cart" in mod.glossary_missing(root, no_part, broken), "glossary: an unreadable glossary passed")
        check(any("no glossary row" in p for p in mod.receipt_problems(FIXTURE_BODY, root, (), no_part, broken)),
              "glossary: the --diff and --check preview does not name it")


def test_the_shipped_glossary_has_a_term_a_meaning_and_a_source_per_row():
    rows = json.loads((HERE.parent / "contracts" / "glossary.json").read_text())["terms"]
    terms = [row.get("term") for row in rows]
    check(rows and len(set(terms)) == len(terms), f"glossary: empty, or a term twice: {terms}")
    for row in rows:
        check(bool(row.get("term") and row.get("means")) and bool(mod.TERM_SOURCE.match(row.get("source", "")))
              and isinstance(row.get("names"), list), f"glossary: incomplete row {row}")
    names = [name for row in rows for name in row["names"]]
    check(len(set(names)) == len(names), f"glossary: one name under two terms: {names}")


def rule_repo(tmp):
    """A fixture repo whose tree holds this check, with one old rule without words and one with them."""
    repo = Repo(tmp)
    root = repo.config

    def commit(body, files=()):
        for name, text in dict(files).items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git(root, "add", "-A")
        git(root, "commit", "-q", "--allow-empty", "-m", "docs: fixture", "-m", body)
        return git(root, "rev-parse", "HEAD")

    base = commit("seed", {"bin/config-land-check.py": "def rule_words_missing(): pass\n", "rules/a.md": OLD_RULES,
                           "references/b.md": "# B\n\nDO sweep the yard on Friday morning.\n"})
    return repo, str(root), base, commit


OLD_RULES = """# A

## Bins
DO empty the bins on Monday before nine.

## Carts
Simon, 2026-01-02: "please wash the carts every single week"
DO wash the carts every single week.
"""
NEW_RULE = "\n## Lamps\nDO light every lamp at dusk. The lamps are old.\n"
SAID = 'Simon\'s words, 2026-01-03: "light them all when it gets dark"'


def test_a_new_rule_line_needs_his_words_or_a_source():
    """Each case is one landing on the same base: what it writes, what its commit says, and whether it stands."""
    def cases():
        added = {"rules/a.md": OLD_RULES + NEW_RULE}
        yield "a new rule with no origin", added, "Evidence:\n- 2026-01-03: a defect", False
        yield "his dated words", added, SAID, True
        yield "his words under a heading, wrapped", added, "Simon's words, 3 Jan 2026:\n- \"light them all\n  when it gets dark\"", True
        yield "his words after the occasion", added, ("- the owner said on 2026-01-03, after two people had fallen on the stairs of the depot in the early "
                                                      'evening: "light them all when it gets dark"'), True
        yield "a quote in the sentence after his", added, '- 2026-01-03: he asked for light. The log read "lamp seven is out again"', False
        yield "his words with no date", added, 'Simon\'s words: "light them all when it gets dark"', False
        yield "a quote of somebody else", added, '- 2026-01-03: the page says "light them all when it gets dark"', False
        yield "a date and no words", added, "- 2026-01-03: his order: light the lamps", False
        yield "a source", added, "Source: measured defect: two falls in the dark on 2 January", True
        yield "his order as the source", added, "Source: his order of 3 January", False
        yield "his order as the source, with the file", added, "Source: rules/a.md: his order of 3 January", False
        yield "the unfilled source", added, "Source: <research page>", False
        yield "a one-word source", added, "Source: research", False
        yield "a quote inside a Reworded record", added, 'Reworded: rules/a.md | wrong: his order of 2026-01-03 | "light them all at night" -> "light them"', False
        yield "his dated words, with the file", added, SAID.replace("2026-01-03", "2026-01-03, for rules/a.md"), True
        yield "his words beside the rule", {"rules/a.md": OLD_RULES + NEW_RULE + 'Simon, 2026-01-03: "light them all when it gets dark"\n'}, "", True
        yield "his old words beside a new rule", {"rules/a.md": OLD_RULES + "DO light every lamp at dusk.\n"}, "", False
        yield "a changed rule with no words", {"rules/a.md": OLD_RULES.replace("Monday before nine", "Tuesday before nine")}, "", False
        yield "a changed rule with a source", {"rules/a.md": OLD_RULES.replace("Monday before nine", "Tuesday before nine")}, "Source: the depot opens on Tuesday", True
        yield "a changed rule that has his words", {"rules/a.md": OLD_RULES.replace("DO wash the carts every single week.", "DO wash the carts every single week, wheels too.")}, "", True
        yield "a moved rule", {"rules/a.md": OLD_RULES.replace("DO empty the bins on Monday before nine.\n", ""),
                               "references/b.md": "# B\n\nDO sweep the yard on Friday morning.\n**DO empty the bins on\nMonday before nine.**\n"}, "", True
        yield "a text that is no rule", {"rules/a.md": OLD_RULES + "\nA DO line and a DON'T line stand here. Never write DO / DON'T twice.\n"}, "", True
        yield "a rule after its condition", {"rules/a.md": OLD_RULES + "\nOn a dark day, **DO** light every lamp.\n"}, "", False
        yield "a DON'T line", {"rules/a.md": OLD_RULES + "\n- **DON'T leave a lamp lit at noon.**\n"}, "", False
        yield "a rule in a skill", {"skills/sk/skills/lamp/SKILL.md": NEW_RULE}, "", False
        yield "a rule in the goals", {"KPIS.md": NEW_RULE}, "", False
        yield "a rule in a file that is no rule page", {"README.md": NEW_RULE, "docs/x.md": NEW_RULE}, "", True

    with tempfile.TemporaryDirectory() as tmp:
        repo, root, base, commit = rule_repo(tmp)
        for name, files, body, stands in cases():
            git(root, "reset", "-q", "--hard", base)
            head = commit(body, files)
            said = mod.rule_words_missing(root, base, head, reader=lambda quotes: "")
            check((said == []) is stands, f"rule words: {name}: {said}")
        git(root, "reset", "-q", "--hard", base)
        head = commit("", {"rules/a.md": OLD_RULES + NEW_RULE})
        said = " ".join(mod.rule_words_missing(root, base, head))
        check('rules/a.md: the new or changed rule "DO light every lamp at dusk."' in said and "bins" not in said
              and "Simon's words, <date>, for rules/a.md:" in said and "Source: rules/a.md:" in said,
              f"rule words: the refusal does not name the rule and the line to add: {said}")
        with patch("config_text.snapshot", side_effect=ValueError("no archive")):
            check(mod.rule_words_missing(root, base, head) == ["the rule lines are unreadable: no archive"],
                  "rule words: an unreadable range passed or crashed")
        check(any("names no origin" in p for p in mod.receipt_problems(FIXTURE_BODY, root, (), base, head)),
              "rule words: the --diff and --check preview does not name it")


def test_rule_words_are_judged_over_the_whole_landing():
    with tempfile.TemporaryDirectory() as tmp:
        repo, root, base, commit = rule_repo(tmp)
        judge = lambda start=base: mod.rule_words_missing(root, start, "HEAD", reader=lambda quotes: "")
        lamps = {"rules/a.md": OLD_RULES + NEW_RULE}
        commit("", lamps)
        commit("Source: the depot manual, page 4", {"notes.txt": "x"})
        check(judge() != [], "rule words: a later commit's own source covered another commit's rule")
        commit("Source: rules/a.md: the depot manual, page 4")
        check(judge() == [], f"rule words: a later body that names the file did not cover it: {judge()}")
        git(root, "reset", "-q", "--hard", base)
        commit(SAID, lamps)
        commit("", {"rules/a.md": (OLD_RULES + NEW_RULE).replace("at dusk", "at early dusk")})
        check(judge() == [], f"rule words: a touch-up inside the landing lost his words: {judge()}")
        landed = commit("", {"rules/a.md": OLD_RULES + NEW_RULE, "references/b.md": "# B\n"})
        git(root, "commit", "-q", "--allow-empty", "-m", "chore: next")
        commit("", {"references/b.md": "# B\n\nDO sweep the yard on Friday morning.\n"})
        check(judge(landed) != [], "rule words: a rule that stood long ago came back with no origin")
        git(root, "reset", "-q", "--hard", landed)
        git(root, "revert", "--no-edit", landed)
        check(judge(landed) == [], f"rule words: a revert was judged as a new rule: {judge(landed)}")
        git(root, "reset", "-q", "--hard", landed)
        yard = {"references/b.md": "# B\n\nDO sweep the yard on Friday morning.\n"}
        commit(f"prior fix {landed}", yard)
        check(judge(landed) != [], "rule words: naming an old commit is no revert, yet the rule passed")
        git(root, "reset", "-q", "--hard", base)
        unlanded = commit("", lamps)
        (repo.config / "rules" / "a.md").write_text(OLD_RULES + NEW_RULE + "The lamps are tall.\n")
        git(root, "commit", "-q", "-am", "revert: nothing", "-m", f"This reverts commit {unlanded}.")
        check(judge() != [], "rule words: a revert of a commit that never landed covered its new rule")
        # Written before the check existed: the old rule holds, like the KPI line.
        git(root, "reset", "-q", "--hard", base)
        git(root, "rm", "-q", "bin/config-land-check.py")
        commit("", lamps)
        commit("", {"bin/config-land-check.py": "def rule_words_missing(): pass\n"})
        check(judge() == [], f"rule words: a commit from before the check was judged: {judge()}")
        # A side branch merged into the landing keeps its own body as the origin.
        git(root, "checkout", "-q", "-b", "side", base)
        commit("Source: the depot manual, page 4", lamps)
        git(root, "checkout", "-q", "-B", "trunk", base)
        commit("", {"notes.txt": "y"})
        git(root, "merge", "-q", "--no-edit", "side")
        check(judge() == [], f"rule words: a merged unit lost its source: {judge()}")


def test_his_words_in_a_commit_body_hold_no_private_name():
    with tempfile.TemporaryDirectory() as tmp:
        repo, root, base, commit = rule_repo(tmp)
        overlay = Path(tmp) / "identity.json"
        overlay.write_text(json.dumps({"privateNames": ["Moon-Bakery"]}))
        asked = []

        def said(words, answer=""):
            git(root, "reset", "-q", "--hard", base)
            commit(f'Simon\'s words, 2026-01-03: "{words}"', {"rules/a.md": OLD_RULES + NEW_RULE})
            with patch.dict(os.environ, AGENT_IDENTITY_FILE=str(overlay)):
                return mod.rule_words_missing(root, base, "HEAD", reader=lambda quotes: asked.append(quotes) or answer)

        found = said("light the lamps of moon bakery at dusk")
        check(len(found) == 1 and "[private name]" in found[0] and "moon" not in found[0].lower() and not asked,
              f"rule words: a private name passed, was printed, or went to the reader: {found} {asked}")
        check(said("light the lamps of [private name] at dusk") == [] and asked == [["light the lamps of [private name] at dusk"]],
              f"rule words: the generic word was refused or not read: {asked}")
        check(len(said("light the lamps of the baker", "a customer")) == 1, "rule words: a refusal of the second reader passed")


def test_a_quote_of_a_rule_is_no_private_detail():
    with tempfile.TemporaryDirectory() as tmp:
        repo, root, base, commit = rule_repo(tmp)
        overlay = Path(tmp) / "identity.json"
        overlay.write_text(json.dumps({"privateNames": ["Moon-Bakery"]}))
        new = OLD_RULES.replace("before nine", "before ten") + NEW_RULE
        lines = {'the new rule': 'Source: rules/a.md: read 2026-01-03, he wrote no word for "DO light every lamp at dusk"',
                 'the rule before': 'Source: rules/a.md: read 2026-01-03, he wrote "DO empty the bins on Monday before nine."',
                 'another file': 'Source: rules/a.md: read 2026-01-03, he wrote "DO sweep the yard on Friday morning."',
                 'his own words': 'Simon\'s words, 2026-01-03, for rules/a.md: "DO light every lamp at dusk"',
                 'a word more': 'Source: rules/a.md: read 2026-01-03, he wrote "DO light every lamp at dusk for the baker"',
                 'a name': 'Source: rules/a.md: read 2026-01-03, he wrote "DO light every lamp of moon bakery at dusk"'}
        for name, line in lines.items():
            git(root, "reset", "-q", "--hard", base)
            commit(line, {"rules/a.md": new.replace("every lamp at dusk", "every lamp of moon bakery at dusk") if name == 'a name' else new})
            asked = []
            with patch.dict(os.environ, AGENT_IDENTITY_FILE=str(overlay)):
                found = mod.rule_words_missing(root, base, "HEAD", reader=lambda quotes: asked.extend(quotes) or "a private detail")
            if name.startswith('the '):
                check(not found and not asked, f"rule quote, {name}: {found} {asked}")
            elif name == 'a name':
                check(len(found) == 1 and "known private name" in found[0] and not asked, f"rule quote, {name}: {found} {asked}")
            else:
                check(len(asked) == 1 and len(found) == 1, f"rule quote, {name}: it was not read: {found} {asked}")


def test_a_landing_with_a_wordless_rule_is_refused():
    with tempfile.TemporaryDirectory() as tmp:
        repo, root, base, commit = rule_repo(tmp)
        git(root, "push", "-q", "origin", "main")
        wt = repo.worktree("lamps", "notes.txt")
        (wt / "rules" / "a.md").write_text(OLD_RULES + NEW_RULE)
        git(wt, "commit", "-q", "-am", "docs: lamps", "-m", FIXTURE_BODY)
        result = repo.run(wt, "--reviewed", repo.digest(wt))
        check(result.returncode != 0 and "names no origin" in result.stderr and repo.origin_main() == base,
              f"rule words: the landing was not refused: {result.stderr[-600:]!r}")
        git(wt, "commit", "-q", "--allow-empty", "-m", "docs: origin", "-m", "Source: rules/a.md: the depot manual, page 4")
        result = repo.run(wt, "--reviewed", repo.digest(wt))
        check(result.returncode == 0 and repo.origin_main() == git(wt, "rev-parse", "HEAD"),
              f"rule words: the landing with its source did not land: {result.stderr[-600:]!r}")


def test_a_non_home_machine_refuses_to_land():
    """Config has one writer: on any machine whose host is not configHomeHost the landing stops before the lock,
    and origin/main does not move; --diff still works there (it only reads)."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("remote", "r.txt")
        away = Path(tmp) / "identity-remote.json"
        away.write_text(json.dumps({"configHomeHost": "the-home-mac"}))
        before = repo.origin_main()
        digest = repo.digest(wt)
        result = repo.run(wt, "--reviewed", digest, AGENT_IDENTITY_FILE=str(away))
        check(result.returncode != 0 and "config lands only on the home machine" in result.stderr,
              f"home: a non-home machine was not refused: {result.stderr!r}")
        check(repo.origin_main() == before, "home: a refused remote landing still pushed")


def test_a_recorded_pass_on_the_same_tree_is_reused():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("kappa", "k.txt")
        calls = Path(tmp) / "calls"
        mod.record_suite_pass(str(wt), git(wt, "rev-parse", "HEAD^{tree}"), "config-contract.test.py")
        result = repo.run(wt, "--reviewed", repo.digest(wt), STUB_SUITE_CALLS=str(calls), STUB_SUITE_EXITS="1")
        check(result.returncode == 0, f"reuse: a pass recorded for this tree did not land: {result.stderr!r}")
        check("already passed on tree" in result.stderr and "not run again" in result.stderr,
              f"reuse: the landing did not say it reused the pass: {result.stderr!r}")
        check(calls_of(calls) == [], f"reuse: the suite ran again on a tree that already passed: {calls_of(calls)}")
        check(repo.origin_main() == git(wt, "rev-parse", "HEAD"), "reuse: the head did not land")


def test_a_pass_on_another_tree_or_a_stale_one_runs_the_suite():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("lambda", "l.txt")
        calls, before = Path(tmp) / "calls", repo.origin_main()
        mod.record_suite_pass(str(wt), "0" * 40, "config-contract.test.py")
        result = repo.run(wt, "--reviewed", repo.digest(wt), STUB_SUITE_CALLS=str(calls), STUB_SUITE_EXITS="1,1")
        check(result.returncode == 1 and "the contract suite failed" in result.stderr
              and calls_of(calls) == ["", "--only stub-criterion"],
              f"other tree: a pass on another tree let the suite skip: {result.stderr!r} {calls_of(calls)}")
        tree = git(wt, "rev-parse", "HEAD^{tree}")
        mod.record_suite_pass(str(wt), tree, "config-contract.test.py")
        check(mod.recorded_suite_pass(str(wt), tree, now=time.time() + mod.SUITE_PASS_MAX_AGE_S + 60) is None,
              "stale: a pass older than SUITE_PASS_MAX_AGE_S still counted")
        check(repo.origin_main() == before, "other tree: a failed suite pushed")
        mod.record_suite_pass(str(wt), "1" * 40, "x")
        check(mod.recorded_suite_pass(str(wt), tree) is not None, "record: a later entry dropped an earlier tree")


def test_an_agent_cannot_land_a_looser_guard_past_the_queue():
    """The direct way asks the same gate as the queue, before it validates or takes a lock (nightly_landing.test.py proves its answers)."""
    import config_home
    import nightly_landing
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("looser", "g.txt")
        with patch.object(config_home, "is_home", return_value=(True, "")), patch.object(nightly_landing, "gate", return_value=("attended", ["a person says yes"])) as gate, \
                patch.object(mod, "validate", side_effect=AssertionError("went past the gate")), patch.object(sys, "argv", ["x", "--root", str(wt), "--reviewed", "a" * 64]), \
                patch.object(mod, "common_dir", return_value="one"), patch.object(mod, "install_sigterm"):
            try:
                mod.main()
                said = "landed"
            except (SystemExit, AssertionError) as end:
                said = str(end)
        check(gate.called and "went past" not in said and said != "landed", f"the direct way did not stop at the gate: {said}")


def test_a_branch_checked_before_queuing_is_not_checked_again():
    """--check records the affected pass; the landing reuses it for that exact tree and runs the criteria again on
    the merged tree whenever main moved, in the branch's own files or elsewhere."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        calls = Path(tmp) / "calls"
        def go(wt, *args, **env):
            return repo.run(wt, *args, STUB_SUITE_CALLS=str(calls), AGENT_LAND_PRELAND="", **env)
        (repo.config / "shared.txt").write_text("".join(f"line {i}\n" for i in range(40)))
        git(repo.config, "add", "shared.txt")
        git(repo.config, "commit", "-q", "-m", "fix: shared", "-m", FIXTURE_BODY)
        git(repo.config, "push", "-q", "origin", "main")
        same = repo.worktree("same", "s.txt")
        elsewhere = repo.worktree("elsewhere", "e.txt")
        overlap = repo.worktree("overlap", "o.txt")
        (overlap / "shared.txt").write_text("branch\n" + "".join(f"line {i}\n" for i in range(1, 40)))
        git(overlap, "commit", "-q", "-am", "fix(overlap): first line", "-m", FIXTURE_BODY)
        failing = repo.worktree("failing", "f.txt")
        for wt in (same, elsewhere):
            r = go(wt, "--check")
            check(r.returncode == 0 and "ready to queue" in r.stderr + r.stdout, f"check: a good branch was refused: {r.stderr!r}")
        check(len(calls_of(calls)) == 2 and all(c.startswith("--affected") for c in calls_of(calls)),
              f"check: expected one affected run each, got {calls_of(calls)}")
        go(same, "--check")
        check(len(calls_of(calls)) == 2, "check: an unchanged branch ran its criteria twice")
        r = go(same, "--reviewed", repo.digest(same))
        check(r.returncode == 0 and len(calls_of(calls)) == 2, f"reuse: the same tree was tested again: {calls_of(calls)} {r.stderr!r}")
        r = go(elsewhere, "--reviewed", repo.digest(elsewhere))
        check(r.returncode == 0 and len(calls_of(calls)) == 3 and calls_of(calls)[2].startswith("--affected"),
              f"reuse: main moved elsewhere, expected the affected criteria on the merged tree: {calls_of(calls)} {r.stderr!r}")
        # main edits another line of the branch's own file: the review stands, the recorded pass does not
        n = len(calls_of(calls))
        check(go(overlap, "--check").returncode == 0 and len(calls_of(calls)) == n + 1, "check: overlap branch refused")
        reviewed = repo.digest(overlap)
        git(repo.config, "fetch", "-q", "origin")
        git(repo.config, "merge", "-q", "--ff-only", "origin/main")
        (repo.config / "shared.txt").write_text("".join(f"line {i}\n" for i in range(39)) + "main\n")
        git(repo.config, "commit", "-q", "-am", "fix: another line on main", "-m", FIXTURE_BODY)
        git(repo.config, "push", "-q", "origin", "main")
        r = go(overlap, "--reviewed", reviewed)
        ran = calls_of(calls)[n + 1:]
        check(r.returncode == 0 and ran and ran[0].startswith("--affected"),
              f"reuse: main changed the branch's own file, yet its criteria did not run again: {ran} {r.stderr!r}")
        n = len(calls_of(calls))
        r = go(failing, "--check", STUB_SUITE_EXITS=",".join(["1"] * (n + 4)))
        check(r.returncode == 1 and "ready to queue" not in r.stderr + r.stdout, "check: a failing branch was called ready")
        r = go(failing, "--reviewed", repo.digest(failing))
        check(any(c.startswith("--affected") for c in calls_of(calls)[n + 2:]), "reuse: a failed check was reused as a pass")


def test_a_landing_records_its_own_pass():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("mu", "m.txt")
        result = repo.run(wt, "--reviewed", repo.digest(wt))
        seen = mod.recorded_suite_pass(str(wt), git(wt, "rev-parse", "HEAD^{tree}"))
        check(result.returncode == 0 and seen and seen.get("by") == "config-land-check",
              f"record: a passing landing did not record its tree: {seen} {result.stderr!r}")


def test_a_timeout_under_load_retries_once():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("nu", "n.txt")
        calls = Path(tmp) / "calls"
        result = repo.run(wt, "--reviewed", repo.digest(wt), STUB_SUITE_CALLS=str(calls),
                          STUB_SUITE_SLEEPS="30,0", AGENT_LAND_SUITE_TIMEOUT_S="1.5")
        check(result.returncode == 0 and "timed out under load after 1.5 s" in result.stderr
              and "retrying it once" in result.stderr and len(calls_of(calls)) == 2,
              f"timeout: a suite slow once did not land on its one retry: {result.stderr!r} {calls_of(calls)}")
        wt2 = repo.worktree("xi", "x.txt")
        calls2, before = Path(tmp) / "calls2", repo.origin_main()
        started = time.monotonic()
        twice = repo.run(wt2, "--reviewed", repo.digest(wt2), STUB_SUITE_CALLS=str(calls2),
                         STUB_SUITE_SLEEPS="30,30", AGENT_LAND_SUITE_TIMEOUT_S="1")
        check(twice.returncode == 1 and "timed out under load twice" in twice.stderr and len(calls_of(calls2)) == 2
              and time.monotonic() - started < 20,
              f"timeout: two timeouts did not fail once, promptly, naming the load: {twice.stderr!r}")
        check(repo.origin_main() == before, "timeout: a suite that never finished pushed")


def test_a_preland_flake_passes_its_rerun_and_a_real_break_does_not():
    """Pre-land reruns only the failed criteria once; landing proceeds only if each passes (2026-12-03)."""
    both = subprocess.CompletedProcess([], 1, "FAIL  a\nFAIL  b\nFAIL sub-check text\n",
                                      "FAIL  b\nFAIL  c\nFAIL  d\nFAIL  e\nFAIL  f\nFAIL  g\n")
    check(mod.failed_criteria(both) == list("abcdefg"),
          "failure ids must include both streams, deduplicate, reject nested text and retain more than five")
    calls = []
    real_run, real_note = mod.run_suite, mod.note
    try:
        mod.note = lambda *a, **k: None
        def flaky(root, *extra, timeout):
            calls.append(extra)
            if "--only" in extra:
                return subprocess.CompletedProcess(["s"], 0, "PASS  cap\n1 pass / 0 fail\n", "")
            return subprocess.CompletedProcess(["s"], 1, "PASS  a\n", "FAIL  cap\nFAIL sub-check text\n")
        mod.run_suite = flaky
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repo(tmp)
            mod.contract_suite(str(repo.config), "t" * 40, affected=["x"])
        check(calls[-1] == ("--only", "cap"), f"preland rerun: wrong rerun call {calls}")
        def broken(root, *extra, timeout):
            return subprocess.CompletedProcess(["s"], 1, "", "FAIL  cap\n")
        mod.run_suite = broken
        refused = False
        try:
            with tempfile.TemporaryDirectory() as tmp:
                repo = Repo(tmp)
                mod.contract_suite(str(repo.config), "t" * 40, affected=["x"])
        except SystemExit:
            refused = True
        check(refused, "preland rerun: a repeat failure must refuse the landing")
        def empty(root, *extra, timeout):  # a rerun that runs nothing never counts as a pass
            if "--only" in extra:
                return subprocess.CompletedProcess(["s"], 0, "0 pass / 0 fail\n", "")
            return subprocess.CompletedProcess(["s"], 1, "FAIL  cap\n", "")
        mod.run_suite = empty
        refused = False
        try:
            with tempfile.TemporaryDirectory() as tmp:
                repo = Repo(tmp)
                mod.contract_suite(str(repo.config), "t" * 40, affected=["x"])
        except SystemExit:
            refused = True
        check(refused, "preland rerun: a rerun that ran nothing must not pass")
    finally:
        mod.run_suite, mod.note = real_run, real_note


def test_nested_fail_lines_are_not_criteria_and_empty_retry_cannot_pass():
    from unittest.mock import patch
    real = 'config-landing-serializes-concurrent-landers'
    sample = subprocess.CompletedProcess([],1,'FAIL  '+real+'\n','FAIL  cap\n')
    check(mod.failed_criteria(sample, HERE.parent) == [real],
          'a nested FAIL cap diagnostic became an unknown criterion and a broad --only retry')
    with patch.object(mod,'run_suite',return_value=subprocess.CompletedProcess([],0,'0 pass / 0 fail\n','')) as again:
        result = mod.rerun_failed_once(HERE.parent,sample,'test',5)
    check(result.returncode != 0, 'a retry selecting zero criteria passed without the actual failure reporting PASS')
    check(again.call_args.args[1:] == ('--only-id', real), 'retry must select only the exact failed criterion')


def test_load_timeout_criteria_are_retried_alone():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("omicron", "o.txt")
        calls = Path(tmp) / "calls"
        result = repo.run(wt, "--reviewed", repo.digest(wt), STUB_SUITE_CALLS=str(calls), STUB_SUITE_EXITS="75,0")
        check(result.returncode == 0 and calls_of(calls) == ["", "--last-failed"],
              f"exit 75: the timed-out criteria were not retried alone: {result.stderr!r} {calls_of(calls)}")
        wt2 = repo.worktree("pi", "p.txt")
        calls2 = Path(tmp) / "calls2"
        again = repo.run(wt2, "--reviewed", repo.digest(wt2), STUB_SUITE_CALLS=str(calls2), STUB_SUITE_EXITS="75,75")
        check(again.returncode == 1 and "timed out under load twice" in again.stderr and len(calls_of(calls2)) == 2,
              f"exit 75: a retry that timed out again did not fail naming the load: {again.stderr!r}")
        wt3 = repo.worktree("rho", "r.txt")
        calls3 = Path(tmp) / "calls3"
        real = repo.run(wt3, "--reviewed", repo.digest(wt3), STUB_SUITE_CALLS=str(calls3), STUB_SUITE_EXITS="1,1")
        check(real.returncode == 1 and calls_of(calls3) == ["", "--only stub-criterion"],
              f"a real failure must block after one named confirming rerun: {calls_of(calls3)}")


def test_a_landing_takes_the_suite_lock_before_queued_validations():
    """The convoy of 2026-12-10: a lander holding the landing lock waited 2 h for the suite lock while queued
    validations kept winning it. While a landing holds SUITE_FIRST, a freed suite lock goes to the landing:
    a validation that is already queued starts its suite only after the landing is done."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Repo(tmp)
        wt = repo.worktree("queued", "q.txt")
        digest = repo.digest(wt)
        common = Path(git(repo.config, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        code = ("import fcntl, os, sys, time\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
                "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); time.sleep(float(sys.argv[2]))\n")
        suite = subprocess.Popen([sys.executable, "-c", code, str(common / mod.SUITE_LOCK), "2"],
                                 stdout=subprocess.PIPE, text=True)  # the suite already running
        landing = subprocess.Popen([sys.executable, "-c", code, str(common / mod.SUITE_FIRST), "5"],
                                   stdout=subprocess.PIPE, text=True)  # a landing waiting for the suite lock
        for p in (suite, landing):
            if p.stdout.readline().strip() != "held":
                raise RuntimeError("fixture never took its lock")
        landing_done = time.time() + 5
        log = Path(tmp) / "suite.log"
        result = repo.run(wt, "--reviewed", digest, STUB_SUITE_LOG=str(log))
        suite.wait()
        landing.wait()
        starts = [float(ln.split()[-1]) for ln in log.read_text().splitlines() if ln.startswith("start")]
        check(result.returncode == 0, f"landing first: the queued lander failed: {result.stderr}")
        check(starts and starts[0] >= landing_done - 0.5,
              f"landing first: the queued validation took the suite lock while a landing waited for it "
              f"(started {starts[0] - landing_done if starts else 'never':} s before the landing finished)")
        check("(a landing goes first)" in result.stderr, f"landing first: no line names the landing ahead: {result.stderr!r}")


def test_the_landing_lock_holder_rechecks_with_suite_priority():
    """main() takes SUITE_FIRST together with the landing lock, so the re-check of a moved main is the one
    suite caller that never defers."""
    source = SCRIPT.read_text()
    check("landing_lock(os.path.join(common_dir(root), LOCK), args.lock_wait, owner), landing_first(root)" in source,
          "landing first: main() no longer takes SUITE_FIRST with the landing lock")


LEASE_HOLDER = """import importlib.util, sys, time
spec = importlib.util.spec_from_file_location('m', sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
m.install_sigterm()
# Pin progress, not the OS scheduler's share of a two-second wall-clock window.
m.tree_cpu = (lambda pid: time.monotonic()) if sys.argv[3] == 'busy' else (lambda pid: 0)
if sys.argv[3].startswith('remote'):  # nothing is used here; the other machine reports its processor time, or stands still
    import threading, itertools
    m._REMOTE_LOG = sys.argv[2] + '.remote'
    def report():
        for n in itertools.count(1):
            open(m._REMOTE_LOG, 'ab').write(b'\\x1ecpu %d\\n' % (n if sys.argv[3] == 'remote-works' else 7))
            time.sleep(0.2)
    threading.Thread(target=report, daemon=True).start()
with m.landing_lock(sys.argv[2], 5, {'root': '/held/root', 'branch': 'config-update/' + sys.argv[3]}):
    print('held', flush=True)
    end = time.monotonic() + 60
    while time.monotonic() < end:
        if sys.argv[3] == 'busy':
            sum(i * i for i in range(200000))  # a live suite burns CPU
        else:
            time.sleep(0.2)  # a holder yielding on load: alive, no progress
"""


def _lease_holder(lock, kind, env):
    p = subprocess.Popen([sys.executable, "-c", LEASE_HOLDER, str(SCRIPT), str(lock), kind], env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.stdout.readline().strip() != "held":
        raise RuntimeError(f"lease holder never took the lock: {p.stderr.read()}")
    return p


def test_a_stalled_holder_loses_the_lock_and_a_progressing_one_keeps_it():
    """Lease semantics: a holder with no progress past N loses the lock to a waiter's atomic takeover (logged,
    nobody killed) and exits 75 when its heartbeat notices; a holder burning CPU renews its lease and keeps it."""
    with tempfile.TemporaryDirectory() as tmp:
        lock = Path(tmp) / "agent-config-suite.lock"
        env = {**os.environ, "AGENT_LAND_STALE_S": "2", "AGENT_LAND_HEARTBEAT_S": "0.3"}
        saved = {k: os.environ.get(k) for k in ("AGENT_LAND_STALE_S", "AGENT_LAND_HEARTBEAT_S")}
        os.environ.update({"AGENT_LAND_STALE_S": "2", "AGENT_LAND_HEARTBEAT_S": "0.3"})
        try:
            busy = _lease_holder(lock, "busy", env)
            try:
                mod.landing_lock(str(lock), 5, {"root": tmp, "branch": "waiter"}).__enter__()
                check(False, "lease: a waiter took the lock from a holder that keeps making progress")
            except mod.LockTimeout:
                pass
            finally:
                busy.kill()
                busy.wait()
            check(not (Path(tmp) / mod.TAKEOVERS).exists(), "lease: a progressing holder was taken over")
            lock.unlink()

            idle = _lease_holder(lock, "idle", env)
            started = time.monotonic()
            with mod.landing_lock(str(lock), 20, {"root": tmp, "branch": "waiter"}):
                took = time.monotonic() - started
                held = json.loads(lock.read_text())
                check(held.get("pid") == os.getpid() and held.get("progress"),
                      f"lease: the waiter's lease record is missing pid or progress: {held}")
                code = idle.wait(timeout=10)
            check(took < 10, f"lease: takeover of a stalled holder took {took:.1f} s for N = 2 s")
            check(code == mod.EXIT_LOCK_TIMEOUT, f"lease: the stalled holder did not exit 75 on noticing: {code}")
            rows = [json.loads(ln) for ln in (Path(tmp) / mod.TAKEOVERS).read_text().splitlines()]
            check(len(rows) == 1 and rows[0]["holder"]["pid"] == idle.pid and "no progress" in rows[0]["why"]
                  and rows[0]["taker"]["pid"] == os.getpid(), f"lease: the takeover log is wrong: {rows}")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_a_suite_on_another_machine_keeps_its_lock_while_it_works():
    """25 Dec 2026: a suite at work on the Linux server used no processor time here, so its lock was near its end after 35 min."""
    short = {"AGENT_LAND_STALE_S": "2", "AGENT_LAND_HEARTBEAT_S": "0.3"}
    for kind, kept in (("remote-works", True), ("remote-stands-still", False)):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, short):
            lock = Path(tmp) / "agent-config-suite.lock"
            holder = _lease_holder(lock, kind, dict(os.environ))
            try:
                with mod.landing_lock(str(lock), 6, {"root": tmp, "branch": "waiter"}):
                    took = True
            except mod.LockTimeout:
                took = False
            info = json.loads(lock.read_text() or "{}")  # empty once a waiter took and released it
            holder.kill()
            holder.wait()
            check(took != kept, f"lease: {kind}: a waiter {'took' if took else 'did not take'} the lock")
            check(not kept or info.get("remote"), f"lease: the record does not say that the other machine works: {info}")
    # A second run under the same lock counts from the start again: its lower count is progress too, the same count is none.
    counts, writes, stop = iter([160000, 160000, 50, 50, 90, None]), [], threading.Event()
    def next_count():
        count = next(counts)
        if count is None:
            stop.set()
        return count
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AGENT_LAND_HEARTBEAT_S="0.01"), \
         patch.object(mod, "remote_ticks", side_effect=next_count), patch.object(mod, "tree_cpu", return_value=1.0), \
         patch.object(mod.os, "pwrite", side_effect=lambda fd, data, at: writes.append(data)):
        lock = Path(tmp) / "lock"
        with open(lock, "w") as held:
            mod._heartbeat(held.fileno(), str(lock), {}, stop)
    check(len(writes) == 3, f"remote: three of six reports were progress, {len(writes)} renewed the lock")
    # The run itself: the reports reach the log while it goes on, and never the output that is judged.
    import machine_allocator
    with tempfile.TemporaryDirectory() as tmp:
        repo, seen, real = Repo(tmp), [], subprocess.run
        def run(command, *a, **kw):
            if command[0] != "fixture-ssh":
                return real(command, *a, **kw)
            if hasattr(kw.get("stderr"), "write"):
                seen.append(command[-1])
                kw["stderr"].write(b"\x1ecpu 5\nred line\n\x1ecpu 9\nlast line\n")
                kw["stderr"].flush()
                seen.append(mod.remote_ticks())
            return subprocess.CompletedProcess(command, 0, b"PASS  a\n" if "stderr" in kw else git(repo.config, "rev-parse", "HEAD"), b"")
        with patch.object(machine_allocator, "ssh_argv", return_value=["fixture-ssh"]), patch.object(mod.subprocess, "run", side_effect=run), \
             patch.object(mod, "note"):
            got = mod.remote_suite(str(repo.config), "fixture", ["--only", "x"], 5)
        check(got is not None and (got.stdout, got.stderr) == ("PASS  a\n", "red line\nlast line\n"), f"remote output: {got}")
        check(seen[1:] == [9] and mod.remote_ticks() is None, f"remote: the last report was not read, or outlived its run: {seen[1:]}")
        check("/proc/$s/stat" in seen[0] and 'wait "$s"; rc=$?' in seen[0], "remote: the suite no longer reports its processor time")


def test_a_yielding_process_holds_no_lock():
    """Admission comes before the lock: yield_to_priority never waits while this process holds a lock, and every
    caller yields before it takes one (2026-12-11: a land check yielded 4 h under the suite lock)."""
    calls = []
    real = mod.subprocess.run

    def fake(cmd, *a, **kw):
        if "background-wait" in cmd:
            calls.append(mod._HELD)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real(cmd, *a, **kw)
    mod.subprocess.run = fake
    try:
        with tempfile.TemporaryDirectory() as tmp:
            mod.yield_to_priority()
            with mod.landing_lock(str(Path(tmp) / "x.lock"), 5, {"root": tmp, "branch": "b"}):
                mod.yield_to_priority()
    finally:
        mod.subprocess.run = real
    check(calls == [0], f"yield: background-wait ran with a lock held or not at all: {calls}")
    source = SCRIPT.read_text()
    for before, lock in (("yield_to_priority()  # admission before the lock: a yielding", "SUITE_LOCK), SUITE_LOCK_WAIT_S"),
                         ("yield_to_priority()  # admission before the lock\n", "POST_LOCK), lock_wait"),
                         ("yield_to_priority()  # admission before the landing lock", "LOCK), args.lock_wait, owner)")):
        check(before in source and source.index(before) < source.index(lock),
              f"yield: a caller does not yield before taking {lock.split(')')[0]}")


def test_landing_requires_bounded_outcome_and_observe_fields():
    from unittest import mock
    sys.path.insert(0,str(SCRIPT.parent))
    import outcome_verification
    for fields in ('', '\nOutcome: usable', '\nOutcome: usable\nObserve: someday'):
        body=FIXTURE_BODY.split('\n\nOutcome:')[0]+fields
        with mock.patch.object(mod,'merged_and_reviewed',return_value=('head','digest')), \
             mock.patch.object(mod,'git',side_effect=lambda *args,**kw: body if 'log' in args else 'base'), \
             mock.patch.object(mod,'contract_suite') as suite, mock.patch('config_text.range_problems',return_value=[]), \
             mock.patch.object(mod,'rule_words_missing',return_value=[]):
            try:
                mod.validate('/tmp','origin','digest','base')
                check(False,'missing or unbounded intended-outcome metadata passed')
            except SystemExit:
                check(not suite.called,'outcome metadata check ran after the suite')
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ,AGENT_OUTCOME_STATE=str(Path(tmp)/'outcomes.json')):
        (Path(tmp)/'orchestrator-log.jsonl').touch()
        row=outcome_verification.config_landed(tmp,'head',FIXTURE_BODY,now=100)
        check(row['state']=='pending' and row['outcome'] and row['observe'],
              'landing did not create an unverified outcome/observe record')
        check(Path(tmp,'outcomes.json').stat().st_mode & 0o777 == 0o600,'private outcome record permissions')


def test_mainstream_receipt_and_upfront_inventory_are_required():
    names, records, errors = mod.mainstream_errors(FIXTURE_BODY)
    check(names == ['fixture'] and 'fixture' in records and not errors,'valid mainstream receipt failed')
    for body in ('mainstream: https://example.test/',
                 FIXTURE_BODY.replace('Capabilities: ["fixture"]','Capabilities: ["fixture","missing"]'),
                 FIXTURE_BODY.replace('"kind": "official"','"kind": "stars"').replace('"value": "Git project"','"value": 23')):
        check(bool(mod.mainstream_errors(body)[2]),'weak mainstream record passed')


def test_mainstream_landing_logging_failure_is_isolated():
    from unittest.mock import patch
    import orchestrator_log
    with patch.object(mod,'common_dir',return_value=str((Path.home()/'.agents/.git').resolve())), \
         patch.object(orchestrator_log,'_append',side_effect=RuntimeError('unavailable')) as write:
        mod.record_mainstream_landing('.', 'a'*40, FIXTURE_BODY)
        event = write.call_args.args[0][0]
        check(event['phase']=='config-landed' and event['validated_count']==event['capability_count']==1,
              'successful capability validation not counted')
        write.reset_mock()
        mod.record_mainstream_landing('.', 'b'*40, 'Capabilities: ["missing"]')
        check(not write.called,'missing receipt produced mainstream telemetry')
        with patch.object(mod,'common_dir',return_value='/tmp/other/.git'):
            mod.record_mainstream_landing('.', 'c'*40, FIXTURE_BODY)
            check(not write.called,'fixture checkout wrote native production telemetry')


def test_confirmed_landing_survives_unavailable_telemetry():
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp,'.git').mkdir()
        reads=iter(['before','before','head'])
        def git(_root,*args,**_):
            if args[:1]==('rev-parse',):return next(reads)
            if args[:1]==('log',):return FIXTURE_BODY
            return 'example.py'
        with patch.object(mod,'common_dir',return_value=str(Path(tmp,'.git'))), \
             patch.object(mod,'git',side_effect=git),patch.object(mod,'arm_observation'), \
             patch.object(mod,'activate_live'),patch.object(mod.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'')), \
             patch.object(mod.subprocess,'Popen',side_effect=RuntimeError('telemetry unavailable')):
            check(mod.land(tmp,'origin','head','digest','origin/main')=='before',
                  'confirmed successful push was lost because background telemetry failed')


def test_acceptance_requires_named_pass_not_only_suite_exit_zero():
    from unittest import mock
    with mock.patch.object(mod,'recorded_suite_pass',return_value=None), \
         mock.patch.object(mod,'supports_exact_ids',return_value=True), \
         mock.patch.object(mod,'record_suite_pass'),mock.patch.object(mod,'suite_host',return_value=None), \
         mock.patch.object(mod,'run_suite',return_value=subprocess.CompletedProcess([],0,'no rows','')) as run:
        try:
            mod.contract_suite('/tmp','tree',affected=['x'],required={'specific-criterion'})
            check(False,'exit zero without named acceptance PASS was credited')
        except SystemExit:
            check(run.call_count==2,'missing named proof did not get exactly one targeted check')
            check(run.call_args.args[1:]==('--only-id','specific-criterion'),
                  'mandatory acceptance fallback expanded its exact criterion selection')
    with mock.patch.object(mod,'recorded_suite_pass',return_value=None), \
         mock.patch.object(mod,'record_suite_pass'),mock.patch.object(mod,'run_suite',return_value=subprocess.CompletedProcess([],0,'PASS  specific-criterion','')) as run:
        mod.contract_suite('/tmp','tree',affected=['x'],required={'specific-criterion'})
        check(run.call_count==1,'matching current-tree PASS was rerun')


def test_diff_preflight_names_missing_receipts():
    root = HERE.parent
    bare = "fix(x): y\n\nKPI: speed =\n"
    problems = mod.receipt_problems(bare, root)
    joined = "; ".join(problems)
    check(any("Outcome" in p for p in problems), "preflight misses Outcome/Observe: " + joined)
    check(any("upfront capability inventory" in p for p in problems), "preflight misses Capabilities: " + joined)
    check(any("missing Acceptance: JSON" in p for p in problems), "preflight misses Acceptance: " + joined)
    check(not any("KPI" in p for p in problems), "a present KPI line was reported missing: " + joined)


def test_a_change_to_the_open_asks_check_needs_its_saved_cases():
    import ask_score
    with patch.object(ask_score, "problem", return_value="no passing run") as asked:
        check(mod.saved_cases_problem("/r", {"bin/ask_audit.test.py", "README.md"}) == "" and not asked.called, "another change was held up")
        check(mod.saved_cases_problem("/r", {"bin/ask_audit.py"}) == "no passing run", "an unproven version was let through")
        check(any("saved cases" in p for p in mod.receipt_problems("KPI: q", HERE.parent, {"bin/ask_audit.py"})), "--diff does not name it")
    import inspect
    check("saved_cases_problem(" in inspect.getsource(mod.validate), "the landing itself does not ask")


def test_a_stacked_unit_is_judged_on_its_own_commits():
    with tempfile.TemporaryDirectory() as td:
        repo = Repo(td)
        wt = repo.worktree("stack-low", "low.md")
        git(wt, "commit", "-q", "--allow-empty", "-m", "fix: the unit below", "-m", FIXTURE_BODY)
        git(wt, "checkout", "-q", "-b", "config-update/stack-high")
        (wt / "high.md").write_text("one\n")
        git(wt, "add", "high.md")
        git(wt, "commit", "-q", "-m", "fix: the unit above")
        times = Path(mod.common_dir(str(wt))) / "agent-config-contract-durations.json"
        (wt / "hooks/config-contract.test.py").write_text("\nCONTRACT_SELECTION_PROTOCOL = 1\n")
        said = subprocess.CompletedProcess
        for case, kept, answer, code, line in (
                ("green", '{"quick-one": 0.4}', said([], 0, "PASS  quick-one\n", ""), 0, "none red of 1"),
                ("no times", "{}", None, 1, "NOT RUN"), ("a bad call", '{"quick-one": 0.4}', said([], 2, "", "usage"), 1, "NOT RUN")):
            times.write_text(kept)
            shown = io.StringIO()
            with patch.object(mod, "local_suite", return_value=answer), patch.object(mod, "receipt_problems", return_value=[]), contextlib.redirect_stdout(shown):
                check(mod.preview(str(wt), "config-update/stack-low") == code, f"{case}: wrong exit code")
            check(line in shown.getvalue(), f"{case}: {shown.getvalue()}")
        with patch.object(mod, "receipt_problems", return_value=[]) as judged:
            mod.own_receipts(str(wt), git(wt, "rev-parse", "config-update/stack-low").strip())
        given = judged.call_args[0]
        check(given[0].strip() == "fix: the unit above" and set(given[2]) == {"high.md"}, f"judged with the unit below: {given[:3]}")


def test_the_preview_runs_the_added_package_gate_too():
    """The actual --diff entry must name a package the landing gate refuses."""
    with tempfile.TemporaryDirectory() as td:
        repo = Repo(td)
        wt = repo.worktree("preview-package", "package.json")
        (wt / "package.json").write_text('{"dependencies":{"left-pad":"1.3.0"}}')
        git(wt, "add", "package.json")
        git(wt, "commit", "-q", "-m", "fix: add package", "-m", FIXTURE_BODY)
        shown = repo.run(wt, "--diff")
        check(shown.returncode == 0, "preview failed to show the diff: " + shown.stderr)
        check("left-pad" in shown.stdout and "receipts MISSING" in shown.stdout,
              "preview omitted the added-package refusal: " + shown.stdout[-2000:])
        problems = mod.receipt_problems(FIXTURE_BODY, str(wt), (), "HEAD", "HEAD")
        check(not any("left-pad" in p for p in problems), "unchanged manifest blamed for an added package")


def test_receipt_logging_failure_is_isolated():
    with tempfile.TemporaryDirectory() as td:
        with patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": td + "/log.jsonl"}):
            row = mod.record_receipts(["a", "b"])
            check(row and row["t"] == "land-receipts" and row["missing"] == 2, f"receipt row wrong: {row}")
            check(json.loads(Path(td, "log.jsonl").read_text())["missing"] == 2, "receipt row not written")
    import orchestrator_log
    with patch.object(orchestrator_log, "_append", side_effect=OSError("disk full")):
        check(mod.record_receipts(["a"]) is None, "a failed telemetry write escaped record_receipts")


def test_quotes_land_as_text_without_private_details():
    from unittest.mock import patch
    sys.path.insert(0, str(SCRIPT.parent))
    import config_text as ct
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / 'repo'
        (root / 'rules').mkdir(parents=True)
        overlay = Path(tmp) / 'identity.json'
        overlay.write_text(json.dumps({'privateNames': ['Bakery', 'Moon-Bakery'], 'ticketUrls': {'MOON-': 'https://t.example/MOON-', '': ''}}))
        run = lambda *a: subprocess.run(['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@example.com', *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        run('init', '-q')
        rule = root / 'rules/a.md'
        old_words = 'Simon: "an old line about Moon Bakery that is already public"\nLabel a tab as `MOON-1662 · Settings`.\n'
        rule.write_text(old_words)
        run('add', '.'); run('commit', '-qm', 'base')
        base = run('rev-parse', 'HEAD')

        def land(text, extra=None):
            run('reset', '-q', '--hard', base)
            rule.write_text(old_words + text)
            for name, data in (extra or {}).items():
                (root / name).write_bytes(data)
            run('add', '.'); run('commit', '-qm', 'change')
            asked = []
            def judge(kind, data):
                asked.append((kind, data))
                return verdict
            with patch.dict(os.environ, AGENT_IDENTITY_FILE=str(overlay)), patch('haiku_judge.judge', side_effect=judge):
                return ct.range_problems(root, base), asked

        good = '\nSimon\'s words:\n- "keep looping till\n  it is realy done" (1 Jan)\n'
        verdict = {'ok': True, 'source': 'model'}
        errors, asked = land(good)
        check(errors == [] and asked == [('config-quote-private', {'quotes': ['keep looping till it is realy done']})],
              f'a clean new quote is read once, joined, without the old quotes: {errors} {asked}')
        check(land('\nA rule without any quote.\n') == ([], []), 'no new quote: no reader call')
        for name in ('Moon-Bakery', 'moon bakery', 'MoonBakery', 'MOON-1662', 'moon-7'):
            errors, asked = land(f'\nSimon: "the button of {name} sits in the wrong place"\n')
            check(len(errors) == 1 and 'known private name' in errors[0] and name not in errors[0] and 'moon' not in errors[0].lower() and not asked,
                  f'a known private name is refused without printing it: {errors}')
        check(land('\nSimon: "the button of [product] sits in the wrong place"\n')[0] == [], 'the generic word passes')
        short = '\nClose it with "no ask". DO answer him in the same reply, "ok" never does. Simon: "make the button blue on every page"\n'
        check(land(short) == ([], [('config-quote-private', {'quotes': ['make the button blue on every page']})]),
              f'a short quote hides no long one, and the rule between two quotes is no quote: {land(short)}')
        errors, asked = land('\nClose it with "no ask". DO show the page of moon bakery in the reply, "ok" never does.\n')
        check(len(errors) == 1 and 'known private name' in errors[0] and not asked, f'a known name between two quotes is still refused: {errors}')
        check('make it 5 inches wide on every page' in str(land('\nA 5" part. Simon: "make it 5 inches wide on every page"\n')[1]), 'a mark without a partner hides nothing')
        run('reset', '-q', '--hard', base)
        rule.write_text(old_words.replace('Moon Bakery', 'a customer').replace('MOON-1662', 'ABC-12'))
        masked = ('Reworded: rules/a.md | wrong: it named a customer | "about %s that" -> "about a customer that"\n'
                  'Reworded: rules/a.md | wrong: a real ticket | "`%s · Settings`" -> "`ABC-12 · Settings`"')
        for word, passes in ((('[private name]',) * 2, True), (('[some name]', '[private name]'), False), (('[private name]', '[some name]'), False)):
            run('add', '.'); run('commit', '-q', '--allow-empty', '-m', 'take the name out\n\n' + masked % word)
            with patch.dict(os.environ, AGENT_IDENTITY_FILE=str(overlay)), patch('haiku_judge.judge', return_value=verdict):
                check((not [e for e in ct.range_problems(root, base) if 'Reworded' in e]) is passes, 'a record without the name: ' + str(word))
            run('reset', '-q', '--soft', base)
        for name, data in (('shot.png', b'\x89PNG\r\n\x1a\n\0\0'), ('note.m4a', b'text'), ('rules/blob', b'\0\1\2')):
            errors, _ = land('', {name: data})
            check(len(errors) == 1 and errors[0].startswith(name), f'media or binary file refused: {name} {errors}')
        errors, _ = land('\n![x](data:image/png;base64,' + 'A' * 300 + ')\n')
        check(any('embedded media' in e for e in errors), f'embedded media refused: {errors}')
        verdict = {'ok': None, 'source': 'timeout'}
        check(len(land(good)[1]) == 2, 'a reader that gives no answer is asked once more')
        for verdict in ({'ok': False, 'source': 'model', 'reason': 'a customer name'}, {'ok': None, 'source': 'error'},
                        {'ok': True, 'source': 'stub'}):
            check(len(land(good)[0]) == 1, f'no affirmative second reader, no landing: {verdict}')


def test_config_text_preserves_words_over_the_whole_landing_range():
    import config_text as ct
    before = {'rules/a.md': 'DO retain the full example.\nDO retain the other line.\n'}
    changed = {'rules/a.md': 'DO keep the example.\nDO retain the other line.\n'}
    missing = ct.line_problems(before, changed, '')
    check(any('rules/a.md:1:' in e and 'DO retain the full example.' in e for e in missing),
          'reworded source line must be named')
    reason = 'Reworded: rules/a.md | wrong: the example instruction was incorrect | "DO retain the full example." -> "DO keep the example."'
    check(ct.line_problems(before, changed, reason) == [], 'exact named correction passes')
    wrong = 'Reworded: rules/a.md | repeated: duplicated elsewhere | "DO retain the other line." -> "DO retain the other line."'
    check(bool(ct.line_problems(before, changed, wrong)), 'a reason naming another line does not cover the change')
    moved = {'rules/a.md': 'DO retain the other line.\n', 'references/owner.md': 'DO retain the full example.\n'}
    check(ct.line_problems(before, moved, '') == [], 'verbatim cross-file move needs no reason')
    check(ct.line_problems(before, {'rules/a.md': 'DO retain the\nfull example. DO retain the other line.\n'}, '') == [],
          'wrapping and joining preserve words')
    check(ct.line_problems(before, {**before, 'skills/sample/SKILL.md': 'DO add one example.\n'}, '') == [], 'pure addition passes')
    repeated = {'rules/a.md': 'DO keep both.\nDO keep both.\n'}
    check(ct.line_problems(repeated, {'rules/a.md': 'DO keep both.\n'}, '') == [], 'a verbatim surviving sentence retains the instruction')
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        git(root, 'init', '-q')
        git(root, 'config', 'user.name', 'fixture')
        git(root, 'config', 'user.email', 'fixture@example.invalid')
        (root/'rules').mkdir()
        (root/'rules/a.md').write_text(before['rules/a.md'])
        git(root, 'add', '.')
        git(root, 'commit', '-qm', 'seed')
        base = git(root, 'rev-parse', 'HEAD')
        (root/'rules/a.md').write_text(changed['rules/a.md'])
        git(root, 'add', '.')
        git(root, 'commit', '-qm', 'unexplained first commit')
        (root/'unrelated').write_text('later commit')
        git(root, 'add', '.')
        git(root, 'commit', '-qm', 'later commit is harmless')
        check(bool(ct.range_problems(root, base)), 'last harmless commit cannot hide an earlier rewording')
        git(root, 'commit', '--allow-empty', '-qm', reason)
        check(ct.range_problems(root, base) == [], 'whole-range exact reason covers the source change')
        with patch.object(ct, 'range_problems', return_value=['rules/a.md:1: missing reason']) as gate:
            errors = mod.receipt_problems(FIXTURE_BODY, root, (), base, 'HEAD')
            check('rules/a.md:1: missing reason' in errors and gate.call_count == 1, 'real preflight includes the text check')
    with tempfile.TemporaryDirectory() as td:
        root = Path(td);git(root,'init','-q');git(root,'config','user.name','fixture');git(root,'config','user.email','fixture@example.invalid')
        goals = '# Goals\n\n1. **Response.** Keep the result exact.\n'
        (root/'KPIS.md').write_text(goals);git(root,'add','.');git(root,'commit','-qm','seed goals')
        base = git(root,'rev-parse','HEAD')
        (root/'KPIS.md').write_text(goals+'   - TEST: wrong results = 0.\n\n2. **Speed.** Answer sooner.\n');git(root,'commit','-qam','add a goal and a line')
        check(ct.range_problems(root,base) == [], 'added goal lines land like any added line, with no approval step')
        (root/'KPIS.md').write_text(goals.replace('exact','good'));git(root,'commit','-qam','reword a goal')
        check(any('KPIS.md' in e for e in ct.range_problems(root,base)), 'a reworded goal needs its reason like any line')
    # Final landing and moved-main recheck must use the same check, before their suite runs.
    source = SCRIPT.read_text()
    for entry, end in (('def validate(', 'def recheck('), ('def recheck(', 'def land(')):
        section = source.split(entry, 1)[1].split(end, 1)[0]
        check('config_text.range_problems(root, base, head)' in section, 'landing path omits the whole-range text check: ' + entry)


def test_instruction_sentences_preserve_whole_obligations():
    import config_text as ct
    original = {'CLAUDE.md': 'DO retain this sentence. Keep the cap at most 4.5 GiB.\n'}
    inserted = {'CLAUDE.md': 'DO retain this sentence. Add a separate new sentence. Keep the cap at most 4.5 GiB.\n'}
    check(ct.line_problems(original, inserted, '') == [], 'a new sentence between original sentences is an addition')
    for after in ('Keep the cap at most 4.5 GiB.', 'DO retain this sentence. Keep the cap 4.5 GiB.',
                  'DO retain this sentence. Keep the cap at most 8.5 GiB.',
                  'DO retain this extra sentence. Keep the cap at most 4.5 GiB.'):
        check(bool(ct.line_problems(original, {'CLAUDE.md':after}, '')), 'deleted, softened, changed-number or inside-sentence addition needs a reason: '+after)
    check(bool(ct.line_problems({'AGENTS.md':'Do NOT remove the boundary.'}, {'AGENTS.md':'Do remove the boundary.'}, '')), 'dropped NOT is refused')
    check(bool(ct.line_problems({'rules/a.md':'Keep both halves together.'}, {'references/one.md':'Keep both', 'references/two.md':'halves together.'}, '')), 'half sentences in different files do not establish a move')
    check(ct.line_problems(original, {'references/owner.md':original['CLAUDE.md']}, '') == [], 'whole sentences move across any protected instruction file')
    units = ct.sentences('Read `a.b. c.d` at 4.5 GiB from folder/file.test.py. Then keep it.\n\n# Heading with a.dot\n| cap | 4.5 |\n- First item.\n- Second item.\n')
    check(units[:2] == ['Read `a.b. c.d` at 4.5 GiB from folder/file.test.py.', 'Then keep it.'], 'code, decimals, filenames and paths do not create sentence ends')
    check('Heading with a.dot' in units and 'cap 4.5' in units and 'First item.' in units and 'Second item.' in units, 'headings, table rows and list boundaries are preserved')
    for prefix in ('Never ', 'Do not ', 'Unless he asks, '):
        check(bool(ct.line_problems({'rules/a.md':'Merge a green PR yourself.'}, {'rules/a.md':prefix+'Merge a green PR yourself.'}, '')), 'a prefix turning meaning around is a changed whole sentence: '+prefix)
    check(ct.line_problems({'rules/a.md':'- Keep this sentence.'}, {'references/a.md':'Keep this sentence.'}, '') == [], 'list marks do not prevent a whole-sentence move')
    check(ct.sentences('Run ``one.` two.`` now. Stop.') == ['Run ``one.` two.`` now.', 'Stop.'], 'matching code-mark width protects inner punctuation')


def rule_map_repo(tmp):
    """A small invented config with a map that fits it."""
    sys.path.insert(0, str(SCRIPT.parent))
    import config_text as ct
    root = Path(tmp)
    roles = {'orchestrator': 'lead', 'worker': 'hand'}
    pages = {
        'CLAUDE.md': '# Index\n\nRead the rules.\n',
        'rules/a.md': '# A\n\n## Boats\n\n**DO** tie the boat to the north pier. TEST: the rope\nholds.\n\n- DON\'T sail in fog.\n'
                      '\nPack these:\n- a lamp\n- a map\n',
        'rules/b.md': '# B\n\nDO ask before paying for a ticket.\n',
        'KPIS.md': '# K\n\nA plain sentence about speed.\n\n- DO measure the wait.\n',
        'references/boats.md': '# Boats\n\n## Tie a boat\n\nWith a rope.\n',
        'hooks/fog.py': '',
        'contracts/agent_roles.json': json.dumps({'roles': [{'role': r, 'skill': s} for r, s in roles.items()]}),
        **{f'skills/sk/skills/{s}/SKILL.md': f'---\nname: {s}\n---\n# {s}\n\nDO the work of the {s}.\n' for s in roles.values()},
    }
    for name, text in pages.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    classes = {'**DO** tie': dict(topic='boats', owner=['references/boats.md § Tie a boat'], needed_by=['worker'], step='build'),
               '- DON\'T sail': dict(topic='boats', owner=['rules/a.md'], enforced_by='hooks/fog.py', needed_by=['worker'], step='build', part=True)}
    rows = []
    for line in ct.rule_lines(root):
        given = next((c for start, c in classes.items() if line['text'].startswith(start)), {})
        rows.append({**{k: line[k] for k in ('file', 'text', 'hash')}, 'topic': 'money' if line['file'] == 'rules/b.md' else 'rest',
                     'owner': [line['file']], 'enforced_by': 'nothing', 'needed_by': ['all'], 'step': 'start', **given})
    ct.write_rule_map(root, {'rest': 'r', 'boats': 'b', 'money': 'm'}, ['money'], rows)
    return ct, root


def test_the_rule_cutter_covers_every_byte_of_a_page():
    sys.path.insert(0, str(SCRIPT.parent))
    import config_text as ct
    page = ('---\nname: x\n---\n# Title\n\n## Part\n\n**DO** one thing. DON\'T do\nthe other. TEST: both hold.\n\n'
            'Say `DO nothing` and "stop. DO it" here. DO-led too.\n\nTake:\n- a\n- b\n\nLong list:\n- DO c\n- d\n\n```\n- DO not cut\n\ncode\n```\n')
    rows = ct.rule_units(page)
    check(sum(r[3] for r in rows) + len('---\nname: x\n---\n') == len(page.encode()), f'bytes got lost: {rows}')
    check([(r[1], r[2]) for r in rows] == [
        ('do', '**DO** one thing.'), ('dont', "DON'T do the other."), ('test', 'TEST: both hold.'),
        ('text', 'Say `DO nothing` and "stop. DO it" here. DO-led too.'), ('text', 'Take: - a - b'), ('text', 'Long list:'),
        ('do', '- DO c'), ('text', '- d ``` - DO not cut code ```')], f'rules cut wrongly: {rows}')
    check([r[0] for r in rows] == [8, 8, 9, 11, 13, 17, 18, 19], f'line numbers: {rows}')


def test_a_rule_without_a_row_is_refused_and_one_command_repairs_the_map():
    row = lambda ct, root, start: next((r for r in ct.read_rule_map(root)[2] if r['text'].startswith(start)), None)
    kind = lambda r: {k: v for k, v in r.items() if k not in ('file', 'text', 'hash')}

    def case(change, name='rules/a.md'):
        """(problems before, what the refresh says, problems after, the reader) of one edit to a page."""
        path = root / name
        path.write_text(change(path.read_text()))
        before = ct.rule_map_problems(root)
        return before, ct.refresh_rule_map(root), ct.rule_map_problems(root)

    with tempfile.TemporaryDirectory() as tmp:
        ct, root = rule_map_repo(tmp)
        check(ct.rule_map_problems(root) == [] and ct.refresh_rule_map(root) == [], 'a map that fits its pages has nothing to say')
        check(not any('plain sentence' in r['text'] for r in ct.read_rule_map(root)[2]), 'an unmarked line of KPIS.md is no rule')
        tie, fog = kind(row(ct, root, '**DO** tie')), kind(row(ct, root, "- DON'T sail"))

        before, said, after = case(lambda t: t.replace('pier. TEST: the rope\nholds.', 'pier. TEST:\nthe rope holds.'))
        check(before == [] and said == [], f'new wrapping is no change: {before} {said}')

        before, said, after = case(lambda t: t.replace('the north pier', 'the south pier, twice'))
        check(any('rules/a.md:5: no row for' in e for e in before) and any('gone' in e for e in before), f'a changed line went unseen: {before}')
        check(after == [] and kind(row(ct, root, '**DO** tie the boat to the south')) == tie and len(said) == 1 and 'new words' in said[0],
              f'changed words keep their class: {said} {after}')

        before, said, after = case(lambda t: t.replace('sail in fog', 'sail in thick fog'))
        check(kind(row(ct, root, "- DON'T sail in thick")) == fog and 'check that hooks/fog.py still acts on it' in said[0], f'{said}')

        before, said, after = case(lambda t: t + '\nDO count the passengers.\n')
        new = row(ct, root, 'DO count')
        check(len(before) == 1 and after == [] and new['read'] is False and new['needed_by'] == ['all'] and new['enforced_by'] == 'nothing'
              and new['owner'] == ['rules/a.md'], f'a new rule goes to everybody and claims no check: {new} {before}')
        check(ct.show_rule_map(root, 'unread')[0].startswith('1 '), 'a row nobody read is counted')

        words = "- DON'T sail in thick fog.\n"
        (root / 'rules/b.md').write_text((root / 'rules/b.md').read_text() + '\n' + words)
        before, said, after = case(lambda t: t.replace(words, ''))
        moved = row(ct, root, "- DON'T sail")
        check(before and after == [] and moved['file'] == 'rules/b.md' and kind(moved) == {**fog, 'owner': ['rules/b.md']} and 'moved' in said[0],
              f'a moved line keeps its class: {moved} {said}')

        before, said, after = case(lambda t: t.replace('DO count the passengers.\n', ''))
        check(len(before) == 1 and after == [] and row(ct, root, 'DO count') is None, f'a removed line leaves no row: {before}')

        path = root / ct.RULE_MAP
        mine = path.read_text()
        line = next(x for x in mine.splitlines() if '**DO** tie' in x)
        other = line.replace('south pier', 'west pier').replace(row(ct, root, '**DO** tie')['hash'], '0' * 12)
        path.write_text(mine.replace(line, '<<<<<<< HEAD\n' + line + '\n=======\n' + other + '\n' + line + '\n>>>>>>> theirs'))
        said = ct.refresh_rule_map(root)
        check(ct.rule_map_problems(root) == [] and path.read_text() == mine and len(said) == 1, f'a merge conflict is one command: {said}')

        before, said, after = case(lambda t: t.replace('## Tie a boat', '## Tie up a boat'), 'references/boats.md')
        tied = row(ct, root, '**DO** tie')
        check('no section "Tie a boat"' in before[0] and after == [] and tied['owner'] == ['references/boats.md § Tie up a boat'] and tied['read'] is False,
              f'a renamed section: {before} {tied}')
        (root / 'references/boats.md').write_text('# Boats\n')
        (root / 'references/ropes.md').write_text('# Ropes\n\n## Tie up a boat\n')
        ct.refresh_rule_map(root)
        check(row(ct, root, '**DO** tie')['owner'] == ['references/ropes.md § Tie up a boat'], 'a section moved to another page')
        (root / 'hooks/fog.py').unlink()
        check('no file hooks/fog.py' in ct.rule_map_problems(root)[0], 'a check that is gone enforces nothing')
        ct.refresh_rule_map(root)
        gone = row(ct, root, "- DON'T sail")
        check(ct.rule_map_problems(root) == [] and gone['enforced_by'] == 'nothing' and 'part' not in gone and gone['read'] is False, f'{gone}')


def test_the_rule_map_shows_owners_and_what_a_role_never_needs():
    with tempfile.TemporaryDirectory() as tmp:
        ct, root = rule_map_repo(tmp)
        topics, always, rows = ct.read_rule_map(root)
        lead, hand = (ct.never_needed(root, ct.mapped_rules(root), r) for r in ('orchestrator', 'worker'))
        check([r['text'][:10] for r in lead] == ['**DO** tie', "- DON'T sa"] and hand == [], f'{lead} {hand}')
        check(ct.show_rule_map(root, role='orchestrator')[0].startswith('2 rules, '), 'the bytes a role never needs')
        rows[0]['owner'], rows[1]['owner'] = [], ['rules/a.md', 'rules/b.md']
        ct.write_rule_map(root, topics, always, rows)
        check([ct.show_rule_map(root, k)[0].split()[0] for k in ('without-owner', 'two-owners', 'unenforced', 'part')]
              == ['1', '1', str(len(rows) - 1), '1'], 'the counts of the reader')
        for key, value, why in (('topic', 'cats', 'unknown topic'), ('step', 'lunch', 'unknown step'), ('needed_by', ['cook'], 'unknown role'),
                                ('needed_by', [], 'unknown role'), ('owner', ['references/none.md'], 'no page'), ('enforced_by', 'hooks/none.py', 'no file')):
            broken = [dict(r) for r in rows]
            broken[1][key] = value
            ct.write_rule_map(root, topics, always, broken)
            problems = ct.rule_map_problems(root)
            check(len(problems) == 1 and why in problems[0], f'{key}={value}: {problems}')
        broken = [dict(r, needed_by=['worker']) if r['topic'] == 'money' else r for r in rows]
        ct.write_rule_map(root, topics, always, broken)
        check(any("belongs in every role's start text" in e for e in ct.rule_map_problems(root)), 'a money rule left a start text')
        ct.write_rule_map(root, topics, always, rows[1:])
        result = subprocess.run([sys.executable, str(SCRIPT.parent / 'config_text.py'), 'map', '--check', '--root', str(root)], capture_output=True, text=True)
        check(result.returncode == 1 and 'config_text.py map --refresh' in result.stderr, f'the refusal names the one command: {result}')
        log = Path(tmp) / 'log.jsonl'
        refresh = lambda to: subprocess.run([sys.executable, str(SCRIPT.parent / 'config_text.py'), 'map', '--refresh', '--root', str(root)],
                                            capture_output=True, text=True, env={**os.environ, 'AGENT_ORCHESTRATOR_LOG': str(to)})
        result = refresh(log)
        check(result.returncode == 0 and ct.rule_map_problems(root) == [], f'the command repairs it: {result}')
        row = json.loads(log.read_text())
        check((row['t'], row['problems'], row['new'], row['unread'], row['rules']) == ('rule-map', 0, 1, 1, len(rows)), f'the counts of a refresh: {row}')
        size = log.stat().st_size
        check(refresh(log).returncode == 0 and log.stat().st_size == size, 'a refresh that changed nothing logs nothing')


def test_a_log_that_cannot_be_written_never_stops_the_refresh():
    with tempfile.TemporaryDirectory() as tmp:
        ct, root = rule_map_repo(tmp)
        (root / 'rules/a.md').write_text((root / 'rules/a.md').read_text() + '\nDO count the passengers.\n')
        result = subprocess.run([sys.executable, str(SCRIPT.parent / 'config_text.py'), 'map', '--refresh', '--root', str(root)],
                                capture_output=True, text=True, env={**os.environ, 'AGENT_ORCHESTRATOR_LOG': str(root)})
        check(result.returncode == 0 and ct.rule_map_problems(root) == [], f'a log that is a folder stopped the command: {result}')


def test_the_worker_pages_hold_every_rule_once_in_its_own_words():
    sys.path.insert(0, str(SCRIPT.parent))
    import config_text as ct
    root = SCRIPT.parent.parent
    topics, always, rows = ct.read_rule_map(root)
    pages, at = ct.worker_pages(root), {}
    flat = {path: ct.norm(re.sub(r'(?m)^#+ .*$', '', text)) for path, text in pages.items()}
    owners = {(r['file'], r['hash']): r for r in rows}
    for file in {r['file'] for r in rows if ct.always_loaded(r['file'])}:
        home = None
        for _, _, said, _ in ct.rule_pieces((root / file).read_text()):
            row = owners[file, hashlib.sha256(said.encode()).hexdigest()[:12]]
            before, home = home, ct.worker_page_of(row, always)
            if ct.RULE_CHECK.match(said) and home != 'start' and before not in (None, 'other'):
                home = before
            want = ct.START_PAGE if home == 'start' else ct.worker_page(home)
            found = [path for path, text in flat.items() if said in text]
            check(want in found and (len(found) == 1 or len(said) < 60), f'on one page, word for word: {file}: {said[:70]} {found}')
            at.setdefault(home, set()).add(row['topic'])
    check(set(always) <= at['start'] and not set(always) & set().union(*(t for home, t in at.items() if home != 'start')),
          f'safety, spend, credentials, production and boundary rules are all in the start text: {at}')
    late = [r['text'] for r in rows if r['topic'] in ('asks', 'shell', 'waits', 'payments') and {'all', 'worker'} & set(r['needed_by'])
            and ct.always_loaded(r['file']) and ct.worker_page_of(r, always) != 'start']
    check(not late, f'finishing every ask, safe shell, waits and payments bind from the first minute: {late}')
    check(all('`~/.agents/' + path + '`' in pages[ct.START_PAGE] for path in pages if path != ct.START_PAGE), 'the start page names every other page')
    long = {step: len(pages[ct.worker_page(step)].encode()) for step in ct.WORKER_STEPS if len(pages[ct.worker_page(step)].encode()) > 8_000}
    check(not long, f'every page a hook brings fits whole into 8 KB with its first line; give a kind of work its own page (BUILD_PAGES): {long}')
    kinds = {home: set(topics) & at.get(home, set()) for home in ('code', 'ui', 'copy', 'service')}
    check(kinds == {'code': {'design', 'hardening'}, 'ui': {'ui'}, 'copy': {'copy', 'outside'}, 'service': {'connectors'}}, f'a page per kind of work: {kinds}')
    start = len(pages[ct.START_PAGE].encode())
    check(start < 28_000, f'the start page stays near 8,000 to 10,000 tokens: {start} bytes')


def test_the_worker_pages_follow_the_rules():
    with tempfile.TemporaryDirectory() as tmp:
        ct, root = rule_map_repo(tmp)
        order = [sys.executable, str(SCRIPT.parent / 'config_text.py'), 'map', '--root', str(root)]
        topics, always, rows = ct.read_rule_map(root)
        next(r for r in rows if r['text'].startswith('TEST: the rope'))['step'] = 'test'
        ct.write_rule_map(root, topics, always, rows)
        run = lambda flag: subprocess.run([*order, flag], capture_output=True, text=True, env={**os.environ, 'AGENT_ORCHESTRATOR_LOG': str(Path(tmp) / 'log')})
        missing = run('--check')
        check(missing.returncode == 1 and 'worker-pages/start/CLAUDE.md: missing' in missing.stderr, f'missing pages: {missing}')
        check(run('--refresh').returncode == 0 and run('--check').returncode == 0, 'one command writes them')
        start, build, other = ((root / name).read_text() for name in (ct.START_PAGE, ct.worker_page('build'), ct.worker_page('other')))
        check('DO ask before paying for a ticket.' in start and 'north pier' not in start and '### Boats' in build and 'north pier. TEST: the rope\nholds.' in build,
              f'each rule on the page of its step, its TEST with it: {start} {build}')
        topics, always, rows = ct.read_rule_map(root)
        for row in rows:
            if row['topic'] in ('money', 'boats'):
                row['needed_by'] = ['orchestrator']
        ct.write_rule_map(root, topics, always, rows)
        moved = ct.worker_pages(root)
        check('north pier' in moved[ct.worker_page('other')] and 'paying for a ticket' in moved[ct.START_PAGE],
              'a rule no worker needs is kept on the last page; one of an always topic never leaves the start')
        for row in rows:
            if row['topic'] == 'money':
                row['needed_by'] = ['all']
        ct.write_rule_map(root, topics, always, rows)
        check(run('--refresh').returncode == 0, 'a map that fits again')
        page = root / 'rules/a.md'
        page.write_text(page.read_text().replace('tie the boat to the north pier.', 'tie the boat (same file, § Tie a boat).'))
        ct.refresh_rule_map(root)
        stale = run('--check')
        check(stale.returncode == 1 and 'worker-pages/other.md: older than the rules' in stale.stderr and '--refresh' in stale.stderr, f'pages older than a rule: {stale}')
        run('--refresh')
        check('§ Tie a boat). [`references/boats.md § Tie a boat`]' in (root / ct.worker_page('other')).read_text(), f'a pointer to the rule above names its page: {(root / ct.worker_page("other")).read_text()}')
        (root / 'worker-pages/lunch.md').write_text('by hand')
        check('worker-pages/lunch.md: no longer generated' in run('--check').stderr and run('--refresh').returncode == 0
              and not (root / 'worker-pages/lunch.md').exists(), 'a page nobody generates goes')


def test_reworded_records_ignore_unprotected_files():
    import config_text as ct
    old = {'rules/a.md': 'Keep the cap at most 4.5 GiB.'}
    new = {'rules/a.md': 'Keep the cap at most 8.5 GiB.'}
    for path in ('README.md', 'bin/helper.py', 'contracts/example.py'):
        body = 'Reworded: '+path+' | REASON: | not a protected record'
        check(ct.line_problems(old, old, body) == [], 'unprotected record is ignored before syntax validation: '+path)
        check(any('missing Reworded' in error for error in ct.line_problems(old, new, body)), 'unprotected path cannot cover a missing protected sentence')
    wrong = 'Reworded: rules/other.md | wrong: another source | "4.5" -> "8.5"'
    check(any('missing Reworded' in error for error in ct.line_problems(old, new, wrong)), 'a protected sentence still needs its own source path')
    check(bool(ct.line_problems(old, new, 'Reworded: rules/a.md | REASON: | "4.5" -> "8.5"')), 'a placeholder never supplies a reason')
    unreadable = 'Reworded: rules/a.md | wrong: sample | old: "4.5" | new: "8.5"'
    valid = 'Reworded: rules/a.md | wrong: sample cap corrected | "4.5" -> "8.5"'
    missing = ct.line_problems(old, new, unreadable)
    check(any('missing Reworded' in error for error in missing) and any(unreadable in error for error in missing), 'unreadable record plus missing sentence refuses with its hint')
    check(ct.line_problems(old, new, unreadable+'\n'+valid) == [], 'a later valid record covers the missing sentence despite an unreadable record')
    check(ct.line_problems(old, old, unreadable) == [], 'an unreadable record alone never refuses retained content')
    chain = valid+'\nReworded: rules/a.md | wrong: revised sample cap | "8.5" -> "9.5"'
    final = {'rules/a.md':'Keep the cap at most 9.5 GiB.'}
    check(ct.line_problems(old, final, chain) == [], 'a record can change intermediate wording from the same range')
    check(bool(ct.line_problems(old, final, valid)), 'unresolved intermediate wording never passes')


def test_record_suggestions_are_exact_complete_and_unapproved():
    import config_text as ct
    cases = [
        ('Keep the cap at most 4.5 GiB.', 'Keep the cap at most 8.5 GiB.'),
        ('Merge a green PR yourself.', 'Never Merge a green PR yourself.'),
        ('Keep this. Remove the retired sentence. Keep that.', 'Keep this. Keep that.'),
        ('Keep 4 examples. Keep the cap at most 4 GiB.', 'Keep 4 examples. Keep the cap at most 8 GiB.'),
        ('Read `a.b` and "quoted" words.\nKeep the other\nwrapped instruction.', 'Read `c.d` and "quoted" words.\nKeep another\nwrapped instruction.'),
        ('| Rule | Keep the cap at most 4 |\n', '| Rule | Keep the cap at most 8 |\n'),
        ('Keep the retired sentence.\nKeep the retired sentence.\n', ''),
        ('# Retired heading\n\n- Retired instruction.\n', ''),
        ('# Previous heading\n\n- Keep the old item.\n', '# Current heading\n\n- Keep the new item.\n'),
    ]
    for before, after in cases:
        old, new = {'rules/a.md':before}, {'rules/a.md':after}
        records = ct.record_suggestions(old, new)
        check(bool(records), 'a changed sentence needs a ready record: '+before)
        check(bool(ct.line_problems(old, new, '\n'.join(records))), 'generated placeholder is refused')
        reasoned = '\n'.join(records).replace('| REASON: |', '| wrong: the sample content was incorrect |')
        check(ct.line_problems(old, new, reasoned) == [], 'exact suggested fragments cover every missing sentence: '+before)
        check(ct.record_suggestions(old, new, reasoned) == [], 'existing records are applied before suggesting more')
    records = ct.record_suggestions({'rules/a.md':'Keep the cap at most 4.5 GiB.'}, {'rules/a.md':'Keep the cap at most 8.5 GiB.'})
    check(records == ['Reworded: rules/a.md | REASON: | "4" -> "8"'], 'only the smallest changed piece is suggested')
    check(ct.record_suggestions({'rules/a.md':'Keep this.'}, {'references/moved.md':'Keep this.'}) == [], 'unchanged moved words need no record')
    with tempfile.TemporaryDirectory() as td:
        root = Path(td);git(root,'init','-q');git(root,'config','user.name','fixture');git(root,'config','user.email','fixture@example.invalid')
        (root/'rules').mkdir();(root/'rules/a.md').write_text('Keep the cap at most 4.5 GiB.')
        git(root,'add','.');git(root,'commit','-qm','seed');base = git(root,'rev-parse','HEAD')
        (root/'rules/a.md').write_text('Keep the cap at most 8.5 GiB.');git(root,'add','.');git(root,'commit','-qm','changed cap')
        command = [sys.executable, str(HERE/'config_text.py'), 'records', '--root', str(root), '--base', base]
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        check(result.returncode == 0 and result.stdout.strip() == records[0], 'records CLI prints the exact ready line')
        check(any('config_text.py records --root' in error for error in ct.range_problems(root,base)), 'landing refusal names the records command')
        body = result.stdout.replace('| REASON: |', '| wrong: the sample cap was incorrect |')
        git(root,'commit','--allow-empty','-qm',body)
        check(ct.range_problems(root,base) == [], 'a later reason commit covers the whole range')
        (root/'rules/a.md').write_text('Keep the cap at most 9.5 GiB.');git(root,'add','.')
        git(root,'commit','-qm','Reworded: rules/a.md | wrong: the sample changes again | "8.5" -> "9.5"')
        check(ct.range_problems(root,base) == [], 'real commits apply reasons oldest first, including intermediate words')
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        check(result.returncode == 0 and not result.stdout, 'records CLI uses the same chronological application')


def test_a_kpi_line_names_all_ten_only_on_work_written_under_the_rule():
    """A commit written before the rule, and waiting in the range, keeps the old rule; one written after names all ten."""
    with tempfile.TemporaryDirectory() as tmp:
        git(tmp, "init", "-q", "-b", "main")
        git(tmp, "config", "user.email", "fixture@example.com")
        git(tmp, "config", "user.name", "Fixture")
        def commit(name, body, text="x"):
            path = Path(tmp) / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
            git(tmp, "add", "-A")
            git(tmp, "commit", "-q", "-m", f"c\n\n{body}")
            return git(tmp, "rev-parse", "HEAD")
        base = commit("a.txt", "start")
        three = "KPI: speed +, quality =, coverage = (x)"
        before = commit("b.txt", three)
        check(mod.kpi_line_problems(tmp, base, "HEAD") == [], "a commit written before the rule was judged by it")
        rule = commit("bin/config-land-check.py", three, "def kpi_line_problems():\n    pass\n")
        got = mod.kpi_line_problems(tmp, base, "HEAD")
        check(len(got) == 2 and rule[:8] in got[0] and before[:8] not in " ".join(got) and "business" in got[0], f"all ten: {got}")
        printed = got[-1].split("`")[1] if got else ""
        check(printed.startswith("KPI:") and mod_names(printed) == [], f"the printed line is not itself accepted: {printed}")
        commit("c.txt", printed)
        check(len(mod.kpi_line_problems(tmp, "HEAD~1", "HEAD")) == 0, "a full line was refused")
        check(any("business" in p for p in mod.receipt_problems(f"{three}\n", tmp, base=base, head="HEAD")), "the check before queueing misses it")


def mod_names(line):
    sys.path.insert(0, str(HERE))
    import kpi
    return kpi.kpi_names_missing(line)


PARTS = 6  # one after another the cases need over ten minutes on a busy Mac; in 3 parts they outgrew the check's limit (29 Dec 2026)


def end_with_parent(parent):
    """A part whose starter was stopped at a time limit stops as well."""
    while os.getppid() == parent:
        time.sleep(1)
    os._exit(1)


def in_parts(cases):
    with ThreadPoolExecutor(PARTS) as pool:
        done = list(pool.map(lambda part: subprocess.run([sys.executable, __file__, str(part)], text=True, stdin=subprocess.DEVNULL,
                                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT), range(PARTS)))
    passed = sum(int(n) for d in done for n in re.findall(r"^config-land-check: (\d+) cases passed$", d.stdout, re.M))
    bad = [d.stdout for d in done if d.returncode]
    if bad or passed != cases:
        print("\n".join(bad) or f"FAIL: {passed} of {cases} cases ran")
        return 1
    print(f"config-land-check: {cases} cases passed")
    return 0


# GitHub's runners as a suite host: a real bare remote, the real secret scan and a stand-in `gh`; no network.
SUITE_STUB = """import json, sys
CATALOG = ['alpha', 'beta', 'gamma']
if '--selection-json' in sys.argv:
    print(json.dumps({'catalog': CATALOG, 'selected': CATALOG}))
    sys.exit()
ids = [sys.argv[i + 1] for i, a in enumerate(sys.argv) if a == '--only-id']
red = 'RED' in open('seed').read()
for cid in ids:
    if cid != 'beta' or not red:
        print('PASS  ' + cid)
    else:  # as the real suite says why: under its FAIL line, on stderr
        why = ['bin/made_up.test.py failed:', *('line %d' % n for n in range(80)), *(['AKIA' + 'QWERTYUIOP' + '234567'] if 'KEY' in open('seed').read() else []), '', '::set-output name=x::y', '##[error]boo' + chr(27), 'SUITE-PART {}']
        sys.stderr.write('FAIL  beta' + chr(10) + '      what beta holds' + chr(10) + '      -> ' + (chr(10) + ' ' * 9).join(why) + chr(10))
print('a detail under /made/up/path')
import os, subprocess  # as the real suite: what each took, in a file in the checkout's Git folder
where = subprocess.run(['git', 'rev-parse', '--absolute-git-dir'], capture_output=True, text=True).stdout.strip()
with open(os.path.join(where, 'agent-config-contract-durations.json'), 'w') as took:
    json.dump({cid: {'alpha': 90, 'beta': 5, 'gamma': 4}[cid] for cid in ids}, took)
sys.exit(int(red and 'beta' in ids))
"""


class GitHubFixture:
    """A config repo that carries the workflow, one commit ahead of its bare public remote, and the answers `gh` would give."""
    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.root, self.origin = self.tmp / "config", self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(self.tmp, "init", "-q", "-b", "main", str(self.root))
        for key, value in (("user.email", "t@example.invalid"), ("user.name", "t"), ("commit.gpgsign", "false")):
            git(self.root, "config", key, value)
        self.write("dotfiles/secret-scan.sh", (HERE.parent / "dotfiles" / "secret-scan.sh").read_text())
        self.write("hooks/config-contract.test.py", SUITE_STUB)
        self.write(".github/workflows/suite.yml", "on:\n  push:\n    branches: ['suite/**']\n")
        self.commit("seed", "fine\n", "chore: seed")
        git(self.root, "remote", "add", "origin", str(self.origin))
        git(self.root, "push", "-q", "origin", "main")
        git(self.root, "switch", "-q", "-c", "config-update/unit")
        self.commit("unit", "one\n", "fix: one unit")
        self.identity = self.tmp / "identity.json"
        self.identity.write_text(json.dumps({"privateNames": ["Zanzibar Widgets"]}))
        self.calls, self.visibility, self.conclusion, self.states = [], "PUBLIC", "success", ["queued", "in_progress", "completed"]
        self.broken, self.change, self.printed, self.carrier, self.message = False, lambda parts: parts, "", "", ""
        self.logs, self.left, self.kept, self.blips = [], {}, False, 0

    def write(self, name, text):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(text)

    def commit(self, name, text, subject):
        self.write(name, text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", subject)

    def head(self):
        return git(self.root, "rev-parse", "HEAD")

    def pushed(self):
        return git(self.origin, "for-each-ref", "--format=%(refname)", "refs/heads").split()

    def job_logs(self):
        """What the two runners' job logs would hold, made by the runner's own code from the pushed commit."""
        parts, said = [], []
        for share in range(2):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                mod.suite_part(str(self.root), f"{share}/2", self.carrier)
            *why, verdicts = out.getvalue().splitlines()
            parts.append(json.loads(verdicts.partition("SUITE-PART ")[2]))
            said.append(why)
        stamp = "2026-01-01T00:00:00.0000000Z "
        return ["\ufeff" + stamp + "setting up\n" + stamp + self.printed + "\n" + "".join(stamp + line + "\n" for line in said[part["part"]])
                + stamp + "SUITE-PART " + json.dumps(part) + "\n" for part in self.change(parts)]

    def gh(self, root, *args, timeout=60):
        self.calls.append(args)
        if args[:2] == ("repo", "view"):
            return json.dumps({"visibility": self.visibility})
        if args[:2] == ("api", "-X"):
            if args[2] == "DELETE" and self.kept and args[3].endswith("/9/logs"):
                raise subprocess.CalledProcessError(1, "gh")
            return ""
        if self.broken:
            raise subprocess.CalledProcessError(1, "gh")
        if self.blips and "/jobs" in args[1]:
            self.blips -= 1
            raise subprocess.CalledProcessError(1, "gh", stderr="gh: HTTP 502")
        if args[1].endswith("/jobs?per_page=100"):
            self.logs = self.job_logs()
            return json.dumps({"jobs": [{"id": i, "conclusion": "success"} for i in range(len(self.logs))]})
        if args[1].endswith("/logs"):
            return self.logs[int(args[1].split("/")[-2])]
        carrier = args[1].partition("head_sha=")[2]
        if carrier in self.left:  # a run a killed lander left behind
            return json.dumps({"workflow_runs": [{"id": 9, "head_sha": carrier, "status": self.left[carrier]}]})
        if subprocess.run(["git", "-C", str(self.origin), "cat-file", "-e", carrier], capture_output=True).returncode:
            return json.dumps({"workflow_runs": []})  # a push that never arrived started nothing
        if carrier != self.carrier:
            self.carrier = carrier
            self.message = git(self.origin, "show", "-s", "--format=%B", carrier)
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return json.dumps({"workflow_runs": [{"id": 7, "head_sha": carrier, "path": ".github/workflows/suite.yml",
                                              "status": state, "conclusion": self.conclusion if state == "completed" else None}]})

    def run(self, extra=(), timeout=30, **env):
        env = {"AGENT_IDENTITY_FILE": str(self.identity), "AGENT_LAND_GITHUB_POLL_S": "0.01",
               "AGENT_LAND_GITHUB_START_S": "5", "AGENT_LAND_SUITE_GITHUB": "", "AGENT_LAND_SUITE_HOST": "", **env}
        said = io.StringIO()
        with patch.dict(os.environ, env), patch.object(mod, "gh", self.gh), contextlib.redirect_stderr(said):
            result = mod.remote_suite(str(self.root), mod.GITHUB, list(extra), timeout)
        self.said = said.getvalue()
        return result

    def called(self, method, end):
        return any(call[:3] == ("api", "-X", method) and call[3].endswith(end) for call in self.calls)


@contextlib.contextmanager
def github_fixture():
    with tempfile.TemporaryDirectory() as tmp:
        yield GitHubFixture(tmp)


def test_github_runs_the_exact_commit_and_its_branch_is_deleted():
    with github_fixture() as fx:
        main, head = git(fx.origin, "rev-parse", "main"), fx.head()
        result = fx.run(["--only-id", "alpha", "--only-id", "gamma"])
        check(result is not None and result.returncode == 0, f"a green run gave no pass: {result} {fx.said}")
        if result is None:
            return
        run = mod.CriterionRun(result, ["alpha", "gamma"])
        check(not run.difference and run.verdicts == {"alpha": "PASS", "gamma": "PASS"}, f"verdicts: {run.verdicts}")
        check(f"Commit: {head}" in fx.message and "Only: alpha gamma" in fx.message, f"carried: {fx.message}")
        check(git(fx.origin, "rev-parse", f"{fx.carrier}^") == head and git(fx.origin, "rev-parse", f"{fx.carrier}^{{tree}}")
              == git(fx.root, "rev-parse", "HEAD^{tree}"), "what was pushed is not an empty commit on the commit under test")
        check(f"suite: {head[:12]}" in fx.message and f"suite/{head[:12]}" in fx.said, f"branch name: {fx.said}")
        check(fx.pushed() == ["refs/heads/main"] and git(fx.origin, "rev-parse", "main") == main,
              f"a suite branch is left, or main moved: {fx.pushed()}")
        check(not fx.called("POST", "/cancel") and not fx.called("DELETE", "/logs"), "a clean finished run was cancelled or lost its logs")
        check(not any("made/up/path" in log for log in fx.logs), "the runner printed the suite's own output into a public log")
        rows = [json.loads(line) for line in (fx.root / "state" / "orchestrator-log.jsonl").read_text().splitlines()]
        check([(r["t"], r["host"], r["code"]) for r in rows] == [("landing_suite", "github", 0)], f"no row for the run GitHub gave: {rows}")


def test_github_without_a_selection_runs_the_whole_catalog_and_one_red_part_is_red():
    with github_fixture() as fx:
        fx.commit("seed", "RED\n", "test: red")
        fx.conclusion = "failure"
        result = fx.run()
        check(result is not None and result.returncode == 1, f"a red part: {result} {fx.said}")
        if result is not None:
            run = mod.CriterionRun(result, ["alpha", "beta", "gamma"])
            check(not run.difference and run.verdicts == {"alpha": "PASS", "beta": "FAIL", "gamma": "PASS"}, f"verdicts: {run.verdicts}")
        check("Only:" not in fx.message and fx.pushed() == ["refs/heads/main"], f"{fx.message} {fx.pushed()}")


def test_the_next_run_is_split_by_what_each_criterion_took():
    with github_fixture() as fx:
        first = fx.run()
        check(first is not None and "Seconds:" not in fx.message, f"a split with nothing measured: {fx.message} {fx.said}")
        check(mod.github_seconds(str(fx.root)) == {"alpha": 90, "beta": 5, "gamma": 4}, f"kept: {mod.github_seconds(str(fx.root))}")
        fx.commit("unit", "two\n", "fix: another commit")
        second = fx.run()
        check(second is not None and "Seconds: alpha=90 beta=5 gamma=4" in fx.message, f"carried: {fx.message} {fx.said}")
        parts = [json.loads(log.split("SUITE-PART ")[1]) for log in fx.logs]
        check([sorted(p["verdicts"]) for p in parts] == [["alpha"], ["beta", "gamma"]], f"the long one is not alone: {parts}")
    ids = [f"c{n}" for n in range(20)]
    took = {cid: 1 + n % 7 for n, cid in enumerate(ids[:-2])} | {"c3": 100}
    shares = [mod.share_of(ids, took, part, 4) for part in range(4)]
    check(sorted(sum(shares, [])) == sorted(ids) and shares[0] == ["c3"], f"each exactly once, the longest alone: {shares}")
    check([mod.share_of(ids, {}, part, 4) for part in range(4)] == [ids[part::4] for part in range(4)], "without numbers: as before")
    even = [len(mod.share_of(ids, {"c0": 0, "c1": 0}, part, 4)) for part in range(4)]
    check(even == [5, 5, 5, 5], f"criteria measured as 0 seconds all went to one part: {even}")


def test_a_failed_criterion_says_why_and_no_line_of_it_is_a_command():
    with github_fixture() as fx:
        fx.commit("seed", "RED\n", "test: red")
        fx.conclusion = "failure"
        result, again = fx.run(), fx.run()
        said = getattr(result, "said", {}).get("beta", [])
        check(len(said) == 60 and said[0] == "bin/made_up.test.py failed:" and said[1] == "line 24",
              f"not the first and the last lines: {len(said)} {said[:2]} {fx.said}")
        check(said[-3:] == ["::set-output name=x::y", "## [error]boo ", "SUITE-PART {}"], f"the end: {said[-3:]}")
        lines = [line.partition("Z ")[2] for log in fx.logs for line in log.splitlines()]
        check(all(line.startswith(("SUITE-SAID beta | ", "SUITE-PART {")) or line in ("setting up", "") for line in lines)
              and not any("##[" in line for line in lines), f"a printed line stands on its own: {lines[-6:]}")
        run = result and mod.CriterionRun(result, ["alpha", "beta", "gamma"])
        check(run is not None and not run.difference and run.verdicts["beta"] == "FAIL", "what was said changed the verdicts")
        check(getattr(again, "said", None) == result.said, f"the kept result lost it: {again}")


def test_a_push_that_runs_out_of_time_leaves_no_branch_and_no_logs():
    real = subprocess.run

    def out_of_time(reaches):
        def run(cmd, *args, **kw):
            if "push" in cmd and str(cmd[-1]).partition(":")[0] and ":refs/heads/suite/" in str(cmd[-1]):
                if reaches:
                    real(cmd, *args, **kw)
                raise subprocess.TimeoutExpired(cmd, 120)
            return real(cmd, *args, **kw)
        return patch.object(mod.subprocess, "run", run)

    with github_fixture() as fx:
        fx.states = ["in_progress"]
        with out_of_time(True):
            check(fx.run() is None, "a push that ran out of time gave a result")
        check(fx.pushed() == ["refs/heads/main"], f"its branch is left: {fx.pushed()}")
        check(fx.called("POST", "/7/cancel") and fx.called("DELETE", "/7/logs"), f"its run kept its logs: {fx.calls[-3:]} {fx.said}")
    with github_fixture() as fx:  # it never arrived, and another lander's branch of this commit is there
        other = git(fx.root, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "suite: another lander's")
        git(fx.root, "push", "-q", "origin", f"{other}:refs/heads/suite/{fx.head()[:12]}")
        with out_of_time(False):
            check(fx.run() is None, "a push that never arrived gave a result")
        check(git(fx.origin, "rev-parse", f"suite/{fx.head()[:12]}") == other, "the other lander's branch moved or went")
        check("still there" not in fx.said, f"said to delete a branch that is not this lander's: {fx.said}")


def test_a_github_run_without_a_whole_result_is_never_a_pass_and_leaves_no_branch():
    def foreign(parts):
        return [dict(parts[0], sha="0" * 40), *parts[1:]]

    def all_foreign(parts):
        return [dict(p, sha="0" * 40) for p in parts]

    def broken(parts):
        return [dict(parts[0], sound=False), *parts[1:]]

    def short(parts):
        return [dict(parts[0], verdicts={"alpha": "PASS"}), *parts[1:]]
    cases = [("a lost part", dict(change=lambda parts: parts[:1])), ("one part of another commit", dict(change=foreign)),
             ("every part of another commit", dict(change=all_foreign)), ("a part whose suite broke", dict(change=broken)),
             ("a criterion in no part", dict(change=short)), ("no part at all", dict(change=lambda parts: [])),
             ("a cancelled run", dict(conclusion="cancelled")), ("red with every part green", dict(conclusion="failure")),
             ("an API error", dict(broken=True))]
    for label, how in cases:
        with github_fixture() as fx:
            for name, value in how.items():
                setattr(fx, name, value)
            result = fx.run()
            check(result is None, f"{label}: {result and result.stdout}")
            check(fx.pushed() == ["refs/heads/main"], f"{label}: a branch is left: {fx.pushed()}")
            check(fx.calls[0][:2] == ("repo", "view") and len(fx.calls) > 1, f"{label}: GitHub was never asked: {fx.calls}")


def test_a_finished_run_is_read_again_after_a_failed_read():
    with github_fixture() as fx:
        fx.blips = 2
        result = fx.run()
        check(result is not None and result.returncode == 0, f"two failed reads threw a green run away: {fx.said}")
    with github_fixture() as fx:
        fx.blips = 99
        check(fx.run() is None and "HTTP 502" in fx.said, f"it never gives up, or does not say why: {fx.said}")
        check(fx.blips == 96 and fx.pushed() == ["refs/heads/main"], f"three reads and no branch left: {99 - fx.blips} {fx.pushed()}")


def test_logs_that_hold_something_private_are_deleted_and_count_as_no_result():
    for label, printed in (("a private name", "cloned for Zanzibar Widgets"), ("a key", "AKIA" + "QWERTYUIOP234567")):
        with github_fixture() as fx:
            fx.printed = printed
            check(fx.run() is None, f"{label}: a result came back")
            check(fx.called("DELETE", "/7/logs") and "its logs are deleted" in fx.said, f"{label}: {fx.calls[-3:]} {fx.said}")
            kept = Path(mod.common_dir(str(fx.root))) / mod.GITHUB_REFUSED
            check(printed in kept.read_text() and kept.stat().st_mode & 0o777 == 0o600, f"{label}: no private copy to look at")


def test_a_failure_that_shows_a_key_hides_it_on_the_runner_and_keeps_the_run():
    with github_fixture() as fx:
        fx.commit("seed", "RED KEY\n", "test: red with a key")
        fx.conclusion = "failure"
        result = fx.run()
        said = getattr(result, "said", {}).get("beta", [])
        check(said.count(mod.HIDDEN) == 1 and "line 79" in said, f"the run was lost, the key shown or the reason hidden with it: {said[-6:]} {fx.said}")
        check(not any("QWERTYUIOP" in log for log in fx.logs), "the key is in the public log")
    with patch.dict(os.environ, PATH="/nowhere"):
        check(mod.looks_like_a_key("plain text"), "without the scanner a text counts as clean")
    with patch.object(mod, "looks_like_a_key", side_effect=lambda text: "\n" in text), github_fixture() as fx:  # only the lines together are one
        fx.commit("seed", "RED\n", "test: red")
        fx.conclusion = "failure"
        check(getattr(fx.run(), "said", None) == {"beta": [mod.HIDDEN]}, "a key over two lines was printed")


def test_a_github_run_that_does_not_start_or_end_is_cancelled_and_its_logs_go():
    with github_fixture() as fx:
        fx.states = ["queued"]
        began = time.monotonic()
        check(fx.run(AGENT_LAND_GITHUB_START_S="0.3") is None and time.monotonic() - began < 20, f"never started: {fx.said}")
        check("no start in" in fx.said and fx.called("POST", "/7/cancel") and fx.pushed() == ["refs/heads/main"], f"{fx.said} {fx.pushed()}")
    with github_fixture() as fx:
        fx.states = ["in_progress"]
        check(fx.run(timeout=1, AGENT_LAND_GITHUB_START_S="0.1") is None and "not through in time" in fx.said, f"never ends: {fx.said}")
        check(fx.called("POST", "/7/cancel") and fx.called("DELETE", "/7/logs") and fx.pushed() == ["refs/heads/main"],
              f"a run nobody read kept its logs: {fx.calls[-3:]}")


def test_what_a_killed_lander_left_goes_with_its_logs_at_the_next_run():
    def leftover(fx, name, age_s, status="completed"):
        when = str(int(time.time()) - age_s)
        with patch.dict(os.environ, GIT_COMMITTER_DATE=f"@{when} +0000"):
            sha = git(fx.root, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", f"suite: {name}")
        git(fx.root, "push", "-q", "origin", f"{sha}:refs/heads/suite/{name}")
        fx.left[sha] = status
        return sha

    with github_fixture() as fx:
        leftover(fx, "old", 3 * 3600, "in_progress")
        leftover(fx, "young", 600)
        check(fx.run() is not None, f"no result beside leftovers: {fx.said}")
        check(fx.pushed() == ["refs/heads/main", "refs/heads/suite/young"], f"leftovers: {fx.pushed()}")
        check(fx.called("POST", "/9/cancel") and fx.called("DELETE", "/9/logs"), f"the old run kept its logs: {fx.calls[:6]}")
    with github_fixture() as fx:  # this commit's own, past a run's budget: its logs first, then this run
        leftover(fx, fx.head()[:12], 26 * 60)
        check(fx.run() is not None and fx.called("DELETE", "/9/logs") and fx.pushed() == ["refs/heads/main"], f"{fx.said} {fx.pushed()}")
    with github_fixture() as fx:  # a younger one may be another machine's live run: it is left alone and nothing is pushed over it
        sha = leftover(fx, fx.head()[:12], 10 * 60, "in_progress")
        check(fx.run() is None and "refused" in fx.said, f"a live run's branch was taken: {fx.said}")
        check(git(fx.origin, "rev-parse", f"suite/{fx.head()[:12]}") == sha, "the other lander's branch moved or went")
        check(not fx.called("POST", "/9/cancel") and not fx.called("DELETE", "/9/logs"), f"its run was touched: {fx.calls}")
    with github_fixture() as fx:
        leftover(fx, "old", 3 * 3600)
        fx.kept = True
        check(fx.run() is not None, f"no result beside logs that stay: {fx.said}")
        check("refs/heads/suite/old" in fx.pushed() and "still public" in fx.said, f"a branch whose logs stay was dropped: {fx.said}")


def test_a_github_run_has_twenty_minutes_from_its_push():
    with github_fixture() as fx, patch.object(mod, "GITHUB_BUDGET_S", 0.5):
        fx.states = ["in_progress"]
        began = time.monotonic()
        check(fx.run(timeout=600) is None and time.monotonic() - began < 30, f"the budget did not end the run: {fx.said}")
        check("not through in time" in fx.said and fx.called("POST", "/7/cancel") and fx.pushed() == ["refs/heads/main"], fx.said)
    check(mod.GITHUB_BUDGET_S == 20 * 60, f"budget: {mod.GITHUB_BUDGET_S}")


def test_the_priority_turn_is_asked_only_when_work_starts_on_our_machines():
    """A real priority grant: a whole GitHub result needs no turn and a free server none; nothing starts on this machine
    while the priority is held."""
    catalog = ["alpha", "beta", "gamma"]

    def run(github, held, server=None):
        started = []

        def local(root, *options, timeout):
            if "--selection-json" in options:
                return subprocess.CompletedProcess([], 0, json.dumps({"catalog": catalog, "selected": catalog}), "")
            started.append("here")
            return subprocess.CompletedProcess([], 0, "".join(f"PASS  {c}\n" for c in catalog if c in options or "--only-id" not in options), "")

        def remote(root, host, extra, timeout):
            if host != "github":
                started.append(host)
                return subprocess.CompletedProcess([], 0, "".join(f"PASS  {c}\n" for c in catalog), "")
            return github and subprocess.CompletedProcess([], 1 if "FAIL" in github else 0, github, "")
        with github_fixture() as fx:
            capacity = fx.tmp.resolve() / "capacity"
            capacity.mkdir(mode=0o700)
            (capacity / "pressure.json").write_text(json.dumps({"load": 0, "cores": 8, "idle": 100}))
            env = dict(AGENT_LAND_CAPACITY_ROOT=str(capacity), LOCAL_CAPACITY_PRESSURE_JSON=str(capacity / "pressure.json"),
                       AGENT_LAND_SUITE_HOST="" if server else "github", AGENT_LAND_SUITE_GITHUB="")
            with patch.dict(os.environ, env), patch.object(mod, "supports_exact_ids", return_value=True), \
                    patch.object(mod, "local_suite", local), patch.object(mod, "remote_suite", remote), \
                    patch.object(mod, "suite_host", return_value=server or "github"), \
                    patch.object(mod, "calm_host", side_effect=lambda first: first), \
                    patch.object(mod, "remote_machines", return_value=[server] if server else []), \
                    patch.object(mod, "refuses", return_value=None), contextlib.redirect_stderr(io.StringIO()):
                if held:
                    subprocess.run([sys.executable, str(HERE / "local-capacity.py"), "--root", str(capacity), "prioritize",
                                    "--owner", "914113e1", "--minutes", "30", "--workspace", "/"], check=True,
                                   capture_output=True, text=True)
                try:
                    with mod.landing_lock(str(fx.tmp / "landing.lock"), 5, {"root": str(fx.root), "branch": "b"}):
                        return mod.run_suite(str(fx.root), timeout=30).returncode, started
                except mod.Deferred:
                    return "waits", started
    green = "".join(f"PASS  {c}\n" for c in catalog)
    left = green.replace("PASS  beta", "FAIL  beta")
    for label, how, want in (("a whole result, priority held", (green, True), (0, [])),
                             ("no result, priority held", (None, True), ("waits", [])),
                             ("leftovers, priority held", (left, True), ("waits", [])),
                             ("no result, a free server, priority held", (None, True, "box"), (0, ["box"])),
                             ("no result, no priority", (None, False), (0, ["here"])),
                             ("leftovers, no priority", (left, False), (0, ["here"])),
                             ("no result, a server, no priority", (None, False, "box"), (0, ["box"]))):
        got = run(*how)
        check(got == want, f"{label}: {got}, not {want}")
    with github_fixture() as fx:  # what GitHub left last time does not start here beside its next run
        started = []
        with patch.dict(os.environ, AGENT_LAND_SUITE_HOST="github"), patch.object(mod, "supports_exact_ids", return_value=True), \
                patch.object(mod, "host_gaps", return_value=["beta"]), patch.object(mod, "remote_suite",
                    side_effect=lambda *a: subprocess.CompletedProcess([], 0, green, "")), \
                patch.object(mod, "local_suite", side_effect=lambda root, *o, timeout: started.append(o) or subprocess.CompletedProcess(
                    [], 0, json.dumps({"catalog": catalog, "selected": catalog}), "")), contextlib.redirect_stderr(io.StringIO()):
            code = mod.run_suite(str(fx.root), timeout=30).returncode
        check(code == 0 and len(started) == 1, f"something started here beside the GitHub run: {code} {started}")


def test_githubs_whole_result_is_reused_for_the_same_commit_and_criteria_only():
    two = ["--only-id", "alpha", "--only-id", "gamma"]

    def asked(fx, extra=()):
        before = len(fx.calls)
        result = fx.run(extra)
        return result, len(fx.calls) > before

    with github_fixture() as fx:
        first, ran = asked(fx, two)
        again, ran_again = asked(fx, ["--only-id", "gamma", "--only-id", "alpha"])
        check(first is not None and ran and again is not None and not ran_again, f"not reused: {ran} {ran_again} {fx.said}")
        check(again is not None and first is not None and (again.returncode, again.stdout) == (first.returncode, first.stdout), "another result")
        check(asked(fx)[1], "a result for two criteria stood for the whole catalog")
        fx.commit("unit", "two\n", "fix: another commit")
        check(asked(fx, two)[1], "a result crossed to another commit")
        path = fx.root / ".git" / "agent-config-github-results.json"
        kept = json.loads(path.read_text())["results"]
        path.write_text(json.dumps({"results": [dict(e, epoch=e["epoch"] - 25 * 3600) for e in kept]}))
        check(len(kept) == 3 and asked(fx, two)[1], f"a result older than a day stood: {len(kept)}")
        check(len(json.loads(path.read_text())["results"]) == 1, "old results were not removed")
    with github_fixture() as fx:
        fx.change = lambda parts: parts[:1]
        check(asked(fx)[0] is None, "a partial run gave a result")
        fx.change = lambda parts: parts
        result, ran = asked(fx)
        check(ran and result is not None, f"a partial result was kept: {ran} {fx.said}")


def test_a_held_priority_is_waited_for_with_no_lock_and_github_is_not_run_twice():
    """run(): the leftovers of a GitHub run meet a real priority grant under a lock. The lander waits in place, with no
    lock, starts over with GitHub's kept result and ends green; an exit 75 would have used one of the queue's attempts."""
    catalog = ["alpha", "beta", "gamma"]
    real = mod.yield_to_priority
    with github_fixture() as fx:
        fx.commit("seed", "RED\n", "test: red")
        fx.conclusion = "failure"
        capacity = fx.tmp.resolve() / "capacity"
        capacity.mkdir(mode=0o700)
        (capacity / "pressure.json").write_text(json.dumps({"load": 0, "cores": 8, "idle": 100}))
        grant = [sys.executable, str(HERE / "local-capacity.py"), "--root", str(capacity), "prioritize", "--owner", "914113e1", "--workspace", "/"]
        waits, here = [], []

        def turn(probe=False):
            if probe:
                return real(probe=True)
            waits.append(mod._HELD)
            subprocess.run([*grant, "--clear"], check=True, capture_output=True, text=True)

        def local(root, *options, timeout):
            if "--selection-json" in options:
                return subprocess.CompletedProcess([], 0, json.dumps({"catalog": catalog, "selected": catalog}), "")
            here.append(options)
            return subprocess.CompletedProcess([], 0, "PASS  beta\n", "")

        def landing():
            with mod.landing_lock(str(fx.tmp / "landing.lock"), 5, {"root": str(fx.root), "branch": "b"}):
                return mod.run_suite(str(fx.root), timeout=30).returncode
        env = {"AGENT_LAND_CAPACITY_ROOT": str(capacity), "LOCAL_CAPACITY_PRESSURE_JSON": str(capacity / "pressure.json"),
               "AGENT_IDENTITY_FILE": str(fx.identity), "AGENT_LAND_GITHUB_POLL_S": "0.01",
               "AGENT_LAND_SUITE_GITHUB": "", "AGENT_LAND_SUITE_HOST": "github"}
        with patch.dict(os.environ, env), patch.object(mod, "gh", fx.gh), patch.object(mod, "main", landing), \
                patch.object(mod, "supports_exact_ids", return_value=True), patch.object(mod, "local_suite", local), \
                patch.object(mod, "yield_to_priority", turn), contextlib.redirect_stderr(io.StringIO()) as said:
            subprocess.run([*grant, "--minutes", "30"], check=True, capture_output=True, text=True)
            code = mod.run()
        views = sum(call[:2] == ("repo", "view") for call in fx.calls)
        check(code == 0 and waits == [0] and len(here) == 1, f"waited in place: exit {code}, waits {waits}, ran here {here} {said.getvalue()}")
        check(views == 1, f"GitHub ran {views} times for one commit")


def test_nothing_is_pushed_that_may_not_be_public():
    def name(fx):
        fx.commit("unit", "for Zanzibar Widgets\n", "fix: two")

    def name_in_history(fx):
        name(fx)
        fx.commit("unit", "for a customer\n", "fix: three")

    def name_in_message(fx):
        fx.commit("unit", "two\n", "fix: for Zanzibar Widgets")

    def by_hand(fx):
        git(fx.root, "switch", "-q", "-c", "config-update/by-hand-looser")

    def by_hand_merged(fx):
        git(fx.root, "branch", "config-update/by-hand-looser")
        fx.commit("unit", "two\n", "fix: on top of it")

    def private(fx):
        fx.visibility = "PRIVATE"

    def no_list(fx):
        fx.identity.unlink()
    for case in (name, name_in_history, name_in_message, by_hand, by_hand_merged, private, no_list):
        with github_fixture() as fx:
            case(fx)
            check(fx.run() is None, f"{case.__name__}: a result came back")
            check(fx.pushed() == ["refs/heads/main"] and not fx.carrier, f"{case.__name__}: something was pushed: {fx.said}")
            check("nothing pushed" in fx.said or "public repository only" in fx.said, f"{case.__name__}: {fx.said}")


def test_a_landing_reads_each_commit_and_stops_without_the_list_of_names():
    """29 Dec 2026, by an outside reader: a name put in by one commit and taken out by the next passed, as did any name on a
    machine whose list could not be read."""
    with tempfile.TemporaryDirectory() as tmp:
        fx = GitHubFixture(tmp)
        base = git(fx.root, "rev-parse", "origin/main")

        def said(identity=None):
            out = io.StringIO()
            with patch.dict(os.environ, AGENT_IDENTITY_FILE=str(identity or fx.identity)), contextlib.redirect_stderr(out):
                try:
                    mod.secret_scan(str(fx.root), base, git(fx.root, "rev-parse", "HEAD"))
                except SystemExit:
                    return out.getvalue()
            return "passed"

        assert said() == "passed", f"a clean landing was stopped: {said()}"
        broken = Path(tmp) / "broken.json"
        broken.write_text("{")
        for unreadable in (broken, Path(tmp) / "absent.json"):
            assert "private names cannot be checked" in said(unreadable), "a landing without a readable list of names passed"
        fx.commit("unit", "for zanzibar-widgets\n", "fix: name it")
        fx.commit("unit", "for a customer\n", "fix: take it out")
        first = git(fx.root, "rev-parse", "HEAD~1")
        assert f"commit {first[:12]} holds it" in said(), f"a name that only the history holds passed: {said()}"


def test_a_merge_of_main_is_read_against_main_and_a_clean_commit_is_read_once():
    with tempfile.TemporaryDirectory() as tmp:
        fx = GitHubFixture(tmp)
        git(fx.root, "switch", "-q", "main")
        fx.commit("shop", "for Zanzibar Widgets\n", "chore: main holds a name that was listed later")
        git(fx.root, "push", "-q", "origin", "main")
        git(fx.root, "switch", "-q", "config-update/unit")
        git(fx.root, "merge", "-q", "--no-edit", "main")
        ran, during = [], []
        real = subprocess.run

        def run(argv, *a, **k):
            if isinstance(argv, list) and "--range" in argv:
                ran.append(argv[-1])
                while during:
                    during.pop()()
            return real(argv, *a, **k)

        def scan(**more):
            ran.clear()
            with patch.dict(os.environ, {"AGENT_IDENTITY_FILE": str(fx.identity), **more}), patch.object(mod.subprocess, "run", run), \
                    contextlib.redirect_stderr(io.StringIO()):
                try:
                    mod.secret_scan(str(fx.root), git(fx.root, "rev-parse", "origin/main"), git(fx.root, "rev-parse", "HEAD"))
                except SystemExit:
                    return "stopped"
            return len(ran)

        assert scan(SKIP_IDENTITY_GUARD="1") == 3 and scan() == 3, "an exception was kept as clean"
        assert scan() == 1, "commits that passed were read again"
        fx.identity.write_text(json.dumps({"privateNames": ["Zanzibar Widgets", "Another Shop"]}))
        assert scan() == 3, "a new list of names did not read them again"
        fx.identity.write_text(json.dumps({"privateNames": ["A Third Shop"]}))
        during.append(lambda: fx.identity.write_text(json.dumps({"privateNames": ["Zanzibar Widgets", "A Fourth Shop"]})))
        assert scan() == 3 and scan() == 3, "a name listed while the scan ran counted as looked for"
        Path(mod.clean_file(str(fx.root), str(fx.identity))).write_bytes(b"\xff\xfe")
        assert scan() == 3, "a memory that is no text stopped the landing"
        here = os.getcwd()
        try:
            os.chdir(fx.tmp)
            git(fx.root, "commit", "-q", "--allow-empty", "-m", "fix: for Zanzibar Widgets")
            assert scan(AGENT_IDENTITY_FILE=fx.identity.name) == "stopped", "a list named by a relative path was not read"
        finally:
            os.chdir(here)
        git(fx.root, "reset", "-q", "--hard", "HEAD~1")
        (fx.root / "unit").write_text("for Zanzibar Widgets\n")
        git(fx.root, "commit", "-q", "--amend", "-a", "--no-edit")
        assert scan() == "stopped", "a name put in while merging passed"


def test_github_comes_first_then_the_machines_and_it_can_be_left_out():
    with github_fixture() as fx, patch.dict(os.environ, {"AGENT_LAND_SUITE_HOST": "", "AGENT_LAND_SUITE_GITHUB": ""}):
        check(mod.github_first(str(fx.root)), "a commit with the workflow did not go to GitHub")
        for host, switch, want in (("local", "", False), ("box", "", False), ("", "off", False), ("github", "off", True)):
            os.environ.update(AGENT_LAND_SUITE_HOST=host, AGENT_LAND_SUITE_GITHUB=switch)
            check(mod.github_first(str(fx.root)) is want, f"host {host!r}, switch {switch!r}")
        check(mod.suite_host() == "github", "AGENT_LAND_SUITE_HOST=github does not name it")
        os.environ.update(AGENT_LAND_SUITE_HOST="", AGENT_LAND_SUITE_GITHUB="")
        git(fx.root, "rm", "-q", ".github/workflows/suite.yml")
        git(fx.root, "commit", "-q", "-m", "chore: no workflow")
        check(not mod.github_first(str(fx.root)), "a commit without the workflow went to GitHub")
        ran, answers = [], {}
        with patch.object(mod, "suite_host", return_value="a"), patch.object(mod, "calm_host", side_effect=lambda first: first), \
                patch.object(mod, "remote_machines", return_value=["a", "b"]), patch.object(mod, "refuses", return_value=None), \
                patch.object(mod, "remote_suite", side_effect=lambda _root, host, *_: ran.append(host) or answers.get(host)):
            for answers, want, order in (({"github": "G"}, ("github", "G"), ["github"]),
                                         ({"a": "A"}, ("a", "A"), ["github", "a"]), ({"b": "B"}, ("b", "B"), ["github", "a", "b"])):
                ran.clear()
                got = mod.remote_somewhere("/r", "github", [], 1)
                check(got == want and ran == order, f"{answers}: {got}, asked {ran}")


def test_what_github_skips_runs_on_a_machine_of_ours_or_the_landing_waits():
    catalog = ["alpha", "beta", "gamma"]

    def lines(ids, skip, red):
        said = "".join(f"SKIP  {c}: not here\n" if c in skip else f"FAIL  {c}\n" if c in red else f"PASS  {c}\n" for c in ids)
        return subprocess.CompletedProcess([], int(bool(set(ids) & set(red))), said, "")

    def named(options):
        return [options[i + 1] for i, a in enumerate(options) if a == "--only-id"] or catalog

    def run(github, here=((), ()), there=((), ()), machines=("box",)):
        asked = []

        def local(root, *options, timeout):
            if "--selection-json" in options:
                return subprocess.CompletedProcess([], 0, json.dumps({"catalog": catalog, "selected": catalog}), "")
            return lines(named(options), *here)

        def remote(root, host, extra, timeout):
            if host == "github":
                got = lines(catalog, *github)
                got.said = {"beta": [f"why {n}" for n in range(7)]}
                return got
            asked.append((host, named(extra)))
            return None if there is None else lines(named(extra), *there)
        said, code, waits = io.StringIO(), None, ""
        with github_fixture() as fx, patch.dict(os.environ, AGENT_LAND_SUITE_HOST="github"), \
                patch.object(mod, "supports_exact_ids", return_value=True), patch.object(mod, "local_suite", local), \
                patch.object(mod, "remote_suite", remote), patch.object(mod, "remote_machines", return_value=list(machines)), \
                contextlib.redirect_stderr(said):
            try:
                code = mod.run_suite(str(fx.root), timeout=30).returncode
            except mod.Deferred as why:
                waits = str(why)
        return code, waits, asked, said.getvalue()
    skipped = (["beta"], [])
    code, waits, asked, said = run(skipped)
    check(code == 0 and not waits and not asked and "did not pass beta" in said, f"run here and named: {code} {waits} {asked} {said}")
    code, waits, asked, said = run(skipped, here=(["beta"], []))
    check(code == 0 and asked == [("box", ["beta"])] and "run on box" in said, f"run on a machine of ours: {code} {waits} {asked} {said}")
    for label, how in (("skipped there too", dict(there=(["beta"], []))), ("no machine", dict(machines=())),
                       ("the machine gives no result", dict(there=None))):
        code, waits, asked, said = run(skipped, here=(["beta"], []), **how)
        check(code is None and "waits: beta" in waits, f"{label}: a skip counted as passed, or the wait names nothing: {code} {waits}")
    code, waits, asked, said = run(([], ["beta"]), here=([], ["beta"]))
    check(code == 1 and not waits and "passed here" not in said, f"a real failure is a failure: {code} {waits} {said}")
    code, waits, asked, said = run(([], ["beta"]))
    check(code == 0 and "beta passed here, failed on GitHub:" in said and "why 6" in said and "why 2" in said and "why 1" not in said,
          f"why it failed there is not shown: {code} {said}")
    code, waits, asked, said = run((["alpha"], ["beta"]), here=(["alpha"], ["beta"]), machines=())
    check(code == 1 and not waits, f"a failure beside a skip is reported as the failure: {code} {waits}")


def test_a_runner_runs_its_share_of_the_commit_it_was_given():
    with github_fixture() as fx:
        head = fx.head()

        def carrier(*only, commit=head):
            said = "suite: x\n\nCommit: " + commit + ("\nOnly: " + " ".join(only) if only else "")
            return git(fx.root, "commit-tree", "HEAD^{tree}", "-p", head, "-m", said)

        def part(share, what):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = mod.suite_part(str(fx.root), share, what)
            return code, json.loads(out.getvalue().partition("SUITE-PART ")[2])
        code, said = part("1/2", carrier())
        check(code == 0 and said == {"sha": head, "part": 1, "of": 2, "total": 3, "sound": True, "verdicts": {"beta": "PASS"}, "seconds": {"beta": 5}},
              f"{code} {said}")
        code, said = part("1/2", carrier("gamma"))
        check(code == 0 and said["verdicts"] == {} and said["sound"], f"a share with nothing to run ran something: {said}")
        for bad in (carrier(commit="0" * 40), carrier("no-such-criterion")):
            try:
                part("0/2", bad)
                check(False, "a runner took a commit or a criterion it was not given")
            except SystemExit:
                pass


def main():
    tests = [test_a_kpi_line_names_all_ten_only_on_work_written_under_the_rule, test_a_change_to_the_open_asks_check_needs_its_saved_cases, test_the_preview_runs_the_added_package_gate_too, test_quotes_land_as_text_without_private_details, test_config_text_preserves_words_over_the_whole_landing_range, test_instruction_sentences_preserve_whole_obligations, test_reworded_records_ignore_unprotected_files, test_record_suggestions_are_exact_complete_and_unapproved,
             test_diff_preflight_names_missing_receipts, test_receipt_logging_failure_is_isolated, test_confirmed_landing_survives_unavailable_telemetry, test_mainstream_landing_logging_failure_is_isolated, test_acceptance_requires_named_pass_not_only_suite_exit_zero, test_mainstream_receipt_and_upfront_inventory_are_required, test_landing_requires_bounded_outcome_and_observe_fields, test_a_first_failure_keeps_what_it_said_when_the_rerun_passes, test_a_suite_on_another_machine_keeps_its_lock_while_it_works, test_a_stalled_holder_loses_the_lock_and_a_progressing_one_keeps_it, test_a_yielding_process_holds_no_lock, test_a_landing_takes_the_suite_lock_before_queued_validations, test_the_landing_lock_holder_rechecks_with_suite_priority, test_a_land_check_defers_its_suite_while_a_priority_is_held, test_a_non_home_machine_refuses_to_land, test_a_landing_that_adds_a_part_needs_a_glossary_row, test_every_kind_of_new_name_is_judged_and_only_new_ones, test_the_shipped_glossary_has_a_term_a_meaning_and_a_source_per_row, test_a_landing_without_a_kpi_line_is_refused, test_a_landing_without_evidence_or_practice_is_refused, test_a_code_landing_without_a_reuse_table_is_refused, test_two_landers_validate_in_parallel_and_both_land, test_suites_run_on_a_remote_linux_machine_unless_local, test_remote_reuses_present_head_and_transfers_only_missing_objects, test_a_criterion_the_host_fails_is_decided_here, test_finished_units_land_on_affected_criteria_only, test_a_post_merge_failure_reverts_the_landing_and_reports, test_three_landings_start_one_post_merge_not_three, test_a_failing_range_reverts_only_the_landing_that_first_fails, test_a_criterion_red_before_the_range_reverts_nothing, test_a_post_merge_exit_naming_no_criterion_is_never_reverted, test_a_post_merge_failure_that_passes_its_rerun_is_kept, test_the_post_merge_run_starts_from_the_main_checkout, test_a_green_landing_starts_the_restarts_and_never_waits_or_fails_for_them, test_parallel_landers_on_one_file_rerun_the_full_suite_under_the_lock, test_timeout_ends_non_zero_and_names_holder, test_the_suite_never_runs_on_a_ruled_out_machine, test_host_hand_backs_start_here_while_the_host_runs, test_cached_selection_is_read_only_and_empty_overlap_runs_no_checks, test_a_new_rule_line_needs_his_words_or_a_source, test_rule_words_are_judged_over_the_whole_landing, test_his_words_in_a_commit_body_hold_no_private_name, test_a_quote_of_a_rule_is_no_private_detail, test_a_landing_with_a_wordless_rule_is_refused, test_a_landing_keeps_the_clauses_a_reader_must_see,
             test_protocol_attempts_require_complete_current_verdicts, test_out_of_time_on_the_host_is_no_host_gap, test_the_follow_up_of_a_landing_outlives_its_worktree, test_reference_scope_fallback_and_foreign_outer_verdict,
             test_required_reference_expiry_retries_exact_scope_and_optional_expiry_is_observed,
             test_mixed_reference_timeout_cannot_revert_a_landing,
             test_timeout_then_one_assertion_has_no_rollback_confirmation, test_post_merge_expiry_retry_uses_original_budget,
             test_the_rule_cutter_covers_every_byte_of_a_page, test_a_rule_without_a_row_is_refused_and_one_command_repairs_the_map,
             test_the_rule_map_shows_owners_and_what_a_role_never_needs, test_a_log_that_cannot_be_written_never_stops_the_refresh,
             test_the_worker_pages_hold_every_rule_once_in_its_own_words, test_the_worker_pages_follow_the_rules,
             test_native_runner_separates_diagnostics_and_platform_skips_from_full_passes,
             test_post_merge_checks_pass_with_a_marshal_parent,
             test_killed_holder_releases_the_lock, test_main_change_to_the_reviewed_lines_needs_a_new_review,
             test_main_change_elsewhere_in_a_touched_file_keeps_the_review,
             test_a_moved_line_needs_a_new_review_and_a_merge_elsewhere_does_not,
             test_a_server_that_gets_too_little_processor_time_hands_the_suite_to_the_next,
             test_a_host_that_gives_no_result_hands_the_suite_to_the_next_one_not_to_this_machine,
             test_two_branches_editing_one_file_both_survive_and_a_clash_stops,
             test_a_recorded_pass_on_the_same_tree_is_reused, test_a_pass_on_another_tree_or_a_stale_one_runs_the_suite,
             test_a_landing_records_its_own_pass, test_an_agent_cannot_land_a_looser_guard_past_the_queue, test_a_branch_checked_before_queuing_is_not_checked_again, test_a_timeout_under_load_retries_once,
             test_load_timeout_criteria_are_retried_alone, test_nested_fail_lines_are_not_criteria_and_empty_retry_cannot_pass, test_a_preland_flake_passes_its_rerun_and_a_real_break_does_not,
             test_a_quick_red_ends_the_check_before_the_long_run, test_a_stacked_unit_is_judged_on_its_own_commits,
             test_a_failed_criterion_says_why_and_no_line_of_it_is_a_command, test_the_next_run_is_split_by_what_each_criterion_took,
             test_a_push_that_runs_out_of_time_leaves_no_branch_and_no_logs,
             test_a_failure_that_shows_a_key_hides_it_on_the_runner_and_keeps_the_run,
             test_github_runs_the_exact_commit_and_its_branch_is_deleted, test_github_without_a_selection_runs_the_whole_catalog_and_one_red_part_is_red,
             test_a_github_run_without_a_whole_result_is_never_a_pass_and_leaves_no_branch, test_a_finished_run_is_read_again_after_a_failed_read, test_a_github_run_that_does_not_start_or_end_is_cancelled_and_its_logs_go,
             test_nothing_is_pushed_that_may_not_be_public, test_a_landing_reads_each_commit_and_stops_without_the_list_of_names,
             test_a_merge_of_main_is_read_against_main_and_a_clean_commit_is_read_once, test_github_comes_first_then_the_machines_and_it_can_be_left_out,
             test_a_runner_runs_its_share_of_the_commit_it_was_given, test_logs_that_hold_something_private_are_deleted_and_count_as_no_result,
             test_what_github_skips_runs_on_a_machine_of_ours_or_the_landing_waits,
             test_what_a_killed_lander_left_goes_with_its_logs_at_the_next_run, test_a_github_run_has_twenty_minutes_from_its_push,
             test_the_priority_turn_is_asked_only_when_work_starts_on_our_machines,
             test_githubs_whole_result_is_reused_for_the_same_commit_and_criteria_only,
             test_a_held_priority_is_waited_for_with_no_lock_and_github_is_not_run_twice]
    if len(sys.argv) == 1:
        return in_parts(len(tests))
    part = int(sys.argv[1])
    threading.Thread(target=end_with_parent, args=(os.getppid(),), daemon=True).start()
    for test in tests[part::PARTS]:
        try:
            test()
        except Exception as e:  # a crash in one case is a failure, not a skipped suite
            FAILS.append(f"{test.__name__} crashed: {e!r}")
    if FAILS:
        print("\n".join(f"FAIL: {f}" for f in FAILS))
        return 1
    print(f"config-land-check: {len(tests[part::PARTS])} cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
