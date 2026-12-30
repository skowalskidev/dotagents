#!/usr/bin/env python3
"""Cooperative, machine-wide admission for local heavy commands, simulators and dev stacks.

At most heavy_cap() owners hold a heavy lease at once (one on a machine with up to 4 cores and on the Mac, a second
there only while memory is free, never over HEAVY_SLOTS), one lease per owner, and at most
MAX_BOOTED_SIMULATORS simulator is claimed, leased or booted machine-wide. A priority owner named
by `prioritize` reserves one slot while absent; other owners use spare slots. Proven session workers share
its priority under their own --owner, and `background-wait` holds background work (config suites) behind it. One supervised priority command may progress through CPU contention within the
heavy-slot and 1.5 load-per-core limits (Linux). On a Mac memory holds a heavy step only on what the machine itself says
is wrong now (machine_reason): kernel pressure critical, a nearly full disk, or a process of ours the kernel killed in
the last minutes; a warn level, swap, a RAM line of ours, load and a busy processor are no reason. On Linux CPU idle and
the allocator's memory guard (thrash_reason: PSI memory stall, swap paging, available RAM under its floor) decide;
swap in use alone never defers. `run` watches its own step: while
pressure stays critical, the newest leased step of the lowest priority is ended by its own run (critical_end, exit 76),
never anything without a lease.
Explicitly pause-safe foreground runs yield their own group under primary contention.
Local Docker dev stacks take a
separate stack lease capped by max_stacks(), derived from measured Docker VM memory. `status` and `watchdog` flag hot processes, unleased
simulators, idle simulator claims and extra test browsers; `reclaim-sim` shuts down and unclaims an
unleased simulator only when its claim owner has no live session. Admission, `status` and `watchdog`
automatically release a provably dead heavy lease (reap_dead_leases), a simulator lease once simctl reads
its device shut down; a waiting run names the inspected release for any orphan it cannot release. A
`prioritize --replace` leaves the displaced owner a notice it reads on its next run, acquire or status
until its own grant would have ended. A lease's pids name processes only inside the PID namespace it was taken in
(a sandboxed worker has its own), so elsewhere its hold file's lock alone says whether the holder lives (liveness).
This does not impose an OS CPU or
memory limit: every participating session must acquire before a heavy command, simulator boot
or stack start.
"""

from capacity_probes import probe as capacity_probe
import host_platform
import wait_beacon

import argparse
import calendar
import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import shlex
import signal
import stat
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path


BUSY = 75
ENDED = 76  # a started step ended for memory; 75 says it never started
TIMEOUT = 124
HEAVY_SLOTS = 3  # the one ceiling: how many owners may hold a heavy lease at once
SMALL_CORES = 4  # a machine with up to this many cores runs one heavy step (24 Dec 2026: 126 steps ran, 2 were put off)
MAC_HEAVY_SLOTS = 2  # the Mac's most, and only while memory is free; else 1
SWAP_VOLUME = "/System/Volumes/VM"  # where macOS keeps its swap files
DISK_FLOOR_GIB = 10  # less free there is nearly full: swap grows in 1 GiB files (16 of them on 29 Dec 2026)
KILL_REPORTS = Path("/Library/Logs/DiagnosticReports")  # the kernel writes a JetsamEvent report here when it kills
KILL_WINDOW_S = 600  # a kernel kill of ours holds a simulator this long
OWN_LIMIT_KILLS = ("per-process-limit", "highwater")  # one process over its own limit; the machine had not run out
CRITICAL_HOLD_S = 30  # kernel pressure critical this long ends the next step in line
CRITICAL_CHECK_S = 10
STAGE_END_SECONDS = 15  # an ended run's stages end their own groups first: two readings and two 2 s waits
PROBE_TRIES = 3  # a teardown asks the process table this often before it gives up
MEMORY_KEYS = ("memory_pressure_level", "mem_available_gib", "psi_memory_some10", "swap_total_gib", "swap_free_gib")
LEASE_SLOT = "lease.json"
SECOND_SLOT = "priority-lease.json"  # file name kept so leases already on disk stay valid
THIRD_SLOT = "lease-3.json"
SLOTS = (LEASE_SLOT, SECOND_SLOT, THIRD_SLOT)
assert len(SLOTS) == HEAVY_SLOTS
MIN_IDLE_PERCENT = 20  # admission defers while current CPU idle is below this (iostat, second sample)
MAX_SWAP_MIB_S = host_platform.SWAP_THRASH_MIB_S  # swap paging that defers heavy work (memory thrash)
LOAD_PER_CORE = 1.5  # high load is above this many 1-minute load units per logical core
MAX_BOOTED_SIMULATORS = 1  # the one simulator ceiling: claimed, leased or booted, all sessions
HOT_CPU_PERCENT = 200  # watchdog: ps %cpu at or above this...
HOT_MIN_SECONDS = 120  # ...on a process at least this old (younger is boot or startup)
MAX_TEST_BROWSERS = 1  # watchdog: more Chrome for Testing instances than this is flagged
STACK_GIB_EACH = 3  # Docker VM memory budgeted per local dev stack when no running stack can be measured
STACK_CEILING = 2  # most local dev stacks at once on that unmeasured budget
STACK_MIN_GIB = 1  # smallest per-stack memory a measurement may claim (a stack still booting reads low)
HOST_STACK_GIB = 4.5  # one stack in use on a Linux box, where Docker shares the host's memory: its server process
# grew to 3.0 GiB and its web server to 1.3 before the kernel killed them (22 Dec 2026, a 7.1 GiB box that was allowed
# 6 stacks because one at rest read 0.6 GiB)
STACK_RESERVE = 1  # stacks' worth of Docker VM memory kept free beyond the measured use
STACK_IDLE_MIN = 60  # a stack with no live session and no change for this long is idle
STACK_HELD_QUIET_MIN = 120  # a stack a live session holds with no change for this long is named by the watchdog
STACK_KEEP_MAX_HOURS = 24  # longest keep-until marker a stack owner may set
STACK_TEST_KEEP_HOURS = 4  # keep-until marker `stack-start` sets: one evening of testing
STACK_START_GRACE_MIN = 15  # a stack lease counts this long before its containers appear
PRIORITY_DEFAULT_MIN = 60
PRIORITY_MAX_MIN = 180
RETRY_SECONDS = 10
HOST_REFUSAL = re.compile(r"\bheavy work deferred: ")  # deferral_text: the machine has no room, as against a taken slot
WAIT_SECONDS = 300
CLEANUP_WAIT_SECONDS = 30
CLEANUP_RETRY_SECONDS = 0.25
RECOVERY_SAMPLES = 2
PAUSE_MAX_SECONDS = 300
MAX_WAIT_MIN = 60  # longest admission wait one run may request
LEGACY_LOCK_GRACE_SECONDS = 3  # a waiting supervisor holds a legacy lock only for its state check
ALLOWANCE_SLOT = "priority-run.json"
REPLACED_SLOT = "priority-replaced.json"  # the grant a --replace displaced, kept until its own expiry
OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}\Z")
UDID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\Z")
TOKEN = re.compile(r"[0-9a-f]{64}\Z")
AGENT_WORKTREE = re.compile(r"agent-([A-Za-z0-9_-]{1,64})\Z")
SIMCTL_FIXTURE = None
PRESSURE_FIXTURE = None
PROC_STAT = Path("/proc/stat")
DEDICATED_FIXTURE = None  # tests: {"dedicated": bool, "psi_memory_some10": n, "mem_available_gib": n, "ram_gib": n}
HOST_FIXTURE = None
DEVICE_PATH = re.compile(r"/CoreSimulator/Devices/([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})/")
TEST_BROWSER = "/Contents/MacOS/Google Chrome for Testing"
SUPABASE_LABEL = "com.supabase.cli.project"
PORT_REGISTRY = Path(__file__).with_name("port-registry.sh")
GRANT_LAUNCHER = (
    "import os,sys; fd=int(sys.argv[1]); grant=os.read(fd,3); os.close(fd); "
    "[os.set_inheritable(int(x),True) for x in sys.argv[2].split(',') if x]; "
    "sys.exit(125) if grant != b'go\\n' else os.execvp(sys.argv[3],sys.argv[3:])"
)


class GateError(Exception):
    pass


class Busy(GateError):
    """Deferred, exit 75. `kind` names a cap refusal and `first` what runs before it, for the log row."""
    kind = first = None
    wait_kind = None

    def waiting(self, kind):
        """Carry the already-read blocker to the final result; no probe or per-attempt row."""
        self.wait_kind = kind
        return self


def cap_busy(kind, message, first=""):
    busy = Busy(message)
    busy.kind, busy.first = kind, first
    return busy


class ProbeFailed(Busy):
    """A host probe could not read the machine, so the answer is defer (exit 75), never a hard failure."""


class StateLockBusy(Busy):
    """Transient contention only; resource or ownership refusals remain distinct."""


def retry_state_lock(operation, deadline):
    """Bound contention retries; the operation must reacquire and revalidate on every attempt."""
    while True:
        try:
            return operation()
        except StateLockBusy:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(CLEANUP_RETRY_SECONDS, remaining))


def root_path(value):
    if value is None:
        return Path.home().resolve() / ".agents/state/local-capacity"
    return Path(value).expanduser()


def refuse_nested_lease(root):
    """A command already inside a leased run cannot take a second lease for the same owner, so the
    retryable deferral would spin until its wait budget ends. Refuse it once, non-retryably."""
    parent = os.environ.get("LOCAL_CAPACITY_RUN_ROOT")
    if parent and Path(parent).expanduser().resolve() == Path(root).expanduser().resolve():
        raise GateError("nested lease refused: this command already runs inside a leased run on this capacity "
                        "root, and retrying cannot admit it while the parent runs. Run the heavy step inside the "
                        "parent: local-capacity.py stage --timeout-seconds <n> -- <command>")


def secure_root(root):
    if not root.is_absolute() or ".." in root.parts:
        raise GateError("capacity state directory must be an absolute canonical path without '..'")
    def check_components():
        part = Path(root.anchor)
        for component in root.parts[1:]:
            part = part / component
            if part.is_symlink():
                raise GateError("capacity state path contains a symlink: %s" % part)
    check_components()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_components()
    if not root.is_dir():
        raise GateError("capacity state directory is unsafe")
    os.chmod(root, 0o700)


def secure_open(path):
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise GateError("capacity state file is unsafe or inaccessible: %s" % exc) from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode) or path.is_symlink():
        os.close(fd)
        raise GateError("capacity state file is not a regular file")
    os.fchmod(fd, 0o600)
    return fd


@contextmanager
def locked(root):
    secure_root(root)
    fd = secure_open(root / "lock")
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StateLockBusy("capacity state is being checked by another session; retry once shortly") from exc
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def pid_namespace():
    """The PID namespace this program sees, None when a Linux cannot say."""
    if not sys.platform.startswith("linux"):
        return NO_PID_NAMESPACES
    try:
        return os.stat("/proc/self/ns/pid").st_ino
    except OSError:
        return None


def sandboxed():
    """True on Linux unless this program sees the machine's first PID namespace. That one has a fixed number, and a host
    whose number reads differently still shows it: pid 2 is a kernel thread (kthreadd), which lives nowhere else and
    which only the kernel can mark (PF_KTHREAD). /proc/self has to name this pid, or that /proc is another
    namespace's."""
    if pid_namespace() in (NO_PID_NAMESPACES, HOST_PID_NAMESPACE):
        return False
    try:
        if os.readlink(str(PROC / "self")) != str(os.getpid()):
            return True
        flags = int((PROC / "2/stat").read_text().rsplit(")", 1)[1].split()[6])
    except (OSError, ValueError, IndexError):
        return True
    return not flags & PF_KTHREAD


def hold_path(root, token):
    return Path(root) / (HOLD_PREFIX + hashlib.sha256(token.encode()).hexdigest()[:32])


def write_hold(root, token, held):
    """Record the PID namespace a lease was taken in. `held`: this program keeps the file's lock while it lives and hands
    the descriptor to its command, so the kernel frees it only after both ended, and any namespace can test that."""
    fd = secure_open(hold_path(root, token))
    data = json.dumps({"pid_ns": pid_namespace(), "held": held}).encode()
    os.write(fd, data)
    os.ftruncate(fd, len(data))
    os.fsync(fd)  # as durable as the lease it speaks for, the folder entry too
    folder = os.open(str(root), os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)
    if not held:
        os.close(fd)
        return
    fcntl.flock(fd, fcntl.LOCK_SH)  # shared, so a stage of the run can hold it too
    HELD[token] = fd


def join_hold(root, token):
    """A further descriptor holding a run's lock, for a stage and its command; None for a lease with no hold file."""
    try:
        fd = os.open(str(hold_path(root, token)), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    fcntl.flock(fd, fcntl.LOCK_SH)
    return fd


def let_go(token):
    fd = HELD.pop(token, None)
    if fd is not None:
        os.close(fd)


def read_hold(root, token):
    """(record, free) of a lease's hold file. record: {"pid_ns", "held"}, None when none can be read (a lease written
    before hold files, or a file lost or cut off). free: True when no program holds its lock, None when unknown."""
    try:
        fd = os.open(str(hold_path(root, token)), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None, None
    free = None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # before the read: a holder rewrites its record, then lets go
            fcntl.flock(fd, fcntl.LOCK_UN)
            free = True
        except BlockingIOError:
            free = False
        record = json.loads(os.read(fd, 257))
        if isinstance(record, dict) and set(record) == {"pid_ns", "held"}:
            return record, free
    except (OSError, ValueError):
        pass
    finally:
        os.close(fd)
    return None, free


def elsewhere(root, lease):
    """True when the lease was taken in another PID namespace than this program's."""
    record = read_hold(root, lease["token"])[0]
    return record is not None and (pid_namespace() is None or record["pid_ns"] != pid_namespace())


def liveness(root, lease):
    """(pids, alive): how this reader may judge a lease's holder. pids True: its pids name the same processes here, so
    they decide, as they always did. Else only its lock does: alive True (held), False (free, so holder and command
    ended) or None (nothing proves either, so the lease counts as live)."""
    if lease["token"] in HELD:
        return True, None
    record, free = read_hold(root, lease["token"])
    here = pid_namespace()
    if record is None:  # nothing says where it was taken: only a system without PID namespaces knows, else it waits
        if free is False:
            return False, True
        return here == NO_PID_NAMESPACES or time.time() - lease["created"] >= OLD_LEASE_S, None
    if here is not None and record["pid_ns"] == here:
        return True, None
    if free is False:
        return False, True
    return False, False if free and record["held"] else None


def read_state(root, allow_old=False, slot=LEASE_SLOT):
    fd = secure_open(root / slot)
    try:
        raw = os.read(fd, 16385)
    finally:
        os.close(fd)
    if len(raw) > 16384:
        raise GateError("capacity lease is oversized; inspect it before retrying")
    if not raw:
        return None
    try:
        lease = json.loads(raw.decode("utf-8"))
        old_fields = {"owner", "pid", "pid_start", "simulator", "token", "created", "child"}
        if isinstance(lease, dict) and set(lease) == old_fields and not allow_old:
            raise GateError("old capacity lease schema; run migrate before admission")
        if not isinstance(lease, dict) or set(lease) not in ((old_fields, old_fields | {"stages"}) if allow_old else (old_fields | {"stages"},)):
            raise ValueError("unexpected fields")
        if "stages" not in lease:
            lease["stages"] = []
        if not isinstance(lease["owner"], str) or not OWNER.fullmatch(lease["owner"]) or type(lease["pid"]) is not int or lease["pid"] <= 0:
            raise ValueError("invalid owner or pid")
        if not isinstance(lease["pid_start"], str) or not lease["pid_start"] or len(lease["pid_start"]) > 80:
            raise ValueError("invalid pid identity")
        if lease["simulator"] is not None and (not isinstance(lease["simulator"], str) or not UDID.fullmatch(lease["simulator"])):
            raise ValueError("invalid simulator")
        if not isinstance(lease["token"], str) or not TOKEN.fullmatch(lease["token"]) or type(lease["created"]) not in (int, float) or not math.isfinite(lease["created"]):
            raise ValueError("invalid token or time")
        child = lease["child"]
        if child is not None:
            if not isinstance(child, dict) or set(child) not in ({"state"}, {"pid", "pgid", "pid_start"}):
                raise ValueError("invalid child receipt")
            if "state" in child:
                if child["state"] != "pending":
                    raise ValueError("invalid child state")
            elif (type(child["pid"]) is not int or child["pid"] <= 0 or
                  type(child["pgid"]) is not int or child["pgid"] != child["pid"] or
                  not isinstance(child["pid_start"], str) or not child["pid_start"] or len(child["pid_start"]) > 80):
                raise ValueError("invalid child identity")
        if not isinstance(lease["stages"], list) or len(lease["stages"]) > 64:
            raise ValueError("invalid stage receipts")
        for stage in lease["stages"]:
            if (not isinstance(stage, dict) or set(stage) != {"pid", "pgid", "pid_start"} or
                type(stage["pid"]) is not int or stage["pid"] <= 0 or
                type(stage["pgid"]) is not int or stage["pgid"] != stage["pid"] or
                not isinstance(stage["pid_start"], str) or not stage["pid_start"]):
                raise ValueError("invalid stage identity")
        return lease
    except (UnicodeError, ValueError, TypeError, KeyError) as exc:
        raise GateError("capacity lease is corrupt; inspect it before retrying") from exc


def write_state(root, lease, slot=LEASE_SLOT):
    # A partial write after process failure remains visibly corrupt and blocks admission.
    fd = secure_open(root / slot)
    try:
        data = (json.dumps(lease, sort_keys=True, separators=(",", ":")) + "\n").encode() if lease else b""
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, data)
        os.ftruncate(fd, len(data))
        os.fsync(fd)
    finally:
        os.close(fd)


def find_lease(root, match):
    """Return (slot, lease) for the first held lease that `match` accepts, else (None, None)."""
    for slot in SLOTS:
        lease = read_state(root, slot=slot)
        if lease and match(lease):
            return slot, lease
    return None, None


def read_priority(root):
    """Return the live priority record, or None. Call under `locked`; clears an expired record."""
    fd = secure_open(root / "priority.json")
    try:
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
    if not raw:
        write_state(root, None, "priority-session.json")
        return None
    try:
        record = json.loads(raw.decode("utf-8"))
        if (len(raw) > 4096 or not isinstance(record, dict) or set(record) != {"owner", "expires"} or
                not isinstance(record["owner"], str) or not OWNER.fullmatch(record["owner"]) or
                type(record["expires"]) not in (int, float) or not math.isfinite(record["expires"]) or
                record["expires"] > time.time() + PRIORITY_MAX_MIN * 60 + 60):
            raise ValueError("invalid priority record")
    except (UnicodeError, ValueError, TypeError) as exc:
        raise GateError("priority record is corrupt; run prioritize --clear --owner <own>") from exc
    if record["expires"] <= time.time():
        record = renew_for_prs(root, dict(record, workspaces=read_priority_scope(root, record)))
        if record is None:
            write_priority(root, None)
            return None
        return record
    return dict(record, workspaces=read_priority_scope(root, record))


PRS_SLOT = "priority-prs.json"
PR_RECHECK_MIN = 30  # a PR-bound grant re-reads its PRs this often; a merge clears it within this window
PR_STALE_HOURS = 6  # dead-owner backstop: no open PR updated and no owner transcript written for this long
OLD_LEASE_S = PR_STALE_HOURS * 3600  # a lease with no hold file is kept this long where its pids may not be ours
NO_PID_NAMESPACES = 0  # macOS has one set of pids, so every reader shares it
HOST_PID_NAMESPACE = 0xEFFFFFFC  # Linux's first PID namespace (PROC_PID_INIT_INO, include/linux/proc_ns.h)
PF_KTHREAD = 0x00200000  # the flag of a kernel thread in /proc/<pid>/stat (include/linux/sched.h)
PROC = Path("/proc")
HOLD_PREFIX = "hold-"
RANK_PREFIX = "rank-"
HELD = {}  # token -> descriptor: the locks this program itself holds


def read_priority_prs(root):
    """{"owner", "prs", "cwd"} binding the grant to Simon's named PRs, or None. Call under `locked`."""
    fd = secure_open(root / PRS_SLOT)
    try:
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
    try:
        record = json.loads(raw) if raw else None
        if record is not None and (not isinstance(record, dict) or set(record) != {"owner", "prs", "cwd"}
                                   or not isinstance(record["prs"], list) or not record["prs"]
                                   or any(type(n) is not int or n <= 0 for n in record["prs"])):
            raise ValueError("invalid priority PRs")
        return record
    except (UnicodeError, ValueError, TypeError):
        return None


def pr_states(prs, cwd):
    """{number: (state, updated epoch)} from gh, run in the grant's checkout; raises GateError on any failure."""
    fixture = host_fixture("prs", None)
    if fixture is not None:
        return {n: (fixture[str(n)]["state"], fixture[str(n)]["updated"]) for n in prs}
    import datetime
    states = {}
    for number in prs:
        try:
            result = subprocess.run(["gh", "pr", "view", str(number), "--json", "state,updatedAt"], cwd=cwd,
                                    capture_output=True, text=True, timeout=10, check=False)
            data = json.loads(result.stdout) if result.returncode == 0 else None
            updated = datetime.datetime.fromisoformat(data["updatedAt"].replace("Z", "+00:00")).timestamp()
            states[number] = (data["state"], updated)
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError) as exc:
            raise GateError("PR state probe failed for #%d" % number) from exc
    return states


def renew_for_prs(root, record, now=None):
    """A grant Simon tied to PRs (prioritize --pr) outlives its timer: renewed for PR_RECHECK_MIN while any named PR
    is open, cleared once every one is merged or closed. A failed probe keeps it. The only other end is a dead
    owner: no open PR updated and no owner transcript written for PR_STALE_HOURS. None when it ends. Under `locked`."""
    now = time.time() if now is None else now
    bound = read_priority_prs(root)
    if bound is None or bound["owner"] != record["owner"]:
        return None
    stale = PR_STALE_HOURS * 3600
    age = owner_transcript_age(record["owner"], now)
    owner_quiet = age is None or age > stale
    try:
        states = pr_states(bound["prs"], bound["cwd"])
    except GateError:
        states = None
    if states is not None:
        open_updates = [updated for state, updated in states.values() if state == "OPEN"]
        if not open_updates:
            return None  # every named PR merged or closed: the priority's work is done
        if owner_quiet and now - max(open_updates) > stale:
            return None
    elif owner_quiet:
        return None
    renewed = dict(record, expires=now + PR_RECHECK_MIN * 60)
    write_priority(root, renewed, keep_prs=True)
    return renewed


def priority_grant(record):
    data = json.dumps({key: record[key] for key in ("owner", "expires")}, sort_keys=True).encode()
    return hashlib.sha256(data).hexdigest()


def read_priority_scope(root, record):
    """Bind scope to this exact grant while keeping priority.json readable by live supervisors."""
    fd = secure_open(root / "priority-session.json")
    try:
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
    if not raw:
        return None
    try:
        scope = json.loads(raw)
        if (len(raw) > 4096 or not isinstance(scope, dict)
                or set(scope) not in ({"grant", "workspaces"}, {"grant", "workspace"})
                or not isinstance(scope["grant"], str) or not TOKEN.fullmatch(scope["grant"])):
            raise ValueError("invalid scope")
        # Existing live grants keep their bytes and expiry; normalize only the reader's result.
        workspaces = scope["workspaces"] if "workspaces" in scope else [scope["workspace"]]
        if (not isinstance(workspaces, list) or not workspaces
                or any(not isinstance(ws, str) or not Path(ws).is_absolute()
                       or ".." in Path(ws).parts or any(c in ws for c in "\n\r\t")
                       for ws in workspaces)):
            raise ValueError("invalid scope")
    except (ValueError, TypeError) as exc:
        raise GateError("priority session scope is corrupt; reissue prioritize or --clear --owner <own>") from exc
    if not secrets.compare_digest(scope["grant"], priority_grant(record)):
        write_state(root, None, "priority-session.json")
        return None  # a different grant never inherits this session's scope
    return workspaces


