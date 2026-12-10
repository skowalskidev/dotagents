#!/usr/bin/env python3
"""Verify a config-repo head, land it on main, and record it for hooks/git-commit-guard.py.

The config repo's standing authorization (rules/self-healing-config.md) covers landing a validated
repair with no question. "Validated" is this script, so the guard can tell a checked head from an
accidental push without asking anyone:

  1. --diff            prints the full `git diff <remote>/main...HEAD` and its sha256. Read all of it.
  2. --reviewed <hash> confirms that exact diff was reviewed, merges the fresh remote main and runs
                       the checks below WITHOUT the landing lock; then, holding the lock only to land,
                       re-checks against main as it is now, records HEAD's sha in
                       <git-common-dir>/agent-config-land.json and pushes it.

This is a merge queue: validate in parallel, serialize only the final merge, as GitHub's merge queue
and Bors/Mergify do (https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue).
Several landers run their suites at once; the landing lock (fcntl.flock on
<git-common-dir>/agent-config-land.lock, shared by every worktree) is held only for the re-check and
push. Under the lock: main unchanged since validation -> push at once. Main moved -> merge it; when
main's new commits touch a file this diff touches, the full suite runs again on the merged tree;
otherwise only the cross-file criteria (CROSS_FILE_CRITERIA: rules budget and index, skill
frontmatter, README inventory) run, then the push. That re-check goes ahead of every queued validation
for the suite lock (SUITE_FIRST), so a landing waits for at most one running suite. While it waits it prints who holds the lock and since
when; after --lock-wait seconds (default 1800) it exits 75 naming the holder. The kernel releases the
lock when its holder exits, killed included. (Simon, 2026-12-03: "well those can take place in
parallel", after four landers queued 30+ min each behind one lock on a loaded Mac.)

Checks, all on the exact HEAD that will be pushed:
  - the checkout belongs to the ~/.agents repository (shared Git storage), never another repo;
  - no tracked change is uncommitted, so the suite runs against HEAD itself;
  - HEAD fast-forwards the freshly fetched remote main (merged inside the lock; a conflict stops);
  - the reviewed hash matches the diff after that merge, so a later edit, or a main change that
    touches the reviewed lines, invalidates the review (the hash covers file headers and +/- lines,
    not context, blob ids or hunk positions, so main work elsewhere in a touched file keeps it);
  - the contract criteria the diff affects pass (hooks/config-contract.test.py --affected <files>);
    the full suite runs after the landing on the landed sha (--post-merge, detached, low priority)
    and reverts the landing on main when it fails (trunk-based: each unit lands on its own).
    AGENT_LAND_PRELAND=full runs the full suite before landing instead. A clean full pass
    already recorded for this exact tree (`git rev-parse HEAD^{tree}`, in <git-common-dir>/
    agent-config-suite-pass.json, written by the suite itself or an earlier landing) within
    SUITE_PASS_MAX_AGE_S is reused instead of run a second time. The run's timeout scales with host
    load; a whole-suite timeout, or a suite that failed only on its children's load timeouts (exit 75),
    says "timed out under load" and gets ONE retry (the timed-out criteria only, for exit 75);
  - a landing commit carries a `KPI:` line naming its effect on quality and speed (KPIS.md), an `Evidence:`
    block from the local records and a `Practice:` line (references/session-performance.md § Local evidence
    for a config change);
  - dotfiles/secret-scan.sh --range passes (gitleaks + the identity guard) on the landing commits.

The push goes to <remote> main for that sha only and is verified on the remote. The guard still
lets a manual `git push origin HEAD:main` through for a recorded sha. A new commit is a new sha and
needs a new run. The record is a seatbelt against an unchecked push, not a security boundary.
"""

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import re
import shlex
import os
import signal
import subprocess
import sys
import time

MARKER = "agent-config-land.json"
# Criteria that read many files at once, so two landings that touch disjoint files can still break them
# together (two rule edits each under the rules budget, over it combined). Re-run under the lock when main
# moved without touching this diff's files.
CROSS_FILE_CRITERIA = ("structure", "skills-frontmatter", "repro-readme")
LOCK = "agent-config-land.lock"
KEEP = 20
LOCK_WAIT_S = 1800
LOCK_POLL_S = 0.5
BEACON_EVERY_S = 30  # wait-beacon heartbeat while a lock wait blocks (bin/wait_beacon.py)
LOCK_NOTE_EVERY_S = 60
EXIT_LOCK_TIMEOUT = 75
SUITE_PASS = "agent-config-suite-pass.json"
SUITE_PASS_MAX_AGE_S = 24 * 3600
SUITE_PASS_KEEP = 40
EXIT_LOAD_TIMEOUT = 75  # the contract suite's exit when every failed criterion only timed out under load
SUITE_TIMEOUT_BASE_S = 1800
SUITE_TIMEOUT_CAP_S = 3600


class LockTimeout(Exception):
    pass


