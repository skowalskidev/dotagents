#!/usr/bin/env python3
"""Verify a config-repo head, land it on main, and push it through the normal queue.

The config repo's standing authorization (rules/self-healing-config.md) covers landing a validated
repair with no question. This script verifies the reviewed head before pushing:

  0. --check           before queuing: receipts, secret scan and the affected criteria on the branch's own tree. The
                       pass is recorded; the landing reuses it only when the merged tree is that same tree.
     --preview         about a minute, before queuing: this unit's own receipts and the quick checks. `--on <branch>` names the
                       unit it stands on, whose receipts would otherwise hide what this one lacks until that one has landed.
  1. --diff            prints the full `git diff <remote>/main...HEAD` and its sha256. Read all of it.
  2. --reviewed <hash> confirms that exact diff was reviewed, merges the fresh remote main and runs
                       the checks below WITHOUT the landing lock; then, holding the lock only to land,
                       re-checks against main as it is now, records HEAD's sha for queue monitoring
                       in <git-common-dir>/agent-config-land.json and pushes it.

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

Where a suite runs: on GitHub's runners first when the commit carries .github/workflows/suite.yml (github_suite: the commit goes
to the branch suite/<sha> of the public repository after the secret scan and the private-name check, never from a by-hand
branch, its logs scanned too, the branch deleted after), else or when GitHub gives no whole result on a registered machine, else
here. A criterion GitHub skips or fails runs on a machine of ours; one that no machine can run makes the landing wait, and
a held priority makes work on this machine wait in place (admit_our_machines, run). GitHub's run takes no turn, and its
whole result is reused for a day for the same commit and criteria.
AGENT_LAND_SUITE_HOST names one place ("github", a machine, "local"); AGENT_LAND_SUITE_GITHUB=off leaves GitHub out.

Checks, all on the exact HEAD that will be pushed:
  - the checkout belongs to the ~/.agents repository (shared Git storage), never another repo;
  - no tracked change is uncommitted, so the suite runs against HEAD itself;
  - HEAD fast-forwards the freshly fetched remote main (merged inside the lock; a conflict stops);
  - the reviewed hash matches the diff after that merge, so a later edit, or a main change that
    touches the reviewed lines, invalidates the review (the hash covers file headers and +/- lines,
    not context, blob ids or hunk positions, so main work elsewhere in a touched file keeps it);
  - the contract criteria the diff affects pass (hooks/config-contract.test.py --affected <files>);
    the full suite runs after the landing (trunk-based: each unit lands on its own), coalesced: the
    landing is recorded in <git-common-dir>/agent-config-postmerge-pending.json and one run
    (--post-merge-pending, low priority) covers every pending landing on the newest sha. Under the
    marshal (bin/config_land_queue.py) it runs when the queue empties or POST_MAX_PENDING (5) landings
    or POST_MAX_AGE_S (2 h) wait unverified, so a queue of N drains in about N affected runs, not N
    full suites. On a failure the failing criteria alone run at the range's base and at each landing,
    oldest first, and only the landing that first fails one is reverted; a criterion already red on
    the base reverts nothing.
    AGENT_LAND_PRELAND=full runs the full suite before landing instead. A clean full pass
    already recorded for this exact tree (`git rev-parse HEAD^{tree}`, in <git-common-dir>/
    agent-config-suite-pass.json, written by the suite itself or an earlier landing) within
    SUITE_PASS_MAX_AGE_S is reused instead of run a second time. The run's timeout scales with host
    load; a whole-suite timeout, or a suite that failed only on its children's load timeouts (exit 75),
    says "timed out under load" and gets ONE retry (the timed-out criteria only, for exit 75);
  - a landing commit carries a `KPI:` line naming its effect on quality and speed (KPIS.md), an `Evidence:`
    block from the local records and a `Practice:` line (references/session-performance.md § Local evidence
    for a config change);
  - each bin/, hooks/, skill, reference or agent role name the landing ADDS has a row in contracts/glossary.json
    (references/code-best-practices.md § Use the industry's name);
  - each DO / DON'T line the landing ADDS or CHANGES in rules/, references/, KPIS.md or a skill has the owner's dated
    words or a `Source:` line (references/config-writing-standard.md § Simon's raw words stand beside the rule);
  - dotfiles/secret-scan.sh --range passes (gitleaks + the identity guard) on the landing commits.

The push goes to <remote> main for that sha only and is verified on the remote. The landing record
feeds queue-stall monitoring. A changed head needs a fresh diff review and checks in the normal queue.
"""

import argparse
import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import re
import shlex
import shutil
import os
import signal
import subprocess
import sys
import tempfile
import time

# Criteria that read many files at once, so two landings that touch disjoint files can still break them
# together (two rule edits each under the rules budget, over it combined). Re-run under the lock when main
# moved without touching this diff's files.
CROSS_FILE_CRITERIA = ("structure", "skills-frontmatter", "repro-readme")
LOCK = "agent-config-land.lock"
MARKER = "agent-config-land.json"  # obligations.py queue-stall history
KEEP = 20
LOCK_WAIT_S = 1800
LOCK_POLL_S = 0.5
BEACON_EVERY_S = 30  # wait-beacon heartbeat while a lock wait blocks (bin/wait_beacon.py)
LOCK_NOTE_EVERY_S = 60
EXIT_LOCK_TIMEOUT = 75
SUITE_PASS = "agent-config-suite-pass.json"
SUITE_PASS_MAX_AGE_S = 24 * 3600
SUITE_PASS_KEEP = 40
BY_HAND_PASS_S = 14 * 86400  # how long the pass of a branch that waits for the human counts, so how long passes are kept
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
    """sha256 of the reviewed change itself: its file headers, its +/- lines and the unchanged line right above each group
    of them, with no blob ids or hunk positions. A clean merge of main work elsewhere in a touched file keeps the
    review; any change to an added or removed line, a new file, or a line moved to another place, needs a new one (on 23 Dec
    2026 a moved line changed what a page did and kept its review; of 40 landings after a merge of main none would have lost it)."""
    raw = diff_text(root, base, "--unified=1").splitlines(keepends=True)
    kept = [ln for ln, after in zip(raw, [*raw[1:], b""]) if not ln.startswith((b"index ", b"@@"))
            and (not ln.startswith(b" ") or after.startswith((b"+", b"-")))]
    return hashlib.sha256(b"".join(kept)).hexdigest()


def describe_holder(path):
    return describe_holder_info(read_holder(path))


def describe_holder_info(info):
    if not isinstance(info, dict) or not info.get("pid"):
        return "an unknown holder"
    return (f"pid {info.get('pid')} ({info.get('branch') or 'unknown branch'} at "
            f"{info.get('root') or 'unknown root'}) since {info.get('since') or 'an unknown time'}"
            + (f", last progress {info['progress']}" if info.get("progress") else ""))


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


# Lease semantics on top of flock (the Kubernetes Lease / etcd / Consul session model: a holder renews its
# lease while it makes progress; a lease not renewed within its duration is free to take): the kernel still
# frees the flock when its holder dies, and the lock file carries holderIdentity (pid, branch, root),
# acquireTime ("since") and renewTime ("progress"), renewed by a heartbeat only while the holder's own process
# tree burns CPU or it waits on another lock. A waiter that finds the lease expired takes the lock over by
# atomically replacing the lock file (os.replace, rename(2)), so new openers flock a fresh inode; the stale
# holder's next heartbeat sees its inode gone and exits 75. No agent ever kills another process for a lock
# (2026-12-11: a yielding land check held the suite lock 4 h on 1.7 s of CPU and its stop went to Simon).
# https://kubernetes.io/docs/concepts/architecture/leases/ ; https://etcd.io/docs/v3.5/learning/api/#lease-api ;
# https://developer.hashicorp.com/consul/docs/dynamic-app-config/sessions ; flock(2), rename(2).
STALE_DEFAULT_S = 127 * 60  # p95 wall time of 18 post-merge full suites (landing -> result), measured 2026-12-11
STALE_FLOOR_S = 15 * 60
SUITE_TIMES = "agent-config-suite-times.jsonl"
SUITE_TIMES_MIN = 10
TAKEOVERS = "agent-config-lock-takeovers.jsonl"
HEARTBEAT_S = 30
_HELD = 0
_WAITING = 0
_LOST = []
_REMOTE_LOG = None  # what a suite on another machine writes, while it runs
REMOTE_TICK = re.compile(rb'^\x1ecpu (\d+)$', re.M)


def stale_after_s(lock_dir):
    """N: the p95 wall time of the recorded suite runs (SUITE_TIMES, the last 50, once there are 10), else the
    measured default, never under 15 min. AGENT_LAND_STALE_S sets it exactly (tests)."""
    fixed = os.environ.get("AGENT_LAND_STALE_S", "")
    if fixed:
        return max(0.1, float(fixed))
    times = []
    with contextlib.suppress(Exception):
        with open(os.path.join(lock_dir, SUITE_TIMES), encoding="utf-8") as f:
            times = sorted(float(json.loads(ln)["s"]) for ln in f.readlines()[-50:] if ln.strip())
    if len(times) < SUITE_TIMES_MIN:
        return STALE_DEFAULT_S
    return max(STALE_FLOOR_S, times[min(len(times) - 1, int(round(0.95 * (len(times) - 1))))])


def record_suite_time(root, seconds):
    with contextlib.suppress(OSError):
        with open(os.path.join(common_dir(root), SUITE_TIMES), "a", encoding="utf-8") as f:
            f.write(json.dumps({"s": round(seconds, 1), "at": now_iso()}) + "\n")


def _cpu_seconds(text):
    days, _, rest = text.strip().rpartition("-")
    total = 0.0
    for part in rest.split(":"):
        total = total * 60 + float(part)
    return total + (int(days) * 86400 if days else 0)


def tree_cpu(pid):
    """CPU seconds of pid and every descendant (ps), the holder's progress signal."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,time="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    kids, cpu = {}, {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3:
            with contextlib.suppress(ValueError):
                kids.setdefault(int(parts[1]), []).append(int(parts[0]))
                cpu[int(parts[0])] = _cpu_seconds(parts[2])
    total, todo = 0.0, [pid]
    while todo:
        p = todo.pop()
        total += cpu.get(p, 0.0)
        todo.extend(kids.get(p, []))
    return total


def read_holder(path):
    try:
        with open(path, encoding="utf-8") as f:
            info = json.loads(f.read() or "{}")
    except (OSError, ValueError):
        return {}
    return info if isinstance(info, dict) else {}


def _epoch(info, key):
    with contextlib.suppress(Exception):
        return dt.datetime.fromisoformat(info[key]).timestamp()
    return None


def stale_reason(info, stale_s, now=None):
    """Why the recorded holder's lease is expired, or None while it is live: its pid is gone, or its last
    progress (or, for a holder written before leases, its start) is older than stale_s."""
    pid = info.get("pid")
    if not pid:
        return None
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return f"owner pid {pid} is dead"
    except (PermissionError, ValueError, OverflowError):
        pass
    last = _epoch(info, "progress") or _epoch(info, "since")
    idle = (time.time() if now is None else now) - last if last else None
    if idle is not None and idle > stale_s:
        return f"no progress for {int(idle)} s (stale after {int(stale_s)} s)"
    return None


def take_over(path, seen_ino, info, why, owner):
    """Replace a stale lock file atomically, under a short mutex so two waiters never both take it, and log
    who took it from whom and why. True when this call replaced it."""
    mutex = os.open(path + ".takeover", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(mutex, fcntl.LOCK_EX)
        try:
            if os.stat(path).st_ino != seen_ino:
                return False  # another waiter already replaced it
        except FileNotFoundError:
            return False
        tmp = f"{path}.{os.getpid()}.new"
        os.close(os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600))
        os.replace(tmp, path)
    finally:
        os.close(mutex)
    row = {"at": now_iso(), "lock": os.path.basename(path), "taker": {**owner, "pid": os.getpid()},
           "holder": info, "why": why}
    with contextlib.suppress(OSError):
        with open(os.path.join(os.path.dirname(path), TAKEOVERS), "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    note(f"took over the {os.path.basename(path)} from {describe_holder_info(info)}: {why}")
    return True


def _lose_lock(path):
    """The heartbeat found this process's lock replaced: stop cleanly with exit 75 (SIGTERM unwinds run_suite)."""
    _LOST.append(path)
    note(f"lost {os.path.basename(path)} to a takeover (no progress past the lease); exiting 75 to land again")
    os.kill(os.getpid(), signal.SIGTERM)


def install_sigterm():
    """Unwind on SIGTERM, so run_suite stops its suite group; a lease lost to a takeover exits 75 (land again)."""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(EXIT_LOCK_TIMEOUT if _LOST else 143))


def remote_ticks():
    """The processor time a suite on another machine last reported, or None. It is invisible here: on 24 and 25 Dec 2026 a
    working suite looked idle, lost its lock after 25 minutes once and was proposed for a stop once."""
    if _REMOTE_LOG is None:
        return None
    try:
        with open(_REMOTE_LOG, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 65536))
            seen = REMOTE_TICK.findall(f.read())
    except OSError:
        return None
    return int(seen[-1]) if seen else None


def _heartbeat(fd, path, owner_row, stop):
    pid = os.getpid()
    last_cpu, last_tick = tree_cpu(pid), None
    while not stop.wait(float(os.environ.get("AGENT_LAND_HEARTBEAT_S", HEARTBEAT_S))):
        try:
            mine = os.stat(path).st_ino == os.fstat(fd).st_ino
        except OSError:
            mine = False
        if not mine:
            _lose_lock(path)
            return
        cpu = tree_cpu(pid)
        tick = remote_ticks()
        moved = tick is not None and tick != last_tick  # a lower count is the next run under the same lock
        if moved:
            last_tick, owner_row["remote"] = tick, now_iso()
        if moved or _WAITING or (cpu is not None and last_cpu is not None and cpu > last_cpu + 0.05):
            owner_row["progress"] = now_iso()
            data = json.dumps(owner_row).encode()
            with contextlib.suppress(OSError):
                os.ftruncate(fd, 0)
                os.pwrite(fd, data, 0)
        last_cpu = cpu


@contextlib.contextmanager
def landing_lock(path, wait_s, owner, what="landing lock", defer_to=None):
    """Hold an exclusive flock on path for the block, as a lease (above); wait at most wait_s, then raise
    LockTimeout. A stale holder (dead pid, or no progress past stale_after_s) is taken over, never killed.
    With defer_to, give the lock back at once while another process holds defer_to: a landing that already
    holds the landing lock goes ahead of every queued validation (SUITE_FIRST)."""
    import threading
    global _HELD, _WAITING
    fd = None
    start = time.monotonic()
    next_note = start
    stale_s = stale_after_s(os.path.dirname(path))
    _WAITING += 1
    beacon = None  # a wait beacon while blocked, so a task list shows this landing "queued", never "stale"
    last_beat = float("-inf")
    try:
        while True:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if os.stat(path).st_ino != os.fstat(fd).st_ino:  # replaced between open and flock: retry
                    os.close(fd)
                    fd = None
                    continue
                if defer_to and contested(defer_to):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    raise BlockingIOError
                break
            except BlockingIOError:
                info = read_holder(path)
                why = stale_reason(info, stale_s)
                seen = os.fstat(fd).st_ino
                os.close(fd)
                fd = None
                if why and take_over(path, seen, info, why, owner):
                    continue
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
    except BaseException:
        if fd is not None:
            os.close(fd)
        raise
    finally:
        _WAITING -= 1
        if beacon is not None:  # the wait is over, held or given up
            beacon.__exit__(None, None, None)
    row = {**owner, "pid": os.getpid(), "since": now_iso(), "progress": now_iso()}
    os.ftruncate(fd, 0)
    os.pwrite(fd, json.dumps(row).encode(), 0)
    stop = threading.Event()
    beat = threading.Thread(target=_heartbeat, args=(fd, path, row, stop), daemon=True)
    beat.start()
    _HELD += 1
    try:
        yield
    finally:
        _HELD -= 1
        stop.set()
        beat.join(timeout=5)
        with contextlib.suppress(OSError):
            if os.stat(path).st_ino == os.fstat(fd).st_ino:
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