def write_priority(root, record, keep_prs=False):
    scope = ({"grant": priority_grant(record), "workspaces": record["workspaces"]}
             if record and record["workspaces"] is not None else None)
    write_state(root, scope, "priority-session.json")
    if not keep_prs:
        write_state(root, {"owner": record["owner"], "prs": record["prs"], "cwd": record["cwd"]}
                    if record and record.get("prs") else None, PRS_SLOT)
    write_state(root, {key: record[key] for key in ("owner", "expires")} if record else None, "priority.json")


def read_replaced(root):
    """The displaced grant's record while its original expiry lasts, else None. Call under `locked`."""
    fd = secure_open(root / REPLACED_SLOT)
    try:
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
    if not raw:
        return None
    try:
        record = json.loads(raw)
        workspaces = record["workspaces"] if isinstance(record, dict) else None
        if (len(raw) > 4096 or not isinstance(record, dict)
                or set(record) != {"owner", "workspaces", "by", "at", "expires"}
                or not all(isinstance(record[key], str) and OWNER.fullmatch(record[key]) for key in ("owner", "by"))
                or not all(type(record[key]) in (int, float) and math.isfinite(record[key]) for key in ("at", "expires"))
                or not (workspaces is None or (isinstance(workspaces, list) and workspaces and all(
                    isinstance(ws, str) and Path(ws).is_absolute() for ws in workspaces)))):
            raise ValueError("invalid replaced record")
    except (UnicodeError, ValueError, TypeError):
        write_state(root, None, REPLACED_SLOT)  # a notice, never a gate: drop a corrupt one
        return None
    if record["expires"] <= time.time():
        write_state(root, None, REPLACED_SLOT)
        return None
    return record


def replaced_notice(root, owner):
    """The line telling a displaced priority owner it no longer goes first, else ''. Call under `locked`."""
    record = read_replaced(root)
    if record is None or priority_scope(record, owner) is not True:
        return ""
    at = time.strftime("%H:%M:%S %Z", time.localtime(record["at"]))
    return ("priority replaced: your grant (%s) was replaced by %s at %s via --replace, so this session no "
            "longer goes first. Tell Simon; only his word restores it: local-capacity.py prioritize --owner %s "
            "--replace" % (record["owner"], record["by"], at, shlex.quote(record["owner"])))


def priority_text(record):
    until = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(record["expires"]))
    return "%s until %s (%d min left)" % (record["owner"], until, max(1, math.ceil((record["expires"] - time.time()) / 60)))


def checkout_path(workspace):
    """Normalize commands launched in a checkout subdirectory to the same session scope."""
    path = Path(workspace).resolve(strict=True)
    try:
        result = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                                capture_output=True, text=True, timeout=5, check=False)
        return str(Path(result.stdout.strip()).resolve(strict=True)) if result.returncode == 0 else str(path)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GateError("priority checkout probe failed; session scope is unknown") from exc


def live_priority_or_corrupt(root):
    """Return (record, corrupt) under `locked`; a corrupt record names no owner to protect."""
    try:
        return read_priority(root), False
    except GateError:
        return None, True


def prioritize(root, owner, minutes, clear, workspace=None, replace=False, prs=None):
    """One machine-wide record: a live grant is never silently replaced or cleared by another owner."""
    if owner is None or not OWNER.fullmatch(owner):
        raise GateError("prioritize needs --owner with a safe label (--clear --owner <own> clears only your own grant)")
    if clear:
        with locked(root):
            record, corrupt = live_priority_or_corrupt(root)
            if record is not None and record["owner"] != owner:
                raise GateError("priority is held by " + priority_text(record) + "; --clear --owner %s clears only "
                                "its own grant, nothing cleared" % owner)
            write_priority(root, None)
        return "priority cleared" if record is not None or corrupt else "no live priority; nothing to clear"
    if not math.isfinite(minutes) or minutes <= 0 or minutes > PRIORITY_MAX_MIN:
        raise GateError("--minutes must be above 0 and at most %d" % PRIORITY_MAX_MIN)
    if workspace is not None:
        workspace = list(dict.fromkeys(checkout_path(ws) for ws in
                                       ([workspace] if isinstance(workspace, str) else workspace)))
        if any(char in ws for ws in workspace for char in "\n\r\t"):
            raise GateError("invalid priority workspace")
    prs = sorted(set(prs or []))
    if any(type(n) is not int or n <= 0 for n in prs):
        raise GateError("--pr must be a positive PR number")
    if prs:
        minutes = min(minutes, PR_RECHECK_MIN)
    record = {"owner": owner, "expires": time.time() + minutes * 60, "workspaces": workspace,
              "prs": prs, "cwd": (workspace or [str(Path.cwd())])[0]}
    with locked(root):
        held, _ = live_priority_or_corrupt(root)
        if held is not None and held["owner"] != owner and not replace:
            raise GateError("priority is held by " + priority_text(held) + "; nothing changed. Tell Simon; "
                            "pass --replace only on his word that %s goes first" % owner)
        write_priority(root, record)
        if held is not None and held["owner"] != owner:
            # The displaced session reads this on its next run, acquire or status: never a silent loss.
            write_state(root, {"owner": held["owner"], "workspaces": held["workspaces"], "by": owner,
                               "at": time.time(), "expires": held["expires"]}, REPLACED_SLOT)
        else:
            replaced_record = read_replaced(root)
            if replaced_record is not None and replaced_record["owner"] == owner:
                write_state(root, None, REPLACED_SLOT)  # Simon gave the displaced owner its priority back
    replaced = (" (replaced %s); %s reads the replacement on its next run, acquire or status" % (held["owner"], held["owner"])
                if held is not None and held["owner"] != owner else "")
    held_for = ("; held while any of PR %s is open, cleared when all are merged or closed" %
                ", ".join("#%d" % n for n in prs) if prs else "")
    return "priority set: " + priority_text(record) + held_for + replaced


def claude_projects_dir():
    configured = host_fixture("projects", None)
    return Path(configured) if configured is not None else Path.home() / ".claude/projects"


def session_prefix(owner):
    """The session id prefix an owner label starts with (its first 8 hex digits), or '' for a plain label."""
    return owner[:8] if SESSION_OWNER.fullmatch(owner[:8]) else ""


def agent_transcript_owned(checkout, workspaces, session=""):
    """An Agent-tool worker worktree (<repo>/.claude/worktrees/agent-<id>, or a path inside it) belongs to
    a prioritized session whose transcript records that agent:
    ~/.claude/projects/<slug(workspace)>/<session>/subagents/agent-<id>.jsonl. With `session` (a session id
    prefix) only that session's transcripts count, so a second session in the same checkout never matches.
    A missing or unreadable transcript directory is not ownership, and a sibling checkout never matches."""
    parts = Path(checkout).parts
    agents = [match.group(1) for index in range(len(parts) - 2)
              if parts[index] == ".claude" and parts[index + 1] == "worktrees"
              for match in [AGENT_WORKTREE.fullmatch(parts[index + 2])] if match]
    return agents_recorded(agents, workspaces, session)


def agents_recorded(agents, workspaces, session=""):
    """True when a transcript of a session in one of the workspaces (only `session`'s, when given) records one
    of the agent ids."""
    if not agents:
        return False
    projects = claude_projects_dir()
    for workspace in workspaces:
        try:
            sessions = [entry for entry in (projects / re.sub(r"[^A-Za-z0-9]", "-", workspace)).iterdir()
                        if entry.is_dir() and entry.name.startswith(session)]
        except OSError:
            continue
        for entry in sessions:
            for agent in agents:
                try:
                    if (entry / "subagents" / ("agent-%s.jsonl" % agent)).is_file():
                        return True
                except OSError:
                    continue
    return False


def priority_scope(record, owner):
    """True when this caller holds the priority, False when it does not, None when its checkout ownership
    is unknown (a failed probe). An explicit --owner wins over the working directory and always names its own
    lease: another owner is in the priority only as a proven worker of the priority owner's session (an agent
    worktree or agent id its transcript records, or a `<session-id>-<slice>` label with that session's id) in a
    prioritized checkout, never by merely running inside it or in a worktree nested in it (the fix for another
    session's lease, started under the prioritized main checkout, landing under the priority owner and
    blocking its timing run). The priority owner's own checkout owns its nested linked worktrees, never
    sibling repositories; unknown never grants priority and never aborts admission."""
    if not record:
        return False
    if record["workspaces"] is None:
        return record["owner"] == owner
    try:
        checkout = checkout_path(Path.cwd())
    except (GateError, OSError):
        return None
    if owner != record["owner"]:
        session = session_prefix(record["owner"])
        if agent_transcript_owned(checkout, record["workspaces"], session):
            return True
        return checkout in record["workspaces"] and bool(session) and (
            owner.startswith(session + "-") or (AGENT_WORKTREE.fullmatch("agent-" + owner) is not None
                                                and agents_recorded([owner], record["workspaces"], session)))
    if checkout in record["workspaces"] or agent_transcript_owned(checkout, record["workspaces"]):
        return True
    try:
        return session_owns_workspace(checkout, record["workspaces"])
    except GateError:
        return None


def priority_matches(record, owner):
    return priority_scope(record, owner) is True


def priority_binding(record):
    """Only call after priority_matches succeeds; this proof belongs to one supervisor."""
    try:
        cwd = Path.cwd()
        identity = cwd.stat()
        return (record["owner"], record["workspaces"], str(cwd), identity.st_dev, identity.st_ino)
    except OSError as exc:
        raise GateError("priority checkout identity is unknown") from exc


def bound_priority_matches(record, binding):
    if not record or binding is None or (record["owner"], record["workspaces"]) != binding[:2]:
        return False
    return priority_binding(record) == binding


def allowance_token(root):
    """One machine-wide contention allowance, tied to a retained heavy lease. Call under lock."""
    fd = secure_open(root / ALLOWANCE_SLOT)
    try:
        raw = os.read(fd, 1025)
    finally:
        os.close(fd)
    if not raw:
        return None
    try:
        record = json.loads(raw)
        if (len(raw) > 1024 or not isinstance(record, dict) or set(record) != {"token"}
                or not isinstance(record["token"], str) or not TOKEN.fullmatch(record["token"])):
            raise ValueError("invalid allowance")
    except (ValueError, TypeError) as exc:
        raise GateError("priority allowance receipt is corrupt; inspect before admission") from exc
    _, lease = find_lease(root, lambda item: secrets.compare_digest(item["token"], record["token"]))
    if not lease:
        write_state(root, None, ALLOWANCE_SLOT)
        return None
    return record["token"]


def migrate(root, priority_workspace=None):
    with locked(root):
        if priority_workspace is not None:
            record = read_priority(root)
            if record is not None:
                record["workspaces"] = [checkout_path(priority_workspace)]
                write_priority(root, record, keep_prs=True)
        lease = read_state(root, allow_old=True)
        if lease is None:
            return "no lease to migrate"
        fd = secure_open(root / "lease.json")
        try:
            raw = os.read(fd, 16385)
        finally:
            os.close(fd)
        old_shape = "stages" not in json.loads(raw)
        if not old_shape:
            return "lease already current"
        write_state(root, lease)
        return "lease migrated; owner and child receipt retained"