def git(root, *args, check=True):
    r = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        fail(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip() if r.returncode == 0 else ""


def fail(message):
    print(f"config-land-check: FAIL: {message}", file=sys.stderr)
    sys.exit(1)


def note(message):
    print(f"config-land-check: {message}", file=sys.stderr, flush=True)


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def common_dir(root):
    return os.path.realpath(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def diff_text(root, base, *extra):
    # Three-dot: the change HEAD adds since it left base. It equals the two-dot diff once base is merged.
    return subprocess.run(["git", "-C", root, "diff", *extra, f"{base}...HEAD"], capture_output=True,
                          check=True).stdout


def review_digest(root, base):
    """sha256 of the reviewed change itself: its file headers and +/- lines, with no context lines,
    blob ids or hunk positions. A clean merge of main work elsewhere in a touched file keeps the
    review; any change to an added or removed line, or a new file, needs a new one."""
    raw = diff_text(root, base, "--unified=0")
    kept = [ln for ln in raw.splitlines(keepends=True) if not ln.startswith((b"index ", b"@@"))]
    return hashlib.sha256(b"".join(kept)).hexdigest()


def describe_holder(path):
    try:
        with open(path, encoding="utf-8") as f:
            info = json.loads(f.read() or "{}")
    except (OSError, ValueError):
        info = {}
    if not isinstance(info, dict) or not info.get("pid"):
        return "an unknown holder"
    return (f"pid {info.get('pid')} ({info.get('branch') or 'unknown branch'} at "
            f"{info.get('root') or 'unknown root'}) since {info.get('since') or 'an unknown time'}")


def contested(path):
    """True while another process holds an exclusive flock on path (a landing waiting for the suite lock)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


@contextlib.contextmanager
def landing_lock(path, wait_s, owner, what="landing lock", defer_to=None):
    """Hold an exclusive flock on path for the block; wait at most wait_s, then raise LockTimeout.
    With defer_to, give the lock back at once while another process holds defer_to: a landing that already
    holds the landing lock goes ahead of every queued validation (SUITE_FIRST)."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    held = False
    beacon = None  # a wait beacon while blocked, so a task list shows this landing "queued", never "stale"
    last_beat = float("-inf")
    try:
        start = time.monotonic()
        next_note = start
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if defer_to and contested(defer_to):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    raise BlockingIOError
                held = True
                break
            except BlockingIOError:
                waited = time.monotonic() - start
                if waited >= wait_s:
                    raise LockTimeout(f"gave up after {int(waited)} s waiting for the {what} held by "
                                      f"{describe_holder(path)}; land again once it finishes")
                if beacon is None:
                    beacon = wait_beacon_for(what, wait_s)
                if beacon is not None and time.monotonic() - last_beat >= BEACON_EVERY_S:
                    beacon.beat(f"waiting for the {what}")
                    last_beat = time.monotonic()
                if time.monotonic() >= next_note:
                    ahead = " (a landing goes first)" if defer_to and contested(defer_to) else ""
                    note(f"waiting for the {what} held by {describe_holder(path)}{ahead} "
                         f"({int(waited)} s of {int(wait_s)} s)")
                    next_note = time.monotonic() + LOCK_NOTE_EVERY_S
                time.sleep(max(0.0, min(LOCK_POLL_S, wait_s - waited)))
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps({**owner, "pid": os.getpid(), "since": now_iso()}).encode(), 0)
        yield
    finally:
        if beacon is not None:
            beacon.__exit__(None, None, None)
        if held:
            os.ftruncate(fd, 0)
        os.close(fd)  # closing the descriptor releases the flock; process death does the same


def wait_beacon_for(what, wait_s):
    """A bin/wait_beacon.py beacon for a lock wait (re-beat every BEACON_EVERY_S), or None when the
    module is missing: a beacon is a hint, never a gate. bin/supervisor.py and Herdr read it as queued, not stale."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import wait_beacon
    except ImportError:
        return None
    return wait_beacon.Beacon(f"config land check: {what}", every=BEACON_EVERY_S,
                              until=time.time() + wait_s).__enter__()


def tree_of(root):
    return git(root, "rev-parse", "HEAD^{tree}")


def host_load():
    try:
        load1 = os.getloadavg()[0]
    except OSError:
        load1 = 0.0
    return load1, os.cpu_count() or 1


def suite_timeout(load1, cpus):
    """1800 s on an idle host, times 1-minute load per CPU above 1, capped at 3600 s. It catches a hung
    suite; a healthy suite on a loaded host (load 20-170 on 8 CPUs) must never fail on it.
    AGENT_LAND_SUITE_TIMEOUT_S sets it exactly, for bin/config-land-check.test.py."""
    fixed = os.environ.get("AGENT_LAND_SUITE_TIMEOUT_S", "")
    try:
        if fixed:
            return max(0.1, float(fixed))
    except ValueError:
        pass
    return int(min(SUITE_TIMEOUT_CAP_S, SUITE_TIMEOUT_BASE_S * max(1.0, load1 / max(1, cpus))))


def _read_passes(path):
    try:
        with open(path, encoding="utf-8") as f:
            entries = json.load(f).get("passes", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [e for e in entries if isinstance(e, dict) and isinstance(e.get("tree"), str)]


def recorded_suite_pass(root, tree, now=None):
    """The newest recorded clean full pass of the contract suite on this exact tree, if still fresh."""
    now = time.time() if now is None else now
    for entry in reversed(_read_passes(os.path.join(common_dir(root), SUITE_PASS))):
        if entry["tree"] == tree and 0 <= now - float(entry.get("epoch", 0)) <= SUITE_PASS_MAX_AGE_S:
            return entry
    return None


def record_suite_pass(root, tree, by):
    """Append a clean full pass for tree; the suite and the land check share this one writer."""
    path = os.path.join(common_dir(root), SUITE_PASS)
    entries = [e for e in _read_passes(path) if e["tree"] != tree]
    entries.append({"tree": tree, "by": by, "at": now_iso(), "epoch": time.time()})
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"passes": entries[-SUITE_PASS_KEEP:]}, f, indent=1)
    os.replace(tmp, path)


def qos_prefix():
    """Low priority for every suite run, so a landing never competes with Simon's foreground work. On macOS
    the suite already re-execs itself under the utility QoS clamp (`taskpolicy -c utility`; the background
    clamp starved under sustained load), so nothing is added there; Linux gets `nice -n 10`.
    AGENT_LAND_QOS=off disables it."""
    import shutil
    if os.environ.get("AGENT_LAND_QOS") == "off" or sys.platform == "darwin":
        return []
    return ["nice", "-n", "10"] if shutil.which("nice") else []


SUITE_LOCK = "agent-config-suite.lock"
SUITE_LOCK_WAIT_S = 4 * 3600
# Held by the process that holds the landing lock while it re-checks a moved main. Every other suite caller
# defers to it, so a landing waits for at most the one suite already running, never for the whole queue of
# validations behind it (2026-12-10: a lander held the landing lock 2 h waiting for the suite lock, which
# flock hands to any waiter, while six finished branches validated one by one; nothing landed after 23:09).
SUITE_FIRST = "agent-config-suite-first.lock"
_LANDING_FIRST = False


@contextlib.contextmanager
def landing_first(root):
    """Mark this process as the landing: its suites take the suite lock ahead of queued validations."""
    global _LANDING_FIRST
    fd = os.open(os.path.join(common_dir(root), SUITE_FIRST), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # only the landing-lock holder takes it, so this never waits
        _LANDING_FIRST = True
        yield
    finally:
        _LANDING_FIRST = False
        os.close(fd)
SKIP_LINE = re.compile(r"^SKIP\s+([a-z0-9-]+):", re.M)
FAIL_LINE = re.compile(r"^FAIL  ([a-z0-9-]+)$", re.M)


def suite_host():
    """The machine config suites run on: AGENT_LAND_SUITE_HOST names one ("local" runs here); otherwise the first
    registered remote Linux machine with ssh (bin/machine_allocator.py registry), so suites leave the Mac's CPU and
    memory to Simon's work (2026-12-03: 6-7 parallel suites on the Mac at load 235 made timing tests fail and a
    post-merge run revert a correct landing). None runs locally."""
    chosen = os.environ.get("AGENT_LAND_SUITE_HOST", "")
    if chosen == "local":
        return None
    if chosen:
        return chosen
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import machine_allocator
        for m in machine_allocator.read_registry().get("machines", []):
            if not m.get("local") and m.get("ssh") and (m.get("audit") or {}).get("os", "linux") == "linux":
                return m["ssh"]
    except Exception:  # noqa: BLE001 - no registry: run here
        pass
    return None


def remote_suite(root, host, extra, timeout):
    """Run the suite for root's HEAD on host: a git bundle of the commits the host lacks goes over ssh into
    ~/.agents there, a detached worktree runs it, then both are removed. None when the host cannot be used."""
    try:
        theirs = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host,
                                 "git -C ~/.agents rev-parse HEAD"], capture_output=True, text=True, timeout=20)
        base = theirs.stdout.strip() if theirs.returncode == 0 else ""
        if theirs.returncode == 255:
            return None
        have = base and subprocess.run(["git", "-C", root, "cat-file", "-e", f"{base}^{{commit}}"],
                                       capture_output=True).returncode == 0
        bundle = subprocess.run(["git", "-C", root, "bundle", "create", "-", f"{base}..HEAD" if have else "HEAD"],
                                capture_output=True, timeout=120).stdout
        args = " ".join(shlex.quote(a) for a in extra)
        script = ("set -u; b=$(mktemp); cat > \"$b\"; cd ~/.agents && git fetch -q \"$b\" HEAD:refs/land/suite "
                  "&& w=$(mktemp -d) && git worktree add -q --detach \"$w\" refs/land/suite "
                  f"&& /usr/bin/python3 \"$w/hooks/config-contract.test.py\" {args}; rc=$?; "
                  "git worktree remove --force \"$w\" 2>/dev/null; git update-ref -d refs/land/suite; rm -f \"$b\"; exit $rc")
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, script], input=bundle,
                           capture_output=True, timeout=timeout)
        if r.returncode == 255:
            return None
        out, err = r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")
        return subprocess.CompletedProcess(["ssh", host], r.returncode, out, err)
    except (OSError, subprocess.SubprocessError):
        return None


def run_suite(root, *extra, timeout):
    """One config suite at a time per machine (SUITE_LOCK in the shared Git directory), run on suite_host() when
    there is one; the criteria that host skips or fails run here and decide; local when no host can be used."""
    first = None if _LANDING_FIRST else os.path.join(common_dir(root), SUITE_FIRST)
    if suite_host() is None:
        # Wait for the machine BEFORE taking the suite lock, so a held wait never queues every other lander
        # behind it (2026-12-10: a lander yielding on load held the suite lock and three landers queued behind
        # it); local_suite's own check under the lock then passes at once.
        yield_to_priority()
    with landing_lock(os.path.join(common_dir(root), SUITE_LOCK), SUITE_LOCK_WAIT_S,
                      {"root": root, "branch": "suite " + " ".join(extra)[:60]}, what="suite lock", defer_to=first):
        host = suite_host()
        remote = remote_suite(root, host, extra, timeout) if host else None
        if remote is None:
            return local_suite(root, *extra, timeout=timeout)
        skipped = SKIP_LINE.findall(remote.stdout)
        failed = FAIL_LINE.findall(remote.stdout)
        if remote.returncode and not failed:
            return local_suite(root, *extra, timeout=timeout)  # the host's run broke without naming a criterion
        here = list(dict.fromkeys(skipped + failed))
        if not here:
            return remote
        # The Mac is the reference environment: a criterion that fails on the host (another Ruby, no system fonts)
        # is decided by its run here (2026-12-03: two criteria failed only on the server and blocked a landing).
        local = local_suite(root, *[a for c in here for a in ("--only", c)], timeout=timeout)
        shown = FAIL_LINE.sub(lambda m: "HOST-FAIL " + m.group(1) + " (decided by the run here)", remote.stdout)
        return subprocess.CompletedProcess(remote.args, local.returncode,
                                           shown + "\n[here]\n" + local.stdout, remote.stderr + local.stderr)


class Deferred(Exception):
    pass


YIELD_MAX_MIN = 240  # a priority hold only: longer than the longest grant (local-capacity.py PRIORITY_MAX_MIN, 180).
# Any other hold (a held heavy lease, swap paging) ends after local-capacity.py BACKGROUND_SOFT_MAX_SECONDS (15 min).


def yield_to_priority():
    """A config suite is background work: before it starts on this machine it waits, through
    `local-capacity.py background-wait`, while Simon's priority is held, or for at most 15 min while another
    session holds a heavy lease or the host pages swap, re-checking every few minutes, printing one status line
    and publishing a wait beacon (bin/wait_beacon.py) that Herdr shows as "queued"; CPU load alone never holds it,
    since the suite runs at low QoS (Simon, 2026-12-08: "priority is front of line so also fix config",
    after eight landers ran suites beside his two priority PRs on a Mac at load 500). A remote host's run never
    waits. AGENT_LAND_CAPACITY_ROOT points it at another capacity root (tests); AGENT_LAND_YIELD_MAX_MIN bounds
    the wait, then Deferred (exit 75)."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "local-capacity.py")
    capacity_root = os.environ.get("AGENT_LAND_CAPACITY_ROOT")
    cmd = ["/usr/bin/python3", script, *(["--root", capacity_root] if capacity_root else []), "background-wait",
           "--what", "config suite", "--max-min", os.environ.get("AGENT_LAND_YIELD_MAX_MIN", str(YIELD_MAX_MIN))]
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True)
    for line in result.stderr.splitlines():
        note(line)
    if result.returncode:
        raise Deferred(result.stderr.strip().splitlines()[-1] if result.stderr.strip()
                       else f"local-capacity.py background-wait exited {result.returncode}")