def give_way_s():
    """Extra time for a suite that may wait for the first item between two criteria (hooks/config-contract.test.py give_way)."""
    try:
        import machine_allocator
        hold = machine_allocator.read_hold() or {}
        return 1800 if (hold.get("first_until") or 0) > time.time() else 0
    except Exception:  # noqa: BLE001 - no hold to read: the usual limit
        return 0


STEAL_MAX = 30   # percent of processor time a host gives to others


def stolen(ssh, run=subprocess.run):
    """Percent of its processor time that machine lost to its host in the last second, None when it does not say."""
    import machine_allocator
    try:
        got = run(machine_allocator.ssh_argv(ssh, timeout=8) + ["head -1 /proc/stat; sleep 1; head -1 /proc/stat"],
                  capture_output=True, text=True, timeout=20)
        first, last = ([int(n) for n in line.split()[1:9]] for line in got.stdout.splitlines()[:2])
        spent = [b - a for a, b in zip(first, last)]
        return 100 * spent[7] / sum(spent)
    except (OSError, ValueError, IndexError, ZeroDivisionError, subprocess.SubprocessError):
        return None


def refuses(ssh):
    """That machine's own reason for taking no heavy job now, or for being slow (timed checks go red there), or None."""
    import machine_allocator
    try:
        machine = next(m for m in machine_allocator.read_registry().get("machines", []) if m.get("ssh") == ssh)
        reading = machine_allocator.probe_load(machine)
        room = machine_allocator.room(reading)
        return machine_allocator.turns_away(reading) or (f"runs at {room['share']:.0%} of its speed" if room.get("share", 1) < 1 else None)
    except (Exception, SystemExit):  # noqa: BLE001 - no reading: the measured steal below decides
        return None


def calm_host(first):
    """FIRST, or the next registered machine when FIRST gets too little of its processor: there each check with a time limit
    goes red and runs again on the Mac (24 Dec 2026, a host that got 30%). When every one is like that, one that did not say no; when all said
    no, FIRST and never the Mac: there the suite runs inside the share that machine allows itself."""
    if not first or first == GITHUB or os.environ.get("AGENT_LAND_SUITE_HOST"):
        return first
    willing = []
    for ssh in [first, *(m for m in remote_machines() if m != first)]:
        if tired := refuses(ssh):
            note(f"remote suite: {ssh}: {tired}")
            continue
        willing.append(ssh)
        lost = stolen(ssh)
        if lost is not None and lost <= STEAL_MAX:
            return ssh
        note(f"remote suite: {ssh} " + ("does not say how much processor time it gets" if lost is None else f"loses {lost:.0f}% of its processor time"))
    return willing[0] if willing else first


def remote_machines():
    """The registered Linux machines a suite may run on, in registry order."""
    import machine_allocator
    return [m["ssh"] for m in machine_allocator.read_registry().get("machines", [])
            if not machine_allocator.quiet_active(m.get('_quiet_order')) and not machine_allocator.is_ruled_out(m)
            and not m.get("local") and m.get("ssh") and (m.get("audit") or {}).get("os", "linux") == "linux"]


def remote_somewhere(root, host, extra, timeout):
    """(the machine that answered, its suite) from HOST, else from the next registered one; (HOST, None) when none did, and only then does the
    suite run here. A busy host that ran out of time gave the whole suite to the Mac while the other one stood idle (28 Dec 2026, load 234).
    After GitHub's runners come the machines, the calmest first (calm_host)."""
    if host == GITHUB:
        result = remote_suite(root, host, extra, timeout)
        if result is not None:
            return host, result
        host = None if os.environ.get("AGENT_LAND_SUITE_HOST") else calm_host(suite_host())
        if not host:
            admit_our_machines()
            return GITHUB, None
    others = [] if os.environ.get("AGENT_LAND_SUITE_HOST") else [m for m in remote_machines() if m != host]
    full = {ssh: tired for ssh in others if (tired := refuses(ssh))}
    for ssh in [host, *(m for m in others if m not in full), *full]:  # one that said no is still before this machine
        if ssh in full:
            note(f"remote suite: {ssh}, the last one left: {full[ssh]}")
        result = remote_suite(root, ssh, extra, timeout)
        if result is not None:
            return ssh, result
    return host, None


GITHUB = "github"  # a suite host beside the ssh machines: GitHub's runners, free without limit for a public repository
WORKFLOW = ".github/workflows/suite.yml"
GITHUB_START_S = 180  # a run that has not started by then: the next host takes over
GITHUB_BUDGET_S = 20 * 60  # from the push: a run that has not ended by then is cancelled and the next host takes over
GITHUB_STALE_S = 2 * 3600  # a suite/ branch this old belongs to a lander that was killed
GITHUB_OWN_STALE_S = 25 * 60  # this commit's own: past a run's budget, so no other machine still waits for it
GITHUB_RESULTS = "agent-config-github-results.json"
GITHUB_KEPT_S = 24 * 3600
GITHUB_POLL_S = 15
GITHUB_ERRORS = 3     # polls in a row that may fail before the run counts as lost
HELD_BRANCH = "by-hand-"  # waits for the human's typed yes (rules/self-healing-config.md): never pushed
GITHUB_RUNS = "repos/{owner}/{repo}/actions/runs"  # gh fills the two names in from this checkout's remote


def github_first(root):
    """Whether the suite goes to GitHub's runners before any machine of ours. AGENT_LAND_SUITE_HOST names it ("github") or
    another place; unset, it goes there when the commit carries the workflow and AGENT_LAND_SUITE_GITHUB is not "off"."""
    chosen = os.environ.get("AGENT_LAND_SUITE_HOST", "")
    if chosen or os.environ.get("AGENT_LAND_SUITE_GITHUB") == "off":
        return chosen == GITHUB
    return "suite/**" in git(root, "show", f"HEAD:{WORKFLOW}", check=False)


def gh(root, *args, timeout=60):
    """What one `gh` call prints; an error of subprocess's own when it gives nothing."""
    return subprocess.run(["gh", *args], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=timeout, check=True).stdout