def pid_start(pid):
    """When the process started, the same text in every zone and language (capacity_probes.PLAIN)."""
    try:
        result = capacity_probe(["/bin/ps", "-p", str(pid), "-o", "lstart="],
                                capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return "UTC " + result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def same_start(pid, recorded):
    """Whether `pid` is still the process a lease names; None when it ended or cannot be read. Until 30 Dec 2026 a lease held
    the local time of the shell that wrote it."""
    now, form = pid_start(pid), "%a %b %d %H:%M:%S %Y"
    if now is None:
        return None
    if now == recorded or recorded.startswith("UTC "):
        return now == recorded
    try:
        return time.mktime(time.strptime(recorded, form)) == calendar.timegm(time.strptime(now, "UTC " + form))
    except ValueError:
        return False


def require_simulator_host():
    if SIMCTL_FIXTURE is None and not host_platform.has("ios-simulator"):
        raise GateError(host_platform.reason("ios-simulator") + "; continue web checks here and hand native stages to a Mac host")


# `status` asks four slow programs. Started one after another they were 1.2 s of every session start (2026-12-26), so it
# starts them together and each reader below takes its answer here. Admission reads each one fresh, as ever.
EARLY = {}
SIMCTL_LIST = ("/usr/bin/xcrun", "simctl", "list", "devices", "--json")
PROCESS_LIST = ("/bin/ps", "-axo", "pid=,ppid=,pcpu=,etime=,command=")
DOCKER_LISTS = (("ps", "--format", "{{json .}}"), ("info", "--format", "{{.MemTotal}}"))


def host_read(args, runner=None, **kwargs):
    """The answer `status` already asked for, else a fresh run. The simulator and process lists serve one reader each:
    releasing a dead lease can shut a simulator down, and what is read after that must see it."""
    key = tuple(args)
    early = EARLY.get(key) if key[0] == "docker" else EARLY.pop(key, None)
    return early.result() if early else (runner or subprocess.run)(list(args), capture_output=True, text=True, check=False, **kwargs)


def start_status_reads():
    if SIMCTL_FIXTURE is not None or HOST_FIXTURE is not None:
        return
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(4)
    wanted = [(PROCESS_LIST, capacity_probe, 5)]
    if host_platform.has("ios-simulator"):
        wanted.append((SIMCTL_LIST, subprocess.run, 5))
    if not os.environ.get("LOCAL_CAPACITY_OFFLINE"):
        wanted += [(("docker", *args), subprocess.run, 10) for args in DOCKER_LISTS]
    for args, runner, timeout in wanted:
        EARLY[args] = pool.submit(runner, list(args), capture_output=True, text=True, timeout=timeout, check=False)
    pool.shutdown(wait=False)


def probe_devices():
    # Generic web/build admission also reads simulator pressure. A host without the
    # capability has no local iOS devices; it must never run a macOS-only probe.
    if SIMCTL_FIXTURE is None and not host_platform.has("ios-simulator"):
        return {}
    try:
        if SIMCTL_FIXTURE is not None:
            data = json.loads(SIMCTL_FIXTURE.read_text())
        else:
            result = host_read(SIMCTL_LIST, timeout=5)
            if result.returncode:
                raise ValueError("simctl failed")
            data = json.loads(result.stdout)
        devices = data["devices"]
        if not isinstance(devices, dict):
            raise ValueError("unexpected devices")
        states = {}
        for group in devices.values():
            if not isinstance(group, list):
                raise ValueError("unexpected device group")
            for device in group:
                if not isinstance(device, dict):
                    raise ValueError("unexpected device")
                udid = device.get("udid")
                state = device.get("state")
                if not isinstance(udid, str) or not UDID.fullmatch(udid) or not isinstance(state, str):
                    raise ValueError("invalid simulator device")
                states[udid.upper()] = state
        return states
    except (OSError, subprocess.TimeoutExpired, UnicodeError, ValueError, KeyError, TypeError) as exc:
        # An unreadable simctl is an unknown host state: defer (exit 75) like the CPU probe, never a hard 1.
        raise ProbeFailed("simulator probe failed; inspect simctl before retrying") from exc


def observe_booted():
    # The legacy name is retained for callers; Booting/Shutting Down also
    # consume capacity and block release.
    return sorted(udid for udid, state in probe_devices().items() if state != "Shutdown")


def shutdown_owned(udid):
    state = probe_devices().get(udid)
    if state is None:
        raise GateError("owned simulator %s is absent from simctl; inspect it before release" % udid)
    if state != "Shutdown":
        try:
            result = subprocess.run(["/usr/bin/xcrun", "simctl", "shutdown", udid],
                                    capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GateError("shutdown of owned simulator %s did not finish within 30 seconds" % udid) from exc
        if result.returncode:
            raise GateError("shutdown of owned simulator %s failed; inspect it" % udid)
    if probe_devices().get(udid) != "Shutdown":
        raise GateError("owned simulator %s is not confirmed Shutdown; inspect it" % udid)


def simulator_pressure():
    try:
        if PRESSURE_FIXTURE is not None:
            fixture = json.loads(PRESSURE_FIXTURE.read_text())
            if not isinstance(fixture, dict) or not {"load", "cores"} <= set(fixture) <= {"load", "cores", "idle", "os", *MEMORY_KEYS}:
                raise ValueError("invalid pressure fixture")
            load, cores = fixture["load"], fixture["cores"]
        else:
            cores = os.cpu_count()
            load = os.getloadavg()[0]
        if type(cores) is not int or cores <= 0 or type(load) not in (int, float) or not math.isfinite(load):
            raise ValueError("missing load or core count")
        return load, cores
    except (OSError, ValueError) as exc:
        raise ProbeFailed("host load probe failed; defer simulator work") from exc


def cpu_idle_percent():
    """Current CPU idle % from iostat's second one-second sample, never its uptime average
    (host_platform.mac_idle_percent, the one reader, run through the bounded capacity probe)."""
    try:
        if PRESSURE_FIXTURE is not None:
            value = json.loads(PRESSURE_FIXTURE.read_text()).get("idle", 100)
        elif PROC_STAT.exists():
            value = host_platform._linux_cpu(1.0)[1]  # Linux: /proc/stat delta over 1 s (no iostat there)
            if value is None:
                raise ValueError("invalid idle percent")
        else:
            value = host_platform.mac_idle_percent(runner=capacity_probe)
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError("invalid idle percent")
        return value
    except subprocess.TimeoutExpired as exc:
        raise ProbeFailed("CPU probe failed (iostat timed out after 5 seconds); defer heavy work") from exc
    except OSError as exc:
        raise ProbeFailed("CPU probe failed (iostat unavailable); defer heavy work") from exc
    except ValueError as exc:
        # Only fixed classifications belong in diagnostics, never raw probe output.
        detail = str(exc) if str(exc).startswith(("iostat exited ", "iostat CPU header ", "invalid idle percent")) else "invalid CPU sample"
        raise ProbeFailed("CPU probe failed (%s); defer heavy work" % detail) from exc


def sample_host():
    """One bounded probe set per decision; do not resample when evaluating an allowance.
    (idle %, 1-minute load, cores, swap paging MiB/s or None) - paging is read over the iostat interval."""
    if PRESSURE_FIXTURE is not None:
        swap = json.loads(PRESSURE_FIXTURE.read_text()).get("swap_mib_s")
        idle = cpu_idle_percent()
    else:
        pages, start = host_platform.swap_pages(), time.monotonic()
        idle = host_platform.smoothed_idle(cpu_idle_percent())  # min(now, EWMA): a sustained recovery admits
        swap = host_platform.swap_rate_mib_s(pages, host_platform.swap_pages(), time.monotonic() - start)
    load, cores = simulator_pressure()
    if PRESSURE_FIXTURE is None:
        idle = min(100.0, idle + background_cpu_percent(cores))
    return idle, load, cores, swap


BACKGROUND_PRIORITY = 4  # darwin's background-QoS band: Spotlight (mdworker), Photos analysis, Time Machine


def background_cpu_percent(cores):
    """Machine CPU % used by processes in macOS's background QoS band (scheduling priority at or below
    BACKGROUND_PRIORITY), which the scheduler throttles behind user work, so it is capacity a heavy step can
    take. 0 off macOS or when ps fails: then no credit is given and admission reads raw idle.
    (2026-12-02: mediaanalysisd at ~170% CPU, priority 4, held a review walk's admission until it timed out)"""
    if sys.platform != "darwin" or not cores:
        return 0.0
    try:
        result = capacity_probe(["/bin/ps", "-axo", "pri=,pcpu="], capture_output=True, text=True, timeout=5,
                                check=False)
        if result.returncode:
            return 0.0
        total = 0.0
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) == 2 and int(fields[0]) <= BACKGROUND_PRIORITY:
                total += float(fields[1])
        return max(0.0, total / cores)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return 0.0


def memory_status_line(memory=None):
    """One status line: the kernel pressure signal first (macOS level, Linux PSI memory some avg10), then available
    RAM and swap in use, and whether new heavy work is admitted, from the allocator's thrash_reason (the same guard
    admission reads). Swap in use is shown for context only. None under a test fixture or an unreadable probe."""
    if memory is None:
        if PRESSURE_FIXTURE is not None or os.environ.get("LOCAL_CAPACITY_OFFLINE"):
            return None
        try:
            memory = host_platform.memory_capacity()
        except Exception:
            return None
    import machine_allocator
    level = {1: "normal", 2: "warn", 4: "critical"}.get(memory.get("memory_pressure_level"))
    psi = memory.get("psi_memory_some10")
    pressure = ("pressure " + level if level else
                "pressure PSI some %.0f%%" % psi if psi is not None else "pressure unmeasured")
    available = memory.get("mem_available_gib")
    total, free = memory.get("swap_total_gib"), memory.get("swap_free_gib")
    swap = ("swap %.1f/%.1f GiB" % (total - free, total) if total and free is not None else "swap none")
    parts = [pressure] + (["available %.1f GiB" % available] if available is not None else []) + [swap]
    reason = machine_allocator.thrash_reason(memory)
    return "memory: %s: %s" % (", ".join(parts), "DEFER heavy work (%s)" % reason if reason else "GO")


def dedicated_profile():
    """(dedicated?, memory reading) for this machine. Dedicated = its own registry entry says `dedicated: true`
    (bin/machine_allocator.py, the one owner of the profile); the memory reading feeds the allocator's thrash_reason.
    Unreadable registry or probe = (False, None): the conservative profile."""
    if DEDICATED_FIXTURE is not None:
        fixture = dict(DEDICATED_FIXTURE)
        return bool(fixture.pop("dedicated", False)), fixture
    try:
        import machine_allocator
        if not machine_allocator.this_dedicated():
            return False, None
        return True, host_platform.memory_capacity()
    except Exception:
        return False, None


def dedicated_heavy_cap():
    """(heavy leases this dedicated box may hold, why) or None off the dedicated profile: machine_allocator's
    dedicated_slots from its cores and RAM, never above HEAVY_SLOTS. Each heavy job's memory grows after admission,
    so the count is fixed up front (2026-12-11: three suites at once OOM-killed npm ci on a 7 GiB box)."""
    dedicated, memory = dedicated_profile()
    if not dedicated:
        return None
    import machine_allocator
    cores, ram = os.cpu_count() or 1, (memory or {}).get("ram_gib") or 0
    cap = min(HEAVY_SLOTS, machine_allocator.dedicated_slots(cores, ram))
    return cap, "min(%d cores, (%.1f GiB RAM - %.1f reserve) / %.1f GiB per heavy job)" % (
        cores, ram, machine_allocator.dedicated_reserve_gib(ram), machine_allocator.DEDICATED_HEAVY_JOB_GIB)


def memory_now():
    """This machine's memory reading for one decision; {} when it cannot be read, which never counts as free."""
    try:
        if PRESSURE_FIXTURE is not None:
            return {k: v for k, v in json.loads(PRESSURE_FIXTURE.read_text()).items() if k in MEMORY_KEYS}
        return host_platform.memory_capacity() or {}
    except Exception:  # noqa: BLE001 - an unreadable probe is an unread memory
        return {}


def heavy_cap(cores, memory, held, root=None):
    """(heavy leases this machine may hold now, why). On the Mac a second starts once the first is seen at work (its
    command runs) and the kernel level is not critical (next_start_reason). `held` are the leases held now; a start
    counts as not yet seen only while its runner lives, read from `root`."""
    if load_counts_io():
        import machine_allocator
        pending = any(lease["child"] == {"state": "pending"} and (root is None or owner_gone(root, lease) is None)
                      for lease in held)
        why = ("memory is unread" if memory.get("memory_pressure_level") is None else
               machine_allocator.next_start_reason(pending, memory))
        if why:
            return 1, "one at a time on the Mac: %s" % why
        return MAC_HEAVY_SLOTS, "the step before is seen at work and memory pressure is not critical"
    if cores <= SMALL_CORES:
        return 1, "one at a time on a machine with up to %d cores" % SMALL_CORES
    return dedicated_heavy_cap() or (HEAVY_SLOTS, "the ceiling")


def our_tree():
    """This program and everything above it short of pid 1: the agent tree, whose coalition its builds and tools share."""
    try:
        result = capacity_probe(["/bin/ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=5, check=False)
        parents = dict(map(int, line.split()) for line in result.stdout.splitlines() if line.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        parents = {}
    pid, mine = os.getpid(), set()
    while pid > 1 and pid not in mine:
        mine.add(pid)
        pid = parents.get(pid, 0)
    return mine


def kernel_kill_reason():
    """The kernel's own report of a kill of ours in the last KILL_WINDOW_S, or None. Ours: the killed process shares a
    coalition with this program's tree or with a simulator. A process over its own limit is no shortage (the three
    reports of 24 and 25 Dec 2026 killed only two system helpers that way). An unreadable report says nothing."""
    try:
        recent = [(path, time.time() - path.stat().st_mtime) for path in KILL_REPORTS.glob("JetsamEvent-*.ips")]
    except OSError:
        return None
    recent = [(path, age) for path, age in recent if age <= KILL_WINDOW_S]
    mine = our_tree() if recent else set()
    for path, age in recent:
        try:
            rows = json.loads(path.read_text(errors="replace").split("\n", 1)[1])["processes"]
            ours = {row.get("coalition") for row in rows
                    if row.get("pid") in mine or row.get("name") == "launchd_sim"} - {None}
            for row in rows:
                why = row.get("reason")
                if why and why not in OWN_LIMIT_KILLS and row.get("coalition") in ours:
                    return "the kernel killed %s %d min ago (jetsam reason %s)" % (row.get("name"), age // 60, why)
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            continue
    return None


def machine_reason(memory, unread_holds=True):
    """What the machine itself says is wrong now, or None: it holds a simulator, and on a Mac every heavy step. A warn level, swap in use
    and lines of our own are none: in the night of 29/30 Dec 2026 swap 91% at warn with 4.6-5.4 GiB available kept one
    simulator off until morning, and macOS was back at level normal by itself at the same swap. A Mac level that stays
    unread after one more read holds it only while available memory is unread too or under the allocator's floor.
    That hold is a simulator's: any other step leaves an unread probe to thrash_reason and the slot count."""
    if unread_holds and load_counts_io() and memory.get("memory_pressure_level") is None:  # a Mac, not Linux
        import machine_allocator
        memory = memory_now()
        available, floor = memory.get("mem_available_gib"), machine_allocator.memory_floor_gib(None, memory)
        if memory.get("memory_pressure_level") is None and (available is None or available < floor):
            return "the kernel's pressure level cannot be read and %s" % (
                "available memory cannot either" if available is None else
                "%.1f GiB is available, under %g" % (available, floor))
    if (memory.get("memory_pressure_level") or 0) >= 4:
        return "the kernel reports critical memory pressure (kern.memorystatus_vm_pressure_level 4)"
    if PRESSURE_FIXTURE is not None:
        return None  # an offline pressure fixture never reads the live host
    try:
        free = shutil.disk_usage(SWAP_VOLUME).free / 1024 ** 3
    except OSError:
        free = None
    if free is not None and free < DISK_FLOOR_GIB:
        return "the disk is nearly full: %.1f GiB free, under %d, and swap grows there" % (free, DISK_FLOOR_GIB)
    return kernel_kill_reason()


def log_refusal(exc, wait_s):
    """One row per refused step in the orchestrator log, however often it asked again."""
    try:
        import machine_allocator
        machine_allocator.log_rows([{"t": "start-refused", "at": machine_allocator.now(), "kind": exc.kind,
                                     "path": "local-capacity", "reason": str(exc)[:240], "first": (exc.first or "")[:240],
                                     "wait_s": round(wait_s)}])
    except Exception as log_error:  # noqa: BLE001 - a lost row never costs the step its place
        print("refusal log unavailable (%s)" % type(log_error).__name__, file=sys.stderr)


def log_thread_safe_run(code):
    """One row per run whose starter asked for a stop with its thread: `stopped` 1 when it still ended by SIGTERM."""
    try:
        import machine_allocator
        machine_allocator.log_rows([{"t": "thread-safe-run", "at": machine_allocator.now(), "result": code,
                                     "stopped": int(code == 128 + signal.SIGTERM)}])
    except Exception as log_error:  # noqa: BLE001 - a lost row never changes the result
        print("run log unavailable (%s)" % type(log_error).__name__, file=sys.stderr)


def dedicated_memory_reason(memory):
    """The dedicated box's floor, from the allocator's one definition (PSI memory, available RAM), or None."""
    import machine_allocator
    return machine_allocator.thrash_reason(memory, {"dedicated": True})


def full_budget_profile():
    """This Linux worker's explicit full CPU budget and one measured health sample; no effect on other profiles."""
    import machine_allocator
    try:
        machine = next((m for m in machine_allocator.read_registry().get('machines', [])
                        if m.get('local') and machine_allocator.full_cpu_budget(m)), None)
    except (OSError, ValueError, SystemExit):
        return None, None  # unreadable registry retains the conservative admission profile
    if machine is None:
        return None, None
    try:
        return machine, host_platform.load()
    except Exception:
        return machine, {}  # a configured full-budget worker never treats a failed health probe as idle


def load_counts_io():
    """macOS counts threads blocked in uninterruptible disk I/O in its load average (Spotlight mdworker, storage
    scans), so there load is no CPU signal; measured idle and memory pressure decide (Simon 2026-12-18: "the mac can
    handle all that ... not so anal", after load 22-224 at 53% idle refused his priority stack for 25 minutes).
    A pressure fixture names its platform with "os": "macos"; fixtures default to the Linux rule."""
    if PRESSURE_FIXTURE is not None:
        try:
            return json.loads(PRESSURE_FIXTURE.read_text()).get("os") == "macos"
        except (OSError, ValueError):
            return False
    return sys.platform == "darwin"


def critical_memory_reason(memory):
    """The one memory line a priority run and background work observe on macOS: kernel pressure critical."""
    if (memory or {}).get("memory_pressure_level", 0) >= 4:
        return "macOS memory pressure critical; even a priority run waits"
    return None


def simulator_waits(load, cores, others):
    """Why a simulator does not start now, or None. Beside suites or a stack it held this kind of machine over 5 load units per
    core in 68% of the minutes, alone in 40% (54 h to 24 Dec 2026), so it gets the machine to itself. On macOS neither
    the load, which counts disk wait, a busy processor nor a macOS update being prepared holds it."""
    if others:
        return "other heavy work runs here (%s)" % "; ".join(others)
    if load > LOAD_PER_CORE * cores and not load_counts_io():
        return "1-minute load %.1f exceeds %s x %s logical cores" % (load, LOAD_PER_CORE, cores)
    return None


def host_reading(priority_allowance=False, sample=None, profile=None, simulator=False, processor=False):
    """Apply the CPU and memory guards before local heavy work starts; a simulator's memory is machine_reason's. On
    macOS no processor line refuses a start; `processor` reads it all the same, for the callers that only slow
    (a lower step paused beside the priority, the `cpu` line a worker sizes its slices by). Linux: 1-minute load over 1.5 per logical core
    refuses, a priority allowance included. macOS: load counts disk wait, so measured CPU idle decides, and a
    priority allowance (Simon's named PR or route) passes CPU contention and every memory line short of critical."""
    import machine_allocator
    if machine_allocator.quiet_active(machine_allocator.read_hold()):
        return "DEFER quiet machine", "machine quiet by verified sleep order"
    idle, load, cores, *rest = sample_host() if sample is None else sample
    swap = rest[0] if rest else None
    macos = load_counts_io()
    lines = processor or not macos
    if lines and load > LOAD_PER_CORE * cores and not (macos and (priority_allowance or idle >= MIN_IDLE_PERCENT)):
        reason = "1-minute load %.1f exceeds %s x %s logical cores" % (load, LOAD_PER_CORE, cores)
        if macos:
            reason += " and CPU idle %.0f%% is below %d%%" % (idle, MIN_IDLE_PERCENT)
        return "DEFER: " + reason, reason
    if profile is None and PRESSURE_FIXTURE is None and DEDICATED_FIXTURE is None:
        machine, health = full_budget_profile()
        if machine is not None:
            import machine_allocator
            reason = (machine_allocator.budget_reason(machine, health or {}) or
                      machine_allocator.cpu_backlog_reason(machine, health or {}) or
                      machine_allocator.room(health).get('no'))
            return ("DEFER full CPU budget" if reason else "GO full CPU budget: measured steal and memory/swap healthy"), reason
    dedicated, memory = dedicated_profile() if profile is None else profile
    # A remote placement and a locally started heavy job share one memory guard.
    # Fixture-driven samples remain deterministic and never probe the test host.
    if not dedicated and PRESSURE_FIXTURE is None and memory is None:
        memory = host_platform.memory_capacity()
    import machine_allocator
    reading = dict(memory or {}, swap_io_mib_s=swap)
    if simulator:
        reason = None
    elif priority_allowance and macos:
        reason = critical_memory_reason(reading)
    else:
        reason = machine_allocator.thrash_reason(reading, {"dedicated": dedicated})
    if reason:
        return 'DEFER: ' + reason, reason
    if dedicated:
        mem = memory or {}
        line = "GO dedicated: CPU may run flat out (idle=%.0f%% load=%.1f on %d cores); memory psi=%s avail=%s GiB" % (
            idle, load, cores, mem.get("psi_memory_some10"), mem.get("mem_available_gib"))
        return line, None
    reasons = []
    if lines and not priority_allowance and idle < MIN_IDLE_PERCENT:
        reasons.append("CPU idle %.0f%% is below %d%%" % (idle, MIN_IDLE_PERCENT))
    line = "%s idle=%.0f%% (min %d) load=%.1f (%s on %d cores)" % (
        "DEFER" if reasons else "GO", idle, MIN_IDLE_PERCENT, load,
        "macOS: load counts disk wait, idle decides" if macos else "max %.1f" % (LOAD_PER_CORE * cores), cores)
    return line, "; ".join(reasons) or None


def stack_memory_guard():
    """A dev stack start is bounded by its own lease cap (max_stacks, from measured Docker VM memory) and the shared
    memory guard, never the heavy CPU gate: a stack is mostly idle containers (Simon's priority stack waited 25
    minutes on CPU contention, 2026-12-18). Quiet orders still hold."""
    import machine_allocator
    if machine_allocator.quiet_active(machine_allocator.read_hold()):
        raise Busy("stack start deferred: machine quiet by verified sleep order")
    memory = memory_now()  # an unreadable probe leaves the stack cap in charge
    reason = machine_allocator.thrash_reason(memory) or (
        machine_reason(memory, unread_holds=False) if load_counts_io() else None)
    if reason:
        raise Busy("stack start deferred: %s; retry when memory recovers" % reason)


def admission_guard(what, simulator=False):
    """Refuse new heavy work while the host is choked. Applies to every owner, priority included."""
    _, reason = host_reading(simulator=simulator)
    if not reason and (simulator or load_counts_io()):
        reason = machine_reason(memory_now(), unread_holds=simulator)
    if reason:
        raise Busy("%s deferred: %s; run serially or retry at the next task boundary" % (what, reason))


BACKGROUND_RECHECK_SECONDS = 180
# Non-priority holds (a held heavy lease, swap paging) stop holding background work after this long; the work then
# runs anyway at the low QoS its caller sets (config suites: `taskpolicy -c utility` / nice 10). Only Simon's
# priority grant holds it up to --max-min (2026-12-10: nine config branches queued 2+ h on CPU load alone, load
# 20-260 on 8 cores from the orchestrator's own normal work, with no lease or priority held).
BACKGROUND_SOFT_MAX_SECONDS = 15 * 60


def held_leases(root):
    """[(slot number, owner)] of the heavy leases held now (native builds, simulator walks, capacity runs)."""
    with locked(root):
        return [(number, lease["owner"]) for number, name in enumerate(SLOTS, 1)
                for lease in [read_state(root, slot=name)] if lease]


BUSY_RETRY_S = 5.0  # the state lock is held for a read or write of a few ms; contention is not unreadable state


def _read_priority_locked(root):
    with locked(root):
        return read_priority(root)


def _past_busy(read, budget_s=None, sleep=time.sleep):
    """read() retried while another process holds the state lock (StateLockBusy), for at most BUSY_RETRY_S. Two
    config landers checking at the same moment are contention, not an unreadable state; holding the suite for a
    3-minute recheck on it stalled parallel landers (2026-12-11, config-land-check.test.py parallel landers)."""
    deadline = time.monotonic() + (BUSY_RETRY_S if budget_s is None else budget_s)
    delay = 0.05
    while True:
        try:
            return read()
        except StateLockBusy:
            if time.monotonic() >= deadline:
                raise
            sleep(delay)
            delay = min(delay * 2, 0.5)


def background_hold(root, sample=None):
    """(reason, priority) for why background work (a config landing suite) waits now, or (None, False).
    Simon's priority is front of the line for every Mac resource, so a live grant holds it before the host is
    sampled (priority=True). Otherwise it waits only while another session holds a heavy lease (a native build
    or a human walk), on a Mac while the kernel's level is critical, elsewhere while the host pages swap. CPU idle
    and load alone never hold it: the work runs at low QoS, so the scheduler already puts task work first. An
    unreadable state holds too."""
    import machine_allocator
    if machine_allocator.quiet_active(machine_allocator.read_hold()):
        return "machine quiet by verified sleep order", True
    try:
        priority = _past_busy(lambda: _read_priority_locked(root))
    except GateError as exc:
        return "capacity state unreadable (%s)" % exc, False
    if priority:
        return "Simon's priority %s is front of the line" % priority_text(priority), True
    reasons = []
    try:
        reasons += ["heavy slot %d held by %s" % held for held in _past_busy(lambda: held_leases(root))]
    except GateError as exc:
        reasons.append("capacity state unreadable (%s)" % exc)
    try:
        idle, load, cores, *rest = sample_host() if sample is None else sample
    except GateError as exc:
        return "; ".join(reasons + [str(exc)]), False
    swap = rest[0] if rest else None
    if load_counts_io():  # macOS pages by itself; only its own critical level says it has no room
        memory = memory_now()
        reasons += list(filter(None, ["memory is unread" if memory.get("memory_pressure_level") is None else critical_memory_reason(memory)]))
    elif swap is not None and swap >= MAX_SWAP_MIB_S:
        reasons.append("swap paging %.1f MiB/s at or over %s (memory thrash)" % (swap, MAX_SWAP_MIB_S))
    return ("; ".join(reasons) or None), False


def background_defer_reason(root, sample=None):
    """Why background work must wait now, or None (background_hold without the priority flag)."""
    return background_hold(root, sample)[0]


def background_wait(root, what, max_seconds, recheck=BACKGROUND_RECHECK_SECONDS, sleep=time.sleep, sample=None,
                    soft_seconds=BACKGROUND_SOFT_MAX_SECONDS, waits_dir=None):
    """Hold background work while background_hold names a reason: one status line on the first hold, a re-check
    every `recheck` seconds, and a wait beacon (bin/wait_beacon.py) refreshed on each re-check so a task list
    shows "queued: <reason>" instead of "stale". A priority hold raises Busy once max_seconds pass; any other
    hold ends after min(soft_seconds, max_seconds) and the work runs. Returns True when it waited."""
    start = time.monotonic()
    reason, priority = background_hold(root, sample)
    if not reason:
        return False
    soft = min(soft_seconds, max_seconds)
    print("%s waits as background work: %s; rechecks every %d min, up to %d min (%d min unless it is Simon's "
          "priority, then runs at low priority)" % (what, reason, max(1, round(recheck / 60)), round(max_seconds / 60),
                                                    round(soft / 60)), file=sys.stderr, flush=True)
    beacon = wait_beacon.Beacon(what, every=recheck, until=time.time() + max_seconds, directory=waits_dir)
    with beacon:
        while reason:
            beacon.beat(reason)
            waited = time.monotonic() - start
            if not priority and waited >= soft:
                print("%s stops waiting after %d min (%s) and runs at low priority" % (what, round(waited / 60), reason),
                      file=sys.stderr, flush=True)
                return True
            left = (max_seconds if priority else soft) - waited
            if left <= 0:
                raise Busy("%s deferred: %s; gave up after %d min" % (what, reason, round(max_seconds / 60)))
            sleep(min(recheck, left))
            reason, priority = background_hold(root, sample)
    return True


def legacy_slot_dir():
    return Path(os.environ.get("LOCAL_CAPACITY_LEGACY_SLOT_DIR", str(Path.home() / ".agents/native-slot"))).expanduser()


def legacy_claims():
    path = legacy_slot_dir() / "sims.tsv"
    if not path.exists():
        return {}
    if path.is_symlink():
        raise GateError("legacy simulator ledger is a symlink; inspect it")
    try:
        result = {}
        for line in path.read_text().splitlines():
            fields = line.split("\t")
            if len(fields) < 2 or not UDID.fullmatch(fields[0]) or not OWNER.fullmatch(fields[1]):
                raise ValueError("invalid legacy simulator row")
            result[fields[0].upper()] = fields[1]
        return result
    except (OSError, ValueError, UnicodeError) as exc:
        raise GateError("legacy simulator ledger is unreadable; inspect it") from exc


def read_claim_records(root):
    fd = secure_open(root / "claims.json")
    try:
        raw = os.read(fd, 16385)
    finally:
        os.close(fd)
    if len(raw) > 16384:
        raise GateError("simulator claims are oversized; inspect them")
    if not raw:
        return {}
    try:
        claims = json.loads(raw)
        if not isinstance(claims, dict):
            raise ValueError("invalid claims")
        for udid, record in claims.items():
            owner = record.get("owner") if isinstance(record, dict) else record
            if not UDID.fullmatch(udid) or not isinstance(owner, str) or not OWNER.fullmatch(owner):
                raise ValueError("invalid claim")
            if isinstance(record, dict):
                workspace = record.get("workspace")
                if (set(record) != {"owner", "workspace"} or not isinstance(workspace, str)
                        or not Path(workspace).is_absolute() or ".." in Path(workspace).parts
                        or any(char in workspace for char in "\n\r\t")):
                    raise ValueError("invalid claim workspace")
        return claims
    except (ValueError, UnicodeError, TypeError) as exc:
        raise GateError("simulator claims are corrupt; inspect them") from exc


def read_claims(root):
    """Keep the public owner-label mapping, including claims written before workspace receipts."""
    return {udid: record["owner"] if isinstance(record, dict) else record
            for udid, record in read_claim_records(root).items()}


def write_claims(root, claims, workspaces=None):
    previous = read_claim_records(root)
    records = {}
    for udid, owner in claims.items():
        old = previous.get(udid)
        records[udid] = old if isinstance(old, dict) and old["owner"] == owner else owner
        if workspaces and udid in workspaces:
            records[udid] = {"owner": owner, "workspace": workspaces[udid]}
    fd = secure_open(root / "claims.json")
    try:
        data = (json.dumps(records, sort_keys=True) + "\n").encode()
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, data)
        os.ftruncate(fd, len(data))
        os.fsync(fd)
    finally:
        os.close(fd)


def handoff_sims(root, claims, states, owner, udid):
    """Shut down and unclaim this owner's OTHER simulators that no lease holds, before it claims `udid`: one
    runtime at a time per owner (references/dev-server-hygiene.md § Close what is finished). Returns lines."""
    leased = {lease["simulator"] for lease in states if lease and lease.get("simulator")}
    lines = []
    for other, holder in sorted(claims.items()):
        if holder != owner or other == udid or other in leased:
            continue
        if probe_devices().get(other) is not None:
            shutdown_owned(other)
        claims.pop(other)
        lines.append("handed off: shut down simulator %s before claiming %s" % (other, udid))
        telemetry(root, event="handoff-sim", udid=other, owner=owner, result=0)
    return lines


def handoff(root, owner, keep_workspace=None):
    """Before this owner boots a runtime the engine does not track (an Android emulator): shut down its
    unleased simulators and stop its other stacks. Returns lines."""
    if not OWNER.fullmatch(owner):
        raise GateError("owner must be 1-80 safe label characters")
    with locked(root):
        claims = read_claims(root)
        lines = handoff_sims(root, claims, [read_state(root, slot=name) for name in SLOTS], owner, None)
        write_claims(root, claims)
    keep = canonical_workspace(keep_workspace) if keep_workspace else None
    return lines + handoff_stacks(root, owner, keep)


def claim_sim(root, udid, owner, keep_previous=False):
    if not UDID.fullmatch(udid) or not OWNER.fullmatch(owner):
        raise GateError("claim-sim needs a UUID simulator ID and a safe owner label")
    require_simulator_host()
    udid = udid.upper()
    warning = copied_owner_warning(root, owner)
    if warning:
        print("capacity warning: " + warning, file=sys.stderr)
    admission_guard("simulator claim", simulator=True)
    with locked(root):
        legacy = legacy_claims()
        if udid in legacy:
            raise Busy("simulator %s has an unverified legacy claim by %s; inspect and migrate it" % (udid, legacy[udid]))
        claims = read_claims(root)
        if udid in claims and claims[udid] != owner:
            raise Busy("simulator %s is claimed by %s" % (udid, claims[udid]))
        states = [read_state(root, slot=name) for name in SLOTS]
        if not keep_previous:
            for line in handoff_sims(root, claims, states, owner, udid):
                print(line, file=sys.stderr)
            write_claims(root, claims)
        enforce_simulator_cap(root, states, observe_booted(), udid)
        if udid not in claims:
            # Record the invoking checkout, not a guessed path from its possibly shared label.
            # Repeating a claim must not replace its existing (or unknown) provenance.
            workspace = None
            try:
                result = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True,
                                        text=True, timeout=5, check=False)
                if result.returncode == 0:
                    top = result.stdout.strip()
                    if not Path(top).is_absolute():
                        raise ValueError("invalid workspace root")
                    workspace = Path(top).resolve(strict=True)
            except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                raise GateError("claim workspace probe failed; claim was not recorded") from exc
            claims[udid] = owner
            write_claims(root, claims, {udid: str(workspace)} if workspace is not None else None)


def release_sim(root, udid, owner):
    if not UDID.fullmatch(udid) or not OWNER.fullmatch(owner):
        raise GateError("release-sim needs a UUID simulator ID and a safe owner label")
    udid = udid.upper()
    with locked(root):
        if udid in legacy_claims():
            raise Busy("simulator %s has an unverified legacy claim; inspect and migrate it" % udid)
        claims = read_claims(root)
        held = simulator_lease_text(root, udid)
        if udid not in claims and not held:
            return  # its finished run gave it back already
        if claims.get(udid) != owner:
            raise GateError("simulator claim owner does not match" + held)
        if udid in observe_booted():
            raise Busy("simulator %s is still booted; shut it down before releasing its claim" % udid)
        del claims[udid]
        write_claims(root, claims)


def recorded_groups(lease):
    child = lease["child"]
    return ([child["pgid"]] if isinstance(child, dict) and "pgid" in child else []) + \
        [stage["pgid"] for stage in lease["stages"]]


def group_running(root, lease, pgid):
    """Whether a recorded group may still run: killpg where the pids are ours, else anything but a free lock."""
    pids, alive = liveness(root, lease)
    return group_alive(pgid) if pids else alive is not False


def orphan_release_hint(root, slot, lease):
    """The inspected-release command for a lease whose owner is provably gone and whose groups exited,
    else ''. Simulator leases and acquire-only leases are never auto-released (provably_dead), so this
    is the only way out once a hold's runner is killed; it names the slot file holding the token and
    never prints the token itself."""
    child = lease["child"]
    if isinstance(child, dict) and "state" in child:
        return ""
    try:
        if any(group_running(root, lease, pgid) for pgid in recorded_groups(lease)):
            return ""
    except OSError:
        return ""
    why = "owner gone"
    if owner_gone(root, lease) is None:
        pids, alive = liveness(root, lease)
        # a bare acquire seen from another namespace can never be proved ended: after the wait, name the way out again
        if (child is not None or pids or alive is not None or time.time() - lease["created"] < OLD_LEASE_S
                or same_start(lease["pid"], lease["pid_start"])):
            return ""
        why = "no program holds it and nothing has shown its owner alive for %d h" % PR_STALE_HOURS
    sim = ("shut down %s if it is booted, then " % lease["simulator"]) if lease["simulator"] else ""
    reader = "import json,sys;print(json.load(open(sys.argv[1]))['token'])"
    return ("%s; after inspecting it, %srelease it: python3 ~/.agents/bin/local-capacity.py release "
            "--orphan-inspected --token \"$(python3 -c %s %s)\"" % (why, sim, shlex.quote(reader),
                                                                    shlex.quote(str(Path(root) / slot))))


def simulator_lease_text(root, udid):
    """Name the heavy-slot lease holding a simulator, plus its release command when the owner is gone."""
    slot, lease = find_lease(root, lambda item: item["simulator"] == udid)
    if not lease:
        return ""
    hint = orphan_release_hint(root, slot, lease)
    return "; it is held by a heavy-slot lease (%s), so release that lease, not the claim%s" % (
        holder_text(root, lease), (": " + hint) if hint else "")


RECLAIM_COMMAND = "python3 ~/.agents/bin/local-capacity.py reclaim-sim --udid %s"


def owner_session_live(owner, workspace=None):
    """Retain live or unresolved owners; only a known workspace or empty snapshot proves absence."""
    cwds = live_session_cwds()
    if any(owner in Path(cwd).parts for cwd in cwds):
        return True
    if not cwds:
        return False
    if workspace is None:
        raise GateError("simulator claim workspace is unknown; retain it until its owner releases it")
    return session_owns_workspace(workspace, cwds)


def claim_workspace(root, udid):
    record = read_claim_records(root).get(udid)
    return record.get("workspace") if isinstance(record, dict) else None


def reclaim_hint(root, states, udid, snapshot=None):
    """The exact reclaim command when the simulator's claim owner has ended and no lease holds it, else ''."""
    try:
        record = (read_claim_records(root) if snapshot is None else snapshot["claims"]).get(udid)
        owner = record.get("owner") if isinstance(record, dict) else record
        workspace = record.get("workspace") if isinstance(record, dict) else None
        legacy = legacy_claims() if snapshot is None else snapshot["legacy"]
        if owner is None or udid in legacy or any(lease and lease["simulator"] == udid for lease in states):
            return ""
        if owner_session_live(owner, workspace):
            return ""
    except GateError:
        return ""
    return "claim owner %s has no live session; reclaim it: %s" % (owner, RECLAIM_COMMAND % udid)


def reclaim_sim(root, udid):
    """Shut down and unclaim a simulator whose claim owner has no live session and which holds no lease."""
    if not UDID.fullmatch(udid):
        raise GateError("reclaim-sim needs a UUID simulator ID")
    udid = udid.upper()
    with locked(root):
        if udid in legacy_claims():
            raise GateError("simulator %s has an unverified legacy claim; inspect and migrate it" % udid)
        owner = read_claims(root).get(udid)
        if owner is None:
            raise GateError("simulator %s has no claim, so no ended owner can be proven; inspect it%s" %
                            (udid, simulator_lease_text(root, udid)))
        for slot in SLOTS:
            lease = read_state(root, slot=slot)
            if lease and lease["simulator"] == udid:
                raise GateError("simulator %s holds a lease (%s); reclaim only acts on an unleased simulator" %
                                (udid, holder_text(root, lease)))
        if owner_session_live(owner, claim_workspace(root, udid)):
            raise GateError("simulator %s is claimed by %s, which has a live session; only that owner runs "
                            "xcrun simctl shutdown %s then release-sim" % (udid, owner, udid))
        if probe_devices().get(udid) is not None:
            shutdown_owned(udid)
        claims = read_claims(root)
        claims.pop(udid, None)
        write_claims(root, claims)
        telemetry(root, event="reclaim-sim", udid=udid, owner=owner, result=0)
        return "simulator %s shut down and claim by %s dropped; the simulator is not deleted" % (udid, owner)


def simulators_in_use(root, states, booted, snapshot=None):
    """Map every simulator that counts against MAX_BOOTED_SIMULATORS to a holder description."""
    owners = {}
    for udid, owner in (legacy_claims() if snapshot is None else snapshot["legacy"]).items():
        owners[udid] = "legacy claim by %s" % owner
    claims = read_claims(root) if snapshot is None else {
        udid: record["owner"] if isinstance(record, dict) else record for udid, record in snapshot["claims"].items()}
    for udid, owner in claims.items():
        owners[udid] = "claimed by %s" % owner
    for lease in states:
        if lease and lease["simulator"]:
            owners[lease["simulator"]] = "leased by holder=%s pid=%s" % (lease["owner"], lease["pid"])
    for udid in booted:
        owners.setdefault(udid, "booted with no claim or lease")
    return {udid: "%s (%s, %s)" % (udid, text, "booted" if udid in booted else "shut down")
            for udid, text in owners.items()}


def enforce_simulator_cap(root, states, booted, target):
    others = {udid: text for udid, text in simulators_in_use(root, states, booted).items() if udid != target}
    if len(others) >= MAX_BOOTED_SIMULATORS:
        hints = [hint for hint in (reclaim_hint(root, states, udid) for udid in sorted(others)) if hint]
        raise Busy("simulator deferred: %d of %d machine-wide simulator(s) already in use: %s; stage ONE simulator "
                   "and switch its backend between runs, or wait until that holder shuts down and runs release-sim%s"
                   % (len(others), MAX_BOOTED_SIMULATORS, "; ".join(sorted(others.values())),
                      "".join("; " + hint for hint in hints)))


def parse_elapsed(value):
    """Seconds from ps etime: [[dd-]hh:]mm:ss."""
    days, _, clock = value.rpartition("-")
    parts = [int(part) for part in clock.split(":")]
    if not 2 <= len(parts) <= 3 or (days and not days.isdigit()):
        raise ValueError("invalid elapsed time")
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds + (int(days) * 86400 if days else 0)


def host_fixture(key, default):
    if HOST_FIXTURE is None:
        return None
    data = json.loads(HOST_FIXTURE.read_text())
    if not isinstance(data, dict):
        raise ValueError("invalid host fixture")
    return data.get(key, default)


def process_table():
    """Rows of (pid, ppid, cpu percent, age seconds, command) for every process."""
    try:
        text = host_fixture("ps", "")
        if text is None:
            result = host_read(PROCESS_LIST, capacity_probe, timeout=5)
            if result.returncode:
                raise ValueError("ps failed")
            text = result.stdout
        rows = []
        for line in text.splitlines():
            fields = line.split(None, 4)
            if len(fields) < 5:
                continue
            rows.append((int(fields[0]), int(fields[1]), float(fields[2]), parse_elapsed(fields[3]), fields[4]))
        return rows
    except (OSError, subprocess.TimeoutExpired, ValueError, UnicodeError) as exc:
        raise GateError("process probe failed") from exc


def process_name(command):
    """Display name; app bundle and runtime paths contain spaces, so argv splitting alone misnames them."""
    bundle = re.search(r"\.app/Contents/MacOS/(.+?)(?= -|$)", command)
    if bundle:
        return bundle.group(1)
    rest = command.rsplit("RuntimeRoot/", 1)[-1]
    return os.path.basename(rest.split()[0]) if rest.split() else "?"


def simulator_of(rows):
    """Map pid -> simulator UDID for each launchd_sim and every process below it."""
    parents = {pid: ppid for pid, ppid, _, _, _ in rows}
    roots = {}
    for pid, _, _, _, command in rows:
        match = DEVICE_PATH.search(command)
        if match and os.path.basename(command.split()[0]) == "launchd_sim":
            roots[pid] = match.group(1).upper()
    owned = {}
    for pid in parents:
        current, depth = pid, 0
        while current not in roots and current in parents and depth < 64 and parents[current] != current:
            current, depth = parents[current], depth + 1
        if current in roots:
            owned[pid] = roots[current]
    return owned


def report_snapshot(root):
    """Read metadata under a short lock; diagnostics never hold it during external probes."""
    with locked(root):
        return {"states": [read_state(root, slot=name) for name in SLOTS],
                "priority": read_priority(root), "claims": read_claim_records(root),
                "legacy": legacy_claims(), "stacks": read_stack_leases(root),
                "legacy_slot": (legacy_slot_dir() / "slot.d").exists(),
                "legacy_lanes": len(bridge_paths(root)) + int((legacy_slot_dir() / "slot.d").exists())}


def watchdog_lines(root, snapshot=None):
    """Read-only runaway report. Names each owner; never stops anything."""
    snapshot = report_snapshot(root) if snapshot is None else snapshot
    states = snapshot["states"]
    claims = {udid: record["owner"] if isinstance(record, dict) else record for udid, record in snapshot["claims"].items()}
    leased = {lease["simulator"]: lease["owner"] for lease in states if lease and lease["simulator"]}
    try:
        rows = process_table()
    except GateError:
        return ["watchdog: process probe failed (unknown); inspect with ps before starting heavy work"]
    lines = []
    sims = simulator_of(rows)
    for pid, _, cpu, age, command in rows:
        if cpu < HOT_CPU_PERCENT or age < HOT_MIN_SECONDS:
            continue
        line = "watchdog: HOT pid=%d %s cpu=%.0f%% age=%ds" % (pid, process_name(command), cpu, age)
        udid = sims.get(pid)
        if udid:
            owner = leased.get(udid) or claims.get(udid) or "nobody"
            hint = "" if udid in leased else reclaim_hint(root, states, udid, snapshot)
            if hint:
                line += " simulator=%s owner=%s; %s" % (udid, owner, hint)
            else:
                line += (" simulator=%s owner=%s; that owner runs xcrun simctl shutdown %s then release-sim; "
                         "another session never stops it" % (udid, owner, udid))
        else:
            line += "; if your session started it, stop it"
        lines.append(line)
    for udid in sorted(set(sims.values())):
        if udid not in leased:
            hint = reclaim_hint(root, states, udid, snapshot)
            lines.append("watchdog: simulator %s is booted with no lease (claim owner=%s); %s" % (
                udid, claims.get(udid, "nobody"),
                hint or "that owner runs xcrun simctl shutdown %s then release-sim" % udid))
    for udid, owner in sorted(claims.items()):
        if udid not in leased and udid not in sims.values():
            hint = reclaim_hint(root, states, udid, snapshot)
            lines.append("watchdog: simulator claim %s owner=%s is idle and holds the simulator cap; %s" % (
                udid, owner,
                hint or "release it: local-capacity.py release-sim --udid %s --owner %s" % (udid, owner)))
    lines += held_quiet_stack_lines(root)
    browsers = sorted(pid for pid, _, _, _, command in rows if TEST_BROWSER in command and "Helper" not in command)
    if len(browsers) > MAX_TEST_BROWSERS:
        lines.append("watchdog: %d Chrome for Testing instances (pids %s), above %d; each session closes the one it "
                     "launched when its batch ends" % (len(browsers), ",".join(map(str, browsers)), MAX_TEST_BROWSERS))
    return lines or ["watchdog: clear"]


def docker_json_lines(args):
    if os.environ.get("LOCAL_CAPACITY_OFFLINE"):
        raise FileNotFoundError("offline test run: no docker CLI")  # reads as "no docker": nothing observed
    result = host_read(["docker", *args], timeout=10)
    if result.returncode:
        raise ValueError("docker %s failed" % args[0])
    return result.stdout


def canonical_workspace(workspace):
    """One spelling per stack workspace: an absolute path with every symlink resolved; any other key (a
    compose project name standing in for a missing workdir) as given. Every stack key, observed or leased, is
    stored and compared in this form, so `/tmp/x` and `/private/tmp/x` (macOS /tmp is a symlink) are one stack.
    (the fix for an idle sweep that stopped a leased stack recorded as /tmp/x while Docker reported /private/tmp/x)"""
    return os.path.realpath(workspace) if os.path.isabs(workspace) else workspace


def created_at(text):
    """Epoch seconds of docker's CreatedAt ("2026-01-31 21:35:10 +0700 +07"), or 0 when it cannot be read."""
    try:
        return datetime.datetime.strptime(" ".join(str(text).split()[:3]), "%Y-%m-%d %H:%M:%S %z").timestamp()
    except ValueError:
        return 0


def observe_stacks():
    """Running local dev stacks keyed by canonical workspace: {workspace: {"project", "supabase", "ids", "started"}},
    where "ids" holds the stack's short container ids and "started" when its newest container was created."""
    try:
        fixture = host_fixture("stacks", [])
        if fixture is None:
            text = docker_json_lines(["ps", "--format", "{{json .}}"])
            fixture = []
            for line in text.splitlines():
                row = json.loads(line)
                labels = dict(item.split("=", 1) for item in str(row.get("Labels", "")).split(",") if "=" in item)
                project = labels.get(SUPABASE_LABEL) or labels.get("com.docker.compose.project")
                if not project:
                    continue
                workdir = (labels.get("com.supabase.cli.workdir") or
                           labels.get("com.docker.compose.project.working_dir") or project)
                fixture.append({"project": project, "workdir": workdir, "supabase": SUPABASE_LABEL in labels,
                                "id": str(row.get("ID", ""))[:12], "started": created_at(row.get("CreatedAt"))})
        stacks = {}
        for item in fixture:
            stack = stacks.setdefault(canonical_workspace(item["workdir"]), {
                "project": item["project"], "supabase": bool(item["supabase"]), "ids": [], "started": 0})
            stack["started"] = max(stack["started"], item.get("started", 0))
            if item.get("id"):
                stack["ids"].append(item["id"])
        return stacks
    except FileNotFoundError:
        return {}  # no docker CLI: no stack can run
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, UnicodeError) as exc:
        raise GateError("docker stack probe failed; inspect docker before starting a stack") from exc


def docker_vm_gib():
    try:
        value = host_fixture("vm_gib", None)
        if value is None and HOST_FIXTURE is None:
            value = int(docker_json_lines(["info", "--format", "{{.MemTotal}}"]).strip()) / 2 ** 30
        return float(value) if value is not None else None
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
        return None


def docker_shares_host():
    """True on Linux, where containers use the host's own memory beside agents, dev servers and tests; Docker on
    macOS runs in a VM of its own."""
    shared = host_fixture("docker_shares_host", None)
    return bool(shared) if shared is not None or HOST_FIXTURE is not None else sys.platform.startswith("linux")


MEM_UNITS = {"B": 1, "KIB": 2 ** 10, "MIB": 2 ** 20, "GIB": 2 ** 30, "TIB": 2 ** 40,
             "KB": 10 ** 3, "MB": 10 ** 6, "GB": 10 ** 9, "TB": 10 ** 12}


def mem_usage_gib(text):
    """GiB from the used half of a `docker stats` MemUsage cell, e.g. "1.45GiB / 7.75GiB" -> 1.45."""
    match = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)", str(text))
    if not match or match.group(2).upper() not in MEM_UNITS:
        raise ValueError("unreadable memory usage %r" % text)
    return float(match.group(1)) * MEM_UNITS[match.group(2).upper()] / 2 ** 30


def stack_usage(running):
    """Measured Docker VM memory: {"total": GiB used by every running container, "stacks": {workspace: GiB}},
    or None when it cannot be measured (no docker stats, or a running stack with no measured container)."""
    try:
        fixture = host_fixture("stack_usage", None)
        if fixture is not None:
            return {"total": float(fixture["total"]),
                    "stacks": {canonical_workspace(ws): float(gib) for ws, gib in fixture["stacks"].items()}}
        if HOST_FIXTURE is not None or not running or not all(stack.get("ids") for stack in running.values()):
            return None  # nothing measurable: no docker stats call
        per_id = {}
        for line in docker_json_lines(["stats", "--no-stream", "--format", "{{json .}}"]).splitlines():
            row = json.loads(line)
            per_id[str(row.get("ID") or row.get("Container", ""))[:12]] = mem_usage_gib(row.get("MemUsage", ""))
        stacks = {}
        for workspace, stack in running.items():
            ids = [cid for cid in stack.get("ids", []) if cid in per_id]
            if not ids:
                return None
            stacks[workspace] = sum(per_id[cid] for cid in ids)
        return {"total": sum(per_id.values()), "stacks": stacks}
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, AttributeError):
        return None