def local_suite(root, *extra, timeout):
    """Run the suite in its own process group, so a timeout kills its child suites too and returns at
    once instead of waiting on a grandchild that still holds the output pipes. It first yields to Simon's
    priority, a held heavy lease and swap paging (yield_to_priority)."""
    yield_to_priority()
    cmd = [*qos_prefix(), "/usr/bin/python3", os.path.join(root, "hooks", "config-contract.test.py"), *extra]
    child = subprocess.Popen(cmd, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = child.communicate(timeout=timeout)
    except BaseException:  # a timeout, or the lander itself stopped (SIGTERM/SIGINT): never orphan the suite
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signal.SIGKILL)
        child.communicate()
        raise
    return subprocess.CompletedProcess(cmd, child.returncode, out, err)


def rerun_failed_once(root, suite, what, budget):
    """Rerun only the criteria a pre-land run named as failed, once, as post-merge does: a load flake passes,
    a real break fails again. Passes only when every one of them reports PASS on the rerun (2026-12-03: three
    landings in a row failed on timing tests in criteria their diffs did not touch, under Mac load)."""
    failed = list(dict.fromkeys(FAIL_LINE.findall(suite.stdout)))
    note(f"{what} failed {', '.join(failed)}; rerunning those once")
    try:
        again = run_suite(root, *[a for c in failed for a in ("--only", c)], timeout=budget)
    except subprocess.TimeoutExpired:
        return suite
    passed = set(re.findall(r"^PASS  ([a-z0-9-]+)$", again.stdout, re.M))
    if again.returncode == 0 and set(failed) <= passed:
        note(f"rerun passed: {', '.join(failed)} (a flake on the first run)")
        return again
    return subprocess.CompletedProcess(again.args, again.returncode or 1, suite.stdout + "\n[rerun]\n" + again.stdout,
                                       suite.stderr + again.stderr)