def gh_read(root, poll_s, *args, timeout=60):
    """gh() for reading a finished run, asked again after a wait, as the polls are: one failed read threw away a green run of nine
    minutes and with it its logs (29 Dec 2026)."""
    for wait in (4, 12, None):  # polls: 1 and 3 minutes
        try:
            return gh(root, *args, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            if wait is None:
                raise
            time.sleep(wait * poll_s)


def private_list(root):
    """The identity file whose private names the landing's scan reads, or None: secret-scan.sh passes silently without it."""
    identity = os.environ.get("AGENT_IDENTITY_FILE") or os.path.join(root, "identity.local.json")
    if not os.environ.get("AGENT_IDENTITY_FILE") and not os.path.isfile(identity):
        identity = os.path.join(os.path.dirname(common_dir(root)), "identity.local.json")
    try:
        with open(identity, encoding="utf-8") as listed:
            known = isinstance(json.load(listed), dict)
    except (OSError, ValueError):
        known = False
    return os.path.abspath(identity) if known and shutil.which("jq") else None


def scanned(root, repository, span, identity):
    """Whether the landing's secret scan and private-name check pass on those commits of `repository`."""
    env = {k: v for k, v in os.environ.items() if k != "SKIP_IDENTITY_GUARD"}
    env["AGENT_IDENTITY_FILE"] = identity
    return not subprocess.run(["bash", os.path.join(root, "dotfiles", "secret-scan.sh"), "--range", span], cwd=repository,
                              env=env, capture_output=True).returncode


def unpublishable(root, target):
    """Why `target` may not be pushed to the public repository, or "". What it adds to origin/main becomes public, history
    included, so the landing's scan must pass on the whole range and on each commit of it."""
    base = git(root, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main", check=False)
    if not base:
        return "origin/main is unknown here"
    added = git(root, "rev-list", f"{base}..{target}").split()
    tips = git(root, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/remotes").splitlines()
    names = [git(root, "rev-parse", "--abbrev-ref", "HEAD", check=False)]
    names += [name for sha, _, name in (line.partition(" ") for line in tips) if sha in added]
    if any(HELD_BRANCH in name for name in names):
        return "a by-hand branch waits for the human's yes and is never pushed"
    identity = private_list(root)
    if not identity:
        return "the private names cannot be checked here (no readable identity.local.json, or no jq)"
    kept = clean_file(root, identity)
    for span, sha in spans_to_scan(root, base, target, kept):
        if not scanned(root, root, span, identity):
            return "the secret scan or the private-name check found something in these commits"
        keep_clean(kept, sha)
    return ""


def printed_is_clean(root, text):
    """Whether what a run printed, public like everything on a public repository, passes the landing's scan: it is committed
    in a throwaway repository and scanned there as a landing's own commits are."""
    identity = private_list(root)
    if not identity:
        return False
    with tempfile.TemporaryDirectory(prefix="config-github-logs-") as folder:
        def in_folder(*args):
            subprocess.run(["git", "-C", folder, "-c", "user.name=scan", "-c", "user.email=scan@example.invalid", "-c",
                            "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args], check=True, capture_output=True)
        in_folder("init", "-q")
        in_folder("commit", "-q", "--allow-empty", "-m", "empty")
        with open(os.path.join(folder, "log.txt"), "w", encoding="utf-8") as kept:
            kept.write(text.replace("\0", " "))  # git shows no lines of a file it takes for binary
        in_folder("add", "-f", "log.txt")
        in_folder("commit", "-q", "-m", "log")
        return scanned(root, folder, "HEAD~1..HEAD", identity)


PART_LINE = re.compile(r"^\ufeff?\S+Z SUITE-PART (\{.*\})\r?$", re.M)  # the one line of verdicts a runner reports (suite_part)
SAID_LINE = re.compile(r"^\ufeff?\S+Z SUITE-SAID ([a-z0-9-]+) \| (.*?)\r?$", re.M)  # what a failed criterion printed there
SAID_MAX = 60
HIDDEN = "(this line looks like a key and stays on the runner)"


GITHUB_REFUSED = "agent-config-github-refused.log"  # the last logs the scan refused, in the Git folder of this machine only


def looks_like_a_key(text):
    """Whether gitleaks finds a credential in `text`; without gitleaks the answer is yes, because a printed key is public."""
    try:
        return bool(subprocess.run(["gitleaks", "stdin", "--no-banner", "--redact"], input=text, text=True, capture_output=True, timeout=60).returncode)
    except (OSError, subprocess.SubprocessError):
        return True


def said_under(printed, cid):
    """What the suite printed under `FAIL  cid`, ready for a public log: at most SAID_MAX lines, the first (it names the test)
    and the last ones, with no control character and no `##[`, which GitHub reads as a command wherever it stands in a line."""
    lines = printed.split("\n")
    if f"FAIL  {cid}" not in lines:
        return []
    block = []
    for line in lines[lines.index(f"FAIL  {cid}") + 1:]:
        if not line.startswith((" ", "LOAD-TIMEOUT  ")):
            break
        block.append(line)
    first = next((n for n, line in enumerate(block) if line.startswith("      -> ")), len(block))  # past the criterion's statement
    said = ["".join(c if c.isprintable() else " " for c in line[9:]).replace("##[", "## [")[:300] for line in block[first:] if line.strip()]
    return said if len(said) <= SAID_MAX else [said[0], *said[1 - SAID_MAX:]]


def github_result(parts, target, only, conclusion):
    """The parts of one run as one suite result, or None: every part is there, each ran `target`, together they were given
    every criterion once (`only`, when the landing named some), and each gave one verdict for each of its own."""
    parts = sorted(parts, key=lambda part: part["part"])
    if not parts or [part["part"] for part in parts] != list(range(parts[0]["of"])) or {p["sha"] for p in parts} != {target}:
        return None
    ids = [cid for part in parts for cid in part["verdicts"]]
    if {part["total"] for part in parts} != {len(ids)}:
        return None  # a criterion of this run is in no part
    if not all(part["sound"] for part in parts) or not ids or len(ids) != len(set(ids)) or only and set(ids) != set(only):
        return None
    verdicts = {cid: status for part in parts for cid, status in part["verdicts"].items()}
    if not set(verdicts.values()) <= {"PASS", "FAIL", "SKIP", "TIMEOUT"}:
        return None
    failed = [cid for cid, status in verdicts.items() if status in ("FAIL", "TIMEOUT")]
    if conclusion != "success" and not failed:
        return None  # red for a reason no criterion names
    lines = []
    for cid, status in verdicts.items():
        if status == "SKIP":
            lines.append(f"SKIP  {cid}: skipped on GitHub's runner")
        else:
            lines += [f"FAIL  {cid}", f"LOAD-TIMEOUT  {cid}"] if status == "TIMEOUT" else [f"{status}  {cid}"]
    code = EXIT_LOAD_TIMEOUT if failed and all(verdicts[cid] == "TIMEOUT" for cid in failed) else int(bool(failed))
    return subprocess.CompletedProcess([GITHUB], code, "\n".join(lines) + "\n", "")


GITHUB_SECONDS = "agent-config-github-seconds.json"  # what each criterion last took on a runner, to split the next run evenly


def github_seconds(root):
    try:
        with open(os.path.join(common_dir(root), GITHUB_SECONDS), encoding="utf-8") as kept:
            return {cid: float(took) for cid, took in json.load(kept).items() if re.fullmatch(r"[a-z0-9-]+", cid)}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def keep_github_seconds(root, parts):
    """Side work: without numbers the next run is split as before."""
    try:
        import atomic_file
        took = github_seconds(root) | {cid: s for part in parts for cid, s in part.get("seconds", {}).items()}
        atomic_file.write_text(os.path.join(common_dir(root), GITHUB_SECONDS), json.dumps(took, sort_keys=True), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        note(f"could not keep the runners' seconds: {type(exc).__name__}")


def share_of(ids, seconds, part, of):
    """One runner's criteria. With measured seconds, the longest first onto the part that has least so far; an unmeasured
    one counts as the middle one. Without any, every `of`th. Each runner works this out alone from the same two lists."""
    if not seconds:
        return ids[part::of]
    usual = sorted(seconds.values())[len(seconds) // 2]
    parts, loads = [[] for _ in range(of)], [0.0] * of
    for cid in sorted(ids, key=lambda c: (-seconds.get(c, usual), c)):
        least = loads.index(min(loads))
        parts[least].append(cid)
        loads[least] += max(1.0, seconds.get(cid, usual))  # rounded to 0 is not free: all zeros would put every criterion in one part
    return parts[part]


def record_github_suite(root, code):
    """One text-free row for each suite GitHub's runners gave a whole result for: the check in real use reads it."""
    try:
        import orchestrator_log
        orchestrator_log._append([{"t": "landing_suite", "at": now_iso(), "host": GITHUB, "code": code}],
                                 os.path.join(os.path.dirname(common_dir(root)), "state", "orchestrator-log.jsonl"))
    except Exception as exc:  # noqa: BLE001 - a row that cannot be written never stops a landing
        note(f"could not record the suite's host: {type(exc).__name__}")


def github_results(root):
    """GitHub's whole results of the last GITHUB_KEPT_S, beside the other land records in the shared Git folder."""
    try:
        with open(os.path.join(common_dir(root), GITHUB_RESULTS), encoding="utf-8") as kept:
            return [e for e in json.load(kept)["results"] if 0 <= time.time() - float(e["epoch"]) < GITHUB_KEPT_S]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def keep_github_result(root, key, result):
    """So a landing that has to start over (TurnFirst, a lost queue turn) does not run the same suite again."""
    try:
        import atomic_file
        entries = [e for e in github_results(root) if e.get("key") != key]
        entries.append({"key": key, "epoch": time.time(), "code": result.returncode, "out": result.stdout, "said": result.said})
        atomic_file.write_text(os.path.join(common_dir(root), GITHUB_RESULTS), json.dumps({"results": entries}, indent=1),
                               encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - a result that cannot be kept never stops a landing
        note(f"could not keep GitHub's result: {type(exc).__name__}")


def github_suite(root, extra, timeout):
    """This exact commit's suite on GitHub's runners (WORKFLOW). None when GitHub gave no whole result (not a public
    repository, something that may not be published, no start in time, an API error, a cancelled run, a lost or foreign
    part, something private in what it printed): the next host then runs it, and nothing counts as passed. Only
    suite/<sha> is pushed, and it is deleted again.

    What is pushed is an empty commit on top of the commit under test, whose message names that commit and the criteria to
    run: a push can carry it, and its own sha tells this run from every earlier one. The logs of a public repository are
    public: they stay only when the landing's scan passed on them."""
    global _REMOTE_LOG
    if set(extra[0::2]) - {"--only-id"}:
        return None  # a substring selector: no suite that has this workflow takes one
    only, pushed, run, clean = list(extra[1::2]), False, None, False
    target = git(root, "rev-parse", "HEAD")
    branch = f"suite/{target[:12]}"
    key = [target, tree_of(root), sorted(only)]  # one commit, one list of criteria; empty is the whole catalog
    for kept in github_results(root):
        if kept.get("key") == key:
            note(f"remote suite on {GITHUB}: the whole result it gave for {target[:12]} within a day stands")
            result = subprocess.CompletedProcess([GITHUB], kept["code"], kept["out"], "")
            result.said = kept.get("said", {})
            return result
    poll_s = float(os.environ.get("AGENT_LAND_GITHUB_POLL_S", GITHUB_POLL_S))

    def push(*what):
        return subprocess.run(["git", "-C", root, "push", "--quiet", *what], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120).returncode == 0

    def runs(sha):
        listed = json.loads(gh(root, "api", f"{GITHUB_RUNS}?head_sha={sha}"))["workflow_runs"]
        return next((r for r in listed if r["head_sha"] == sha and r["path"].startswith(WORKFLOW)), None)
    try:
        if "suite/**" not in git(root, "show", f"{target}:{WORKFLOW}", check=False):
            note(f"remote suite on {GITHUB}: {target[:12]} carries no {WORKFLOW}")
            return None
        if json.loads(gh(root, "repo", "view", "--json", "visibility"))["visibility"] != "PUBLIC":
            note(f"remote suite on {GITHUB}: not used, its runners are free for a public repository only")
            return None
        sweep_suite_branches(root, branch, poll_s)
        if why := unpublishable(root, target):
            note(f"remote suite on {GITHUB}: nothing pushed: {why}")
            return None
        said = [f"suite: {target[:12]}", "", f"Commit: {target}", *([f"Only: {' '.join(only)}"] if only else [])]
        if took := github_seconds(root):
            said.append("Seconds: " + " ".join(f"{cid}={s:.0f}" for cid, s in sorted(took.items())))
        carrier = git(root, "commit-tree", f"{target}^{{tree}}", "-p", target, "-m", "\n".join(said))
        pushed = True  # a push that runs out of time may still have reached GitHub
        if not push("origin", f"{carrier}:refs/heads/{branch}"):  # never forced: a young branch of this commit is another lander's
            pushed = False
            note(f"remote suite on {GITHUB}: the push of {branch} was refused")
            return None
        note(f"remote suite on {GITHUB}: {branch}, {len(only) or 'all'} criteria")
        start_s = float(os.environ.get("AGENT_LAND_GITHUB_START_S", GITHUB_START_S))
        budget_s = min(GITHUB_BUDGET_S, timeout)
        began, errors, ticks, started = time.monotonic(), 0, 0, False
        with tempfile.NamedTemporaryFile(prefix="config-github-suite-") as log:
            _REMOTE_LOG = log.name  # the run is this lock holder's work and is invisible here (remote_ticks)
            while True:
                try:
                    run = runs(carrier) or run
                    errors = 0
                except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                    errors += 1
                    if errors >= GITHUB_ERRORS:
                        raise
                if run and run["status"] == "completed":
                    break
                started = started or bool(run) and run["status"] == "in_progress"
                waited = time.monotonic() - began
                if waited > (budget_s if started else min(start_s, budget_s)):
                    note(f"remote suite on {GITHUB}: " + ("not through in time" if started else f"no start in {start_s:g} s"))
                    return None
                if started:
                    ticks += 1
                    log.write(b"\x1ecpu %d\n" % ticks)
                    log.flush()
                time.sleep(poll_s)
        jobs = json.loads(gh_read(root, poll_s, "api", f"{GITHUB_RUNS}/{run['id']}/jobs?per_page=100"))["jobs"]
        logs = [gh_read(root, poll_s, "api", f"repos/{{owner}}/{{repo}}/actions/jobs/{job['id']}/logs", "--allow-escape-sequences", timeout=120)  # gh withholds them otherwise
                for job in jobs if job["conclusion"] != "skipped"]
        if not printed_is_clean(root, "\n".join(logs)):
            kept = os.path.join(common_dir(root), GITHUB_REFUSED)
            with open(os.open(kept, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as private:
                private.write("\n".join(logs))
            note(f"remote suite on {GITHUB}: run {run['id']} printed a secret or a private name; its logs are deleted, a copy to look at: {kept}")
            return None
        clean = True
        if run["conclusion"] not in ("success", "failure"):
            note(f"remote suite on {GITHUB}: the run ended {run['conclusion']}")
            return None
        parts = [json.loads(line) for text in logs for line in PART_LINE.findall(text)]
        result = github_result(parts, target, only, run["conclusion"])
        if result is None:
            note(f"remote suite on {GITHUB}: run {run['id']} gave no whole result for {target[:12]}")
        else:
            result.said = {}
            for cid, text in SAID_LINE.findall("\n".join(logs)):
                result.said.setdefault(cid, []).append(text)
            record_github_suite(root, result.returncode)
            keep_github_seconds(root, parts)
            keep_github_result(root, key, result)
        return result
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        why = str(getattr(exc, "stderr", "") or "").strip()[:200]
        note(f"remote suite on {GITHUB}: unavailable ({type(exc).__name__}{': ' + why if why else ''})")
        return None
    finally:
        _REMOTE_LOG = None
        if pushed and not run:  # its run may be there though this lander never saw it: its logs are read by nobody
            with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError, KeyError):
                run = runs(carrier)
        if run and not clean:
            remove_logs(root, run, poll_s)
        if pushed:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                # The lease: only the branch this lander pushed goes, never one another lander has there.
                if (not push(f"--force-with-lease=refs/heads/{branch}:{carrier}", "origin", f":refs/heads/{branch}")
                        and carrier in git(root, "ls-remote", "origin", f"refs/heads/{branch}", check=False)):
                    note(f"remote suite on {GITHUB}: {branch} is still there; delete it with git push origin :{branch}")


def sweep_suite_branches(root, mine, poll_s):
    """What a killed lander left on the public repository: its suite/ branch, and logs nobody scanned. Each such branch older
    than GITHUB_STALE_S, this commit's own already after GITHUB_OWN_STALE_S, loses its runs' logs and then goes; one whose
    logs stay is kept for the next run. A younger one may be a run that another machine is waiting for."""
    try:
        for line in git(root, "ls-remote", "origin", "refs/heads/suite/*", check=False).splitlines():
            sha, ref = line.split()
            subprocess.run(["git", "-C", root, "fetch", "--quiet", "--no-write-fetch-head", "origin", ref],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
            made = git(root, "show", "-s", "--format=%ct", sha, check=False)  # the pushed commit is made at the push
            if not made or time.time() - int(made) < (GITHUB_OWN_STALE_S if ref == f"refs/heads/{mine}" else GITHUB_STALE_S):
                continue
            left = json.loads(gh(root, "api", f"{GITHUB_RUNS}?head_sha={sha}"))["workflow_runs"]
            if all([remove_logs(root, run, poll_s, tries=2) for run in left]):  # a list: every run is tried
                subprocess.run(["git", "-C", root, "push", "--quiet", "origin", f":{ref}"], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=120)
                note(f"remote suite on {GITHUB}: removed the leftover {ref.removeprefix('refs/heads/')}")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        note(f"remote suite on {GITHUB}: leftover suite branches not removed ({type(exc).__name__})")


def remove_logs(root, run, poll_s, tries=10):
    """A run nobody has scanned, or that printed something private, keeps no logs: it is stopped, then they are deleted
    (GitHub deletes them only once the run has ended). Whether they are gone."""
    path = f"{GITHUB_RUNS}/{run['id']}"
    if run["status"] != "completed":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            gh(root, "api", "-X", "POST", f"{path}/cancel")
    for _ in range(tries):
        try:
            gh(root, "api", "-X", "DELETE", f"{path}/logs")
            return True
        except (OSError, subprocess.SubprocessError):
            time.sleep(poll_s)
    note(f"remote suite on {GITHUB}: the logs of run {run['id']} are still public; delete them with "
         f"gh api -X DELETE '{path}/logs'")
    return False


def suite_part(root, share, carrier):
    """One runner's share of the suite (WORKFLOW calls this in a checkout of the commit under test). `share` is "I/N";
    `carrier` is the pushed commit whose message names that commit and the criteria (github_suite). Of the suite's output it
    prints only what failed criteria said, each line behind SUITE-SAID, and one line of verdicts, which github_result reads.
    Returns the suite's exit code."""
    part, of = (int(n) for n in share.split("/"))
    target = git(root, "rev-parse", "HEAD")
    said = dict(line.split(": ", 1) for line in git(root, "show", "-s", "--format=%B", carrier).splitlines() if ": " in line)
    if said.get("Commit") != target:
        fail(f"the pushed commit names {said.get('Commit')}, this checkout is {target}")
    suite = [sys.executable, os.path.join(root, "hooks", "config-contract.test.py")]
    listed = subprocess.run([*suite, "--selection-json"], cwd=root, capture_output=True, text=True, check=True)
    catalog = json.loads(listed.stdout)["catalog"]
    only = said.get("Only", "").split()
    if set(only) - set(catalog):
        fail("criteria the catalog does not have: " + ", ".join(sorted(set(only) - set(catalog))))
    wanted = only or catalog
    seconds = {cid: float(s) for cid, _, s in (word.partition("=") for word in said.get("Seconds", "").split())}
    ids = share_of(wanted, seconds, part, of)
    # The suite's own file of seconds, in this checkout's Git folder: it starts the longest first and writes what each took.
    timed = os.path.join(git(root, "rev-parse", "--absolute-git-dir"), "agent-config-contract-durations.json")
    if seconds:
        with open(timed, "w", encoding="utf-8") as known:
            json.dump(seconds, known)
    ran = (subprocess.run([*suite, *criterion_args(ids, True)], cwd=root, capture_output=True, text=True) if ids
           else subprocess.CompletedProcess(suite, 0, "", ""))  # nothing named: the suite would run everything
    seen = CriterionRun(ran, ids)
    for cid, status in seen.verdicts.items():
        if status in ("FAIL", "TIMEOUT"):
            why = said_under(ran.stderr, cid)
            if looks_like_a_key("\n".join(why)):  # a scanner's own test prints made-up ones; one of them costs the whole run its logs
                why = [HIDDEN if looks_like_a_key(text) else text for text in why]
                why = [HIDDEN] if looks_like_a_key("\n".join(why)) else why  # a key over two lines
            for text in why:
                print(f"SUITE-SAID {cid} | {text}", flush=True)
    try:
        with open(timed, encoding="utf-8") as measured:
            took = {cid: round(s) for cid, s in json.load(measured).items() if cid in ids}
    except (OSError, ValueError, TypeError, AttributeError):
        took = {}
    print("SUITE-PART " + json.dumps({"sha": target, "part": part, "of": of, "total": len(wanted), "sound": not seen.difference,
                                      "verdicts": seen.verdicts, "seconds": took}), flush=True)
    return ran.returncode


def suite_host():
    """The machine config suites run on: AGENT_LAND_SUITE_HOST names one ("local" runs here); otherwise the first
    registered remote Linux machine with ssh (bin/machine_allocator.py registry), so suites leave the Mac's CPU and
    memory to Simon's work (2026-12-03: 6-7 parallel suites on the Mac at load 235 made timing tests fail and a
    post-merge run revert a correct landing). None runs locally."""
    chosen = os.environ.get("AGENT_LAND_SUITE_HOST", "")
    if chosen == GITHUB:
        return GITHUB
    if chosen == "local":
        return None
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import machine_allocator
        registry = machine_allocator.read_registry()
        if chosen:
            preferred = machine_allocator.machine_alias(registry, chosen)
            any_quiet = any(machine_allocator.quiet_active(m.get('_quiet_order'))
                            for m in registry.get('machines', []))
            # An unrecognized alias could name the quiet endpoint. Use a proven
            # nonquiet registry route until the order ends.
            if (preferred and not machine_allocator.is_ruled_out(preferred)
                    and not machine_allocator.quiet_active(preferred.get('_quiet_order'))
                    or not preferred and not any_quiet):
                return chosen
        return next(iter(remote_machines()), None)
    except Exception:  # noqa: BLE001 - no registry: run here
        pass
    return None


def remote_suite(root, host, extra, timeout):
    """Run the pinned head remotely: reuse its existing object, otherwise transfer a checked bundle. GITHUB pushes it
    instead (github_suite)."""
    if host == GITHUB:
        return github_suite(root, extra, timeout)
    global _REMOTE_LOG
    try:
        import machine_allocator
        target = git(root, 'rev-parse', 'HEAD')
        if not re.fullmatch(r'[0-9a-f]{40}',target):
            raise ValueError('suite head is not a full commit')
        probe = ('git -C ~/.agents rev-parse HEAD 2>/dev/null; '
                 f'if git -C ~/.agents cat-file -e {target}^{{commit}} 2>/dev/null; '
                 'then printf "target-present\\n"; fi')
        theirs = subprocess.run(machine_allocator.ssh_argv(host, timeout=8) +
                                [probe], capture_output=True, text=True, timeout=20)
        lines = theirs.stdout.splitlines() if theirs.returncode == 0 else []
        base = next((line for line in lines if re.fullmatch(r'[0-9a-f]{40}',line)), '')
        if theirs.returncode == 255:
            note(f'remote suite on {host}: SSH unavailable')
            return None
        present = 'target-present' in lines or base == target
        bundle = b''
        if not present:
            have = base and subprocess.run(["git", "-C", root, "cat-file", "-e", f"{base}^{{commit}}"],
                                           capture_output=True).returncode == 0
            command = ["git", "-C", root, "bundle", "create", "-", f"{base}..HEAD" if have else "HEAD"]
            try:
                made = subprocess.run(command,capture_output=True,timeout=120)
            except (OSError,subprocess.SubprocessError):
                made = subprocess.CompletedProcess(command,1,b'',b'')
            if made.returncode:
                result = subprocess.CompletedProcess(made.args, made.returncode, '',
                    'local git bundle preparation failed; remote suite was not started and no local full suite was substituted\n')
                result.preparation_failure = True
                note(f'remote suite on {host}: local bundle preparation failed (exit {made.returncode})')
                return result
            bundle = made.stdout
        note(f'remote suite on {host}: {"reuse existing head, no transfer" if present else "transfer bundle"} {target[:12]}')
        args = " ".join(shlex.quote(a) for a in extra)
        transfer = '' if present else 'b=$(mktemp) && cat > "$b" && git fetch -q --no-write-fetch-head "$b" HEAD && '
        # A non-login SSH shell has no ~/.local/bin, where node, uv and hc live: their checks would fail or skip.
        # Everything the suite writes goes to one folder on disk and leaves with it. /tmp is memory on these servers, with
        # a quota per user: on 23 Dec 2026 workers' files had filled it and two landings failed on "Disk quota exceeded".
        script = ('set -u; b=; w=; export PATH="$HOME/.local/bin:$PATH"; cd ~/.agents || exit 1; '
                  't=$(mktemp -d /var/tmp/suite.XXXXXX) || exit 1; export TMPDIR="$t"; '
                  'cleanup() { rc=$?; trap - EXIT; [ -z "$w" ] || { git worktree remove --force "$w" 2>/dev/null || rmdir "$w"; }; '
                  '[ -z "$b" ] || rm -f "$b"; rm -rf "${t:?}"; exit "$rc"; }; trap cleanup EXIT; '
                  + transfer + f'w=$(mktemp -d) && git worktree add -q --detach "$w" {target} '
                  '|| exit "$?"; '
                  # Its processor time goes back once a minute, so the lock here is kept only while the suite really works.
                  f"/usr/bin/python3 \"$w/hooks/config-contract.test.py\" {args} & s=$!; "
                  '( while [ -r "/proc/$s/stat" ]; do awk \'{printf "\\036cpu %d\\n", $14+$15+$16+$17}\' "/proc/$s/stat" >&2; '
                  'sleep 60 >/dev/null 2>&1; done ) & k=$!; '
                  'wait "$s"; rc=$?; kill "$k" 2>/dev/null; wait "$k" 2>/dev/null; '
                  'exit "$rc"')
        with tempfile.NamedTemporaryFile(prefix="config-remote-suite-") as log:
            _REMOTE_LOG = log.name
            r = subprocess.run(machine_allocator.ssh_argv(host, timeout=8) + [script], input=bundle,
                               stdout=subprocess.PIPE, stderr=log, timeout=timeout + give_way_s())
            log.seek(0)
            r.stderr = re.sub(rb"^\x1ecpu \d+\n", b"", log.read(), flags=re.M)
        if r.returncode == 255:
            note(f'remote suite on {host}: SSH execution failed')
            return None
        out, err = r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")
        return subprocess.CompletedProcess(["ssh", host], r.returncode, out, err)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        note(f'remote suite on {host}: unavailable ({type(exc).__name__})')
        return None


def run_suite(root, *extra, timeout):
    """One config suite at a time per machine (SUITE_LOCK in the shared Git directory), run on suite_host() when
    there is one; the criteria that host skips or fails run here and decide; local when no host can be used."""
    first = None if _LANDING_FIRST else os.path.join(common_dir(root), SUITE_FIRST)
    if not github_first(root) and suite_host() is None:
        yield_to_priority()  # admission before the lock: a yielding process holds no lock
    with landing_lock(os.path.join(common_dir(root), SUITE_LOCK), SUITE_LOCK_WAIT_S,
                      {"root": root, "branch": "suite " + " ".join(extra)[:60]}, what="suite lock", defer_to=first):
        started = time.monotonic()
        try:
            return _suite_under_lock(root, extra, timeout)
        finally:
            record_suite_time(root, time.monotonic() - started)


HOST_GAPS = "agent-config-host-gaps.json"
PASS_LINE = re.compile(r"^PASS  ([a-z0-9-]+)$", re.M)


def host_gaps(root):
    """Criteria the suite host left to this machine last time (it skipped them or failed them for its own
    environment), so the next run starts them here while the host runs the rest."""
    try:
        got = json.loads(open(os.path.join(common_dir(root), HOST_GAPS), encoding="utf-8").read()).get("criteria", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [c for c in got if isinstance(c, str)] if isinstance(got, list) else []


def supports_exact_ids(root):
    # Post-merge attribution can run this lander against a tree from before the collection protocol.
    # A legacy suite may ignore unknown arguments and run everything, so never probe it by execution.
    try:
        with open(os.path.join(root, "hooks", "config-contract.test.py"), encoding="utf-8") as suite:
            return "\nCONTRACT_SELECTION_PROTOCOL = 1\n" in suite.read()
    except OSError:
        return False


def criterion_args(ids, exact):
    option = "--only-id" if exact else "--only"
    return [arg for cid in ids for arg in (option, cid)]


OUTER_VERDICT = re.compile(r"(?:(PASS|FAIL)  ([a-z0-9-]+)|SKIP  ([a-z0-9-]+):.*)")


class CriterionRun:
    """Evidence from one invocation. Nested diagnostics in the protocol runner are indented."""
    def __init__(self, result, expected, *, expired=False):
        self.result = result
        self.expired = expired
        load_ids = set()
        self.verdicts = {}
        self.difference = 0
        self.has_outer_line = False
        for line in (result.stdout + "\n" + result.stderr).splitlines():
            if line.startswith("LOAD-TIMEOUT  "):
                cid = line.removeprefix("LOAD-TIMEOUT  ")
                self.has_outer_line = True
                self.difference += cid in load_ids
                load_ids.add(cid)
                continue
            if not line.startswith(("PASS  ", "FAIL  ", "SKIP  ")):
                continue
            self.has_outer_line = True
            match = OUTER_VERDICT.fullmatch(line)
            if match:
                status, cid, skipped = match.groups()
                cid = cid or skipped
                self.difference += cid in self.verdicts
                self.verdicts[cid] = status or "SKIP"
            else:
                self.difference += 1
        self.difference += len(set(expected).symmetric_difference(self.verdicts))
        failures = {cid for cid, status in self.verdicts.items() if status == "FAIL"}
        self.difference += len(load_ids - failures)
        if result.returncode == EXIT_LOAD_TIMEOUT and not load_ids:
            load_ids = failures  # older suites identify an all-timeout partition by exit code
        expected_code = (EXIT_LOAD_TIMEOUT if failures and failures <= load_ids else int(bool(failures)))
        self.difference += result.returncode != expected_code
        for cid in load_ids & failures:
            self.verdicts[cid] = "TIMEOUT"


def suite_result(runs, verdicts, code):
    """Keep both streams for diagnostics, with only the adjudicated verdicts available for attribution."""
    result = subprocess.CompletedProcess(runs[-1].args, code, "\n".join(r.stdout for r in runs),
                                        "\n".join(r.stderr for r in runs))
    result.criterion_verdicts = verdicts
    if not verdicts:
        result.stderr += "\nNo complete, consistent criterion verdicts for the requested selection.\n"
    return result


def record_reference_scope(root, runs, selected, early, required, invalid_remote, unresolved):
    row = {"t": "landing_reference_criteria", "at": now_iso(),
           "selected": len(selected), "cached_requested": len(early), "required_here": len(required),
           "unresolved": unresolved, "invalid_remote": bool(invalid_remote),
           "requested": sum(len(ids) for ids, _ in runs),
           "observed": sum(len(run.verdicts) for _, run in runs),
           "scope_difference": sum(run.difference for _, run in runs) + int(invalid_remote) + unresolved}
    try:
        import orchestrator_log
        orchestrator_log._append([row], os.path.join(os.path.dirname(common_dir(root)), "state", "orchestrator-log.jsonl"))
    except OSError as exc:
        note(f"could not record reference criterion scope: {exc.strerror}")


def record_selection(root, selected, total, running_code):
    """How many criteria a change needs before it lands: `all_for_a_part` is true when every one runs although no running code changed."""
    row = {"t": "landing_selection", "at": now_iso(), "selected": selected, "of": total, "running_code_changed": bool(running_code),
           "all_for_a_part": selected == total and not running_code}
    log_row(root, row)


def log_row(root, row):
    try:
        import orchestrator_log
        orchestrator_log._append([row], os.path.join(os.path.dirname(common_dir(root)), "state", "orchestrator-log.jsonl"))
    except Exception as exc:  # noqa: BLE001 - a number that cannot be written never stops a landing
        note(f"could not record {row['t']}: {type(exc).__name__}")


def record_host_gaps(root, here, host_passed, catalog=None):
    """Keep the list current: add this run's hand-backs, drop any the host now passes (an installed tool)."""
    passed = set(host_passed)
    keep = [c for c in dict.fromkeys(host_gaps(root) + list(here))
            if c not in passed and (catalog is None or c in catalog)]
    path = os.path.join(common_dir(root), HOST_GAPS)
    with contextlib.suppress(OSError):
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"criteria": keep, "at": dt.datetime.now(dt.timezone.utc).isoformat()}, f)
        os.replace(tmp, path)


def run_the_skipped(root, selected, verdicts, diagnostics, timeout):
    """After a run that asked GitHub first, a criterion that is still SKIP ran nowhere (the runner and this machine both
    skipped it). A registered machine runs those; while none can, the landing waits (Deferred) and names them. A failure
    beside them is reported as the failure it is."""
    unrun = [cid for cid in selected if verdicts.get(cid) == "SKIP"]
    if not unrun:
        return
    try:
        machine = calm_host(next(iter(remote_machines()), None))
    except (Exception, SystemExit):  # noqa: BLE001 - no registry here: no machine to ask
        machine = None
    there = remote_suite(root, machine, criterion_args(unrun, True), timeout) if machine else None
    if there is not None:
        run = CriterionRun(there, unrun)
        if not run.difference:
            note(f"{', '.join(unrun)}: skipped on GitHub's runner and here, run on {machine}")
            diagnostics.append(there)
            verdicts.update(run.verdicts)
    unrun = [cid for cid in unrun if verdicts[cid] == "SKIP"]
    if unrun and set(verdicts.values()) <= {"PASS", "SKIP"}:
        raise Deferred(f"no machine of ours can run these criteria now, so the landing waits: {', '.join(unrun)}")


def _suite_under_lock(root, extra, timeout):
    """The suite run itself, with the suite lock held by run_suite. The criteria the host handed back last time
    start here at the same moment as the host run, so this machine's share overlaps the host's instead of
    following it (2026-12-12: 5 hand-backs ran here after a 532 s host run, under a Mac load near 180)."""
    host = GITHUB if github_first(root) else calm_host(suite_host())
    if not supports_exact_ids(root):
        return legacy_suite(root, host, extra, timeout)

    # Freeze affected paths, substring filters and this checkout's failure cache once.
    plan = local_suite(root, *extra, "--selection-json", timeout=timeout)
    if plan.returncode:
        return suite_result([plan], {}, plan.returncode)
    try:
        selection = json.loads(plan.stdout)
        catalog_ids, selected = selection["catalog"], selection["selected"]
        for ids in (catalog_ids, selected):
            if (not isinstance(ids, list) or not ids or
                    not all(isinstance(cid, str) and re.fullmatch(r"[a-z0-9-]+", cid) for cid in ids) or
                    len(set(ids)) != len(ids)):
                raise ValueError("invalid or empty criterion list")
        catalog = set(catalog_ids)
        requested = {extra[i + 1] for i, arg in enumerate(extra) if arg == "--only-id"}
        if not requested <= set(selected) <= catalog:
            raise ValueError("requested criteria absent from selection")
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        plan.stderr += f"\ninvalid criterion selection: {exc}"
        return suite_result([plan], {}, 2)

    if "--affected" in extra:
        record_selection(root, len(selected), len(catalog), selection.get("running_code_changed"))

    # Preserve the native full-suite mode and avoid repeating impact analysis during execution.
    args = ([] if set(selected) == catalog and "--only" not in extra and "--only-id" not in extra
            else criterion_args(selected, True))
    gaps = set(host_gaps(root)) if host and host != GITHUB else set()  # GitHub's run takes no turn: nothing starts here beside it
    early = [cid for cid in selected if cid in gaps]
    if set(early) == catalog:
        early = []  # never start a speculative full suite

    def local(ids, options):
        if asked_github:
            admit_our_machines()
        try:
            result = local_suite(root, *options, timeout=timeout)
        except subprocess.TimeoutExpired:
            result = subprocess.CompletedProcess(options, EXIT_LOAD_TIMEOUT, "",
                                                 f"reference subprocess timed out after {timeout:g} s")
            return CriterionRun(result, ids, expired=True)
        return CriterionRun(result, ids)

    required, asked_github, said = list(selected), False, {}
    verdicts, diagnostics, references = {}, [], []
    invalid_remote = False
    with concurrent.futures.ThreadPoolExecutor(1) if early else contextlib.nullcontext() as pool:
        first = pool.submit(local, early, criterion_args(early, True)) if early else None
        if host:
            asked_github = host == GITHUB
            host, remote = remote_somewhere(root, host, args, timeout)
            if remote is None:
                note(f"suite path: local fallback; remote {host} unavailable")
            else:
                diagnostics.append(remote)
                said = getattr(remote, "said", {})  # only GitHub's result has it
                evidence = CriterionRun(remote, selected)
                if getattr(remote, "preparation_failure", False):
                    invalid_remote = True
                elif not evidence.difference:
                    verdicts.update(evidence.verdicts)
                    required = [cid for cid in selected if verdicts[cid] != "PASS"]
                    if host == GITHUB and required:
                        note(f"GitHub's runners did not pass {', '.join(required)}: each of these runs on a machine of ours")
                    # Out of time under load says nothing about the machine: on the list it ran on the Mac at every later landing.
                    if host != GITHUB:
                        record_host_gaps(root, [cid for cid in required if verdicts[cid] != "TIMEOUT"], set(selected) - set(required), catalog)
                elif remote.returncode not in (0, EXIT_LOAD_TIMEOUT) and not evidence.has_outer_line:
                    note(f"suite path: local fallback; remote {host} exited {remote.returncode} without a criterion verdict")
                else:
                    invalid_remote = True
        else:
            note("suite path: local (no remote suite host selected)")
        if first:
            references.append((early, first.result()))
        started_ids = set(early)
        remaining = [cid for cid in required if cid not in started_ids]
        if remaining and not invalid_remote:
            options = args if remaining == selected else criterion_args(remaining, True)
            references.append((remaining, local(remaining, options)))

    required_set = set(required)
    invalid_reference = False
    for ids, run in references:
        diagnostics.append(run.result)
        if run.expired:
            # The dispatch scope is known, but this subprocess supplied no criterion verdict.
            # Keep all of it in the receipt; only required IDs need a larger-budget retry.
            verdicts.update((cid, "EXPIRED") for cid in ids if cid in required_set)
        else:
            invalid_reference |= bool(run.difference)
            verdicts.update((cid, status) for cid, status in run.verdicts.items() if cid in required_set)
    if asked_github and not invalid_remote and not invalid_reference:
        run_the_skipped(root, selected, verdicts, diagnostics, timeout)
    for cid, lines in said.items():
        if verdicts.get(cid) == "PASS":
            note(f"{cid} passed here, failed on GitHub:" + "".join(f"\n      {line}" for line in lines[-5:]))
    if host and (references or invalid_remote):
        reference_passes = {cid for _, run in references for cid, status in run.verdicts.items() if status == "PASS"}
        unresolved = len((required_set | started_ids) - reference_passes)
        record_reference_scope(root, references, selected, early, required, invalid_remote, unresolved)
    if invalid_remote or invalid_reference:
        return suite_result(diagnostics, {}, 1)
    statuses = set(verdicts.values())
    code = EXIT_LOAD_TIMEOUT if statuses & {"EXPIRED", "TIMEOUT"} else int(statuses != {"PASS"})
    return suite_result(diagnostics, verdicts, code)


def legacy_suite(root, host, extra, timeout):
    """Historical suites accept substring selectors only and have no collection protocol."""
    if not host:
        return local_suite(root, *extra, timeout=timeout)
    host, remote = remote_somewhere(root, host, extra, timeout)
    if remote is not None and getattr(remote, "preparation_failure", False):
        return remote
    if remote is None or (remote.returncode and not failed_criteria(remote, root)):
        note(f"suite path: local fallback; remote {host} unavailable or exited without a criterion verdict")
        return local_suite(root, *extra, timeout=timeout)
    here = list(dict.fromkeys(SKIP_LINE.findall(remote.stdout) + failed_criteria(remote, root)))
    record_host_gaps(root, here, PASS_LINE.findall(remote.stdout))
    if not here:
        return remote
    reference = local_suite(root, *criterion_args(here, False), timeout=timeout)
    passed = set(PASS_LINE.findall(reference.stdout))
    code = 0 if set(here) <= passed else (reference.returncode or 1)
    def shown(text):
        return FAIL_LINE.sub(lambda m: "HOST-FAIL " + m.group(1) + " (decided by the run here)", text)
    return subprocess.CompletedProcess(remote.args, code, shown(remote.stdout) + "\n[here]\n" + reference.stdout,
                                       shown(remote.stderr) + "\n" + reference.stderr)


class Deferred(Exception):
    pass


class TurnFirst(Deferred):
    """A priority is held where this lander holds a lock: run() waits with none held and starts over."""


YIELD_MAX_MIN = 240  # a priority hold only: longer than the longest grant (local-capacity.py PRIORITY_MAX_MIN, 180).
# Any other hold (a held heavy lease, swap paging) ends after local-capacity.py BACKGROUND_SOFT_MAX_SECONDS (15 min).


def yield_to_priority(probe=False):
    """Never called with a lock held: a process that yields holds no lock, so its wait queues nobody behind it
    (2026-12-11: a land check yielding under the suite lock held it 4 h on 1.7 s of CPU). Under a lock it
    returns at once; the suite runs at low QoS anyway.
    A config suite is background work: before it starts on this machine it waits, through
    `local-capacity.py background-wait`, while Simon's priority is held, or for at most 15 min while another
    session holds a heavy lease or the host pages swap, re-checking every few minutes, printing one status line
    and publishing a wait beacon (bin/wait_beacon.py) that Herdr shows as "queued"; CPU load alone never holds it,
    since the suite runs at low QoS (Simon, 2026-12-08: "priority is front of line so also fix config",
    after eight landers ran suites beside his two priority PRs on a Mac at load 500). A remote host's run never
    waits. AGENT_LAND_CAPACITY_ROOT points it at another capacity root (tests); AGENT_LAND_YIELD_MAX_MIN bounds
    the wait, then Deferred (exit 75). `probe` (admit_our_machines) asks under a lock, never sleeps and raises TurnFirst."""
    if _HELD and not probe:
        return
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "local-capacity.py")
    capacity_root = os.environ.get("AGENT_LAND_CAPACITY_ROOT")
    cmd = ["/usr/bin/python3", script, *(["--root", capacity_root] if capacity_root else []), "background-wait",
           "--what", "config suite", "--max-min", "0" if probe else os.environ.get("AGENT_LAND_YIELD_MAX_MIN", str(YIELD_MAX_MIN))]
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True)
    for line in result.stderr.splitlines():
        note(line)
    if result.returncode:
        raise (TurnFirst if probe else Deferred)(result.stderr.strip().splitlines()[-1] if result.stderr.strip()
                       else f"local-capacity.py background-wait exited {result.returncode}")


def admit_our_machines():
    """A landing that goes to GitHub first takes no turn before its locks, since that run needs none. It asks here, before
    anything heavy starts on this machine. A lock is held by now, so this never sleeps: under a held priority it raises
    TurnFirst and run() takes the wait; a lesser hold lets the suite run at its low priority."""
    yield_to_priority(probe=True)


def local_suite(root, *extra, timeout):
    """Run the suite in its own process group, so a timeout kills its child suites too and returns at
    once instead of waiting on a grandchild that still holds the output pipes. Its caller yields to Simon's
    priority, a held heavy lease and swap paging before taking the suite lock (run_suite)."""
    cmd = [*qos_prefix(), "/usr/bin/python3", os.path.join(root, "hooks", "config-contract.test.py"), *extra]
    child = subprocess.Popen(cmd, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = child.communicate(timeout=timeout + give_way_s())
    except BaseException:  # a timeout, or the lander itself stopped (SIGTERM/SIGINT): never orphan the suite
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signal.SIGKILL)
        child.communicate()
        raise
    return subprocess.CompletedProcess(cmd, child.returncode, out, err)


NAMES_FAULT = re.compile(r'(?:ERROR|FAIL): |[\w.]*(?:Error|Exception|Expired)\b')


def first_failure(suite, wanted, room=12):
    """The lines a failed criterion printed after its name and its statement, at most room for each. Of a longer text the first line
    and the lines that name a fault: on 25 Dec 2026 a failed test was cut off after 12 lines of its normal output."""
    lines = ((suite.stdout or "") + "\n" + (suite.stderr or "")).splitlines()
    out = []
    for n, line in enumerate(lines):
        named = FAIL_LINE.match(line)
        if named and named[1] in wanted:
            said = []
            for text in lines[n + 2:]:
                if FAIL_LINE.match(text) or PASS_LINE.match(text):
                    break
                if text.strip():
                    said.append(text.strip())
            faults = [text for text in said[1:] if NAMES_FAULT.match(text)] if len(said) > room else []
            said = said[:1] + faults[:room - 1] if faults else said[:room]
            out += [f"{named[1]}: {text[:300]}" for text in said]
    return out


def rerun_failed_once(root, suite, what, budget):
    """Rerun only the criteria a pre-land run named as failed, once, as post-merge does: a load flake passes,
    a real break fails again. Passes only when every one of them reports PASS on the rerun (2026-12-03: three
    landings in a row failed on timing tests in criteria their diffs did not touch, under Mac load)."""
    verdicts = getattr(suite, "criterion_verdicts", None)
    wanted = ([cid for cid, status in verdicts.items() if status != "PASS"]
              if verdicts is not None else failed_criteria(suite, root))
    if not wanted:
        return suite
    note(f"{what} has unresolved criteria {', '.join(wanted)}; rerunning those once")
    for line in first_failure(suite, wanted):  # a pass on the rerun left no trace of what failed (four landings, 23 Dec 2026)
        note("  first run: " + line)
    exact = supports_exact_ids(root)
    try:
        again = run_suite(root, *criterion_args(wanted, exact), timeout=budget)
    except subprocess.TimeoutExpired:
        return suite_result([suite], {}, EXIT_LOAD_TIMEOUT)
    if exact:
        current = exact_verdicts(again, wanted)
        if (verdicts is not None and any(status == "FAIL" and verdicts[cid] != "FAIL"
                                              for cid, status in current.items())):
            # A timeout, skip or expiry supplied no ordinary assertion failure.
            current = {}
        unresolved = not current or any(status != "PASS" for status in current.values())
        return suite_result([suite, again], current, again.returncode or int(unresolved))
    passed = set(PASS_LINE.findall(again.stdout))
    if not again.returncode and set(wanted) <= passed:
        return again
    current = {cid: "FAIL" for cid in failed_criteria(again, root) if cid in wanted}
    return suite_result([suite, again], current, again.returncode or 1)


def exact_verdicts(suite, wanted):
    """Structured combined results already exclude diagnostic output from earlier attempts and hosts."""
    current = getattr(suite, "criterion_verdicts", None)
    if current is None:
        run = CriterionRun(suite, wanted)
        current = {} if run.difference else run.verdicts
    return current if set(current) == set(wanted) else {}


def retry_load_timeout(root, suite, timeout):
    if not supports_exact_ids(root) and not failed_criteria(suite, root):
        return run_suite(root, "--last-failed", timeout=timeout)
    if "EXPIRED" in getattr(suite, "criterion_verdicts", {}).values():
        timeout = min(2 * SUITE_TIMEOUT_CAP_S, 2 * timeout)
    return rerun_failed_once(root, suite, "load-limited contract run", timeout)


AFFECTED_PASS = "agent-config-affected-pass.json"


def _pass_key(affected, required):
    return hashlib.sha256(json.dumps([sorted(affected), sorted(required or [])]).encode()).hexdigest()


def affected_pass(root, tree, affected, required, now=None):
    """The recorded pass of the affected criteria on this exact tree and file list, if still fresh."""
    now, key = time.time() if now is None else now, _pass_key(affected, required)
    for entry in reversed(_read_passes(os.path.join(common_dir(root), AFFECTED_PASS))):
        if entry["tree"] == tree and entry.get("key") == key and 0 <= now - float(entry.get("epoch", 0)) <= SUITE_PASS_MAX_AGE_S:
            return entry
    return None


def record_affected_pass(root, tree, affected, required):
    path = os.path.join(common_dir(root), AFFECTED_PASS)
    entries = [e for e in _read_passes(path) if time.time() - float(e.get("epoch", 0)) < BY_HAND_PASS_S]
    entries.append({"tree": tree, "key": _pass_key(affected, required), "at": now_iso(), "epoch": time.time()})
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"passes": entries}, f, indent=1)
    os.replace(tmp, path)


def scope_of(root, base, head, bodies):
    """(affected files, required criteria) of a branch: what its pre-land run covers."""
    import outcome_verification
    rows = outcome_verification.acceptance_rows(bodies)
    tests = {row[field].partition('#')[0] for row in rows for field in ('test', 'isolation_test')}
    return (sorted(changed_files(root, base, head) | tests),
            {cid for row in rows for cid in (row['catalog'], row.get('isolation_catalog', row['catalog']))})


def check_branch(root, remote, base):
    """--check, before the branch joins the queue: its receipts, then the criteria it affects, on its own tree. The
    pass is recorded, so the queued landing runs them again only when merging main changed the tree (23 Dec 2026: 15
    of 43 blocked landings missed a line in a commit body, found after waiting their turn)."""
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        fail("tracked changes are uncommitted; commit them so the checks run on HEAD")
    git(root, "fetch", "--quiet", remote, "main")
    head, start = git(root, "rev-parse", "HEAD"), git(root, "merge-base", "HEAD", base)
    bodies = git(root, "log", "--no-merges", "--format=%B", f"{start}..{head}")
    problems = receipt_problems(bodies, root, changed_files(root, start, head), start, head)
    if problems:
        fail("receipts missing: " + "; ".join(problems))
    secret_scan(root, start, head)
    affected, required = scope_of(root, start, head, bodies)
    if affected_pass(root, tree_of(root), affected, required):
        note(f"affected criteria already passed on {head[:12]}; not run again")
        return 0
    contract_suite(root, tree_of(root), affected=affected, required=required)
    if git(root, "rev-parse", "HEAD") != head:
        fail("HEAD moved while the checks ran")
    record_affected_pass(root, tree_of(root), affected, required)
    note(f"checked {head[:12]}: ready to queue")
    return 0


QUICK_S, QUICK_RUN_S = 2.0, 120


def quick_first(root, *extra):
    """The selected criteria that took at most QUICK_S last time run here first, and a real red ends the check. 91 of 135 are that
    short, 32 s together; 11 of 43 red landings had one of them red and still waited for the long run, 11 minutes at the median
    (2026-12-25), one of them 30 minutes for a text one byte too long. A slow or unreadable quick run decides nothing."""
    try:
        with open(os.path.join(common_dir(root), "agent-config-contract-durations.json"), encoding="utf-8") as kept:
            quick = sorted(cid for cid, seconds in json.load(kept).items() if 0 <= float(seconds) <= QUICK_S)
    except (OSError, ValueError, TypeError, AttributeError, SystemExit):  # common_dir ends the program outside a repository
        return
    if not quick or not supports_exact_ids(root):
        return
    try:
        first = local_suite(root, *extra, *criterion_args(quick, True), timeout=QUICK_RUN_S)
        red = [cid for cid in failed_criteria(first, root) if cid in quick] if first.returncode else []
        again = local_suite(root, *criterion_args(red, True), timeout=QUICK_RUN_S) if red else None
        red = [cid for cid in failed_criteria(again, root) if cid in red] if again is not None and again.returncode else []
    except subprocess.TimeoutExpired:
        note("the quick checks took too long here; the full run decides")
        return
    if first.returncode and not failed_criteria(first, root):
        return
    if red:
        sys.stderr.write(again.stdout[-4000:] + again.stderr[-2000:])
        fail(f"a quick check is red, so the long run was not started: {', '.join(red)}")
    return len(quick)


def preview(root, below):
    """Exit code: 0 when what HEAD adds to `below` carries its own receipts and no quick check is red. On 26 Dec 2026 a stack
    of five units stopped the queue four times for faults this finds in a minute."""
    problems = own_receipts(root, git(root, "merge-base", below, "HEAD"))[1]
    print("receipts: OK" if not problems else "receipts MISSING (the land check will refuse): " + "; ".join(problems), flush=True)
    ran = quick_first(root)
    print(f"quick checks: none red of {ran}" if ran else "quick checks: NOT RUN (no times on record, or too slow here)")
    return 0 if ran and not problems else 1


def own_receipts(root, start):
    """(the commit bodies since `start`, what the land check would refuse in them)"""
    bodies = git(root, "log", "--no-merges", "--format=%B", f"{start}..HEAD")
    return bodies, receipt_problems(bodies, root, changed_files(root, start, "HEAD"), start, "HEAD")


def contract_suite(root, tree, affected=None, required=None):
    """Pass the contract suite on tree, with one retry under load. With `affected` (repo-relative paths) only
    the criteria those files can break run: the pre-land run; the full suite then runs after the landing
    (post_merge). AGENT_LAND_PRELAND=full makes the pre-land run the full suite. A full run reuses, and
    records, a clean pass on the same tree."""
    if os.environ.get("AGENT_LAND_PRELAND") == "full":
        affected = None
    required = set(required or [])
    passed = set()
    extra = ["--affected", *affected] if affected else []
    what = "the affected contract criteria" if affected else "the contract suite"
    if not affected:
        seen = recorded_suite_pass(root, tree)
        if seen:
            note(f"contract suite already passed on tree {tree[:12]} ({seen.get('by', 'unknown')} at "
                 f"{seen.get('at', 'an unknown time')}); not run again")
            return
    if affected:
        quick_first(root, *extra)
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
    passed.update(PASS_LINE.findall(suite.stdout))
    if suite.returncode == EXIT_LOAD_TIMEOUT:
        note(f"{what} has unresolved load timeouts; retrying the outstanding criteria once")
        try:
            suite = retry_load_timeout(root, suite, budget)
        except subprocess.TimeoutExpired:
            fail(f"the retry of {what}'s timed-out criteria timed out under load")
    elif suite.returncode:
        suite = rerun_failed_once(root, suite, what, budget)
    if suite.returncode:
        sys.stderr.write(suite.stdout[-4000:] + suite.stderr[-2000:])
        fail(f"{what} failed" + (" (timed out under load twice)" if suite.returncode == EXIT_LOAD_TIMEOUT else ""))
    passed.update(PASS_LINE.findall(suite.stdout))
    missing = required - passed
    if missing:
        proof = run_suite(root, *criterion_args(missing, supports_exact_ids(root)), timeout=budget)
        if proof.returncode or not missing <= set(PASS_LINE.findall(proof.stdout)):
            fail('acceptance tests lack current-tree named PASS: '+', '.join(sorted(missing)))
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


def spans_to_scan(root, base, head, kept):
    """(`from..to`, commit or "") for the scan of what `base..head` makes public: the whole range, then each commit of it that did not
    pass before under this scan and this list of names. A merge is read from the parent that `base` holds already, so main's own
    lines are not read again and a name put in while merging is."""
    spans = [(f"{base}..{head}", "")]
    clean = clean_commits(kept)
    for line in git(root, "rev-list", "--parents", f"{base}..{head}").splitlines():
        sha, *parents = line.split()
        if sha in clean:
            continue
        public = [p for p in parents[1:] if subprocess.run(["git", "-C", root, "merge-base", "--is-ancestor", p, base],
                                                           capture_output=True).returncode == 0]
        spans.append((f"{public[0] if public else sha + '^'}..{sha}", sha))
    return spans


def clean_file(root, identity):
    """Where the commits that passed are kept: another scan or another list of names starts a new file. Asked once, before the first
    scan: a name listed while the scan runs was not looked for."""
    seal = hashlib.sha256()
    for path in (os.path.join(root, "dotfiles", "secret-scan.sh"), identity):
        with open(path, "rb") as f:
            seal.update(hashlib.sha256(f.read()).digest())
    return os.path.join(common_dir(root), f"agent-config-scanned-{seal.hexdigest()[:16]}")


def clean_commits(kept):
    try:
        with open(kept, encoding="utf-8") as f:
            return set(f.read().split())
    except (OSError, ValueError):
        return set()


def keep_clean(kept, sha):
    if not sha or os.environ.get("SKIP_IDENTITY_GUARD"):
        return  # passed on an exception, not on the list
    try:
        with open(kept, "a", encoding="utf-8") as f:
            f.write(sha + "\n")
    except OSError as exc:
        note(f"could not keep a scanned commit: {exc.strerror}")


def secret_scan(root, base, head):
    """The whole range and each commit of it: a name put in and taken out again stays readable in the public history. Without a
    readable list of private names the scan itself passes silently, so a landing stops there (29 Dec 2026)."""
    identity = private_list(root)
    if not identity:
        fail("the private names cannot be checked here (no readable identity.local.json, or no jq)")
    kept = clean_file(root, identity)
    spans = spans_to_scan(root, base, head, kept)
    for span, sha in spans:
        scan = subprocess.run(["bash", os.path.join(root, "dotfiles", "secret-scan.sh"),
                               "--range", span], cwd=root, env={**os.environ, "AGENT_IDENTITY_FILE": identity}, capture_output=True, text=True)
        if scan.returncode:
            sys.stderr.write(scan.stderr)
            fail("the secret scan blocked the landing commits" + (f": commit {sha[:12]} holds it, and a later commit does not take it "
                                                                  "out of the history" if sha else ""))
        keep_clean(kept, sha)
    log_row(root, {"t": "landing_scan", "at": now_iso(), "commits": len(spans) - 1, "each_commit": True})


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


CONFIG_CODE = re.compile(r"^(?:bin|hooks)/[^/]+\.(?:py|sh|js|mjs|ts)$")


def _guard():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location('mainstream_first_guard', Path(__file__).resolve().parents[1]/'hooks'/'mainstream-first-guard.py')
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    return owner


def reuse_missing(bodies, files):
    """'' unless the landing changes bin/ or hooks/ code (tests excluded) and no commit body carries a valid
    `Reuse:` candidate table (hooks/mainstream-first-guard.py reuse_errors, candidates=True, the one parser)."""
    code = sorted(f for f in files if CONFIG_CODE.match(f) and ".test." not in f)
    if not code:
        return ""
    guard = _guard()
    starts = [m.start() for m in guard.REUSE_HEAD.finditer(bodies)]
    # Every block in the range is checked (one per commit that carries one), not only the first.
    errors = [e for a, b in zip(starts, starts[1:] + [len(bodies)])
              for e in guard.reuse_errors(bodies[a:b], candidates=True)] if starts else guard.reuse_errors(bodies, candidates=True)
    if not errors:
        return ""
    return (f"a `Reuse:` table for the bin/hooks code it changes ({', '.join(code[:3])}): one row per candidate searched "
            f"for the failure class, Component | Upstream | Adoption | Source | Verdict (reuse, extend, replace, "
            f"reject <reason>, decide <trade-off>, or custom with `nothing upstream does <X>`); " + "; ".join(errors[:4]))


def reuse_decisions(bodies):
    """Simon decisions the hand-back must name: an upstream that would replace a whole part."""
    return _guard().reuse_decisions(bodies)


GLOSSARY = "contracts/glossary.json"
ROLES = "contracts/agent_roles.json"
# A part's name is its file's stem (a skill's folder, a role's key). A dot in the stem (x.test.py) or another
# extension (bin/*.html, *.json: data) is no part.
PART_NAME = re.compile(r"(?:bin|hooks)/([^/.]+)(?:\.(?:py|sh|js|mjs|ts|zsh))?|references/([^/]+)\.md"
                       r"|skills/[^/]+/skills/([^/]+)/SKILL\.md")
TERM_SOURCE = re.compile(r"https?://\S+|none found:\s*\S+", re.I)


def part_names(root, rev):
    """The bin/, hooks/, skill, reference and agent role names rev carries."""
    paths = git(root, "ls-tree", "-r", "--name-only", rev).splitlines()
    names = {next(filter(None, m.groups())) for m in map(PART_NAME.fullmatch, paths) if m}
    if ROLES in paths:
        names |= {row["role"] for row in json.loads(git(root, "show", f"{rev}:{ROLES}"))["roles"]}
    return names


def glossary_missing(root, base, head):
    """'' unless base..head adds a part name that no glossary row with a source covers, under `names` or as its
    term. Only added names are judged, so a landing that adds no part is never refused (no network)."""
    added = part_names(root, head) - part_names(root, base)
    if not added:
        return ""
    covered = set()
    try:
        for row in json.loads(git(root, "show", f"{head}:{GLOSSARY}", check=False))["terms"]:
            if TERM_SOURCE.match(row.get("source", "")):
                covered |= {*row.get("names", []), row["term"].replace(" ", "-"), row["term"].replace(" ", "_")}
    except (ValueError, KeyError, TypeError, AttributeError):
        covered = set()  # no readable glossary covers nothing
    missing = sorted(added - covered)
    if not missing:
        return ""
    return (f"no glossary row for the new name(s) {', '.join(missing)}: read {GLOSSARY} first, then list each name "
            f"under its term, or add a row (term, means, source, names) after looking the term up "
            f"(references/code-best-practices.md § Use the industry's name)")


def mainstream_errors(bodies, root=None, base=None, head=None):
    """Reuse the existing mainstream guard rather than reimplementing adoption policy."""
    owner = _guard()
    names,records,errors=owner.capability_inventory(bodies)
    if root is not None:
        errors+=owner.dependency_errors(root,base,head,list(records.values()))
    return names,records,errors


def holds_check(root, sha, name):
    """True when the commit's own tree already holds this check, so its author could meet it."""
    return not subprocess.run(["git", "-C", root, "grep", "-q", f"def {name}(", sha, "--", "bin/config-land-check.py"],
                              capture_output=True).returncode


RULE_FILE = re.compile(r"KPIS\.md|(?:rules|references|skills)/.+\.md")
# An instruction: DO or DON'T in capitals before what to do. "a DO line" and "DO / DON'T" speak about rules.
RULE_LINE = re.compile(r"(?<![\w\"'`/])(?<!/ )(?:DO NOT|DO|DON['’]T)\b[*_:]*\s+(?!(?:lines?|and|or|half|rules?)\b)[a-z`\"“\[(*]")
WORDS_DATE = re.compile(r"\b20\d\d-\d\d-\d\d\b|\b\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b")
HIS = (r"\b(?:his|the owner's)\s+(?:[\w-]+\s+){0,2}(?:words?|orders?|asks?|requests?|messages?)\b"
       r"|\b(?:he|Simon|the owner)\s+(?:typed|said|wrote|asked|ordered|dictated|wanted)\b")
HIS_WORDS = re.compile(rf"(?:{HIS}|\bSimon\b)" r"(?:(?![.!?]\s)[^\"“”]){0,160}(?:\"([^\"]{12,}?)\"|“([^”]{12,}?)”)", re.I)
HIS_ORDER = re.compile(rf"(?:\S+\.md\W+)?(?:an?\s+|the\s+)?(?:{HIS})", re.I)
SOURCE_LINE = re.compile(r"(?:[-*]\s+)?Source:\s*(.*)")
BODY_RECORD = re.compile(r"(?:Reworded|Acceptance|mainstream|Capabilities):|\|")  # quoted text there is no speech
BODY_HEAD = re.compile(r"(?:Before|After|Clause|KPI|Evidence|Practice|Source|Outcome|Observe|Reuse|Reworded|Acceptance"
                       r"|mainstream|Capabilities|Safeguard changes|Co-Authored-By|Simon's words)\b[^:]*:|[-*]\s|\d+[.)]\s|#|\|")


def written_items(text):
    """Paragraphs, bullets and receipt lines with their wrapping joined; a bullet keeps the "Simon's words:" above it."""
    items, lead, fresh = [], "", True
    for line in map(str.strip, text.splitlines()):
        if not line:
            fresh = True
        elif fresh or BODY_HEAD.match(line):
            bullet = re.match(r"[-*]\s", line)
            if items and items[-1].endswith(":"):
                lead = items[-1] + " "
            elif not bullet:
                lead = ""
            items.append((lead if bullet else "") + line)
            fresh = False
        else:
            items[-1] += " " + line
    return items


def his_words(item):
    """The owner's quoted words in one item that also names their date."""
    if BODY_RECORD.match(item) or not WORDS_DATE.search(item):
        return []
    return [a or b for a, b in HIS_WORDS.findall(item)]


def other_source(item):
    """A usable `Source:` line. "his order" is no other source: a rule from him needs his words."""
    found = SOURCE_LINE.match(item)
    return bool(found) and len(found[1].split()) > 1 and "<" not in found[1] and not HIS_ORDER.match(found[1])


def plain_rule(sentence):
    return re.sub(r"[*_`]", "", sentence).rstrip(" .:;")


def section_words(text, plain, sentences):
    """The owner's dated words in the section of text that holds this sentence."""
    for part in re.split(r"(?m)^(?=#{1,6} )", text):
        if plain in {plain_rule(s) for s in sentences(part)}:
            return [w for item in written_items(part) for w in his_words(item)]
    return []


def restored_texts(root, start, body, paths):
    """What a revert brings back: these files as they stood on main in, or just before, a commit the body names."""
    if not re.match(r"(?:revert|reapply|re-land)", body, re.I):
        return []
    named = [sha for sha in EVIDENCE_SHA.findall(body)
             if not subprocess.run(["git", "-C", root, "merge-base", "--is-ancestor", sha, start], capture_output=True).returncode]
    return [text_at(root, rev, path) for sha in named for rev in (sha, sha + "^") for path in paths]


def text_at(root, rev, path):
    return subprocess.run(["git", "-C", root, "show", f"{rev}:{path}"], capture_output=True, text=True).stdout


def rule_words_missing(root, base, head, judged=None, reader=None):
    """Problems of DO / DON'T lines that base..head adds or changes with neither the owner's dated words nor another
    source (references/config-writing-standard.md § Simon's raw words stand beside the rule). The words stand in the body
    of the commit that writes the rule, in any body of the landing that names the rule's file, or new beside the rule. A
    moved line is not new, nor is one a revert brings back; a changed line keeps the words that stood beside it. Only a
    commit whose own tree holds this check is judged, like kpi_line_problems."""
    import functools
    from difflib import SequenceMatcher
    import config_text
    judged = judged or (lambda sha: holds_check(root, sha, "rule_words_missing"))
    sentences = functools.lru_cache(None)(config_text.sentences)
    start = git(root, "merge-base", base, head)
    try:
        old, new = config_text.snapshot(root, start), config_text.snapshot(root, head)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        return [f"the rule lines are unreadable: {exc}"]
    known = {plain_rule(s) for text in old.values() for s in sentences(text)}
    added = {}
    for path, text in new.items():
        if RULE_FILE.fullmatch(path) and text != old.get(path):
            added.update({plain_rule(s): (path, s) for s in sentences(text) if RULE_LINE.search(s) and plain_rule(s) not in known})
    if not added:
        return []
    old_words = {w for text in old.values() for item in written_items(text) for w in his_words(item)}
    settled = {p for p, (path, _) in added.items() if set(section_words(new[path], p, sentences)) - old_words}
    named, quoted = set(), []
    for sha in git(root, "rev-list", "--reverse", "--topo-order", f"{start}..{head}").split():
        paths = [p for p in git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "-c", sha).splitlines() if config_text.protected(p)]
        before = [text_at(root, parent, p) for parent in git(root, "log", "-1", "--format=%P", sha).split() for p in paths]
        gone = {plain_rule(s): text for text in before for s in sentences(text)}
        now = {plain_rule(s) for p in paths for s in sentences(text_at(root, sha, p))}
        fresh = {p for p in now - set(gone) if p in added or RULE_LINE.search(p)}
        body = git(root, "log", "-1", "--format=%B", sha)
        settled |= {plain_rule(s) for text in restored_texts(root, start, body, paths) for s in sentences(text)}
        items = written_items(body)
        backing = [item for item in items if his_words(item) or other_source(item)]
        named |= {p for p, (path, _) in added.items() if any(path in item for item in backing)}
        if backing or not judged(sha):
            settled |= fresh
        if fresh & set(added) or any(path in item for item in backing for path, _ in added.values()):
            quoted += [(w, bool(SOURCE_LINE.match(item))) for item in backing for w in his_words(item)]
        for rule in fresh - settled:  # a changed line keeps the words of the line it was
            likely = [(SequenceMatcher(None, rule, p).ratio(), p) for p in set(gone) - now
                      if SequenceMatcher(None, rule, p).quick_ratio() > 0.6]
            ratio, was = max(likely, default=(0, ""))
            if ratio > 0.6 and (was in settled or section_words(gone[was], was, sentences)):
                settled.add(rule)
    problems = [f'{path}: the new or changed rule "{text[:90]}" names no origin'
                for p, (path, text) in added.items() if p not in settled | named]
    if problems:
        path = next(path for p, (path, _) in added.items() if p not in settled | named)
        problems.append(f"add one line per file to a commit body of this landing, his exact words when the rule comes from him: "
                        f"`Simon's words, <date>, for {path}: \"<what he typed>\"`, else `Source: {path}: <research page, measured "
                        f"defect, or the existing rule it repeats>`; a private name in the quote is cut or written {config_text.PRIVATE}")
    patterns = config_text.private_patterns(root)
    if any(pattern.search(w) for w, _ in quoted for pattern in patterns):  # never print the name
        problems.append(f"his words in a commit body hold a known private name: cut it or write {config_text.PRIVATE}")
    elif quoted and not problems:
        in_text = {q for text in new.values() for q in config_text.quotes(text)}
        # A `Source:` line may quote the rule itself: public in this landing, and no speech of his.
        rules = [plain_rule(config_text.norm(text)) for path, after in new.items() if RULE_FILE.fullmatch(path) and after != old.get(path)
                 for text in (after, old.get(path, ""))]
        his = {config_text.norm(w) for w, sourced in quoted if not sourced or not any(plain_rule(config_text.norm(w)) in text for text in rules)}
        unread = [w for w in dict.fromkeys(config_text.norm(w) for w, _ in quoted) if w in his and w not in in_text]
        said = (reader or config_text.quote_reader)(unread) if unread else ""
        if said:
            problems.append("his words in a commit body may hold a private detail, or the second reader gave no verdict: " + said[:300])
    return problems


def _holds_lean(root, sha):
    """The commit's own tree has KPI 11, so its author could name it."""
    return not subprocess.run(["git", "-C", root, "grep", "-qF", "11. **No waste.**", sha, "--", "KPIS.md"], capture_output=True).returncode


def kpi_line_problems(root, base, head):
    """Each KPI line names all of them, `=` allowed (KPIS.md 10). Only a commit whose own tree already holds this check is
    judged by it: one written before the rule landed, and waiting since, keeps the old rule."""
    import kpi
    problems = []
    for sha in git(root, "rev-list", "--no-merges", f"{base}..{head}").split():
        lines = [x.strip() for x in git(root, "log", "-1", "--format=%B", sha).splitlines() if x.strip().startswith("KPI:")]
        if not lines or not holds_check(root, sha, "kpi_line_problems"):
            continue
        problems += [f"the `KPI:` line of {sha[:8]} does not name {', '.join(gone)}"
                     for gone in (kpi.kpi_names_missing(line, None if _holds_lean(root, sha) else kpi.TEN[:10]) for line in lines) if gone]
    if problems:
        problems.append("copy this line and set each sign to +, = or -: `KPI: " + ", ".join(f"{n} =" for n in kpi.TEN) + "`")
    return problems


def day_kpi_line():
    """What each hand-back of a config change ends with (references/session-performance.md § Adherence to the ten)."""
    try:
        import kpi
        return "for the hand-back: " + kpi.day_line()
    except Exception as exc:  # noqa: BLE001 - a number never stops a landing
        return f"for the hand-back: the KPI numbers are unread ({type(exc).__name__})"


def receipt_problems(bodies, root, files=(), base=None, head=None):
    """Every commit-body receipt validate() refuses a landing without, checked up front by --diff."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import outcome_verification
    problems = []
    if not any(line.strip().startswith("KPI:") for line in bodies.splitlines()):
        problems.append("no `KPI:` line")
    elif base and head:
        problems += kpi_line_problems(root, base, head)
    missing = evidence_missing(bodies)
    if missing:
        problems.append("no " + missing)
    reuse = reuse_missing(bodies, files)
    if reuse:
        problems.append("no " + reuse)
    if set(outcome_verification.metadata(bodies)) != {"outcome", "observe"}:
        problems.append("no `Outcome:` and bounded `Observe:` lines")
    unproven = saved_cases_problem(root, files)
    if unproven:
        problems.append("saved cases: " + unproven)
    capabilities, _, errors = mainstream_errors(bodies, root if base else None, base, head)
    problems += ["mainstream: " + e for e in errors]
    problems += ["acceptance: " + e for e in outcome_verification.acceptance_errors(bodies, root, capabilities)]
    if base is not None:
        import config_text
        problems += config_text.range_problems(root, base, head or "HEAD")
        unnamed = glossary_missing(root, base, head or "HEAD")
        if unnamed:
            problems.append(unnamed)
        problems += ["signals: " + e for e in outcome_verification.signals_gone(root, base, head or "HEAD", bodies)]
        problems += rule_words_missing(root, base, head or "HEAD")
    return problems


def saved_cases_problem(root, files):
    """A change to the check on open asks lands only with a passing run of its saved cases (bin/ask_score.py)."""
    if "bin/ask_audit.py" not in files:
        return ""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import ask_score
    return ask_score.problem(root)


def record_receipts(problems):
    """Counts only, for the acceptance observation (orchestrator-log.jsonl, t=land-receipts): one row per real try to queue
    a landing. A preview that names a missing line is the feature at work, no miss (24 Dec 2026). Never fails the caller."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import orchestrator_log
        row = dict(t="land-receipts", at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), missing=len(problems))
        orchestrator_log._append([row], orchestrator_log.log_path())
        return row
    except Exception:  # Telemetry is side work: the review diff prints either way.
        return None


def record_mainstream_landing(root, head, bodies):
    """Publish a count only after a confirmed native landing. The gate owns the required receipts."""
    import outcome_verification
    import orchestrator_log
    from pathlib import Path
    try:
        if common_dir(root) != str((Path.home()/'.agents/.git').resolve()):
            return
        names, records, errors = mainstream_errors(bodies)
        if names and not errors:
            event = dict(t='mainstream-check', phase='config-landed', head=head, epoch=time.time(),
                         capability_count=len(names), validated_count=sum(n in records for n in names),
                         inventory_digest=hashlib.sha256(json.dumps(sorted(names),separators=(',',':')).encode()).hexdigest())
            orchestrator_log._append([event], str(outcome_verification.source_path('orchestrator-log.jsonl')))
            ident=outcome_verification.record_id('config',head)
            if ident in outcome_verification.read():
                with outcome_verification.transaction(skip_busy=True) as data:
                    if data is not None and ident in data:
                        data[ident]['mainstream_published']=True
            return True
    except Exception:
        # Observability can fail independently of the landing and its required private outcome state.
        return


def arm_observation(root, head, bodies, before):
    """Required declaration gate is bounded; telemetry availability is observation debt."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'outcome_verification.py')
    try:
        result = subprocess.run([sys.executable,script,'config-arm',root,head,before],input=bodies,
                                capture_output=True,text=True,timeout=45)
    except subprocess.TimeoutExpired:
        fail('required observation declaration could not be preserved within 45 seconds; retry the gate')
    if result.returncode:
        fail('required observation declaration unavailable: '+result.stderr[-1000:])


def post_observation(root, head, before, at):
    """One bounded background attempt; native landing history recovers missed activation."""
    import signal
    signal.signal(signal.SIGALRM, lambda *_: sys.exit(1))
    signal.alarm(20)  # detached, so nobody waits; loading the behaviour check alone took 1.5 s on a loaded machine
    import outcome_verification
    subprocess.run([sys.executable,os.path.join(os.path.dirname(os.path.abspath(__file__)),'obligations.py'),
                    'event','landed','--text',head],capture_output=True,timeout=2)
    bodies = git(root,'log','--no-merges','--format=%B',f'{before}..{head}')
    outcome_verification.config_landed(root,head,bodies,now=at)
    record_mainstream_landing(root,head,bodies)
    outcome_verification.scan_acceptance()


def start_observation(root, head, before, at):
    try:
        # From the main checkout: the marshal deletes the landed worktree, and this program's modules with it, seconds later.
        home = os.path.dirname(common_dir(root))
        script = os.path.join(home, 'bin', os.path.basename(__file__))
        root, script = (home, script) if os.path.isfile(script) else (root, os.path.abspath(__file__))
        subprocess.Popen([sys.executable,script,'--post-observe',root,head,before,str(at)],
                         stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception:
        note('landing confirmed; background observation unavailable, native-history recovery remains pending')


def validate(root, remote, reviewed, base):
    """Every check, outside the lock: merge, review hash, KPI/Evidence/Practice lines, contract suite, secret scan.
    Returns (head, digest, the main sha it validated against)."""
    head, digest = merged_and_reviewed(root, remote, reviewed, base)
    # The main this head contains, read now: refs/remotes/<remote>/main is shared by every worktree, so another
    # lander's post-push fetch can move it while this suite runs.
    validated_main = git(root, "merge-base", head, base)
    bodies = git(root, "log", "--no-merges", "--format=%B", f"{base}..{head}")
    import config_text
    text_errors = config_text.range_problems(root, base, head)
    if text_errors:
        fail("config text: " + "; ".join(text_errors))
    kpi_lines = [line for line in bodies.splitlines() if line.strip().startswith("KPI:")]
    if not kpi_lines:
        fail("no landing commit names its KPI effect: add a `KPI:` line to a commit body, e.g. "
             "`KPI: coverage =, quality =, speed +, observation =, giants =, accuracy =, business =, words =, "
             "language =, together + (one fewer Stop block per request)` (KPIS.md)")
    short = kpi_line_problems(root, base, head)
    if short:
        fail("; ".join(short))
    missing = evidence_missing(bodies)
    if missing:
        fail(f"no landing commit carries {missing}: run `python3 ~/.agents/bin/config_evidence.py gather --term "
             f"<phrase>` and the online check, then put its block in a commit body "
             f"(references/session-performance.md § Local evidence for a config change)")
    reuse = reuse_missing(bodies, changed_files(root, base, head))
    if reuse:
        fail(f"no landing commit carries {reuse} (skills/sk/skills/agent-config-update § Search for reuse first)")
    for decision in reuse_decisions(bodies):
        note(f"Simon decision for the hand-back: {decision}")
    unnamed = glossary_missing(root, base, head)
    if unnamed:
        fail(unnamed)
    wordless = rule_words_missing(root, base, head)
    if wordless:
        fail("; ".join(wordless))
    unproven = saved_cases_problem(root, changed_files(root, base, head))
    if unproven:
        fail("saved cases: " + unproven)
    import outcome_verification
    if set(outcome_verification.metadata(bodies)) != {'outcome','observe'}:
        fail('config change record requires Outcome: and Observe: fields: name the intended real-use metric and its bounded observation')
    capabilities, _, errors = mainstream_errors(bodies,root,base,head)
    if errors:
        fail('mainstream evidence: '+ '; '.join(errors))
    acceptance = outcome_verification.acceptance_errors(bodies, root, capabilities)
    if acceptance:
        fail('acceptance evidence: '+ '; '.join(acceptance))
    affected, required = scope_of(root, base, head, bodies)
    if os.environ.get("AGENT_LAND_PRELAND") != "full" and affected_pass(root, tree_of(root), affected, required):
        note(f"affected criteria already passed on this exact tree {tree_of(root)[:12]}; not run again")
    else:
        contract_suite(root, tree_of(root), affected=affected, required=required)
        record_affected_pass(root, tree_of(root), affected, required)  # a retry of this landing starts from here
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
    import config_text
    text_errors = config_text.range_problems(root, base, head)
    if text_errors:
        fail("config text: " + "; ".join(text_errors))
    import outcome_verification
    bodies = git(root,'log','--no-merges','--format=%B',f'{base}..{head}')
    acceptance = outcome_verification.acceptance_rows(bodies)
    required = {cid for row in acceptance for cid in (row['catalog'],row.get('isolation_catalog',row['catalog']))}
    test_files = {row[field].partition('#')[0] for row in acceptance for field in ('test','isolation_test')}
    if overlap:
        note(f"main moved and touched {len(overlap)} file(s) this diff touches ({', '.join(sorted(overlap)[:3])}); "
             f"running the full suite on the merged tree")
        contract_suite(root, tree_of(root), affected=sorted(changed_files(root, base, head) | overlap | test_files),required=required)
    else:
        note(f"main moved ({validated_main[:12]} -> {now_main[:12]}) in other files; re-running the cross-file "
             f"criteria only")
        extra = [arg for c in sorted(set(CROSS_FILE_CRITERIA) | required) for arg in ("--only", c)]
        suite = run_suite(root, *extra, timeout=suite_timeout(*host_load()))
        if suite.returncode or not required <= set(PASS_LINE.findall(suite.stdout)):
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
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import atomic_file
    atomic_file.write_text(path, json.dumps({"verified": entries[-KEEP:]}, indent=1), encoding="utf-8")
    print(f"verified {head}")

    paths = git(root, "diff", "--name-only", base, head, check=False).replace("\n", " ")  # before main moves
    before = git(root, "rev-parse", base)
    import outcome_verification
    bodies = git(root,'log','--no-merges','--format=%B',f'{before}..{head}')
    arm_observation(root,head,bodies,before)
    outcome_verification.plan_behaviour(root,head,before,bodies)  # which clauses a reader must see (KPIS.md 4)
    pushed = subprocess.run(["git", "-C", root, "push", "--quiet", remote, f"{head}:refs/heads/main"],
                            capture_output=True, text=True)
    if pushed.returncode:
        fail(f"the push to {remote}/main was rejected: {pushed.stderr.strip()}. Something landed outside "
             f"the lock; run --diff and land again, never force")
    confirmed_at = time.time()
    git(root, "fetch", "--quiet", remote, "main")
    if git(root, "rev-parse", base) != head:
        fail(f"{remote}/main does not point at {head[:12]} after the push")
    print(f"landed {head} on {remote}/main")
    activate_live(root)
    start_observation(root,head,before,confirmed_at)
    return before


POST_LOCK = "agent-config-postmerge.lock"
POST_LOG = "agent-config-postmerge.jsonl"
# Landed shas the full suite has not yet covered, oldest first (coalesced post-merge, as GitHub's merge queue
# batches and Bors-NG bisects: https://bors.tech/documentation/). One run on the newest covers them all.
POST_PENDING = "agent-config-postmerge-pending.json"
POST_PENDING_LOCK = "agent-config-postmerge-pending.lock"
# Run the coalesced post-merge before the next landing once this many landings, or a landing this old, wait
# unverified, so main is never unverified for long under a constant queue.
POST_MAX_PENDING = 5
POST_MAX_AGE_S = 30 * 60  # also the longest one waits for a fix that is still coming (orchestrator order, 23 Dec 2026)
# A change to a guard, the landing step or the ask recorder gets a full run of its own: nothing shares it.
RUNS_ALONE = re.compile(r"hooks/[\w-]*(guard|gate)[\w-]*\.(py|sh)|hooks/intent-ledger\.sh|settings\.json|dotfiles/secret-scan\.sh"
                        r"|bin/(config-land-check|config_land_queue|intent_intake)\.py")


@contextlib.contextmanager
def _pending_locked(root):
    fd = os.open(os.path.join(common_dir(root), POST_PENDING_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # held for one read-modify-write only
        yield
    finally:
        os.close(fd)


def read_pending(root):
    """The landings no full suite has covered yet, oldest first: [{sha, before, branch, at, epoch}]."""
    try:
        with open(os.path.join(common_dir(root), POST_PENDING), encoding="utf-8") as f:
            rows = json.load(f).get("pending", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("sha"), str) and isinstance(r.get("before"), str)]


def _write_pending(root, rows):
    path = os.path.join(common_dir(root), POST_PENDING)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"pending": rows}, f, indent=1)
    os.replace(tmp, path)


def record_pending(root, sha, before, branch=""):
    with _pending_locked(root):
        rows = [r for r in read_pending(root) if r["sha"] != sha]
        rows.append({"sha": sha, "before": before, "branch": branch, "at": now_iso(), "epoch": time.time()})
        _write_pending(root, rows)


def clear_pending(root, shas):
    """Drop exactly these shas: a landing recorded while their run went on stays pending."""
    with _pending_locked(root):
        _write_pending(root, [r for r in read_pending(root) if r["sha"] not in set(shas)])


def runs_alone(root, before, head):
    """The files of this range that must not share a full run with another landing."""
    return sorted(f for f in changed_files(root, before, head) if RUNS_ALONE.fullmatch(f))


def post_merge_due(pending, queued, now=None, coming=(), alone=()):
    """Why one shared full run should start now, or '' to keep landing or waiting. It starts when nothing is queued
    and no fix is coming (`coming`: branches just finished), at POST_MAX_PENDING landings
    (AGENT_LAND_POST_MERGE_MAX_PENDING), when the oldest is POST_MAX_AGE_S old (AGENT_LAND_POST_MERGE_MAX_AGE_S), or
    when `alone` names files of the newest or the next landing that share no run. bin/config_land_queue.py's marshal
    asks before each landing."""
    if not pending:
        return ""
    if alone:
        return f"{alone[0]} shares no full run"
    if not queued and not coming:
        return "the land queue is empty and no fix is coming"
    limit = int(os.environ.get("AGENT_LAND_POST_MERGE_MAX_PENDING") or POST_MAX_PENDING)
    if len(pending) >= limit:
        return f"{len(pending)} landings wait unverified (cap {limit})"
    max_age = float(os.environ.get("AGENT_LAND_POST_MERGE_MAX_AGE_S") or POST_MAX_AGE_S)
    age = (time.time() if now is None else now) - min(float(r.get("epoch", 0)) for r in pending)
    if age >= max_age:
        return f"the oldest unverified landing is {age / 60:.0f} min old (cap {max_age / 60:.0f} min)"
    return ""


def start_post_merge(root, remote, sha, before, branch=""):
    """Record the landing as pending a full-suite run, then start one coalesced run (trunk-based development:
    small batches land as each unit is done, the full suite runs on trunk after the merge, and a red trunk is
    reverted). Under the marshal (AGENT_LAND_BY_MARSHAL=1) nothing starts: it runs one for every pending landing
    when its queue empties (bin/config_land_queue.py). Otherwise one run starts detached, from the main
    checkout's own script. AGENT_LAND_POST_MERGE=sync runs it inline (tests); =off records and runs nothing."""
    mode = os.environ.get("AGENT_LAND_POST_MERGE", "async")
    if mode == "off":
        return
    record_pending(root, sha, before, branch)
    if os.environ.get("AGENT_LAND_BY_MARSHAL") == "1":
        print(f"post-merge full suite pending for {sha[:12]}: the marshal runs one for every pending landing "
              f"when its queue empties")
        return
    # The run outlives the lander, whose worktree is removed once the landing is verified: it starts from the main
    # checkout beside the common git dir, with that checkout's script, so its sibling bin/ calls still resolve
    # (2026-12-12: seven auto-reverts ran a removed worktree's script, failed to activate and lost their report).
    home = os.path.dirname(common_dir(root))
    script = os.path.join(home, "bin", "config-land-check.py")
    if not os.path.exists(script):
        script = os.path.abspath(__file__)
    cmd = [sys.executable, script, "--root", home, "--remote", remote, "--post-merge-pending"]
    if mode == "sync":
        subprocess.run(cmd, check=False, cwd=home)
        return
    log = open(os.path.join(common_dir(root), "agent-config-postmerge.log"), "a")
    subprocess.Popen(cmd, cwd=home, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    print(f"post-merge full suite started for {sha[:12]} (background; covers every pending landing, auto-reverts "
          f"the one that broke main and reports)")


def report(root, row, text):
    """One line per post-merge result in <git-common-dir>/agent-config-postmerge.jsonl, and to the lander's
    terminal (HC_TERMINAL_ID) when it has one."""
    with open(os.path.join(common_dir(root), POST_LOG), "a", encoding="utf-8") as f:
        f.write(json.dumps({**row, "at": now_iso()}) + "\n")
    if common_dir(root) == os.path.realpath(os.path.expanduser("~/.agents/.git")):  # the real-use reader follows this log
        with contextlib.suppress(ImportError, OSError, ValueError):  # the log never stops a report or a revert
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import orchestrator_log
            orchestrator_log._append([dict(t="post-merge-suite", at=now_iso(), epoch=time.time(), sha=row.get("sha"), result=row.get("result"))],
                                     orchestrator_log.log_path())
            if re.fullmatch(r"[0-9a-f]{40}", str(row.get("sha"))) and row.get("result") in ("pass", "fail"):
                import config_feed
                config_feed.evidence(row["sha"], "post-merge-suite", row["result"] == "pass")
    print(text)
    terminal = os.environ.get("HC_TERMINAL_ID")
    if terminal:
        import machine_allocator
        machine_allocator.run_hc(["hc", "send", terminal, "[from config-land] " + text], capture_output=True, text=True, timeout=30)


def failed_criteria(suite, root=None):
    """Exact criterion failures, checked against the target suite's catalog when available.

    Nested test diagnostics such as FAIL cap are not criterion IDs. Tiny legacy test suites
    without a CRITERIA catalog retain the exact-line protocol, never substring extraction.
    """
    current = getattr(suite, "criterion_verdicts", None)
    if current is not None:
        if set(current.values()) - {"PASS", "FAIL"}:
            return []
        return [cid for cid, status in current.items() if status == "FAIL"]
    names = list(dict.fromkeys(FAIL_LINE.findall(suite.stdout + "\n" + suite.stderr)))
    if root is None or not names:
        return names
    import ast
    from pathlib import Path
    path = Path(root) / 'hooks' / 'config-contract.test.py'
    try:
        tree = ast.parse(path.read_text())
        catalog = None
        for node in tree.body:
            target = node.target if isinstance(node, ast.AnnAssign) else None
            if isinstance(target, ast.Name) and target.id == 'CRITERIA':
                catalog = {row[0] for row in ast.literal_eval(node.value)}
                break
    except (OSError, SyntaxError, ValueError, TypeError):
        catalog = None
    return [name for name in names if catalog is None or name in catalog]


@contextlib.contextmanager
def _worktree_at(root, sha):
    import tempfile
    work = tempfile.mkdtemp(prefix="config-postmerge-")
    git(root, "worktree", "add", "--quiet", "--detach", work, sha)
    try:
        yield work
    finally:
        subprocess.run(["git", "-C", root, "worktree", "remove", "--force", work], capture_output=True)


def full_suite_at(root, sha):
    """The full suite on sha, with the load-timeout retry and one rerun of only the failed criteria before a
    verdict: a host-load flake passes on it, a real break fails again (2026-12-03: three reverts tonight, each
    failing only a capacity probe under memory thrash, would all have passed it)."""
    with _worktree_at(root, sha) as work:
        budget = suite_timeout(*host_load())
        try:
            suite = run_suite(work, timeout=budget)
            if suite.returncode == EXIT_LOAD_TIMEOUT:
                suite = retry_load_timeout(work, suite, budget)
            elif suite.returncode:
                suite = rerun_failed_once(work, suite, f"post-merge suite on {sha[:12]}", budget)
        except subprocess.TimeoutExpired:
            suite = subprocess.CompletedProcess([], EXIT_LOAD_TIMEOUT, "", "timed out under load")
    return suite


class Unattributed(Exception):
    pass


def failing_at(root, sha, criteria):
    """The criteria that fail on sha, each failure confirmed by one rerun there (a flake must not move the blame).
    Unattributed when a run gives no verdict (timeout, or a non-zero exit naming no criterion)."""
    failed, wanted = [], list(criteria)
    with _worktree_at(root, sha) as work:
        exact = supports_exact_ids(work)
        for attempt in range(2):
            try:
                suite = run_suite(work, *criterion_args(wanted, exact), timeout=suite_timeout(*host_load()))
            except subprocess.TimeoutExpired:
                raise Unattributed(f"--only run on {sha[:12]} timed out under load")
            if exact:
                current = exact_verdicts(suite, wanted)
                if not current or set(current.values()) - {"PASS", "FAIL"} or suite.returncode == EXIT_LOAD_TIMEOUT:
                    raise Unattributed(f"incomplete criterion evidence on {sha[:12]}")
                failed = [cid for cid, status in current.items() if status == "FAIL"]
            else:
                failed = [c for c in failed_criteria(suite, work) if c in wanted]
            if suite.returncode and not failed:
                raise Unattributed(f"--only run on {sha[:12]} exited {suite.returncode} naming no criterion")
            if not failed:
                return []
            wanted = failed
    return failed


def attribute(root, batch, failing):
    """{criterion: the landing that first fails it}, oldest first, as Bors-NG bisects a failed batch; None for a
    criterion that already fails on the range's base, which no landing in the range broke (2026-12-12: nine
    landings were reverted one after another for a criterion that was red before all of them)."""
    blame = {c: None for c in failing_at(root, batch[0]["before"], failing)}
    remaining = [c for c in failing if c not in blame]
    for entry in batch[:-1]:
        if not remaining:
            break
        for c in failing_at(root, entry["sha"], remaining):
            blame[c] = entry
        remaining = [c for c in remaining if c not in blame]
    for c in remaining:  # failed twice on the newest sha in the full run itself
        blame[c] = batch[-1]
    return blame


def verify_landings(root, remote, batch, lock_wait):
    """One full suite on the newest landing in batch covers every one; on a failure the failing criteria alone run
    at the range's base and at each landing, oldest first, and only the landing that first fails one is reverted."""
    newest = batch[-1]["sha"]
    shas = [b["sha"] for b in batch]
    covers = f" (covers {len(batch)} landings: {', '.join(s[:12] for s in shas)})" if len(batch) > 1 else ""
    rerun = (f"config-land-check.py --root <main checkout> --post-merge {newest} --before {batch[0]['before']}")
    tree = git(root, "rev-parse", f"{newest}^{{tree}}")
    if recorded_suite_pass(root, tree):
        report(root, {"sha": newest, "result": "pass", "reused": True, "range": shas},
               f"post-merge suite: {newest[:12]} already passed{covers}")
        return 0
    suite = full_suite_at(root, newest)
    if suite.returncode == 0:
        record_suite_pass(root, tree, "post-merge")
        report(root, {"sha": newest, "result": "pass", "range": shas}, f"post-merge suite passed on {newest[:12]}{covers}")
        return 0
    if suite.returncode == EXIT_LOAD_TIMEOUT:
        report(root, {"sha": newest, "result": "unknown", "why": "timed out under load", "range": shas},
               f"post-merge suite on {newest[:12]} timed out under load twice; not reverted. Rerun: {rerun}")
        return 75
    failing = failed_criteria(suite, root)
    # The suite's own output, so a failure can be read from the log rather than guessed.
    print("\n".join((suite.stdout + suite.stderr).splitlines()[-40:]))
    if not failing:
        # A non-zero exit naming no criterion (a crash, a kill, an empty selection) says nothing about the
        # landed change: report it, never revert a landing for it.
        report(root, {"sha": newest, "result": "unknown", "exit": suite.returncode, "range": shas},
               f"post-merge suite on {newest[:12]} ended with exit {suite.returncode} and no failing criterion; "
               f"not reverted. Rerun: {rerun}")
        return 75
    try:
        blame = attribute(root, batch, failing)
    except Unattributed as e:
        report(root, {"sha": newest, "result": "unknown", "failing": failing, "why": str(e), "range": shas},
               f"post-merge suite FAILED on {newest[:12]} ({', '.join(failing)}) but no landing could be blamed ({e}); "
               f"not reverted. Rerun: {rerun}")
        return 75
    before_range = sorted(c for c, e in blame.items() if e is None)
    culprits = {}
    for c, e in blame.items():
        if e is not None:
            culprits.setdefault(e["sha"], (e, []))[1].append(c)
    if before_range:
        report(root, {"sha": newest, "result": "red-before", "failing": before_range, "base": batch[0]["before"],
                      "range": shas},
               f"post-merge suite on {newest[:12]} failed {', '.join(before_range)}, which already fails on main "
               f"before these landings ({batch[0]['before'][:12]}): no landing reverted for it; fix main as its own unit")
    for sha in reversed([s for s in shas if s in culprits]):  # newest first, so each revert applies cleanly
        entry, crits = culprits[sha]
        revert_sha = auto_revert(root, remote, sha, entry["before"], sorted(crits), lock_wait)
        report(root, {"sha": sha, "result": "fail", "failing": sorted(crits), "revert": revert_sha, "range": shas},
               f"post-merge suite FAILED on {sha[:12]} ({', '.join(sorted(crits))}): auto-reverted as "
               f"{(revert_sha or 'NOT REVERTED (conflict)')[:12]}; re-land the fix as a new unit")
    return 1


def queue_state(root):
    """(marshal running, queued entries) from bin/config_land_queue.py, or (False, 0) when it cannot be read."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import config_land_queue
        return bool(config_land_queue.marshal_pid(root)), len(config_land_queue.entries(root))
    except Exception:  # noqa: BLE001 - no queue module: run now
        return False, 0


def post_merge_pending(root, remote, lock_wait, from_marshal=False):
    """One full suite for every pending landing (coalesced, one at a time under the post-merge lock). A run not
    started by the marshal leaves the pending landings to it while it runs with entries queued and no cap reached,
    so landings never wait behind a post-merge run per landing."""
    if not github_first(root) and suite_host() is None:
        yield_to_priority()  # admission before the lock
    with landing_lock(os.path.join(common_dir(root), POST_LOCK), lock_wait, {"root": root, "branch": "post-merge pending"}):
        batch = read_pending(root)
        if not batch:
            print("post-merge: no landing pending; nothing to run")
            return 0
        if not from_marshal:
            running, queued = queue_state(root)
            if running and queued and not post_merge_due(batch, queued):
                print(f"post-merge: {len(batch)} landing(s) pending and {queued} queued; the marshal runs one "
                      f"post-merge when its queue empties")
                return 0
        result = verify_landings(root, remote, batch, lock_wait)
        clear_pending(root, [b["sha"] for b in batch])  # a crash keeps them pending for the next run
        if result == 0:
            start_restarts(root, batch[0]["before"], batch[-1]["sha"])
        return result


def post_merge(root, remote, sha, before, lock_wait):
    """The full suite on one landed sha (a manual rerun); on a failure, revert that landing on main and report."""
    if not github_first(root) and suite_host() is None:
        yield_to_priority()  # admission before the lock
    with landing_lock(os.path.join(common_dir(root), POST_LOCK), lock_wait, {"root": root, "branch": f"post-merge {sha[:12]}"}):
        result = verify_landings(root, remote, [{"sha": sha, "before": before}], lock_wait)
        clear_pending(root, [sha])
        if result == 0:
            start_restarts(root, before, sha)
        return result


def start_restarts(root, before, sha):
    """The landing is green: a detached child restarts the sessions that need it (bin/session_rotate.py after-landing).
    Nobody waits for it, and nothing that goes wrong here fails or delays a landing."""
    try:
        live = os.path.dirname(os.path.realpath(common_dir(root)))
        if live != os.path.realpath(os.path.expanduser("~/.agents")):
            return
        os.makedirs(os.path.join(live, "state", "quota"), exist_ok=True)
        with open(os.path.join(live, "state", "quota", "rotate.log"), "a") as log:
            subprocess.Popen([sys.executable, os.path.join(live, "bin", "session_rotate.py"), "after-landing", "--before", before,
                              "--head", sha], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    except Exception as e:  # noqa: BLE001 - run-due compares by content and catches up
        print(f"post-merge: the restarts were not started ({e}); the next fill starts them")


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
                   f"KPI: coverage =, quality + (main stays green), speed =, observation =, giants =, accuracy =, business =, "
                   f"words =, language =, together =\n"
                   f"Outcome: main is usable after reverting the failed config.\n"
                   f"Observe: next real config invocation, within 24 hours, three consecutive clean uses.\n")
            subprocess.run(["git", "-C", work, "commit", "--quiet", "--no-verify", "-m", msg], check=True)
            head = git(work, "rev-parse", "HEAD")
            try:
                land(work, remote, head, "auto-revert", base)
            except SystemExit:
                # Pushed but not activated: still a revert on main, so it is reported, never lost.
                git(root, "fetch", "--quiet", remote, "main", check=False)
                if git(root, "rev-parse", base, check=False) != head:
                    raise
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
    mode.add_argument("--check", action="store_true",
                      help="before queuing: receipts, secret scan and the affected criteria on this branch, recorded")
    mode.add_argument("--preview", action="store_true", help="before queuing: own receipts and the quick checks, about a minute")
    mode.add_argument("--reviewed", metavar="SHA256", help="the --diff hash you read in full; lands it")
    mode.add_argument("--post-merge", metavar="SHA", help="run the full suite on a landed sha; revert it on failure")
    mode.add_argument("--post-merge-pending", action="store_true",
                      help="one full suite for every landing pending one; revert only the landing that broke main")
    mode.add_argument("--lock-status", action="store_true",
                      help="print each lock's holder, last progress and whether its lease is stale (read-only)")
    mode.add_argument("--suite-part", metavar="I/N", help="on a GitHub runner: run that share of the suite (.github/workflows/suite.yml)")
    ap.add_argument("--carrier", metavar="SHA", help="with --suite-part: the pushed commit that names what to run")
    ap.add_argument("--on", metavar="BRANCH", help="with --preview: the unlanded unit this one stands on (default: main)")
    ap.add_argument("--before", metavar="SHA", help="with --post-merge: main before that landing")
    ap.add_argument("--from-marshal", action="store_true",
                    help="with --post-merge-pending: the marshal decided to run it now (bin/config_land_queue.py)")
    args = ap.parse_args()
    install_sigterm()

    root = os.path.abspath(os.path.expanduser(args.root))
    config = os.path.expanduser("~/.agents")
    if not os.path.isdir(root) or common_dir(root) != common_dir(config):
        fail(f"{root} is not a checkout of the ~/.agents config repository")
    base = f"refs/remotes/{args.remote}/main"

    if args.suite_part:
        if not args.carrier:
            fail("--suite-part needs --carrier <sha>")
        return suite_part(root, args.suite_part, args.carrier)

    if args.lock_status:
        stale_s = stale_after_s(common_dir(root))
        print(f"stale after {int(stale_s)} s without progress (suite p95, {SUITE_TIMES})")
        for name in (LOCK, SUITE_LOCK, POST_LOCK):
            path = os.path.join(common_dir(root), name)
            info = read_holder(path)
            held = contested(path)
            why = stale_reason(info, stale_s) if held else None
            state = "free" if not held else (f"STALE: {why}" if why else "live")
            print(f"{name}: {state}" + (f"; holder {describe_holder_info(info)}" if held else ""))
        return 0

    if args.post_merge:
        if not args.before:
            fail("--post-merge needs --before <main before the landing>")
        return post_merge(root, args.remote, args.post_merge, args.before, max(args.lock_wait, 7200))

    if args.post_merge_pending:
        return post_merge_pending(root, args.remote, max(args.lock_wait, 7200), from_marshal=args.from_marshal)

    if args.check:
        return check_branch(root, args.remote, base)

    if args.preview:
        return preview(root, args.on or base)

    if args.diff:
        git(root, "fetch", "--quiet", args.remote, "main")
        git(root, "rev-parse", "--verify", base)
        sys.stdout.buffer.write(diff_text(root, base))
        print(f"\ndiff-sha256: {review_digest(root, base)}")
        bodies, problems = own_receipts(root, git(root, "merge-base", base, "HEAD"))
        for decision in reuse_decisions(bodies):
            print(f"Simon decision for the hand-back: {decision}")
        print(day_kpi_line())
        # The land check refuses these after a queue wait; say so now, before the branch is queued.
        print("receipts: OK" if not problems else "receipts MISSING (the land check will refuse): " + "; ".join(problems))
        return 0

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import config_home
    home, why = config_home.is_home()
    if not home:
        fail(f"{config_home.REFUSAL} ({why}); this machine's session learning is queued there")
    import nightly_landing
    started_by, reasons = nightly_landing.gate(root)  # the queue's own process passed it when it took the entry
    if reasons:
        fail(f"landing refused (started by: {started_by}): " + "; ".join(reasons))
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        fail("tracked changes are uncommitted; commit them so the checks run on HEAD")
    owner = {"root": root, "branch": git(root, "rev-parse", "--abbrev-ref", "HEAD", check=False)}
    git(root, "fetch", "--quiet", args.remote, "main")
    git(root, "rev-parse", "--verify", base)
    head, digest, validated_main = validate(root, args.remote, args.reviewed, base)
    note(f"validated {head[:12]} against {args.remote}/main {validated_main[:12]} without the lock")
    if not github_first(root) and suite_host() is None:
        yield_to_priority()  # admission before the landing lock: its re-check never yields under it
    try:
        with landing_lock(os.path.join(common_dir(root), LOCK), args.lock_wait, owner), landing_first(root):
            git(root, "fetch", "--quiet", args.remote, "main")
            head, digest = recheck(root, args.remote, args.reviewed, base, validated_main)
            before = land(root, args.remote, head, digest, base)
    except LockTimeout as e:
        print(f"config-land-check: TIMEOUT: {e}", file=sys.stderr)
        return EXIT_LOCK_TIMEOUT
    start_post_merge(root, args.remote, head, before, owner["branch"])  # after the landing lock: it may revert
    return 0


def run():
    """main, with a suite deferred behind Simon's priority ending at exit 75 like a lock timeout. A turn found held under a
    lock (TurnFirst) is waited for here, where every lock is released, and main starts over: an exit would have used one of
    the queue's few attempts, minutes apart, while a priority can last hours."""
    try:
        while True:
            try:
                return main()
            except TurnFirst as why:
                note(f"waiting for the turn with no lock held, then starting over: {why}")
                yield_to_priority()  # Deferred once its own limit passes
    except Deferred as e:
        print(f"config-land-check: DEFERRED: {e}", file=sys.stderr)
        return EXIT_LOCK_TIMEOUT


if __name__ == "__main__":
    if len(sys.argv)==6 and sys.argv[1]=='--post-observe':
        try:
            post_observation(sys.argv[2],sys.argv[3],sys.argv[4],float(sys.argv[5]))
        except Exception:
            sys.exit(1)  # Independent KPI history retains the confirmed landing and missing observation.
    else:
        sys.exit(run())