def stack_gib_each(usage):
    """Memory one more stack needs: the largest measured running stack, at least STACK_MIN_GIB."""
    return max(STACK_MIN_GIB, max(usage["stacks"].values()))


def max_stacks(vm_gib, usage=None, starting=0):
    """How many dev stacks may run at once. Measured (usage of at least one running stack): the running and
    starting stacks, plus as many more as fit in the VM memory left free after every container's measured use,
    each starting stack's share and STACK_RESERVE stacks' worth, at the largest running stack's size.
    Unmeasured: floor(Docker VM GiB / STACK_GIB_EACH), at most STACK_CEILING. At least 1; unknown VM -> 1."""
    if vm_gib is None or not math.isfinite(vm_gib):
        return 1
    if not usage or not usage.get("stacks"):
        return max(1, min(STACK_CEILING, int(vm_gib // STACK_GIB_EACH)))
    each = stack_gib_each(usage)
    free = vm_gib - usage["total"] - starting * each
    more = int(free // each) - STACK_RESERVE
    return max(1, len(usage["stacks"]) + starting + max(0, more))


def stack_ceiling(running, use):
    """(ceiling, VM GiB, measured usage or None) for the stacks in `use` (running plus starting leases)."""
    vm_gib = docker_vm_gib()
    usage = stack_usage(running)
    starting = len([ws for ws in use if ws not in running])
    import machine_allocator
    ceiling = max_stacks(vm_gib, usage, starting)
    if vm_gib and docker_shares_host():
        ceiling = min(ceiling, max(1, int((vm_gib - machine_allocator.dedicated_reserve_gib(vm_gib)) // HOST_STACK_GIB)))
    return ceiling, vm_gib, usage


def live_session_cwds():
    """Working directories of live Claude/Codex sessions, from the shared detector. From inside a sandbox the other
    sessions are invisible, which is never proof that they ended."""
    try:
        fixture = host_fixture("sessions", [])
        if fixture is not None:
            return list(fixture)
        if sandboxed():
            raise ValueError("a sandbox sees no session outside it")
        result = subprocess.run(["bash", str(PORT_REGISTRY), "sessions"], capture_output=True, text=True,
                                timeout=10, check=False)
        if result.returncode:
            raise ValueError("session probe failed")
        return [line for line in result.stdout.splitlines() if line]
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise GateError("live-session probe failed; idle stacks are unknown") from exc


def workspace_activity(workspace):
    """Newest of the last commit, the index, every changed file and every handed test step in the workspace (epoch
    seconds). A test walk changes no tracked file, so its own record (scenario_preconditions.py) speaks for it."""
    fixture = host_fixture("activity", {})
    if fixture is not None:
        return fixture.get(workspace, 0)
    path = Path(workspace)
    if not path.is_dir():
        return 0
    times = []
    def git(*args):
        result = subprocess.run(["git", "-C", workspace, *args], capture_output=True, text=True, timeout=5, check=False)
        return result.stdout if result.returncode == 0 else ""
    try:
        commit = git("log", "-1", "--format=%ct").strip()
        if commit.isdigit():
            times.append(int(commit))
        index = git("rev-parse", "--path-format=absolute", "--git-path", "index").strip()
        changed = [line[3:].split(" -> ")[-1] for line in git("status", "--porcelain").splitlines()[:200]]
        for item in ([index] if index else []) + [str(path / name) for name in changed] + list(
                (path / ".context/scenario-walks").glob("*.json")):
            try:
                times.append(os.stat(item).st_mtime)
            except OSError:
                pass
    except subprocess.TimeoutExpired:
        return time.time()  # unknown activity is treated as active, never as idle
    return max(times, default=0)


def session_owns_workspace(workspace, cwds):
    """Use the port registry's ownership predicate, including nested linked worktrees."""
    if not cwds:
        return False
    try:
        result = subprocess.run(["bash", str(PORT_REGISTRY), "owns-workspace", workspace],
                                input="".join(cwd + "\n" for cwd in cwds), capture_output=True,
                                text=True, timeout=10, check=False)
        if result.returncode not in (0, 1):
            raise ValueError("ownership probe failed with exit %d: %s" % (result.returncode, result.stderr.strip()[-200:]))
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise GateError("workspace ownership probe failed; idle stacks are unknown") from exc


# A lease owner that names a session: its id's first 8 hex digits, or the full session id `--owner <session-id>`
# records (2026-12-21: a full-id owner read as "no transcript", so its stack was held 4 days after it ended).
SESSION_OWNER = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?")


def owner_transcript_age(owner, now=None):
    """Seconds since the newest Claude or Codex transcript of the session `owner` names changed, or None
    when no transcript names it (a label owner such as "reviewer-t34", or an unknown id)."""
    now = time.time() if now is None else now
    fixture = host_fixture("transcripts", None)
    if fixture is not None:
        age = fixture.get(owner)
        return None if age is None else float(age)
    if not SESSION_OWNER.fullmatch(owner):
        return None
    home = Path.home()
    paths = list((home / ".claude/projects").glob("*/%s*.jsonl" % owner))
    paths += list((home / ".codex/sessions").glob("**/*%s*.jsonl" % owner))
    times = []
    for path in paths:
        try:
            times.append(path.stat().st_mtime)
        except OSError:
            pass
    return now - max(times) if times else None


def stack_lease_holds(lease, workspace, now=None, at_cap=False):
    """True when a stack lease protects its stack from every sweep and reclaim: ownership comes from the
    lease record, never from where a session's cwd sits. A lease holds unless its owner is PROVEN ended:
    the owner names a session whose transcript has not changed for STACK_IDLE_MIN and no live session
    works in the workspace. A label owner, or one with no transcript found, is never proven ended; only
    its holder releases it (stack-release), and the watchdog names it.
    (the fix for a live review worker's leased stack swept twice while its session ran from another cwd)
    at_cap: a new stack is refused at the cap. A keep marker then protects only while its owner is live: an owner
    proven ended for STACK_HELD_QUIET_MIN gives the slot back (the fix for a preview kept for hours by an ended
    owner that held 1 of 2 stack slots and blocked a new preview, 2026-12-09)."""
    if not lease:
        return False
    now = time.time() if now is None else now
    kept = lease.get("keep_until", 0) > now
    if kept and not at_cap:
        return True
    age = owner_transcript_age(lease["owner"], now)
    if age is None or age < (STACK_HELD_QUIET_MIN if kept else STACK_IDLE_MIN) * 60:
        return True
    return owner_session_live(lease["owner"], workspace)


CHATS = (".claude*/projects/*/*.jsonl", ".claude*/projects/*/*/subagents/*.jsonl", ".codex*/sessions/*/*/*/*.jsonl")
RESULT_OF = re.compile(rb'"(?:tool_use_id|call_id)":\s*"([^"]+)"')
IN_BACKGROUND = re.compile(rb'"backgroundTaskId":\s*"[^"]')  # the result of a command that goes on in the background comes at once
BACKGROUND_END = re.compile(rb'<tool-use-id>([\w-]+)</tool-use-id>.*?<status>')  # its completion notice names the command's id
CHAT_TAIL = 4_000_000  # bytes of a chat's end, enough for its last two hours


def last_command_in(workspace, now=None, home=None):
    """When a chat on this machine last ran a command naming the folder (its last two parts), 0 when none did in the last
    STACK_HELD_QUIET_MIN; a command without its result yet counts as now, so a long test keeps its stack. So does one that
    runs in the background until its completion notice stands in the chat.
    A test changes no file and its chat may stand in another folder, so neither says a stack is in use.
    (the fix for two stacks stopped under a running test: "no live session, quiet 1298 min", 24 and 25 Dec 2026)"""
    fixture = host_fixture("commands", {})
    if fixture is not None:
        return fixture.get(workspace, 0)
    now = time.time() if now is None else now
    since = now - STACK_HELD_QUIET_MIN * 60
    name = re.compile(r"(?<![\w.-])%s(?![\w.-])" % re.escape("/".join(Path(workspace).parts[-2:])))
    last = 0
    for pattern in CHATS:
        for path in Path(home or Path.home()).glob(pattern):
            try:
                info = path.stat()
                if info.st_mtime < since:
                    continue
                with open(path, "rb") as chat:
                    chat.seek(max(0, info.st_size - CHAT_TAIL))
                    lines = chat.read().splitlines()
            except OSError:
                continue
            ended = set()  # ids of the commands whose result stands further down
            for line in reversed(lines):
                ended.update(BACKGROUND_END.findall(line))
                if (b'"tool_result"' in line or b'_call_output"' in line) and not IN_BACKGROUND.search(line):
                    ended.update(RESULT_OF.findall(line))
                if b'"tool_use"' not in line and b'_call"' not in line:
                    continue
                try:
                    row = json.loads(line)
                    at = datetime.datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
                    if at <= since:
                        break
                    calls = ([(b.get("id"), b.get("input")) for b in row["message"]["content"]] if "message" in row
                             else [(row["payload"].get("call_id"), row["payload"].get("arguments") or row["payload"].get("input"))])
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                named = [call for call, given in calls if name.search(json.dumps(given))]
                if any(call and call.encode() not in ended for call in named):
                    return now
                if named and at <= now:
                    last = max(last, at)
    return last


def log_stop(workspace, project, quiet):
    """One row per stopped stack in the machine's event log; a test writes none."""
    if HOST_FIXTURE is not None or os.environ.get("LOCAL_CAPACITY_OFFLINE"):
        return
    try:
        import orchestrator_log
        orchestrator_log._append([dict(t="stack-stopped", at=orchestrator_log._now(), workspace=str(workspace), project=project, quiet_min=quiet)],
                                 orchestrator_log.log_path())
    except Exception:  # noqa: BLE001 - the stop stands without its row
        pass


def idle_stacks(stacks, exclude=None, leases=None, at_cap=False):
    """(Supabase stacks with no live session in their workspace and no change for STACK_IDLE_MIN, unknown).

    A stack whose lease is held by a live owner, or carries a future keep_until marker, is never idle.

    A failed session or ownership probe counts every stack as active: it returns no stack and the probe
    error, so a sweep stops nothing and the command that asked for the sweep still proceeds."""
    exclude = None if exclude is None else canonical_workspace(exclude)
    stacks = {canonical_workspace(ws): stack for ws, stack in stacks.items()}
    leases = {canonical_workspace(ws): lease for ws, lease in (leases or {}).items()}
    candidates = [(ws, stack) for ws, stack in sorted(stacks.items()) if ws != exclude and stack["supabase"]]
    if not candidates:
        return [], None
    idle = []
    try:
        cwds = live_session_cwds()
        for workspace, stack in candidates:
            if session_owns_workspace(workspace, cwds):
                continue
            if stack_lease_holds(leases.get(workspace), workspace, at_cap=at_cap):
                continue
            # A start is a change: a stack brought up 10 minutes ago in a checkout nobody edited is not idle
            # (the fix for a test stack stopped 10 minutes after its start, while Simon was about to test on it).
            quiet = (time.time() - max(workspace_activity(workspace), stack.get("started", 0))) / 60
            kept = (leases.get(workspace) or {}).get("keep_until", 0) > time.time()
            limit = STACK_HELD_QUIET_MIN if kept else STACK_IDLE_MIN
            if quiet >= limit and (time.time() - last_command_in(workspace)) / 60 >= limit:
                idle.append((workspace, stack["project"], int(quiet)))
    except GateError as exc:
        return [], str(exc)
    return idle, None


def held_quiet_stack_lines(root, stacks=None, now=None):
    """Watchdog lines for running stacks the idle sweep keeps because a live session holds them, but whose
    workspace has had no change for STACK_HELD_QUIET_MIN and carries no keep marker: a finished session's stack
    still holding Docker VM memory and CPU. Read-only: it names the owner and the stop command, never stops it
    (2026-12-03: a done session's android stack ran idle beside two live ones while the watchdog said clear)."""
    now = time.time() if now is None else now
    try:
        stacks = observe_stacks() if stacks is None else stacks
        leases = {canonical_workspace(ws): lease for ws, lease in read_stack_leases(root).items()}
    except (GateError, OSError, ValueError):
        return []
    lines = []
    for workspace, stack in sorted(stacks.items()):
        workspace = canonical_workspace(workspace)
        lease = leases.get(workspace) or {}
        if lease.get("keep_until", 0) > now:
            continue
        try:
            quiet = (now - workspace_activity(workspace)) / 60
        except (GateError, OSError, subprocess.SubprocessError):
            continue
        if quiet >= STACK_HELD_QUIET_MIN:
            lines.append("watchdog: stack %s (%s) quiet %d min, owner=%s; if that task is done, its owner stops the "
                         "stack and runs local-capacity.py stack-release --workspace %s" % (
                             stack.get("project", "?"), workspace, int(quiet), lease.get("owner", "no lease"),
                             shlex.quote(workspace)))
    return lines


MACHINE_ROOT = True  # main() clears it when the command runs on any root but the machine's own


def stop_refusal():
    """Why this process may not stop a real stack, or None. Only the machine's own capacity engine, on the
    machine's own state root and outside a test run, stops a stack (`LOCAL_CAPACITY_OFFLINE`, set by the
    capacity tests and inherited by every child process they start, or a --root override refuses).
    (the fix for test runs whose deferral path stopped a live session's leased stack three times)"""
    if os.environ.get("LOCAL_CAPACITY_OFFLINE"):
        return "a test run (LOCAL_CAPACITY_OFFLINE) never stops a real stack"
    if not MACHINE_ROOT:
        return "a command on a --root other than the machine's state never stops a real stack"
    return None


def stop_stack(project):
    """Do what `supabase stop` does without --no-backup: stop and prune containers and network, keep volumes.
    Refuses (GateError) under stop_refusal(): callers report it as a stack that did not stop."""
    refusal = stop_refusal()
    if refusal:
        raise GateError(refusal)
    label = "label=%s=%s" % (SUPABASE_LABEL, project)
    ids = docker_json_lines(["ps", "-q", "--filter", label]).split()
    if ids:
        docker_json_lines(["stop", *ids])
    docker_json_lines(["container", "prune", "-f", "--filter", label])
    docker_json_lines(["network", "prune", "-f", "--filter", label])


def machine_stack_leases():
    """The machine's own stack leases (the default capacity root), whatever root the caller runs with.
    {} when that file does not exist; GateError when it is unreadable (the sweep then stops nothing)."""
    root = root_path(None)
    if not (root / "stacks.json").is_file():
        return {}
    return read_stack_leases(root)


def stack_sweep(apply, exclude=None, leases=None, at_cap=False, leased_only=False):
    """Name (apply=False) or stop (apply=True) idle stacks. A stack the machine's lease file holds is
    stopped only when the caller's own `leases` carries that same lease, i.e. the caller is the machine's
    capacity engine and idle_stacks has proven the holder ended. A sweep run under any other root (a test
    fixture, a --root override) never stops a leased stack: only its holder does (stack-release).
    (the fix for a test-suite deferral that stopped a live session's leased stack, reading an empty temp root)"""
    idle, unknown = idle_stacks(observe_stacks(), exclude, leases, at_cap)
    if unknown:
        return ["idle stacks unknown (%s); nothing stopped" % unknown]
    if leased_only:
        # The reaper's every-tick pass: only a leased stack whose holder idle_stacks proved ended. An unleased stack
        # may belong to a live worker whose cwd is elsewhere, so it waits for the session-start and deferral sweeps.
        held = {canonical_workspace(ws) for ws in (leases or {})}
        idle = [row for row in idle if row[0] in held]
    if apply and idle:
        try:
            machine = machine_stack_leases()
        except (GateError, OSError) as exc:
            return ["idle stacks unknown (machine stack leases unreadable: %s); nothing stopped" % exc]
        given = {canonical_workspace(ws): lease for ws, lease in (leases or {}).items()}
    lines = []
    for workspace, project, quiet in idle:
        if apply and workspace in machine and machine[workspace] != given.get(workspace):
            lines.append("kept stack %s (%s): leased by %s in the machine lease file; only its holder stops it"
                         % (project, workspace, machine[workspace]["owner"]))
            continue
        if apply:
            try:
                stop_stack(project)
                log_stop(workspace, project, quiet)
                lines.append("stopped idle stack %s (%s): no live session, quiet %d min; data volumes kept" % (project, workspace, quiet))
            except (GateError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
                lines.append("idle stack %s (%s) did not stop: %s" % (project, workspace, exc))
        else:
            lines.append("idle stack %s (%s): no live session, quiet %d min; stop it: local-capacity.py stack-sweep --apply"
                         % (project, workspace, quiet))
    return lines


PARK = Path(__file__).resolve().with_name("session_park.py")


def reclaim_under_pressure(root, memory=False):
    """The host deferred heavy work: stop the stacks the idle sweep proves abandoned (no live session in the
    workspace, quiet STACK_IDLE_MIN, no keep marker) now, instead of at the next session start, so their
    Docker VM memory and CPU return to the waiting work. Held stacks are only named (watchdog). Under memory
    pressure also run `session_park.py auto` once (parks done/idle sessions, measures, tunes). Never raises."""
    try:
        lines = list(stack_sweep(True, leases=read_stack_leases(root)))
    except (GateError, OSError, ValueError, subprocess.SubprocessError) as exc:
        lines = ["stack sweep skipped: %s" % exc]
    if memory and PARK.exists() and not sandboxed():  # from inside one, a session's background job cannot be seen
        try:
            out = subprocess.run([sys.executable, str(PARK), "auto"], capture_output=True, text=True,
                                 timeout=120, check=False)
            lines += [line for line in out.stdout.splitlines() if line.strip()]
        except (OSError, subprocess.SubprocessError) as exc:
            lines.append("session park skipped: %s" % type(exc).__name__)
    return lines


def read_stack_leases(root):
    fd = secure_open(root / "stacks.json")
    try:
        raw = os.read(fd, 16385)
    finally:
        os.close(fd)
    if not raw:
        return {}
    try:
        leases = json.loads(raw)
        if len(raw) > 16384 or not isinstance(leases, dict):
            raise ValueError("invalid stack leases")
        for workspace, lease in leases.items():
            if (not Path(workspace).is_absolute() or not isinstance(lease, dict) or
                    set(lease) not in ({"owner", "created"}, {"owner", "created", "keep_until"}) or
                    not isinstance(lease["owner"], str) or not OWNER.fullmatch(lease["owner"]) or
                    type(lease["created"]) not in (int, float) or
                    type(lease.get("keep_until", 0)) not in (int, float)):
                raise ValueError("invalid stack lease")
        # A lease written before keys were canonical, or under two spellings, reads as one key: the newest
        # lease wins and keeps the latest keep-until marker of either.
        canonical = {}
        for workspace, lease in sorted(leases.items(), key=lambda item: item[1]["created"]):
            key = canonical_workspace(workspace)
            keep = max(lease.get("keep_until", 0), canonical.get(key, {}).get("keep_until", 0))
            canonical[key] = dict(lease, **({"keep_until": keep} if keep else {}))
        return canonical
    except (ValueError, UnicodeError, TypeError) as exc:
        raise GateError("stack leases are corrupt; inspect them") from exc


def write_stack_leases(root, leases):
    fd = secure_open(root / "stacks.json")
    try:
        data = (json.dumps(leases, sort_keys=True) + "\n").encode()
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, data)
        os.ftruncate(fd, len(data))
        os.fsync(fd)
    finally:
        os.close(fd)


def stacks_in_use(leases, running):
    """Running stacks plus leases still inside their start grace, keyed by workspace."""
    fresh = time.time() - STACK_START_GRACE_MIN * 60
    use = {workspace: "%s running" % stack["project"] for workspace, stack in running.items()}
    for workspace, lease in leases.items():
        if workspace not in use and lease["created"] >= fresh:
            use[workspace] = "leased by %s, starting" % lease["owner"]
    return use


def handoff_stacks(root, owner, workspace, now=None):
    """Stop this owner's OTHER leased Supabase stacks that carry no future keep marker, before it starts
    `workspace`, keeping data volumes. Returns lines."""
    now = time.time() if now is None else now
    running = {canonical_workspace(ws): stack for ws, stack in observe_stacks().items()}
    lines = []
    with locked(root):
        leases = read_stack_leases(root)
        for ws, lease in sorted(leases.items()):
            if ws == workspace or lease.get("owner") != owner or lease.get("keep_until", 0) > now:
                continue
            stack = running.get(ws)
            if stack and not stack.get("supabase"):
                continue  # a compose stack without the Supabase label is reported, never stopped
            if stack:
                stop_stack(stack["project"])
            leases.pop(ws)
            lines.append("handed off: stopped stack %s before starting %s; data volumes kept" % (ws, workspace))
        write_stack_leases(root, leases)
    return lines


def stack_acquire(root, owner, workspace, keep_hours=None, keep_previous=False):
    if not OWNER.fullmatch(owner):
        raise GateError("owner must be 1-80 safe label characters")
    if not Path(workspace).is_absolute() or ".." in Path(workspace).parts:
        raise GateError("--workspace must be an absolute path without '..'")
    workspace = canonical_workspace(workspace)
    secure_root(root)
    swept = [] if keep_previous else handoff_stacks(root, owner, workspace)
    swept += stack_sweep(True, exclude=workspace, leases=read_stack_leases(root))
    running = observe_stacks()
    if workspace not in running:
        leases = read_stack_leases(root)
        others = {ws: text for ws, text in stacks_in_use(leases, running).items() if ws != workspace}
        if len(others) >= stack_ceiling(running, others)[0]:
            swept += stack_sweep(True, exclude=workspace, leases=leases, at_cap=True)
            running = observe_stacks()
        stack_memory_guard()
    with locked(root):
        running = observe_stacks()
        leases = read_stack_leases(root)
        if workspace not in running:
            others = {ws: text for ws, text in stacks_in_use(leases, running).items() if ws != workspace}
            ceiling = stack_ceiling(running, others)[0]
            if len(others) >= ceiling:
                why = ""
                if load_counts_io() and not (stack_usage(running) or {}).get("stacks"):
                    import machine_allocator  # a count nothing measured: the Mac goes past it one start at a time
                    why = machine_allocator.next_start_reason(any(ws not in running for ws in others), memory_now())
                if why is not None:
                    raise Busy("stack start deferred: %d of %d local dev stacks in use: %s; %sstop one you own, or retry "
                               "when one stops" % (len(others), ceiling, "; ".join(
                                   "%s (%s)" % item for item in sorted(others.items())), why and why + "; "))
        leases = {ws: lease for ws, lease in leases.items() if ws in stacks_in_use(leases, running)}
        before = leases.get(workspace) or {}
        leases[workspace] = {"owner": owner, "created": time.time()}
        if before.get("owner") == owner and before.get("keep_until", 0) > time.time():
            leases[workspace]["keep_until"] = before["keep_until"]  # a project's own start script may acquire again
        if keep_hours is not None:
            if not math.isfinite(keep_hours) or not 0 < keep_hours <= STACK_KEEP_MAX_HOURS:
                raise GateError("--keep-hours must be above 0 and at most %d" % STACK_KEEP_MAX_HOURS)
            leases[workspace]["keep_until"] = time.time() + keep_hours * 3600
        write_stack_leases(root, leases)
    return swept


def stack_start(root, owner, workspace, hours, keep_previous, command):
    """Take the stack lease with its keep marker, then run the project's start command in the workspace: a test stack
    is never up without its marker. A start that fails and leaves no stack gives a new lease back. Returns its exit code."""
    command = command[1:] if command[:1] == ["--"] else command
    if not command:
        raise GateError("stack-start needs the start command after --")
    if not Path(workspace).is_dir():
        raise GateError("--workspace must be an existing directory")
    workspace = canonical_workspace(workspace)
    secure_root(root)
    held = workspace in read_stack_leases(root)
    for line in stack_acquire(root, owner, workspace, hours, keep_previous):
        print(line)
    print("stack lease held for %s, kept for %g hours" % (workspace, hours), flush=True)
    try:
        code = subprocess.run(command, cwd=workspace, check=False).returncode
    except OSError as exc:
        print("stack start command did not run: %s" % exc.strerror, file=sys.stderr)
        code = 127
    if code and not held and workspace not in observe_stacks():
        stack_release(root, workspace)
        print("stack did not start; lease released", file=sys.stderr)
    return code


def stack_keep(root, workspace, hours):
    """Mark a leased stack as handed to Simon: the idle sweep leaves it alone until `hours` from now."""
    if not math.isfinite(hours) or not 0 < hours <= STACK_KEEP_MAX_HOURS:
        raise GateError("--hours must be above 0 and at most %d" % STACK_KEEP_MAX_HOURS)
    workspace = canonical_workspace(workspace)
    with locked(root):
        leases = read_stack_leases(root)
        if workspace not in leases:
            raise GateError("no stack lease for %s; run stack-acquire first" % workspace)
        leases[workspace]["keep_until"] = time.time() + hours * 3600
        write_stack_leases(root, leases)


def stack_stop_owned(root, workspace, owner):
    """The owner's stop, run on its behalf once it is parked or ended (bin/session-reaper.py): refuse unless `owner`
    holds the workspace's lease with no future keep marker, stop the running stack (data volumes kept, as
    stop_stack), then drop the lease. Returns the line to log. (the fix for a preview stack quiet 95 h whose idle
    owner was kept because it held the stack, while the stack was kept because its owner lived, 2026-12-21)"""
    workspace = canonical_workspace(workspace)
    lease = read_stack_leases(root).get(workspace)
    if not lease or lease.get("owner") != owner:
        raise GateError("%s is not the stack lease owner of %s; nothing stopped" % (owner, workspace))
    if lease.get("keep_until", 0) > time.time():
        raise GateError("stack in %s is kept until %s; nothing stopped" % (workspace, int(lease["keep_until"])))
    stack = observe_stacks().get(workspace)
    if stack:
        stop_stack(stack["project"])
    stack_release(root, workspace)
    return ("stopped stack %s (%s) and released its lease" % (stack["project"], workspace) if stack
            else "no running stack in %s; released its lease" % workspace)


def stack_release(root, workspace):
    with locked(root):
        leases = read_stack_leases(root)
        leases.pop(canonical_workspace(workspace), None)
        write_stack_leases(root, leases)


def telemetry(root, **fields):
    secure_root(root)
    path = root / "telemetry.jsonl"
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise GateError("capacity telemetry cannot be opened") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or path.is_symlink():
            raise GateError("capacity telemetry file is unsafe")
        os.fchmod(fd, 0o600)
        os.write(fd, (json.dumps(dict(time=time.time(), **fields), sort_keys=True) + "\n").encode())
    finally:
        os.close(fd)


def bridge_paths(root):
    secure_root(root)
    path = root / "bridge.json"
    paths = []
    if path.exists():
        if path.is_symlink():
            raise GateError("capacity bridge config is a symlink; inspect it")
        try:
            config = json.loads(path.read_text())
            if not isinstance(config, dict) or set(config) != {"lockPaths"} or not isinstance(config["lockPaths"], list):
                raise ValueError("invalid bridge config")
            paths.extend(config["lockPaths"])
        except (OSError, ValueError, UnicodeError) as exc:
            raise GateError("capacity bridge config is invalid; inspect it") from exc
    if os.environ.get("LOCAL_CAPACITY_LEGACY_LOCK"):
        paths.append(os.environ["LOCAL_CAPACITY_LEGACY_LOCK"])
    for item in paths:
        if not isinstance(item, str) or not Path(item).is_absolute() or ".." in Path(item).parts:
            raise GateError("legacy lock paths must be absolute and contain no '..'")
    return sorted(set(paths))


def other_owner_holds_first_slot(root, owner):
    """True when a different owner's run holds the first heavy lease, so a held legacy lock is theirs."""
    with locked(root):
        lease = read_state(root)
        return bool(lease and lease["owner"] != owner)


def own_live_lease(root, owner):
    """The live lease this owner already holds in any heavy slot, else None."""
    with locked(root):
        for name in SLOTS:
            lease = read_state(root, slot=name)
            if lease and lease["owner"] == owner:
                pids, alive = liveness(root, lease)
                if same_start(lease["pid"], lease["pid_start"]) if pids else alive is not False:
                    return lease
    return None


def own_lease_text(root, lease, hint=""):
    """The one wording for an owner meeting its own lease (heavy slot or the legacy lock it holds)."""
    return ("heavy slot busy: %s; one owner holds at most one lease. This is your own owner's lease, "
            "not machine load: a long-lived server or watcher must not hold it (a dev stack takes "
            "stack-acquire), and a step of the holding run goes through `stage`%s"
            % (holder_text(root, lease), "; " + hint if hint else ""))


def waiting_holder_text(root, slot, lease):
    """holder_text plus, for an orphan nothing can auto-release yet, the exact inspected release, so a
    waiting `run` names its way out instead of queueing behind its own killed runner."""
    hint = orphan_release_hint(root, slot, lease)
    return holder_text(root, lease) + ("; " + hint if hint else "")


LSOF_SECONDS = 5  # a busy Mac can take longer: the line then says so instead of blaming a hidden process


def flock_with_grace(fd):
    """Take a legacy flock, polling briefly: another waiter holds it only while checking state."""
    deadline = time.monotonic() + LEGACY_LOCK_GRACE_SECONDS
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def legacy_holder_text(path):
    """Name the live processes holding a legacy lock (PID and command name only, never arguments)."""
    holders, unnamed = [], "a process lsof cannot see"
    try:
        result = subprocess.run([shutil.which("lsof") or "/usr/sbin/lsof", "-t", "--", path], capture_output=True, text=True,
                                timeout=LSOF_SECONDS, check=False)
        for pid in sorted({int(item) for item in result.stdout.split() if item.isdigit()} - {os.getpid()}):
            name = capacity_probe(["/bin/ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True,
                                  timeout=3, check=False).stdout.strip()
            holders.append("pid %d (%s)" % (pid, os.path.basename(name) or "exited"))
    except subprocess.TimeoutExpired:
        unnamed = "a process not named yet (lsof gave no answer within %d s)" % LSOF_SECONDS
    except (OSError, ValueError):
        pass
    who = ", ".join(holders) or unnamed
    return ("legacy native lock %s is held for over %ss by %s, outside the heavy slots; a native build or a "
            "supervisor of an older engine is running. Waiting for it to exit; never signal it. Inspect: lsof %s"
            % (path, LEGACY_LOCK_GRACE_SECONDS, who, path))


@contextmanager
def legacy_bridge(root, owner=None):
    """Hold every bridged lock; yield (fds, skipped).

    Only an owner, while another owner's run holds the first heavy lease, may pass a held
    lock. `skipped` then tells acquire to use a slot other than the first.
    """
    fds = []
    skipped = False
    try:
        for name in bridge_paths(root):
            flags = os.O_RDONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(name, flags, 0o600)
                fds.append(fd)
                if not stat.S_ISREG(os.fstat(fd).st_mode) or Path(name).is_symlink():
                    raise GateError("legacy lock is not a regular file: %s" % name)
                flock_with_grace(fd)
            except BlockingIOError as exc:
                if owner is not None and other_owner_holds_first_slot(root, owner):
                    fds.remove(fd)
                    os.close(fd)
                    skipped = True
                    continue
                own = own_live_lease(root, owner) if owner is not None else None
                raise Busy(own_lease_text(root, own) if own else legacy_holder_text(name)).waiting('own' if own else 'slot') from exc
            except OSError as exc:
                raise GateError("legacy native lock cannot be checked: %s" % exc) from exc
        yield tuple(fds), skipped
    finally:
        for fd in reversed(fds):
            # Inherited children keep the same flock after supervisor exit.
            os.close(fd)


def holder_text(root, lease):
    pids, alive = liveness(root, lease)
    if pids:
        condition = "live" if same_start(lease["pid"], lease["pid_start"]) else "orphan / PID reused; inspect processes and simulator"
    else:
        condition = {True: "live (it holds its lock from another PID namespace)",
                     False: "ended (another PID namespace; its lock is free)",
                     None: "kept (its PID namespace may not be this one and nothing proves it ended)"}[alive]
    sim = " simulator=" + lease["simulator"] if lease["simulator"] else ""
    child = lease["child"]
    if child is None:
        command = ""
    elif "state" in child:
        command = " command=launch unresolved"
    else:
        running = group_alive(child["pgid"]) if pids else alive is not False
        command = " command_group=%s (%s)" % (child["pgid"], "running" if running else "exited")
    return "holder=%s pid=%s %s%s%s" % (lease["owner"], lease["pid"], condition, sim, command)


def deferral_text(reason, priority, is_priority, child_pending, allowance_holder, requested_owner=None,
                  ownership_unknown=False):
    """The real blocker plus the next action, so a waiting session knows why and what happens next."""
    if not is_priority:
        if priority and ownership_unknown:
            return ("heavy work deferred: %s; this checkout's priority ownership is unknown (the ownership probe "
                    "failed), so it waits as ordinary work and rechecks on every retry" % reason)
        if priority and requested_owner == priority["owner"] and priority["workspaces"]:
            workspaces = priority["workspaces"]
            try:
                here = checkout_path(Path.cwd())
            except (GateError, OSError):
                here = os.getcwd()
            command = "local-capacity.py prioritize --owner " + shlex.quote(requested_owner)
            command += "".join(" --workspace " + shlex.quote(ws) for ws in dict.fromkeys([*workspaces, here]))
            return ("heavy work deferred: %s; this checkout is outside the prioritized workspaces %s; "
                    "Simon's priority covers it after: %s" % (reason, workspaces, command))
        nxt = ("only the priority session (%s) may pass CPU contention; this owner waits for the "
               "host to recover" % priority_text(priority) if priority else
               "no session is prioritised; waits for the host to recover. Only Simon's own message may name a "
               "priority (prioritize)")
        return "heavy work deferred: %s; %s" % (reason, nxt)
    if not child_pending:
        return ("heavy work deferred: %s; the priority allowance needs a supervised foreground run; use "
                "local-capacity.py run (or native-slot.sh run) instead of acquire" % reason)
    if allowance_holder is None:  # nothing holds the allowance: name the line the priority run itself hit
        return ("heavy work deferred: %s; the priority allowance is free but this line still holds; this waits "
                "for it to clear" % reason)
    return ("heavy work deferred: %s; the one machine-wide priority allowance is held by %s; this waits for it to "
            "finish" % (reason, allowance_holder))


def acquire(root, owner, pid, simulator, child_pending=False, allow_bridge=False, second_slot_only=False,
            compute_only=False, admission=None, sample=None):
    """Admit one heavy lease; a displaced priority owner reads its replacement on every attempt."""
    warning = copied_owner_warning(root, owner)
    if warning:
        print("capacity warning: " + warning, file=sys.stderr)
    try:
        token = _acquire(root, owner, pid, simulator, child_pending, allow_bridge, second_slot_only,
                         compute_only, admission, sample)
    except Busy as exc:
        notice = displaced_priority_notice(root, owner)
        if notice:
            longer = type(exc)("%s; %s" % (exc, notice))
            longer.kind, longer.first = exc.kind, exc.first
            longer.wait_kind = exc.wait_kind
            raise longer from exc
        raise
    notice = displaced_priority_notice(root, owner)
    if notice:
        print("capacity notice: " + notice, file=sys.stderr)
    return token


def copied_owner_warning(root, owner):
    """Warn, never refuse: --owner names a label registered to another checkout (a live priority grant or a
    simulator claim) while this command runs outside it, the shape of an id copied from a message. '' when
    nothing matches or any probe fails (the fix for a ship agent that ran under another agent's owner id and
    blocked that agent's priority work twice)."""
    try:
        registered = []
        with locked(root):
            priority = read_priority(root)
            if priority and priority["owner"] == owner and priority["workspaces"]:
                registered.extend(priority["workspaces"])
            registered.extend(record["workspace"] for record in read_claim_records(root).values()
                              if isinstance(record, dict) and record["owner"] == owner)
        registered = list(dict.fromkeys(registered))
        if not registered:
            return ""
        here = checkout_path(Path.cwd())
        if here in registered or session_owns_workspace(here, registered):
            return ""
        return ("--owner %s is registered to %s, not this checkout %s; pass your own agent id as --owner, "
                "never an id copied from a message or brief" % (owner, ", ".join(registered), here))
    except Exception:  # noqa: BLE001 - a warning never blocks admission
        return ""


def displaced_priority_notice(root, owner):
    """replaced_notice for a caller the live grant does not cover; '' on any lock or probe failure."""
    try:
        with locked(root):
            if read_replaced(root) is None:
                return ""
            if priority_scope(read_priority(root), owner) is True:
                return ""
            return replaced_notice(root, owner)
    except GateError:
        return ""


def _acquire(root, owner, pid, simulator, child_pending=False, allow_bridge=False, second_slot_only=False,
             compute_only=False, admission=None, sample=None):
    if not OWNER.fullmatch(owner):
        raise GateError("owner must be 1-80 safe label characters")
    if pid <= 0:
        raise GateError("pid must be positive")
    if simulator is not None and not UDID.fullmatch(simulator):
        raise GateError("simulator must be a UDID")
    if simulator is not None:
        require_simulator_host()
    if bridge_paths(root) and not allow_bridge:
        raise GateError("legacy lock bridge is active; use foreground run so its lock remains held")
    # Sample once before locking: iostat waits one interval. Unknown probes fail closed. A runner samples
    # before taking any legacy lock, so a refused waiter never holds that lock through the probe.
    sample = sample_host() if sample is None else sample
    _, reason = host_reading(sample=sample, simulator=bool(simulator))
    memory = memory_now() if simulator or load_counts_io() else {}
    reap_dead_leases(root)
    with locked(root):
        if not compute_only and (legacy_slot_dir() / "slot.d").exists():
            raise Busy("legacy native slot exists; inspect its holder before migration")
        priority = read_priority(root)
        scope = priority_scope(priority, owner)
        is_priority = scope is True
        requested_owner = owner  # an explicit --owner always names its own lease, priority worker or not
        states = [read_state(root, slot=name) for name in SLOTS]
        held = [lease for lease in states if lease]
        allowance_held = allowance_token(root) if reason else None
        priority_reason = (host_reading(priority_allowance=True, sample=sample, simulator=bool(simulator))[1]
                           if reason and is_priority and child_pending and not allowance_held else None)
        priority_allowance = bool(reason and is_priority and child_pending and not allowance_held
                                  and priority_reason is None)
        if reason and not priority_allowance:
            holder_desc = None
            if allowance_held is not None:
                _, holder = find_lease(root, lambda item: secrets.compare_digest(item["token"], allowance_held))
                holder_desc = holder_text(root, holder) if holder else "an ended run"
            raise Busy(deferral_text(priority_reason or reason, priority, is_priority, child_pending,
                                     holder_desc, requested_owner, ownership_unknown=scope is None)).waiting('host')
        if admission is not None:
            admission.update(owner=owner, priority_allowance=priority_allowance,
                             priority_binding=priority_binding(priority) if is_priority else None)
        mine_slot, mine = next(((name, lease) for name, lease in zip(SLOTS, states)
                                if lease and lease["owner"] == owner), (None, None))
        if mine:
            raise Busy(own_lease_text(root, mine, orphan_release_hint(root, mine_slot, mine))).waiting('own')
        why = (machine_reason(memory, unread_holds=bool(simulator)) if simulator or load_counts_io()
               else None)  # a Mac: every heavy step
        if why:
            raise cap_busy("simulator-memory" if simulator else "machine-memory", "%s deferred: %s; it starts once that "
                           "has passed" % ("simulator" if simulator else "heavy step", why)).waiting('host')
        if not is_priority:
            why = simulator_waits(sample[1], sample[2], [holder_text(root, lease) for lease in held if not lease["simulator"]]) if simulator else None
            if why:
                raise Busy("simulator deferred: %s. Test pages in the phone-size browser meanwhile; `native_reach.py` says "
                           "whether this change needs a simulator at all" % why).waiting(
                               'slot' if any(not lease["simulator"] for lease in held) else 'host')
            walk = next(((name, lease) for name, lease in zip(SLOTS, states) if lease and lease["simulator"]), None)
            if walk and not simulator:
                raise Busy("heavy step deferred: a simulator run has this machine to itself (%s); place this step on another "
                           "machine or wait for its end" % waiting_holder_text(root, *walk)).waiting('slot')
        if second_slot_only and not states[0]:
            raise Busy("the run holding the legacy native lock finished while this one waited; retry once")
        legacy_lanes = len(bridge_paths(root)) + int((legacy_slot_dir() / "slot.d").exists())
        if compute_only and legacy_lanes > 1:
            raise Busy("compute sharing deferred: multiple legacy lanes have ambiguous occupancy; reconcile their owners")
        reserve_native = compute_only and legacy_lanes == 1
        free = [name for name, lease in zip(SLOTS, states)
                if not lease and not ((second_slot_only or reserve_native) and name == LEASE_SLOT)]
        cap, cap_why = heavy_cap(sample[2], memory, held, root)
        running = "; ".join(waiting_holder_text(root, name, lease) for name, lease in zip(SLOTS, states) if lease)
        if len(held) >= cap < HEAVY_SLOTS:
            raise cap_busy("heavy-cap", "%d of %d heavy steps run on this machine (%s): %s; keep editing or wait for one "
                           "to finish" % (len(held), cap, cap_why, running), running).waiting('slot')
        if not free:
            raise cap_busy("heavy-cap", "%s: %s; keep editing or inspect and release an exact token" %
                           ("compute slots busy (one native lane reserved)" if reserve_native else
                            "all %d heavy slots busy" % HEAVY_SLOTS, running), running).waiting('slot')
        if (priority and not is_priority and not any(item["owner"] == priority["owner"] for item in held)
                and min(len(free), cap - len(held)) <= 1 < cap):  # one place alone is never kept empty
            raise Busy("last heavy slot reserved: priority owner is %s" % priority_text(priority))
        slot = free[0]
        start = pid_start(pid)
        if not start:
            raise GateError("owner PID is not running or cannot be identified")
        other_sims = {lease["simulator"] for lease in held if lease["simulator"]}
        observed = observe_booted()
        if simulator:
            target = simulator.upper()
            if target in other_sims:
                raise Busy("simulator %s is in use by another heavy lease" % target)
            enforce_simulator_cap(root, held, observed, target)
            claims = read_claims(root)
            legacy = legacy_claims()
            if target in legacy:
                raise Busy("simulator %s has an unverified legacy claim by %s" % (target, legacy[target]))
            if target in claims and claims[target] not in (owner, requested_owner):
                raise Busy("simulator %s is claimed by %s" % (target, claims[target]))
        booted = [udid for udid in observed if udid not in other_sims]
        if booted and not simulator:
            print("note: booted simulator %s has no lease; it holds back only another simulator" % ",".join(booted),
                  file=sys.stderr)
        elif booted:
            hints = ["%s: %s" % (udid, hint) for udid, hint in ((udid, reclaim_hint(root, held, udid)) for udid in booted) if hint]
            raise Busy("heavy slot unavailable: booted simulators %s; inspect their owner and shut them down before acquiring%s"
                       % (",".join(booted), "".join("; " + hint for hint in hints)))
        lease = {"owner": owner, "pid": pid, "pid_start": start,
                 "simulator": simulator.upper() if simulator else None,
                 "token": secrets.token_hex(32), "created": time.time(),
                 "child": {"state": "pending"} if child_pending else None, "stages": []}
        sweep_holds(root, states)
        write_hold(root, lease["token"], held=child_pending)  # a supervised run stays; a bare acquire does not
        write_state(root, lease, slot)
        if priority_allowance:
            write_state(root, {"token": lease["token"]}, ALLOWANCE_SLOT)
        return lease["token"]


def drop_hold(root, token):
    for path in (hold_path(root, token), rank_path(root, token)):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def sweep_holds(root, states):
    """Remove the hold and rank files no lease names (an older engine released them). Call under `locked`."""
    named = {path(root, lease["token"]).name for lease in states if lease for path in (hold_path, rank_path)}
    for path in (*Path(root).glob(HOLD_PREFIX + "*"), *Path(root).glob(RANK_PREFIX + "*")):
        if path.name not in named:
            path.unlink()


def require_ended(root, lease, pgid, what, inspected=False):
    """Refuse a release while a recorded group may run. Where its pids may not be ours and no lock proves either way,
    anything seen alive here still refuses, and otherwise only the inspected release passes."""
    pids, alive = liveness(root, lease)
    if pids:
        running = group_alive(pgid)
    elif alive is None:
        running = group_alive(pgid) or same_start(lease["pid"], lease["pid_start"])
    else:
        running = alive
    if running:
        raise Busy("recorded %s group %s is still running; inspect it before releasing" % (what, pgid))
    if not pids and alive is None and not inspected:
        raise Busy("recorded %s group %s cannot be seen from this PID namespace and nothing proves it ended; inspect "
                   "it, then use release --orphan-inspected" % (what, pgid))


def release(root, token, orphan_inspected=False):
    if not TOKEN.fullmatch(token):
        raise GateError("invalid release token")
    with locked(root):
        slot, lease = find_lease(root, lambda item: secrets.compare_digest(item["token"], token))
        if not lease:
            raise GateError("release token does not match the current lease")
        child = lease["child"]
        if child is not None:
            if "state" in child:
                if not orphan_inspected:
                    raise Busy("command launch is unresolved; inspect its owner, then use release --orphan-inspected after the owner exits")
                alive = liveness(root, lease)[1]
                if alive or (alive is None and same_start(lease["pid"], lease["pid_start"])):
                    raise Busy("pending command owner is still live; wait for it to exit before inspected release")
            else:
                require_ended(root, lease, child["pgid"], "command", orphan_inspected)
        for stage in lease["stages"]:
            require_ended(root, lease, stage["pgid"], "stage", orphan_inspected)
        # Only this lease's own simulator or one its owner claimed can hold its release; another session's
        # booted simulator is that session's to shut down.
        other_sims = {item["simulator"] for item in (read_state(root, slot=name) for name in SLOTS if name != slot)
                      if item and item["simulator"]}
        booted = [udid for udid in observe_booted() if udid not in other_sims]
        if lease["simulator"] in booted:
            raise Busy("owned simulator %s is still booted; shut it down, then release this token" % lease["simulator"])
        claimed = [udid for udid in booted if read_claims(root).get(udid) == lease["owner"]]
        if claimed:
            raise Busy("simulators %s claimed by this owner are still booted; shut them down, then release this token"
                       % ",".join(claimed))
        # A completed simulator lease owns the matching shut-down claim too. Keep every other
        # device and any replaced claim owner; a failed safety check above keeps both resources.
        claims = read_claims(root)
        simulator = lease["simulator"]
        if simulator and claims.get(simulator) == lease["owner"]:
            del claims[simulator]
            write_claims(root, claims)
        write_state(root, None, slot)
        drop_hold(root, token)
        allowance_token(root)  # clears only a receipt whose retained lease is now gone


def require_groups_stopped(root, token):
    with locked(root):
        _, lease = find_lease(root, lambda item: secrets.compare_digest(item["token"], token))
        if not lease:
            raise GateError("command lease changed before simulator cleanup")
        child = lease["child"]
        if child is None or "state" in child:
            raise GateError("command launch is unresolved; simulator cleanup needs inspection")
        if group_running(root, lease, child["pgid"]):
            raise Busy("command group %s still runs; simulator cleanup deferred" % child["pgid"])
        for stage in lease["stages"]:
            if group_running(root, lease, stage["pgid"]):
                raise Busy("stage group %s still runs; simulator cleanup deferred" % stage["pgid"])


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


GROUP_EXIT_SECONDS = 2  # a busy kernel still lists a group for a moment after its last process ended


def group_left_running(pgid):
    """True when a finished command left something running. Without the wait, one ended build in 48 on a busy Mac was
    reported as busy (75) and kept its slot (23 Dec 2026)."""
    deadline = time.monotonic() + GROUP_EXIT_SECONDS
    while group_alive(pgid):
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.05)
    return False


def owner_gone(root, lease):
    """Why the lease owner is provably gone ('not running', 'PID reused' or, from another PID namespace, a free lock),
    else None (live or unknown)."""
    pids, alive = liveness(root, lease)
    if not pids:
        return "owner ended, its lock is free (taken in another PID namespace)" if alive is False else None
    try:
        os.kill(lease["pid"], 0)
    except ProcessLookupError:
        return "owner pid %d not running" % lease["pid"]
    except PermissionError:
        pass
    except OSError:
        return None
    # None: exited between probes or ps failed, unknown until the next check
    return "owner pid %d reused" % lease["pid"] if same_start(lease["pid"], lease["pid_start"]) is False else None


def provably_dead(lease, booted, root):
    """The auto-release reason for a lease nothing can still use, else None.

    Every condition must be proven: owner not running or PID reused, a recorded command group plus
    every stage group with no process left (from another PID namespace one free lock proves all three, liveness), and no simulator still in use. A pending launch needs no group: its command waits on
    the runner's pipe for the grant, so with the runner gone it never ran. A simulator lease is dead
    only when `booted` (one simctl reading) proves its device and every device its owner claimed are
    not booted: the same proof `release --orphan-inspected` demands, so a runner killed mid-queue no
    longer blocks its owner's next run. A live priority session's dead lease is released too: nothing
    can still use it and keeping it only blocks that session. An acquire-only lease (no recorded
    group), a booted or unread simulator or any failed probe keeps the lease for the manual
    `release --orphan-inspected` or `reclaim-sim` path, which the waiting line names.
    """
    child = lease["child"]
    pending = child == {"state": "pending"}
    if not pending and (not isinstance(child, dict) or "pgid" not in child):
        return None
    if lease["simulator"] and (booted is None or lease["simulator"] in booted["devices"]
                               or lease["owner"] in booted["claimed_by"]):
        return None
    try:
        if any(group_running(root, lease, pgid) for pgid in recorded_groups(lease)):
            return None
    except OSError:
        return None
    reason = owner_gone(root, lease)
    if reason is None:
        return None
    ran = "its command never started" if pending else "command group %s exited" % child["pgid"]
    if lease["simulator"]:
        return "%s; %s; simulator %s shut down" % (reason, ran, lease["simulator"])
    return "%s; %s; no simulator" % (reason, ran)


def booted_reading(root, snapshot):
    """One simctl reading for simulator leases in `snapshot`, else None (none held or the probe failed)."""
    if not any(lease and lease["simulator"] for _, lease in snapshot):
        return None
    try:
        devices = set(observe_booted())
        with locked(root):
            claims = read_claims(root)
    except GateError:
        return None
    return {"devices": devices, "claimed_by": {owner for udid, owner in claims.items() if udid in devices}}


def reap_dead_leases(root):
    """Release provably dead heavy leases. Probes run outside the state lock; the write rechecks the
    exact lease under it, and a dead owner cannot record new groups, so the verdict still holds."""
    try:
        with locked(root):
            snapshot = [(name, read_state(root, slot=name)) for name in SLOTS]
    except GateError:
        return []  # lock contention or unreadable state: never a release; the caller reports it
    booted = booted_reading(root, snapshot)
    verdicts = [(name, lease, provably_dead(lease, booted, root)) for name, lease in snapshot if lease]
    lines = []
    for name, lease, reason in verdicts:
        if reason is None:
            continue
        try:
            with locked(root):
                if read_state(root, slot=name) != lease:
                    continue
                write_state(root, None, name)
                drop_hold(root, lease["token"])
                allowance_token(root)  # clears only a receipt whose retained lease is now gone
        except GateError:
            continue
        number = SLOTS.index(name) + 1
        line = "auto-released heavy slot %d of %d: holder=%s (%s)" % (number, HEAVY_SLOTS, lease["owner"], reason)
        print(line, file=sys.stderr)
        lines.append(line)
        try:
            telemetry(root, event="auto-release", owner=lease["owner"], slot=number, pid=lease["pid"],
                      pgid=lease["child"].get("pgid"), reason=reason)
        except GateError:
            print("capacity telemetry could not be written", file=sys.stderr)
    return lines


def record_child(root, token, pid, start):
    if not start:
        raise GateError("launched command identity could not be recorded")

    def recorded():
        with locked(root):
            slot, lease = find_lease(root, lambda item: secrets.compare_digest(item["token"], token))
            if not lease or lease["child"] != {"state": "pending"}:
                raise GateError("command lease changed before its child could be recorded")
            lease["child"] = {"pid": pid, "pgid": pid, "pid_start": start}
            write_state(root, lease, slot)

    retry_state_lock(recorded, time.monotonic() + CLEANUP_WAIT_SECONDS)  # a busy lock never loses a granted start


def asked_again(read):
    """`read`, up to PROBE_TRIES times: one lost or slow `ps` must not leave a step running with nobody over it."""
    for left in range(PROBE_TRIES - 1, -1, -1):
        try:
            return read()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            if not left:
                raise
            time.sleep(0.2)


class OwnedGroup:
    """An unreaped child anchors signals to its original private process group."""

    def __init__(self, child, start):
        self.child, self.start, self.paused = child, start, False

    def group_running(self):
        """An unreaped leader pins its PGID, but a zombie alone cannot receive a signal on Darwin."""
        def read():
            result = capacity_probe(["/bin/ps", "-axo", "pgid=,stat="], capture_output=True,
                                    text=True, timeout=3, check=False)
            if result.returncode:
                raise ValueError("process group probe failed")
            rows = [line.split() for line in result.stdout.splitlines() if line.strip()]
            return any(int(group) == self.child.pid and not state.startswith("Z") for group, state in rows)

        try:
            return asked_again(read)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise GateError("owned process group state is unknown; retain its lease") from exc

    def child_identity(self):
        """ps retains parent/group/start metadata for an unreaped zombie on macOS Python 3.9 too."""
        def read():
            result = capacity_probe(["/bin/ps", "-p", str(self.child.pid), "-o", "pid=,ppid=,pgid=,lstart=,stat="],
                                    capture_output=True, text=True, timeout=3, check=False)
            fields = result.stdout.split()
            if result.returncode or len(fields) != 9:
                raise ValueError("child identity unavailable")
            return (int(fields[0]), int(fields[1]), int(fields[2]), fields[3:8], fields[8])

        try:
            return asked_again(read)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise GateError("cooperative child identity is unknown; retain its lease") from exc

    def signal(self, sig, identity=None):
        if self.child.returncode is not None:
            return False
        pid, parent, group, start, state = identity or self.child_identity()
        if (pid != self.child.pid or parent != os.getpid() or group != self.child.pid
                or start != self.start.split()[-5:]):
            raise GateError("owned child PID/parent/start/group changed; retain its lease")
        try:
            os.killpg(self.child.pid, sig)
        except ProcessLookupError:
            return False
        except PermissionError as exc:
            if not self.group_running():  # Darwin can report EPERM for a zombie-only group, and `state` may be
                return False  # older than that: the step finished while its stop waited, and reports its own end
            raise GateError("owned process group signal refused; retain its lease") from exc
        return True

    def terminate(self, grace=2):
        if self.child.returncode is not None:
            return  # A reaped PID no longer anchors its old process group.
        if getattr(self.child, "_capacity_teardown_started", False) is True:
            raise GateError("owned teardown already failed; retain its lease without another signal")
        self.child._capacity_teardown_started = True
        if self.signal(signal.SIGTERM) and self.paused:
            self.signal(signal.SIGCONT)
            self.paused = False
        for sig, wait in ((signal.SIGKILL, grace), (None, 2)):
            deadline = time.monotonic() + wait
            while self.group_running() and time.monotonic() < deadline:
                time.sleep(0.05)
            if not self.group_running():
                break
            if sig is None:
                raise GateError("owned group did not stop; retain its lease")
            self.signal(sig)
        # Reap only after all live descendants are gone; the leader pins PGID until here.
        try:
            self.child.wait(timeout=2)
        except subprocess.TimeoutExpired as exc:
            raise GateError("owned child did not exit; retain its lease") from exc


def terminate_group(child):
    if child.returncode is not None:
        return
    for _ in range(PROBE_TRIES):
        start = pid_start(child.pid)
        if start:
            break
    else:
        raise GateError("owned child identity is unknown; retain its lease")
    OwnedGroup(child, start).terminate()


HEAVY_NICE = 10  # leased heavy commands run below interactive work (the Orchestrator, Simon's apps): nice(1)


SCOPE_PROBE = None  # tests: True/False instead of probing systemd-run --user


def user_scope_works():
    """True when `systemd-run --user --scope` can start a transient scope here (Linux, a user manager with the
    memory controller delegated: cgroup v2). Probed once per run; any failure means run without a scope."""
    if SCOPE_PROBE is not None:
        return SCOPE_PROBE
    if not sys.platform.startswith("linux") or not shutil.which("systemd-run"):
        return False
    try:
        return subprocess.run(["systemd-run", "--user", "--scope", "-q", "-p", "MemoryMax=infinity", "--", "true"],
                              capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def memory_scope(command, ram_gib=None, cap=None):
    """On Linux, run a leased heavy command inside its own cgroup v2 scope with MemoryHigh/MemoryMax/MemorySwapMax
    from machine_allocator.job_memory_limits, so a runaway job is throttled and then OOM-killed alone instead of
    taking the box (2026-12-11: three suites on asus, 7 GiB, OOM-killed npm ci). systemd-run --scope runs the
    command synchronously in the caller's process (https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html),
    so its pid and process group stay the lease's. macOS and a Linux without a user manager run it unchanged."""
    if not user_scope_works():
        return command
    import machine_allocator
    if ram_gib is None:
        info = host_platform._meminfo() if Path("/proc/meminfo").exists() else {}
        ram_gib = host_platform._gib(info.get("MemTotal")) or 0
    if cap is None:
        cap = heavy_cap(os.cpu_count() or 1, {}, [])[0]
    limits = machine_allocator.job_memory_limits(ram_gib, cap)
    props = []
    for key in ("MemoryHigh", "MemoryMax", "MemorySwapMax"):
        props += ["-p", "%s=%dM" % (key, int(limits[key] * 1024))]
    return ["systemd-run", "--user", "--scope", "-q", "--collect", *props, "--", *command]


def launch_granted(command, read_fd, legacy_fds=(), env=None):
    """Start the granted command at nice HEAVY_NICE: full speed on an idle host, behind interactive work on a
    busy one. Not `taskpolicy -b`/utility QoS: those throttle I/O and keep a build on efficiency cores even
    when the host is idle. On Linux it runs inside its own memory-limited scope (memory_scope)."""
    command = memory_scope(command)
    if os.path.exists("/usr/bin/nice"):
        command = ["/usr/bin/nice", "-n", str(HEAVY_NICE), *command]
    return subprocess.Popen([sys.executable, "-c", GRANT_LAUNCHER, str(read_fd),
                             ",".join(str(fd) for fd in legacy_fds), *command],
                            pass_fds=(read_fd, *legacy_fds), start_new_session=True, env=env)


def owns_group(root, lease):
    """Whether this program runs in the lease's command group. A group number repeats across sandboxes, so the lease
    must also be from this PID namespace."""
    return (isinstance(lease["child"], dict) and lease["child"].get("pgid") == os.getpgrp()
            and not elsewhere(root, lease))


def record_stage(root, pid, start, token):
    if not start:
        raise GateError("stage identity could not be recorded")
    with locked(root):
        slot, lease = find_lease(root, lambda item: owns_group(root, item))
        if not lease or lease["token"] != token:
            raise GateError("stage must run inside the same owned foreground run")
        if not same_start(lease["pid"], lease["pid_start"]):
            raise GateError("stage owner is no longer live")
        if len(lease["stages"]) >= 64:
            raise GateError("stage receipt limit reached; finish existing stages before starting another")
        stage = {"pid": pid, "pgid": pid, "pid_start": start}
        lease["stages"].append(stage)
        write_state(root, lease, slot)
        return stage


def finish_stage(root, stage, token):
    if group_alive(stage["pgid"]):
        return
    with locked(root):
        slot, lease = find_lease(root, lambda item: stage in item["stages"])
        if lease and lease["token"] == token:
            lease["stages"].remove(stage)
            write_state(root, lease, slot)


def stage_command(root, seconds, command):
    if command and command[0] == "--":
        command = command[1:]
    if not command or seconds <= 0:
        raise GateError("stage needs positive --timeout-seconds and a foreground command")
    if os.environ.get("LOCAL_CAPACITY_RUN_ROOT") != str(root):
        raise GateError("stage must run inside local-capacity run")
    if os.environ.get("LOCAL_CAPACITY_PAUSE_SAFE") == "1":
        raise GateError("pause-safe runs cannot launch separate stage groups; use separate run commands")
    if os.environ.get("LOCAL_CAPACITY_RESOURCE") == "compute":
        raise GateError("compute runs cannot launch native stages; use separate compute run commands")
    try:
        legacy_fds = tuple(int(item) for item in os.environ.get("LOCAL_CAPACITY_LEGACY_FDS", "").split(",") if item)
        for fd in legacy_fds:
            os.fstat(fd)
    except (ValueError, OSError) as exc:
        raise GateError("stage legacy lock descriptors are unavailable") from exc
    interrupted = [None]
    old_handlers = {}
    def stop(sig, _frame):
        if interrupted[0] is None:
            interrupted[0] = sig
    child = None
    read_fd, write_fd = os.pipe()
    stage = None
    token = None
    hold = None
    deadline = time.monotonic() + seconds

    def metadata(operation):
        retry_deadline = min(deadline, time.monotonic() + CLEANUP_WAIT_SECONDS)
        def checked():
            if interrupted[0] is not None:
                raise InterruptedError("stage interrupted while waiting for metadata")
            if time.monotonic() >= deadline:
                raise TimeoutError("stage deadline expired while waiting for metadata")
            return operation()
        return retry_state_lock(checked, retry_deadline)

    def identify():
        with locked(root):
            slot, lease = find_lease(root, lambda item: owns_group(root, item))
            if not lease or not same_start(lease["pid"], lease["pid_start"]):
                raise GateError("stage must run inside a live owned foreground run")
            return slot, lease["token"]

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handlers[sig] = signal.signal(sig, stop)
        slot, token = metadata(identify)
        if bridge_paths(root) and not legacy_fds and slot == LEASE_SLOT:
            raise GateError("stage would lose the legacy lock bridge")
        hold = join_hold(root, token)
        child = launch_granted(command, read_fd, legacy_fds if hold is None else (*legacy_fds, hold))
        os.close(read_fd)
        read_fd = -1
        if interrupted[0] is None:
            stage = metadata(lambda: record_stage(root, child.pid, pid_start(child.pid), token))
        if interrupted[0] is not None:
            terminate_group(child)
            return 128 + interrupted[0]
        if time.monotonic() >= deadline:
            raise TimeoutError("stage deadline expired before payload grant")
        os.write(write_fd, b"go\n")
        while True:
            if interrupted[0] is not None:
                terminate_group(child)
                return 128 + interrupted[0]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                terminate_group(child)
                print("stage timed out after %s seconds; stop this run and inspect its lease" % seconds, file=sys.stderr)
                return TIMEOUT
            try:
                code = child.wait(timeout=min(0.2, remaining))
                return code if code >= 0 else 128 - code
            except subprocess.TimeoutExpired:
                continue
    except (GateError, OSError) as exc:
        if child is None and not isinstance(exc, (Busy, InterruptedError, TimeoutError)):
            raise
        if child is not None:
            try:
                terminate_group(child)
            except (GateError, OSError) as cleanup_exc:
                print("stage teardown retained for inspection: %s" % cleanup_exc, file=sys.stderr)
        print("stage failed safely: %s" % exc, file=sys.stderr)
        if interrupted[0] is not None:
            return 128 + interrupted[0]
        return TIMEOUT if isinstance(exc, TimeoutError) else BUSY
    finally:
        if read_fd >= 0:
            os.close(read_fd)
        os.close(write_fd)
        if stage is not None:
            try:
                metadata(lambda: finish_stage(root, stage, token))
            except (GateError, OSError):
                pass  # A retained receipt blocks release until inspected.
        if hold is not None:
            os.close(hold)
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)


def rank_path(root, token):
    return Path(root) / (RANK_PREFIX + hashlib.sha256(token.encode()).hexdigest()[:32])


def write_rank(root, token, named):
    """What a watching run says of itself: whether it holds the named priority. Only its own checkout can tell."""
    fd = secure_open(rank_path(root, token))
    try:
        os.pwrite(fd, b"1" if named else b"0", 0)
    finally:
        os.close(fd)


def read_rank(root, token):
    """True or False as the lease's run said it, None when it never did (an older engine, or no check yet)."""
    try:
        return {b"1": True, b"0": False}.get(rank_path(root, token).read_bytes())
    except OSError:
        return None


def critical_end(root, token, since, owner):
    """(critical since, line): the line says this run's step is to end for memory. Each run judges only its own step, so
    none ever signals another's processes: it is next while it is the newest watching step of the lowest priority, and
    it ends once the kernel has said critical for CRITICAL_HOLD_S. New starts are refused all along. A step of the named
    priority goes only when every running step is one, and nobody goes while a lost runner's step still holds memory."""
    if (memory_now().get("memory_pressure_level") or 0) < 4:
        return None, None
    try:
        with locked(root):
            priority = read_priority(root)
        # unknown ownership counts as the priority: it then goes last
        named = bool(priority) and (owner == priority["owner"] or priority_scope(priority, owner) is not False)
        with locked(root):
            write_rank(root, token, named)
            running = []
            for lease in (read_state(root, slot=name) for name in SLOTS):
                if not lease or not isinstance(lease["child"], dict) or "pid" not in lease["child"]:
                    continue  # no run supervises it: nothing of ours may end it
                pids, alive = liveness(root, lease)
                if same_start(lease["pid"], lease["pid_start"]) if pids else alive:
                    running.append((lease, read_rank(root, lease["token"])))
                elif any(group_running(root, lease, pgid) for pgid in recorded_groups(lease)):
                    return None, None  # its memory is not back yet: ending a healthy step too would not help
    except (GateError, OSError):
        return since, None
    if named and not all(rank for _, rank in running):
        return None, None
    mine = [lease for lease, rank in running if rank is named]
    if not mine or max(mine, key=lambda lease: lease["created"])["token"] != token:
        return None, None
    since = since or time.monotonic()
    if time.monotonic() - since < CRITICAL_HOLD_S:
        return since, None
    return since, ("ended for memory: kern.memorystatus_vm_pressure_level 4 (critical) for %d s, and this was the newest "
                   "leased step of the lowest priority (owner %s). It had started: exit %d, not %d. Run it again once "
                   "the level drops; token=%s" % (time.monotonic() - since, owner, ENDED, BUSY, token))


class CooperativeRun(OwnedGroup):
    """Only the supervisor may signal its unreaped child and recorded private process group."""

    def __init__(self, root, owner, token, child, start):
        self.root, self.owner, self.token = root, owner, token
        self.child, self.start = child, start
        self.paused = False
        self.paused_at = None
        self.healthy = 0
        self.next_check = time.monotonic() + RETRY_SECONDS

    def signal(self, sig):
        if self.child.returncode is not None:
            return False
        # Both readings come before the lock: a slow `ps` under it made others give up (a priority run after 10 s).
        # The unreaped child pins its pid and group, so nothing can take them over in between.
        own = next(filter(None, (pid_start(os.getpid()) for _ in range(PROBE_TRIES))), None)
        identity = self.child_identity()

        def checked():
            with locked(self.root):
                _, lease = find_lease(self.root, lambda item: secrets.compare_digest(item["token"], self.token))
                receipt = {"pid": self.child.pid, "pgid": self.child.pid, "pid_start": self.start}
                if (not lease or lease["pid"] != os.getpid() or lease["pid_start"] != own
                        or lease["child"] != receipt or lease["stages"] or lease["simulator"]):
                    raise GateError("cooperative command identity changed; retain its lease for inspection")
                return OwnedGroup.signal(self, sig, identity)

        return retry_state_lock(checked, time.monotonic() + CLEANUP_WAIT_SECONDS)

    def tick(self):
        now = time.monotonic()
        if now < self.next_check:
            return
        self.next_check = now + RETRY_SECONDS
        if self.paused and now - self.paused_at >= PAUSE_MAX_SECONDS:
            raise Busy("cooperative pause exceeded %s seconds; defer remaining work" % PAUSE_MAX_SECONDS)
        try:
            with locked(self.root):
                priority = read_priority(self.root)
            # Without a primary, full CPU utilization is useful work, not contention.
            reason = (host_reading(processor=True)[1]
                      if priority and not priority_matches(priority, self.owner) else None)
        except Busy as exc:
            reason = str(exc)  # failed probes never permit a resume
        if reason:
            self.healthy = 0
            if not self.paused and self.signal(signal.SIGSTOP):
                self.paused, self.paused_at = True, now
                print("capacity paused owned command: %s; lease and memory remain held" % reason, file=sys.stderr)
        elif self.paused:
            self.healthy += 1
            if self.healthy >= RECOVERY_SAMPLES and self.signal(signal.SIGCONT):
                self.paused, self.paused_at, self.healthy = False, None, 0
                print("capacity resumed owned command after stable recovery", file=sys.stderr)


PR_SET_PDEATHSIG, PR_GET_PDEATHSIG = 1, 2


def outlive_starting_thread():
    """The pid whose end still ends this run, or None when nobody asked for that.

    Codex on Linux asks the kernel to stop a command when its parent dies, and for the kernel the parent is the THREAD that
    started it (prctl PR_SET_PDEATHSIG(2const)): once Codex retires that idle thread, a healthy job gets SIGTERM at a random
    moment (https://github.com/openai/codex/issues/46702; seven jobs in 45 minutes, 25 Dec 2026). Drop the request and watch the
    parent program itself."""
    if not sys.platform.startswith("linux"):
        return None
    import ctypes
    libc, asked = ctypes.CDLL(None), ctypes.c_int(0)
    parent = os.getppid()
    if libc.prctl(PR_GET_PDEATHSIG, ctypes.byref(asked), 0, 0, 0) or not asked.value or libc.prctl(PR_SET_PDEATHSIG, 0, 0, 0, 0):
        return None
    return parent


def starter_gone(starter):
    return starter is not None and os.getppid() != starter


def _run_command(root, owner, simulator, command, max_seconds, metrics, legacy_fds, second_slot_only=False,
                 pause_safe=False, resource="native", sample=None):
    if not command:
        raise GateError("run requires a foreground command after --")
    if command[0] == "--":
        command = command[1:]
    if not command:
        raise GateError("run requires a foreground command after --")
    admission = {}
    token = acquire(root, owner, os.getpid(), simulator, child_pending=True, allow_bridge=True,
                    second_slot_only=second_slot_only, compute_only=resource == "compute", admission=admission,
                    sample=sample)
    owner = admission["owner"]
    allowance = admission["priority_allowance"]
    if allowance:
        print("capacity priority allowance: this command runs up to --max-min (%g seconds); it stops early "
              "when the priority ends or changes" % max_seconds, file=sys.stderr)
    metrics["token"] = token
    metrics["start"] = time.monotonic()
    metrics["wait"] = metrics["start"] - metrics["requested"]
    child = None
    cooperative = None
    interrupted = [None]
    old_handlers = {}

    def stop(sig, _frame):
        if interrupted[0] is None:
            interrupted[0] = sig

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handlers[sig] = signal.signal(sig, stop)
        # The shell waits on a private pipe until its PID/start/PGID are durably
        # recorded. exec preserves the identity when the real command begins.
        read_fd, write_fd = os.pipe()
        try:
            child_env = os.environ.copy()
            child_env["LOCAL_CAPACITY_RUN_ROOT"] = str(root)
            child_env["LOCAL_CAPACITY_LEGACY_FDS"] = ",".join(str(fd) for fd in legacy_fds)
            child_env["LOCAL_CAPACITY_RESOURCE"] = resource
            if pause_safe:
                child_env["LOCAL_CAPACITY_PAUSE_SAFE"] = "1"
            child = launch_granted(command, read_fd, (*legacy_fds, HELD[token]), child_env)
        except OSError:
            os.close(write_fd)
            raise
        finally:
            os.close(read_fd)
        try:
            if interrupted[0] is None:
                start = pid_start(child.pid)
                record_child(root, token, child.pid, start)
                if pause_safe:
                    cooperative = CooperativeRun(root, owner, token, child, start)
            if interrupted[0] is not None:
                cooperative.terminate() if cooperative else terminate_group(child)
                print("command interrupted; lease retained for inspection; token=%s" % token, file=sys.stderr)
                return 128 + interrupted[0]
            os.write(write_fd, b"go\n")
        except (GateError, OSError) as exc:
            terminate_group(child)
            print("command receipt failed; lease retained for inspection: %s; token=%s" % (exc, token), file=sys.stderr)
            return BUSY
        finally:
            os.close(write_fd)
        deadline = metrics["start"] + max_seconds
        next_priority_check = metrics["start"]
        next_level_check, critical_since = metrics["start"], None
        while True:
            if interrupted[0] is None and starter_gone(metrics.get("starter")):
                print("the program that started this run has ended; stopping it", file=sys.stderr)
                interrupted[0] = signal.SIGTERM
            if interrupted[0] is not None:
                cooperative.terminate() if cooperative else terminate_group(child)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                cooperative.terminate() if cooperative else terminate_group(child)
                print("run exceeded its --max-min limit of %g seconds and was stopped; lease retained for inspection; "
                      "token=%s. Pass a larger --max-min for a longer command; a long-lived dev server runs outside "
                      "run (references/dev-server-hygiene.md)" % (max_seconds, token), file=sys.stderr)
                return TIMEOUT
            if allowance and time.monotonic() >= next_priority_check:
                next_priority_check = time.monotonic() + RETRY_SECONDS
                try:
                    retry_state_lock(lambda: check_priority_allowance(root, owner, admission["priority_binding"]),
                                     min(deadline, next_priority_check))
                except GateError as exc:
                    cooperative.terminate() if cooperative else terminate_group(child)
                    print(str(exc), file=sys.stderr)
                    return BUSY
            if time.monotonic() >= next_level_check:
                next_level_check = time.monotonic() + CRITICAL_CHECK_S
                critical_since, ended = critical_end(root, token, critical_since, owner)
                if ended:
                    code = child.poll()
                    if code is not None:
                        break  # it finished while the machine was read
                    metrics["ended"] = True
                    print(ended, file=sys.stderr)
                    # the recorded start, not a new reading that could be lost
                    (cooperative or OwnedGroup(child, start)).terminate(STAGE_END_SECONDS)
                    return ENDED
            if cooperative:
                try:
                    cooperative.tick()
                except Busy as exc:
                    cooperative.terminate()
                    print(str(exc), file=sys.stderr)
                    return BUSY
            try:
                code = child.wait(timeout=min(0.2, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        if interrupted[0] is not None:
            print("command interrupted; lease retained for inspection; token=%s" % token, file=sys.stderr)
            return 128 + interrupted[0]
        if group_left_running(child.pid):
            print("command group still running; lease retained for inspection; token=%s" % token, file=sys.stderr)
            return BUSY
        return code if code >= 0 else 128 - code
    except GateError as exc:
        # Identity/state failures cannot authorize another signal, including cleanup.
        print("command supervision stopped safely: %s; token=%s" % (exc, token), file=sys.stderr)
        return BUSY
    except OSError as exc:
        if child is not None:
            try:
                cooperative.terminate() if cooperative else terminate_group(child)
            except (GateError, OSError) as cleanup_exc:
                print("command teardown retained for inspection: %s" % cleanup_exc, file=sys.stderr)
        print("command could not start; lease retained for inspection: %s; token=%s" % (exc, token), file=sys.stderr)
        return BUSY
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)


def check_priority_allowance(root, owner, binding):
    with locked(root):
        priority = read_priority(root)
        ended = not priority or priority["owner"] != owner or not bound_priority_matches(priority, binding)
        notice = replaced_notice(root, owner) if ended else ""
    if ended:
        raise Busy("priority allowance ended: %s" % (notice or "priority expired/changed; while Simon's priority "
                                                     "stands, renew it with the same prioritize command before it expires"))


def cleanup_run(root, token, simulator, ended=False):
    """Retry only lock acquisition; each attempt revalidates the exact token and resources. A run ended for memory
    shuts its own simulator whatever else still runs."""
    deadline = time.monotonic() + CLEANUP_WAIT_SECONDS

    def still_ours():
        with locked(root):
            _, lease = find_lease(root, lambda item: secrets.compare_digest(item["token"], token))
            return bool(lease) and lease["simulator"] == simulator.upper()

    if simulator and ended and retry_state_lock(still_ours, deadline):
        shutdown_owned(simulator.upper())  # only while our own lease still names it: it may be another run's by now

    if simulator:
        retry_state_lock(lambda: require_groups_stopped(root, token), deadline)
        shutdown_owned(simulator.upper())
    retry_state_lock(lambda: release(root, token), deadline)


def keep_leftovers(root, token):
    """A retained lease whose group still runs outside any sandbox: this run ends now and frees the lock while the job
    goes on, so the lock stops proving anything and only pids in its own namespace may free the lease."""
    if sandboxed():  # a sandbox takes its processes with it
        return
    try:
        with locked(root):
            _, lease = find_lease(root, lambda item: secrets.compare_digest(item["token"], token))
            if lease and any(group_alive(pgid) for pgid in recorded_groups(lease)):
                write_hold(root, token, held=False)
    except (GateError, OSError) as exc:
        print("capacity hold record could not be updated: %s" % exc, file=sys.stderr)


def wait_breakdown(metrics, waited):
    """Seconds from the existing clock and blocker snapshot; unclassified overhead stays explicit."""
    sleeps = metrics.get('wait_sleeps', {})
    measured = metrics.get('sampling_seconds', 0) + sum(sleeps.values())
    return dict(attempts=metrics.get('attempts', 0), sampling_seconds=round(metrics.get('sampling_seconds', 0), 3),
                host_seconds=round(sleeps.get('host', 0), 3), slot_seconds=round(sleeps.get('slot', 0), 3),
                own_step_seconds=round(sleeps.get('own', 0), 3), other_seconds=round(sleeps.get('other', 0), 3),
                startup_seconds=round(max(0, waited-measured), 3))


def run_command(root, owner, simulator, command, max_seconds=3600, wait_seconds=WAIT_SECONDS, pause_safe=False,
                resource="native", why=None):
    if not math.isfinite(wait_seconds) or wait_seconds < 0 or wait_seconds > MAX_WAIT_MIN * 60:
        raise GateError("--wait-min must be 0..%d minutes (got %g); for a longer wait, rerun at the next task "
                        "boundary" % (MAX_WAIT_MIN, wait_seconds / 60))
    if not math.isfinite(max_seconds) or max_seconds <= 0:
        raise GateError("--max-min must be a positive number")
    if resource not in ("native", "compute") or (resource == "compute" and simulator):
        raise GateError("compute resource cannot use a simulator")
    if pause_safe and (simulator or (resource != "compute" and bridge_paths(root))):
        raise GateError("pause-safe requires an isolated command without simulator or legacy locks")
    metrics = {"requested": time.monotonic(), "starter": outlive_starting_thread()}
    deadline = metrics["requested"] + wait_seconds
    try:
        while True:
            try:
                if starter_gone(metrics["starter"]):
                    print("the program that started this run has ended; it no longer waits", file=sys.stderr)
                    return 128 + signal.SIGTERM
                began = time.monotonic()
                metrics['attempts'] = metrics.get('attempts', 0) + 1
                try:
                    sample = sample_host()  # before the legacy lock: a refused attempt holds it only briefly
                finally:
                    metrics['sampling_seconds'] = metrics.get('sampling_seconds', 0) + time.monotonic() - began
                metrics["sample"] = sample
                bridge = nullcontext(((), False)) if resource == "compute" else legacy_bridge(root, owner)
                with bridge as (legacy_fds, bridge_skipped):
                    code = _run_command(root, owner, simulator, command, max_seconds, metrics, legacy_fds,
                                        bridge_skipped, pause_safe, resource, sample)
                    if "token" in metrics:
                        try:
                            cleanup_run(root, metrics["token"], simulator, metrics.get("ended", False))
                        except GateError as exc:
                            # a run that finds its own lease gone was judged ended while it lived
                            metrics["lost"] = "does not match" in str(exc) or "lease changed" in str(exc)
                            keep_leftovers(root, metrics["token"])
                            print("lease retained: %s; token=%s" % (exc, metrics["token"]), file=sys.stderr)
                            code = BUSY
                if metrics.get("ended"):
                    code = ENDED  # also when its teardown is retained: it had started
                break
            except Busy as exc:
                if "deferred: " in str(exc) and not metrics.get("reclaimed"):
                    metrics["reclaimed"] = True
                    for line in reclaim_under_pressure(root, memory="swap paging" in str(exc)):
                        print("capacity reclaim: %s" % line, file=sys.stderr)
                remaining = deadline - time.monotonic()
                if exc.kind and not metrics.get("logged"):
                    metrics["logged"] = True
                    log_refusal(exc, wait_seconds)
                if "token" in metrics or remaining <= 0:
                    raise
                print("capacity waiting: %s" % exc, file=sys.stderr)
                asked = time.monotonic()
                time.sleep(min(RETRY_SECONDS, remaining))
                slept = time.monotonic() - asked
                cause = exc.wait_kind or ('host' if isinstance(exc, ProbeFailed) or HOST_REFUSAL.search(str(exc)) else 'other')
                sleeps = metrics.setdefault('wait_sleeps', {})
                sleeps[cause] = sleeps.get(cause, 0) + slept
                if HOST_REFUSAL.search(str(exc)):  # waiting behind another run is the queue at work, not the machine saying no
                    metrics["refused"] = metrics.get("refused", 0) + slept
        try:
            telemetry(root, event="result", owner=owner, result=code, **run_estimate(root, command, owner), **(why or {}),
                      lease_lost=int(metrics.get("lost", False)), wait_seconds=round(metrics.get("wait", 0), 3), refused_seconds=round(metrics.get("refused", 0), 3),
                      wait_breakdown=wait_breakdown(metrics, metrics.get('wait', 0)),
                      hold_seconds=round(time.monotonic() - metrics["start"], 3) if "start" in metrics else 0)
        except GateError:
            print("capacity telemetry could not be written", file=sys.stderr)
        if metrics["starter"] is not None:
            log_thread_safe_run(code)
        return code
    except Busy as exc:
        try:
            waited = metrics.get('wait', time.monotonic() - metrics['requested'])
            telemetry(root, event="deferred", owner=owner, result=BUSY,
                      wait_seconds=round(waited, 3), reason=str(exc)[:120],
                      wait_breakdown=wait_breakdown(metrics, waited),
                      **refusal_reading(metrics.get("sample")))
        except GateError:
            pass
        raise
    finally:
        let_go(metrics.get("token"))  # only after the cleanup: a lock freed earlier would let another reader take the lease


def step_words(command, owner):
    """What names a heavy step's item besides the folder it starts in (machine_allocator.item_place)."""
    return {"command": command or (), "who": (os.environ.get("HC_TERMINAL_ID"), owner)}


def run_estimate(root, command, owner=None):
    """The step's kind and what this machine's past runs of it said it would take; the row itself is the next lesson
    (bin/finish_time.py). An unreadable past leaves the row without them."""
    try:
        import finish_time
        expected = finish_time.expected_run(command, root / "telemetry.jsonl")
        import machine_allocator
        place = machine_allocator.item_place(machine_allocator.read_hold(), os.getcwd(), **step_words(command, owner))[0]
        return dict({"kind": finish_time.kind_of(command)}, **({"expected_seconds": expected} if expected else {}),
                    **({"place": place} if place is not None else {}))
    except Exception:  # noqa: BLE001 - an estimate never costs the run its row
        return {}


def refusal_reading(sample):
    """The numbers behind a refusal, so a deferred row can be judged again later (machine_allocator.refusal_reading).
    Read once, after the wait has already ended; any failure leaves the row without them."""
    if sample is None:
        return {}
    try:
        import machine_allocator
        _, load, cores, *rest = sample
        if PRESSURE_FIXTURE is not None:
            memory = json.loads(PRESSURE_FIXTURE.read_text())
        else:
            memory = host_platform.memory_capacity()
        return machine_allocator.refusal_reading(memory, load, cores, rest[0] if rest else None)
    except (Exception, SystemExit):  # noqa: BLE001 - telemetry never changes the refusal
        return {}


def print_stacks(leases):
    try:
        running = observe_stacks()
    except GateError as exc:
        print("dev stacks: %s" % exc)
        return
    use = stacks_in_use(leases, running)
    ceiling, vm_gib, usage = stack_ceiling(running, use)
    measured = (", %.1f GiB used, %.1f GiB per stack measured" % (usage["total"], stack_gib_each(usage))
                if usage and usage.get("stacks") else ", %d GiB per stack budgeted" % STACK_GIB_EACH)
    print("dev stacks: %d of %d (Docker VM %s GiB%s)%s" % (
        len(use), ceiling, "unknown" if vm_gib is None else "%.1f" % vm_gib, measured,
        (": " + "; ".join("%s (%s)" % item for item in sorted(use.items()))) if use else ""))
    try:
        for line in stack_sweep(False, leases=leases):
            print(line)
    except GateError as exc:
        print("dev stacks: %s" % exc)


def first_step(command=(), owner=None):
    """Marks this machine as used by the first item while its step waits or runs (machine_allocator.first_step)."""
    try:
        import machine_allocator
        return machine_allocator.first_step(os.getcwd(), **step_words(command, owner))
    except Exception:  # noqa: BLE001 - the mark is a hint, never a gate
        return nullcontext()


def misplaced(args):
    """(kind, what to do instead) for a step that belongs elsewhere or is too long, else None. A simulator session a person sits at
    is neither."""
    if args.simulator:
        return None
    if args.max_min > 60 and not (args.long or "").strip():
        return "long", ("a step over 60 minutes holds this machine from everything of higher value: cut it into parts, or name why it "
                        "cannot be cut with --long \"<why>\"")
    if (args.here or "").strip():
        return None
    try:
        import finish_time
        import machine_allocator
        if finish_time.only_shows(args.command, os.getcwd()) and (machine_allocator.item_place(
                machine_allocator.read_hold(), os.getcwd(), **step_words(args.command, args.owner))[1] or {}).get("ordered"):
            return "shown", ("Simon ordered this merge, so its film and pictures are waived: go on with the next step to live. Is this the "
                             "proof of money, access, the way to pay or a small screen? Pass --here \"<which>\"")
    except Exception:  # noqa: BLE001 - an unreadable order keeps the step
        pass
    try:
        import finish_time
        from urllib.parse import urlsplit
        words = [str(w) for w in args.command if w != '--']
        if len(words) == 3 and Path(words[0]).name in ('bash', 'sh', 'zsh') and words[1] in ('-c', '-lc'):
            # Only plain words: an operator, a variable, a substitution or a second line can start something else.
            words = shlex.split(words[2]) if re.fullmatch(r'''[\w./:=@%+,\[\]'" -]*''', words[2]) else []
        if words and words[0] == 'env':
            words = words[1:]
        backends = {}  # the last value counts, and one remote backend beside a local one makes it a remote build
        while words and re.fullmatch(r'[A-Za-z_]\w*=.*', words[0]):
            key, value = words.pop(0).split('=', 1)
            address = urlsplit(value)
            if re.search(r'API|BACKEND|GRAPHQL|SERVER', key, re.I) and address.scheme in ('http', 'https'):
                backends[key] = address.hostname in ('localhost', '127.0.0.1', '::1', '0.0.0.0', '10.0.2.2', 'host.docker.internal')
            else:
                backends.pop(key, None)
        build = ' '.join(words)
        if (backends and all(backends.values()) and re.fullmatch(
                r'(?:(?:npm|pnpm|yarn) (?:run )?build|(?:npx )?(?:vite|next) build)(?: --[\w./:=@%+, -]*)?', build)
                and not any(kind != 'build' and re.search(pattern, finish_time.said_by(args.command, os.getcwd()))
                            for kind, pattern in finish_time.KINDS)):
            return None
    except Exception:  # noqa: BLE001 - what cannot be read never grants the local-build exception
        pass
    try:
        route = finish_time.on_github(args.command, os.getcwd())
    except Exception:  # noqa: BLE001 - a workflow that cannot be read keeps the step here
        return None
    return ("github", "GitHub runs these tests: %s. To diagnose, name up to three test files, or pass --here \"<what you "
            "diagnose>\". The one build a phone check needs for a head passes with --here \"phone check of <head sha>\"" % route) if route else None


def heavy_hold_wait(priority, command, owner=None, gap=None):
    """Before admission: wait while the orchestrator's heavy-step hold on this machine applies to this step's
    priority (machine_allocator.py hold-wait: a cooperative wait with a wait beacon, nothing running is stopped).
    0 to go on, BUSY after the hold's max wait. A missing allocator or hold file means go."""
    try:
        import machine_allocator
    except Exception:  # noqa: BLE001 - the hold is a hint, never a gate on admission itself
        return 0
    hold = machine_allocator.read_hold()
    if not hold:
        return 0
    level, source = machine_allocator.step_priority(priority, hold, os.getcwd(), os.environ.get("HC_TERMINAL_ID"),
                                                    os.environ, command, owner)
    words = [c for c in command or () if c != "--"]
    what = "heavy step: " + (os.path.basename(words[0]) if words else "command")
    code, reason = machine_allocator.hold_wait(level, what, **({"gap": gap} if gap else {}))
    if code:
        print("capacity held: %s (priority %s from %s)" % (reason, level, source), file=sys.stderr)
        return BUSY
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", help="capacity state directory (tests or deliberate override)")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status")
    sub.add_parser("jobs", help="parallel jobs a build or test runner may use now, from smoothed CPU idle (1-4)")
    sub.add_parser("cpu", help="one read-only line. Linux: GO or DEFER from CPU idle and load, exit 75 on DEFER. A Mac: the numbers, no verdict. Memory is never read")
    background_parser = sub.add_parser("background-wait", help="background work (config landing suites) waits while "
                                       "Simon's priority is held (exit 75 after --max-min), or for at most 15 min "
                                       "while a heavy lease is held, a Mac's memory is critical or a Linux pages swap; "
                                       "CPU load alone never holds it")
    background_parser.add_argument("--what", default="background work")
    background_parser.add_argument("--max-min", type=float, default=240)
    sub.add_parser("watchdog", help="read-only runaway report: hot processes, unleased simulators, extra test browsers, idle stacks")
    stack_parser = sub.add_parser("stack-acquire", help="lease a local Docker dev stack before starting it")
    stack_parser.add_argument("--owner", required=True)
    stack_parser.add_argument("--workspace", required=True)
    stack_parser.add_argument("--keep-hours", type=float,
                              help="hand the stack to Simon: the idle sweep skips it for this many hours")
    stack_parser.add_argument("--keep-previous", action="store_true",
                              help="do not stop this owner's other stacks first (a quick back-and-forth)")
    start_parser = sub.add_parser("stack-start", help="start a stack Simon will test on: lease and keep marker first, "
                                  "then the start command after --")
    start_parser.add_argument("--owner", required=True)
    start_parser.add_argument("--workspace", required=True)
    start_parser.add_argument("--keep-hours", type=float, default=STACK_TEST_KEEP_HOURS)
    start_parser.add_argument("--keep-previous", action="store_true",
                              help="do not stop this owner's other stacks first (a quick back-and-forth)")
    start_parser.add_argument("command", nargs=argparse.REMAINDER)
    keep_parser = sub.add_parser("stack-keep", help="keep a leased stack from the idle sweep for N hours")
    keep_parser.add_argument("--workspace", required=True)
    keep_parser.add_argument("--hours", required=True, type=float)
    unstack_parser = sub.add_parser("stack-release", help="drop this workspace's stack lease after stopping it")
    unstack_parser.add_argument("--workspace", required=True)
    stop_parser = sub.add_parser("stack-stop", help="stop a leased stack and drop its lease, only for its lease owner")
    stop_parser.add_argument("--workspace", required=True)
    stop_parser.add_argument("--owner", required=True, help="the session id the lease names")
    sweep_parser = sub.add_parser("stack-sweep", help="list idle stacks; --apply stops them, keeping data volumes")
    sweep_parser.add_argument("--apply", action="store_true")
    sweep_parser.add_argument("--leased-only", action="store_true",
                              help="only leased stacks whose holder is proven ended (the reaper tick)")
    acquire_parser = sub.add_parser("acquire")
    acquire_parser.add_argument("--owner", required=True)
    acquire_parser.add_argument("--pid", required=True, type=int)
    acquire_parser.add_argument("--simulator")
    release_parser = sub.add_parser("release")
    release_parser.add_argument("--token", required=True)
    release_parser.add_argument("--orphan-inspected", action="store_true",
                                help="release an unresolved launch only after inspecting a dead owner and simulators")
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--owner", required=True)
    run_parser.add_argument("--simulator")
    run_parser.add_argument("--max-min", type=float, default=60)
    run_parser.add_argument("--wait-min", type=float, default=WAIT_SECONDS / 60,
                            help="retry admission every 10 seconds for up to this many minutes (default 5, max %d; 0 is immediate)" % MAX_WAIT_MIN)
    run_parser.add_argument("--pause-safe", action="store_true",
                            help="assert isolated CPU job tolerates SIGSTOP, retains no shared locks/services and has no wall-clock-sensitive tests")
    run_parser.add_argument("--resource", choices=("native", "compute"), default="native",
                            help="compute asserts no native/simulator/shared-service use; reserves a native lane and takes no legacy mutex")
    run_parser.add_argument("--priority", choices=("live", "high", "normal", "low"),
                            help="this step's priority for a capped machine's heavy-step hold (machine_allocator.py "
                            "hold-wait); default: AGENT_TASK_PRIORITY, the worker's row in the hold, else normal")
    run_parser.add_argument("--here", metavar="WHY", help="why this step runs here: what you diagnose, or which proof the film of an ordered merge is")
    run_parser.add_argument("--long", metavar="WHY", help="why a step over 60 minutes cannot be cut into parts; it starts only while the first item "
                            "has not used this machine for an hour")
    run_parser.add_argument("command", nargs=argparse.REMAINDER)
    stage_parser = sub.add_parser("stage")
    stage_parser.add_argument("--timeout-seconds", type=float, required=True)
    stage_parser.add_argument("command", nargs=argparse.REMAINDER)
    handoff_parser = sub.add_parser("handoff", help="before booting an untracked runtime (Android emulator): shut down "
                                    "this owner's unleased simulators and stop its other stacks")
    handoff_parser.add_argument("--owner", required=True)
    handoff_parser.add_argument("--keep-workspace", help="the stack this owner still needs")
    claim_parser = sub.add_parser("claim-sim")
    claim_parser.add_argument("--udid", required=True)
    claim_parser.add_argument("--owner", required=True)
    claim_parser.add_argument("--keep-previous", action="store_true",
                              help="do not shut down this owner's other simulator first")
    unclaim_parser = sub.add_parser("release-sim")
    unclaim_parser.add_argument("--udid", required=True)
    unclaim_parser.add_argument("--owner", required=True)
    reclaim_parser = sub.add_parser("reclaim-sim", help="shut down and unclaim an unleased simulator whose claim owner has no live session")
    reclaim_parser.add_argument("--udid", required=True)
    migrate_parser = sub.add_parser("migrate")
    migrate_parser.add_argument("--priority-workspace", help="migrate a label-only priority to its known session checkout without renewing expiry")
    priority_parser = sub.add_parser("prioritize")
    priority_parser.add_argument("--owner")
    priority_parser.add_argument("--minutes", type=float, default=PRIORITY_DEFAULT_MIN)
    priority_parser.add_argument("--clear", action="store_true", help="clear the --owner's own live grant; refuses another owner's")
    priority_parser.add_argument("--pr", type=int, action="append",
                                 help="a PR Simon named; the grant stays live while any named PR is open")
    priority_parser.add_argument("--replace", action="store_true", help="replace another owner's live grant (Simon's word only)")
    priority_parser.add_argument("--workspace", action="append", help="session checkout; defaults to current directory, repeat for every worker checkout and its nested linked worktrees")
    args = parser.parse_args(argv)
    root = root_path(args.root or (os.environ.get("LOCAL_CAPACITY_RUN_ROOT") if args.action == "stage" else None))
    global MACHINE_ROOT
    MACHINE_ROOT = root.resolve() == root_path(None).resolve()
    global SIMCTL_FIXTURE, PRESSURE_FIXTURE, HOST_FIXTURE
    try:
        if args.root and os.environ.get("LOCAL_CAPACITY_SIMCTL_JSON"):
            candidate = Path(os.environ["LOCAL_CAPACITY_SIMCTL_JSON"]).resolve()
            if candidate.parent != root.resolve():
                raise GateError("simctl fixture must be inside the explicit test root")
            SIMCTL_FIXTURE = candidate
        if args.root and os.environ.get("LOCAL_CAPACITY_PRESSURE_JSON"):
            candidate = Path(os.environ["LOCAL_CAPACITY_PRESSURE_JSON"]).resolve()
            if candidate.parent != root.resolve():
                raise GateError("pressure fixture must be inside the explicit test root")
            PRESSURE_FIXTURE = candidate
        if args.root and os.environ.get("LOCAL_CAPACITY_HOST_JSON"):
            candidate = Path(os.environ["LOCAL_CAPACITY_HOST_JSON"]).resolve()
            if candidate.parent != root.resolve():
                raise GateError("host fixture must be inside the explicit test root")
            HOST_FIXTURE = candidate
        if args.action == "status":
            start_status_reads()
            reap_dead_leases(root)
            snapshot = report_snapshot(root)
            states, priority = snapshot["states"], snapshot["priority"]
            booted = observe_booted()
            owned = {lease["simulator"] for lease in states if lease and lease["simulator"]}
            free_text = "free (a simulator booted without a lease holds back only another simulator)" if set(booted) - owned else "free"
            for number, lease in enumerate(states, 1):
                hint = orphan_release_hint(root, SLOTS[number - 1], lease) if lease else ""
                print("heavy slot %d of %d: %s%s" % (number, HEAVY_SLOTS, holder_text(root, lease) if lease else free_text,
                                                    "; " + hint if hint else ""))
            print("heavy steps at once now: %d (%s)" % heavy_cap(os.cpu_count() or 1, memory_now(), [s for s in states if s], root))
            if priority:
                print("priority: " + priority_text(priority))
            with locked(root):
                displaced = read_replaced(root)
            if displaced:
                print("displaced priority: %s, replaced by %s at %s via --replace" % (
                    displaced["owner"], displaced["by"],
                    time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(displaced["at"]))))
            legacy_lanes = snapshot["legacy_lanes"]
            if legacy_lanes:
                print("compute admission: " + ("slot 1 reserved for native capacity" if legacy_lanes == 1 else
                                              "deferred until multiple legacy lanes are reconciled"))
            print("booted simulators: " + (", ".join(booted) if booted else "none"))
            memory_line = memory_status_line()
            if memory_line:
                print(memory_line)
            for udid, record in sorted(snapshot["claims"].items()):
                owner = record["owner"] if isinstance(record, dict) else record
                print("simulator claim: %s owner=%s" % (udid, owner))
            for udid, owner in sorted(snapshot["legacy"].items()):
                print("legacy simulator claim (inspect): %s owner=%s" % (udid, owner))
            if snapshot["legacy_slot"]:
                print("legacy native slot exists; inspect its holder")
            in_use = simulators_in_use(root, states, booted, snapshot)
            print("simulators in use: %d of %d%s" % (len(in_use), MAX_BOOTED_SIMULATORS,
                                                     (": " + "; ".join(sorted(in_use.values()))) if in_use else ""))
            for line in watchdog_lines(root, snapshot):
                print(line)
            print_stacks(snapshot["stacks"])
        elif args.action == "cpu":
            import machine_allocator
            if load_counts_io() and not machine_allocator.quiet_active(machine_allocator.read_hold()):
                idle, load, cores = sample_host()[:3]  # numbers only: a worker reads DEFER as wait
                print("idle=%.0f%% load=%.1f on %d cores (a Mac: no verdict from the processor)" % (idle, load, cores))
                return 0
            line, reason = host_reading(processor=True)
            print(line + ("" if reason is None else "; " + reason))
            return BUSY if reason else 0
        elif args.action == "background-wait":
            if not math.isfinite(args.max_min) or args.max_min < 0:
                raise GateError("--max-min must be a finite number at or above 0")
            background_wait(root, args.what, args.max_min * 60)
        elif args.action == "jobs":
            dedicated, cores = dedicated_heavy_cap() is not None, os.cpu_count() or 1
            print(host_platform.build_jobs(sample_host()[0], dedicated=dedicated,
                                           cores=cores // heavy_cap(cores, {}, [])[0] if dedicated else None))
        elif args.action == "watchdog":
            reap_dead_leases(root)
            lines = [line for line in watchdog_lines(root) if line != "watchdog: clear"]
            try:
                lines += stack_sweep(False, leases=read_stack_leases(root))
            except GateError as exc:
                lines.append("watchdog: %s" % exc)
            for line in lines:
                print(line)
        elif args.action == "stack-acquire":
            for line in stack_acquire(root, args.owner, args.workspace, args.keep_hours, args.keep_previous):
                print(line)
            print("stack lease held for %s" % args.workspace)
        elif args.action == "stack-start":
            return stack_start(root, args.owner, args.workspace, args.keep_hours, args.keep_previous, args.command)
        elif args.action == "stack-keep":
            stack_keep(root, args.workspace, args.hours)
            print("stack kept from the idle sweep for %g hours" % args.hours)
        elif args.action == "stack-release":
            stack_release(root, args.workspace)
            print("stack lease released")
        elif args.action == "stack-stop":
            print(stack_stop_owned(root, args.workspace, args.owner))
        elif args.action == "stack-sweep":
            for line in stack_sweep(args.apply, leases=read_stack_leases(root),
                                    leased_only=args.leased_only) or ["no idle stacks"]:
                print(line)
        elif args.action == "acquire":
            refuse_nested_lease(root)
            print(acquire(root, args.owner, args.pid, args.simulator))
        elif args.action == "release":
            release(root, args.token, args.orphan_inspected)
            print("heavy slot released")
        elif args.action == "run":
            refuse_nested_lease(root)
            if not math.isfinite(args.max_min) or args.max_min <= 0:
                raise GateError("--max-min must be a positive number")
            refused = misplaced(args)
            if refused:
                telemetry(root, event="refused", owner=args.owner, result=2, reason=refused[0])
                raise GateError(refused[1])
            held = heavy_hold_wait(args.priority, args.command, args.owner, **({"gap": 3600} if args.long else {}))
            if held:
                return held
            with first_step(args.command, args.owner):
                return run_command(root, args.owner, args.simulator, args.command, args.max_min * 60,
                                   args.wait_min * 60, args.pause_safe, args.resource,
                                   {k: v[:200] for k, v in (("here", args.here), ("long", args.long)) if v})
        elif args.action == "stage":
            if not math.isfinite(args.timeout_seconds):
                raise GateError("--timeout-seconds must be finite")
            return stage_command(root, args.timeout_seconds, args.command)
        elif args.action == "handoff":
            for line in handoff(root, args.owner, args.keep_workspace) or ["nothing to hand off"]:
                print(line)
        elif args.action == "claim-sim":
            claim_sim(root, args.udid, args.owner, args.keep_previous)
            print("simulator claimed")
        elif args.action == "reclaim-sim":
            print(reclaim_sim(root, args.udid))
        elif args.action == "migrate":
            print(migrate(root, args.priority_workspace))
        elif args.action == "prioritize":
            print(prioritize(root, args.owner, args.minutes, args.clear,
                             None if args.clear else args.workspace or str(Path.cwd()), replace=args.replace,
                             prs=args.pr))
        else:
            release_sim(root, args.udid, args.owner)
            print("simulator claim released")
        return 0
    except Busy as exc:
        print(str(exc), file=sys.stderr)
        return BUSY
    except GateError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        EARLY.clear()


if __name__ == "__main__":
    sys.exit(main())