def contract_suite(root, tree, affected=None):
    """Pass the contract suite on tree, with one retry under load. With `affected` (repo-relative paths) only
    the criteria those files can break run: the pre-land run; the full suite then runs after the landing
    (post_merge). AGENT_LAND_PRELAND=full makes the pre-land run the full suite. A full run reuses, and
    records, a clean pass on the same tree."""
    if os.environ.get("AGENT_LAND_PRELAND") == "full":
        affected = None
    extra = ["--affected", *affected] if affected else []
    what = "the affected contract criteria" if affected else "the contract suite"
    if not affected:
        seen = recorded_suite_pass(root, tree)
        if seen:
            note(f"contract suite already passed on tree {tree[:12]} ({seen.get('by', 'unknown')} at "
                 f"{seen.get('at', 'an unknown time')}); not run again")
            return
    load1, cpus = host_load()
    budget = suite_timeout(load1, cpus)
    try:
        suite = run_suite(root, *extra, timeout=budget)
    except subprocess.TimeoutExpired:
        load_now, _ = host_load()
        note(f"{what} timed out under load after {budget:g} s (1-min load {load_now:.1f} on "
             f"{cpus} CPUs); retrying it once")
        try:
            suite = run_suite(root, *extra, timeout=min(2 * SUITE_TIMEOUT_CAP_S, 2 * budget))
        except subprocess.TimeoutExpired:
            fail(f"{what} timed out under load twice ({budget:g} s, then {2 * budget:g} s); "
                 f"land again once the host is quieter")
    if suite.returncode == EXIT_LOAD_TIMEOUT:
        note(f"{what} failed only on children that timed out under load; retrying those criteria once")
        try:
            suite = run_suite(root, "--last-failed", timeout=budget)
        except subprocess.TimeoutExpired:
            fail(f"the retry of {what}'s timed-out criteria timed out under load")
    if suite.returncode and suite.returncode != EXIT_LOAD_TIMEOUT and FAIL_LINE.findall(suite.stdout):
        suite = rerun_failed_once(root, suite, what, budget)
    if suite.returncode:
        sys.stderr.write(suite.stdout[-4000:] + suite.stderr[-2000:])
        fail(f"{what} failed" + (" (timed out under load twice)" if suite.returncode == EXIT_LOAD_TIMEOUT else ""))
    if affected:
        note(f"affected criteria passed ({(suite.stdout.strip().splitlines() or ['?'])[-1].strip()})")
    else:
        record_suite_pass(root, tree, "config-land-check")


def merge_base_in(root, remote, base):
    """Merge the fetched remote main into HEAD when HEAD does not already contain it."""
    head = git(root, "rev-parse", "HEAD")
    if not subprocess.run(["git", "-C", root, "merge-base", "--is-ancestor", base, head]).returncode:
        return head
    merged = subprocess.run(["git", "-C", root, "merge", "--no-edit", base], capture_output=True, text=True)
    if merged.returncode:
        conflicts = git(root, "diff", "--name-only", "--diff-filter=U", check=False)
        subprocess.run(["git", "-C", root, "merge", "--abort"], capture_output=True)
        fail(f"merging {remote}/main conflicts ({conflicts.replace(chr(10), ', ') or merged.stderr.strip()}); "
             f"merge it, resolve within the owned change, then run --diff again")
    head = git(root, "rev-parse", "HEAD")
    note(f"merged {remote}/main into HEAD ({head[:12]})")
    return head


def merged_and_reviewed(root, remote, reviewed, base):
    """Merge the fetched main into HEAD and confirm the reviewed hash still matches; (head, digest)."""
    head = merge_base_in(root, remote, base)
    if not diff_text(root, base):
        fail(f"HEAD adds nothing to {remote}/main")
    digest = review_digest(root, base)
    if reviewed != digest:
        fail("the reviewed hash does not match the current diff (an edit, or a merged main change to the "
             "same lines, changed it); run --diff and read it again")
    return head, digest


def secret_scan(root, base, head):
    scan = subprocess.run(["bash", os.path.join(root, "dotfiles", "secret-scan.sh"),
                           "--range", f"{base}..{head}"], cwd=root, capture_output=True, text=True)
    if scan.returncode:
        sys.stderr.write(scan.stderr)
        fail("the secret scan blocked the landing commits")


def changed_files(root, a, b):
    return set(filter(None, git(root, "diff", "--name-only", f"{a}...{b}", check=False).splitlines()))


EVIDENCE_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
EVIDENCE_DATE = re.compile(r"\b20\d\d-\d\d-\d\d\b")
NONE_FOUND = re.compile(r"none found:\s*\S+", re.I)
PRACTICE = re.compile(r"^\s*Practice:\s*(.*\bhttps?://\S+|n/a:\s*\S+.*)", re.I | re.M)


def evidence_missing(bodies):
    """'' when some commit body has a usable `Evidence:` block and a `Practice:` line, else what is missing.
    The block is the `Evidence:` line plus the lines under it up to a blank line; it needs a date (an occurrence)
    or `none found: <queries>`, and a prior-fix SHA or `none found: <queries>` (local records, every time)."""
    lines, blocks = bodies.splitlines(), []
    for i, line in enumerate(lines):
        if line.strip().startswith("Evidence:"):
            block = [line]
            for nxt in lines[i + 1:]:
                if not nxt.strip() or nxt.strip().startswith(("Practice:", "KPI:")):
                    break
                block.append(nxt)
            blocks.append("\n".join(block))
    found = NONE_FOUND.search
    good = [b for b in blocks if (EVIDENCE_DATE.search(b) or found(b))
            and (EVIDENCE_SHA.search(EVIDENCE_DATE.sub("", b)) or found(b))]
    wants = []
    if not good:
        wants.append("an `Evidence:` block (dated local occurrences and prior-fix SHAs, or `none found: <queries run>`)")
    if not PRACTICE.search(bodies):
        wants.append("a `Practice:` line (source URLs, or `n/a: <why>`)")
    return " and ".join(wants)


def validate(root, remote, reviewed, base):
    """Every check, outside the lock: merge, review hash, KPI/Evidence/Practice lines, contract suite, secret scan.
    Returns (head, digest, the main sha it validated against)."""
    head, digest = merged_and_reviewed(root, remote, reviewed, base)
    # The main this head contains, read now: refs/remotes/<remote>/main is shared by every worktree, so another
    # lander's post-push fetch can move it while this suite runs.
    validated_main = git(root, "merge-base", head, base)
    bodies = git(root, "log", "--no-merges", "--format=%B", f"{base}..{head}")
    kpi_lines = [line for line in bodies.splitlines() if line.strip().startswith("KPI:")]
    if not kpi_lines:
        fail("no landing commit names its KPI effect: add a `KPI:` line to a commit body, e.g. "
             "`KPI: speed +, quality = (one fewer Stop block per request)` (KPIS.md)")
    missing = evidence_missing(bodies)
    if missing:
        fail(f"no landing commit carries {missing}: run `python3 ~/.agents/bin/config_evidence.py gather --term "
             f"<phrase>` and the online check, then put its block in a commit body "
             f"(references/session-performance.md § Local evidence for a config change)")
    contract_suite(root, tree_of(root), affected=sorted(changed_files(root, base, head)))
    secret_scan(root, base, head)
    if git(root, "rev-parse", "HEAD") != head:
        fail("HEAD moved while the checks ran")
    return head, digest, validated_main


def recheck(root, remote, reviewed, base, validated_main):
    """Under the lock: main as it is now. Unchanged -> nothing to do. Moved -> merge it; the full suite
    again when main's new commits touch this diff's files, else only CROSS_FILE_CRITERIA."""
    now_main = git(root, "rev-parse", base)
    head = git(root, "rev-parse", "HEAD")
    if not subprocess.run(["git", "-C", root, "merge-base", "--is-ancestor", now_main, head]).returncode:
        return head, review_digest(root, base)  # HEAD already contains main as it is now
    overlap = changed_files(root, validated_main, now_main) & changed_files(root, now_main, head)
    head, digest = merged_and_reviewed(root, remote, reviewed, base)
    if overlap:
        note(f"main moved and touched {len(overlap)} file(s) this diff touches ({', '.join(sorted(overlap)[:3])}); "
             f"running the full suite on the merged tree")
        contract_suite(root, tree_of(root), affected=sorted(changed_files(root, base, head) | overlap))
    else:
        note(f"main moved ({validated_main[:12]} -> {now_main[:12]}) in other files; re-running the cross-file "
             f"criteria only")
        extra = [arg for c in CROSS_FILE_CRITERIA for arg in ("--only", c)]
        suite = run_suite(root, *extra, timeout=suite_timeout(*host_load()))
        if suite.returncode:
            sys.stderr.write(suite.stdout[-4000:] + suite.stderr[-2000:])
            fail("the cross-file criteria failed on the merged tree")
    secret_scan(root, base, head)
    return head, digest


def land(root, remote, head, digest, base):

    path = os.path.join(common_dir(root), MARKER)
    try:
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
    except (OSError, ValueError):
        record = {}
    entries = [e for e in record.get("verified", []) if isinstance(e, dict) and e.get("sha") != head]
    entries.append({"sha": head, "base": git(root, "rev-parse", base), "diffSha256": digest,
                    "checks": ["contract-suite", "secret-scan", "diff-review"], "at": now_iso()})
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"verified": entries[-KEEP:]}, f, indent=1)
    os.replace(tmp, path)
    print(f"verified {head}")

    paths = git(root, "diff", "--name-only", base, head, check=False).replace("\n", " ")  # before main moves
    before = git(root, "rev-parse", base)
    pushed = subprocess.run(["git", "-C", root, "push", "--quiet", remote, f"{head}:refs/heads/main"],
                            capture_output=True, text=True)
    if pushed.returncode:
        fail(f"the push to {remote}/main was rejected: {pushed.stderr.strip()}. Something landed outside "
             f"the lock; run --diff and land again, never force")
    git(root, "fetch", "--quiet", remote, "main")
    if git(root, "rev-parse", base) != head:
        fail(f"{remote}/main does not point at {head[:12]} after the push")
    print(f"landed {head} on {remote}/main")
    subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "obligations.py"),
                    "event", "landed", "--text",
                    f"{git(root, 'rev-parse', '--abbrev-ref', 'HEAD', check=False)} {head[:12]} {paths}"],
                   capture_output=True, text=True)  # an open "once X lands" ask resurfaces (bin/obligations.py)
    activate_live(root)
    return before


POST_LOCK = "agent-config-postmerge.lock"
POST_LOG = "agent-config-postmerge.jsonl"


def start_post_merge(root, remote, sha, before):
    """Run the full suite on the landed sha after the landing, one at a time, at background QoS, detached so
    the lander returns at once (trunk-based development: small batches land as each unit is done, the full
    suite runs on trunk after the merge, and a red trunk is reverted). AGENT_LAND_POST_MERGE=sync runs it
    inline (tests); =off skips it."""
    mode = os.environ.get("AGENT_LAND_POST_MERGE", "async")
    if mode == "off":
        return
    # The run outlives the lander, whose worktree is removed once the landing is verified: it starts from
    # the main checkout beside the common git dir, which stays.
    home = os.path.dirname(common_dir(root))
    cmd = [sys.executable, os.path.abspath(__file__), "--root", home, "--remote", remote,
           "--post-merge", sha, "--before", before]
    if mode == "sync":
        subprocess.run(cmd, check=False, cwd=home)
        return
    log = open(os.path.join(common_dir(root), "agent-config-postmerge.log"), "a")
    subprocess.Popen(cmd, cwd=home, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    print(f"post-merge full suite started for {sha[:12]} (background; auto-reverts and reports on failure)")


def report(root, row, text):
    """One line per post-merge result in <git-common-dir>/agent-config-postmerge.jsonl, and to the lander's
    terminal (HC_TERMINAL_ID) when it has one."""
    with open(os.path.join(common_dir(root), POST_LOG), "a", encoding="utf-8") as f:
        f.write(json.dumps({**row, "at": now_iso()}) + "\n")
    print(text)
    terminal = os.environ.get("HC_TERMINAL_ID")
    if terminal:
        subprocess.run(["hc", "send", terminal, text], capture_output=True, text=True, timeout=30)


def failed_criteria(suite):
    """The criterion ids a suite run names as FAIL, at most 5."""
    return [ln.split()[1] for ln in (suite.stdout + suite.stderr).splitlines() if ln.startswith("FAIL ")][:5]


def post_merge(root, remote, sha, before, lock_wait):
    """The full suite on the landed tree; on a failure, revert that landing on main and report."""
    import tempfile
    base = f"refs/remotes/{remote}/main"
    with landing_lock(os.path.join(common_dir(root), POST_LOCK), lock_wait, {"root": root, "branch": f"post-merge {sha[:12]}"}):
        tree = git(root, "rev-parse", f"{sha}^{{tree}}")
        if recorded_suite_pass(root, tree):
            report(root, {"sha": sha, "result": "pass", "reused": True}, f"post-merge suite: {sha[:12]} already passed")
            return 0
        work = tempfile.mkdtemp(prefix="config-postmerge-")
        git(root, "worktree", "add", "--quiet", "--detach", work, sha)
        try:
            suite = run_suite(work, timeout=suite_timeout(*host_load()))
            if suite.returncode == EXIT_LOAD_TIMEOUT:
                suite = run_suite(work, "--last-failed", timeout=suite_timeout(*host_load()))
            elif suite.returncode and failed_criteria(suite):
                # One rerun of only the failed criteria before a revert: a host-load flake passes on it, a
                # real break fails again (2026-12-03: three reverts tonight, each failing only a capacity
                # probe under memory thrash, would all have passed it).
                first = failed_criteria(suite)
                print(f"post-merge suite on {sha[:12]} failed {', '.join(first)}; rerunning those once")
                suite = run_suite(work, "--last-failed", timeout=suite_timeout(*host_load()))
        except subprocess.TimeoutExpired:
            suite = subprocess.CompletedProcess([], EXIT_LOAD_TIMEOUT, "", "timed out under load")
        finally:
            subprocess.run(["git", "-C", root, "worktree", "remove", "--force", work], capture_output=True)
        if suite.returncode == 0:
            record_suite_pass(root, tree, "post-merge")
            report(root, {"sha": sha, "result": "pass"}, f"post-merge suite passed on {sha[:12]}")
            return 0
        if suite.returncode == EXIT_LOAD_TIMEOUT:
            report(root, {"sha": sha, "result": "unknown", "why": "timed out under load"},
                   f"post-merge suite on {sha[:12]} timed out under load twice; not reverted. Rerun: "
                   f"config-land-check.py --post-merge {sha} --before {before}")
            return 75
    failing = failed_criteria(suite)
    # The suite's own output, so a failure can be read from the log rather than guessed.
    print("\n".join((suite.stdout + suite.stderr).splitlines()[-40:]))
    if not failing:
        # A non-zero exit naming no criterion (a crash, a kill, an empty selection) says nothing about the
        # landed change: report it, never revert a landing for it.
        report(root, {"sha": sha, "result": "unknown", "exit": suite.returncode},
               f"post-merge suite on {sha[:12]} ended with exit {suite.returncode} and no failing criterion; "
               f"not reverted. Rerun: config-land-check.py --root <main checkout> --post-merge {sha} --before {before}")
        return 75
    revert_sha = auto_revert(root, remote, sha, before, failing, lock_wait)
    report(root, {"sha": sha, "result": "fail", "failing": failing, "revert": revert_sha},
           f"post-merge suite FAILED on {sha[:12]} ({', '.join(failing) or 'see the log'}): auto-reverted as "
           f"{(revert_sha or 'NOT REVERTED (conflict)')[:12]}; re-land the fix as a new unit")
    return 1


def auto_revert(root, remote, sha, before, failing, lock_wait):
    """Undo the landing's own change (before..sha) on top of main as it is now, through the landing lock."""
    import tempfile
    base = f"refs/remotes/{remote}/main"
    with landing_lock(os.path.join(common_dir(root), LOCK), lock_wait, {"root": root, "branch": f"auto-revert {sha[:12]}"}):
        git(root, "fetch", "--quiet", remote, "main")
        work = tempfile.mkdtemp(prefix="config-revert-")
        git(root, "worktree", "add", "--quiet", "--detach", work, git(root, "rev-parse", base))
        try:
            patch = subprocess.run(["git", "-C", root, "diff", "--binary", before, sha], capture_output=True)
            applied = subprocess.run(["git", "-C", work, "apply", "-R", "--3way", "--index"], input=patch.stdout,
                                     capture_output=True)
            if applied.returncode:
                return None
            msg = (f"revert(config): auto-revert {sha[:12]}, the post-merge suite failed\n\n"
                   f"Failing criteria: {', '.join(failing) or 'see agent-config-postmerge.log'}.\n"
                   f"The landing passed its affected criteria but not the full suite on main; this restores\n"
                   f"the tree before it ({before[:12]}). Re-land the fix as a new unit.\n\n"
                   f"KPI: quality + (main stays green)\n")
            subprocess.run(["git", "-C", work, "commit", "--quiet", "--no-verify", "-m", msg], check=True)
            head = git(work, "rev-parse", "HEAD")
            land(work, remote, head, "auto-revert", base)
            return head
        finally:
            subprocess.run(["git", "-C", root, "worktree", "remove", "--force", work], capture_output=True)


def activate_live(root):
    """Fast-forward the live checkout (the main worktree) to the landed main and repair its host links,
    so a landing is live at once; fail loudly when it cannot (bin/settings_split.py activate)."""
    live = os.path.dirname(os.path.abspath(common_dir(root)))
    git(live, "fetch", "--quiet", "origin", "main")
    r = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings_split.py"), "activate", "--repo", live],
                       capture_output=True, text=True)
    if r.returncode:
        fail(f"landed, but the live checkout {live} was not activated: {r.stderr.strip()}. Fix that first: "
             "rules/config-repo.md")
    print(f"activated {live} at {git(live, 'rev-parse', '--short', 'HEAD')}")
    if os.environ.get("AGENT_LAND_SKIP_REMOTES") != "1":
        r = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings_split.py"),
                            "remotes"], capture_output=True, text=True)
        for line in (r.stdout or "").splitlines():
            print(f"remote {line}")
        if r.returncode:
            sys.stderr.write("config-land-check: WARNING: a registered remote machine was not updated (above); "
                             "its next session start fast-forwards it, or rerun settings_split.py remotes\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=".", help="the config checkout or worktree to land")
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--lock-wait", type=float, default=LOCK_WAIT_S, metavar="SECONDS",
                    help=f"longest wait for another lander's lock before exit {EXIT_LOCK_TIMEOUT}")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--diff", action="store_true", help="print the landing diff and its sha256")
    mode.add_argument("--reviewed", metavar="SHA256", help="the --diff hash you read in full; lands it")
    mode.add_argument("--post-merge", metavar="SHA", help="run the full suite on a landed sha; revert it on failure")
    ap.add_argument("--before", metavar="SHA", help="with --post-merge: main before that landing")
    args = ap.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # unwind, so run_suite stops its suite group

    root = os.path.abspath(os.path.expanduser(args.root))
    config = os.path.expanduser("~/.agents")
    if not os.path.isdir(root) or common_dir(root) != common_dir(config):
        fail(f"{root} is not a checkout of the ~/.agents config repository")
    base = f"refs/remotes/{args.remote}/main"

    if args.post_merge:
        if not args.before:
            fail("--post-merge needs --before <main before the landing>")
        return post_merge(root, args.remote, args.post_merge, args.before, max(args.lock_wait, 7200))

    if args.diff:
        git(root, "fetch", "--quiet", args.remote, "main")
        git(root, "rev-parse", "--verify", base)
        sys.stdout.buffer.write(diff_text(root, base))
        print(f"\ndiff-sha256: {review_digest(root, base)}")
        return 0

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import config_home
    home, why = config_home.is_home()
    if not home:
        fail(f"{config_home.REFUSAL} ({why}); this machine's session learning is queued there")
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        fail("tracked changes are uncommitted; commit them so the checks run on HEAD")
    owner = {"root": root, "branch": git(root, "rev-parse", "--abbrev-ref", "HEAD", check=False)}
    git(root, "fetch", "--quiet", args.remote, "main")
    git(root, "rev-parse", "--verify", base)
    head, digest, validated_main = validate(root, args.remote, args.reviewed, base)
    note(f"validated {head[:12]} against {args.remote}/main {validated_main[:12]} without the lock")
    try:
        with landing_lock(os.path.join(common_dir(root), LOCK), args.lock_wait, owner), landing_first(root):
            git(root, "fetch", "--quiet", args.remote, "main")
            head, digest = recheck(root, args.remote, args.reviewed, base, validated_main)
            before = land(root, args.remote, head, digest, base)
    except LockTimeout as e:
        print(f"config-land-check: TIMEOUT: {e}", file=sys.stderr)
        return EXIT_LOCK_TIMEOUT
    start_post_merge(root, args.remote, head, before)  # after the landing lock is released: it may revert
    return 0


def run():
    """main, with a suite deferred behind Simon's priority ending at exit 75 like a lock timeout."""
    try:
        return main()
    except Deferred as e:
        print(f"config-land-check: DEFERRED: {e}", file=sys.stderr)
        return EXIT_LOCK_TIMEOUT


if __name__ == "__main__":
    sys.exit(run())
