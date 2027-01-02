#!/usr/bin/env python3
"""The supervisor: one reconcile pass that keeps agents, background tasks, sessions, worker terminals and Herdr
spaces healthy with no human click to find them. Herdr shows the state; its Stop button is a manual override.

Practice (Simon, 2026-12-10: "the config should manage everything"):
  - a control loop that moves current state toward desired state, run again and again, idempotent
    (Kubernetes controllers, https://kubernetes.io/docs/concepts/architecture/controller/);
  - a heartbeat with a deadline, then a graceful stop: SIGTERM, a grace period, then SIGKILL
    (systemd WatchdogSec= / TimeoutStopSec=, https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html);
  - restart a failed child with a restart-intensity cap, then give up and escalate
    (Erlang/OTP supervisors, intensity/period, https://www.erlang.org/doc/system/sup_princ.html);
  - a job whose worker died goes back on the queue; one that keeps failing goes to a dead set someone reads
    (Celery task_reject_on_worker_lost, https://docs.celeryq.dev/en/stable/userguide/configuration.html;
    Sidekiq Dead set, https://github.com/sidekiq/sidekiq/wiki/Error-Handling).

Detect and propose; the owner acts visibly. A pass NEVER signals a process or ends a terminal: it writes each stop
it proposes, with the reason and the ownership proof, to proposed.json. The owning session's next prompt lists them,
and its agent runs `supervisor.py apply <id>` as a normal, visible command, which the permission system and its
classifier review like any other kill. `apply` re-checks the proof against a fresh process table before it acts.
A stop with no per-kill review is a permission rule Simon adds himself in settings, never something wired here.

When it runs (no daemon of its own):
  - each turn: `hook` on UserPromptSubmit and Stop starts one detached `pass --session <sid>` at most every
    DEBOUNCE_S per session; on a prompt it prints this session's report lines and pending proposals;
  - the reaper tick (bin/session-reaper.py tick: the nightly LaunchAgent on macOS, the hourly systemd user timer on
    Linux) runs a sessionless pass, which proposes nothing and refreshes the log and the KPI.

Each pass:
  (a) a background shell task (Claude Code's <tmp>/claude-<uid>/<project>/<session>/tasks/<id>.output) still held
      open by a process, with no output for TTL_MIN (30 min) and no live wait beacon (bin/wait_beacon.py), is STALE.
      A live beacon makes it QUEUED until the beacon's `until`, at most QUEUED_MAX_H after it began.
      A stop of its process group (SIGTERM, GRACE_S, then SIGKILL) is proposed only when:
        - the group is provably the task's (the receipt): its leader holds, or is an ancestor of a holder of, the
          task's output file, leads its own group, and is a direct child of the session's `claude` process, never in
          claude's group (the same rule as Herdr's stopGroup);
        - the task is THIS pass's session's. Another live session's task is logged `due` for its own turn; an
          orphan of an ended session is logged and reported, never proposed;
        - no process in the group holds a local-capacity heavy lease, its cwd is not inside a leased stack
          workspace (a human-held walk or stack), and it is not a terminal's foreground group (tpgid == pgid).
  (b) a turn pass starts bin/session-reaper.py `run --event Supervisor` for the session's repo (the reaper's own
      debounced, gated cleanup: finished worker terminals and spaces whose folder is gone). The tick runs it already.
  (c) queued land checks publish a wait beacon (bin/config-land-check.py lock waits, local-capacity background-wait),
      so (a) and Herdr read them as queued, never stale.
  (d) a queue worker (a `running` row of bin/machine_allocator.py parked.json) whose Herdr parent is this session's
      terminal (HC_TERMINAL_ID), whose agent is `working` with no transcript line for STALL_MIN, no live beacon and
      an OPEN pull request named in its label, brief or name: a re-queue is proposed (`apply` ends the terminal with
      `hc kill` and puts the row back to `queued` with a continue-brief; bin/work_queue.py hands it to the next idle
      worker). At most RESTART_MAX re-queues per label in RESTART_PERIOD_H; past that the pass moves the row to the
      dead set (dead.jsonl), a queue-state change only, and the status line names it.
  (e) every proposal, apply, due, orphan and dead entry is a line in actions.jsonl; `summary` prints the day's line
      `bin/obligations.py status` shows; `kpi` counts stale items older than 1 h (KPIS.md, SLO = 0) and
      `session-line` prints a SessionStart warning when the last pass found any or no pass ran for 3 h.
  (f) config landers (processes with the config land locks open): for this session's own landers, a stop is
      proposed for one whose branch is also in the marshal queue (a duplicate) and for the suite-lock holder that
      used under 2 CPU s in 15 min while another lander or the marshal's queue waits; the marshal, its own lander
      and any lander making progress are kept (see the (f) block).

  supervisor.py pass [--session SID] [--terminal T] [--cwd DIR] [--event turn|tick] [--dry-run] [--json]
  supervisor.py apply <id>          (the owner's visible stop or re-queue; re-verifies the proof first)
  supervisor.py proposals [--session SID]
  supervisor.py hook                (stdin: the hook payload)
  supervisor.py summary | kpi [--json] | session-line

State: $AGENT_SUPERVISOR_STATE, else ~/.agents/state/supervisor. AGENT_SUPERVISOR=off makes a pass propose
nothing and `apply` refuse. Private process inspection: only pid, ppid, pgid, tpgid and the executable name are read,
never arguments. Standard library only; Python 3.9+.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import signal
import shlex
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import atomic_file  # noqa: E402

HOME = Path(os.path.expanduser("~"))
TTL_MIN = float(os.environ.get("AGENT_SUPERVISOR_TTL_MIN", "30"))
QUEUED_MAX_H = 6.0
GRACE_S = float(os.environ.get("AGENT_SUPERVISOR_GRACE_S", "10"))
STALL_MIN = 30.0
RESTART_MAX, RESTART_PERIOD_H = 3, 6.0
KPI_STALE_H = 1.0
DEBOUNCE_S = 300
SESSION_LINE_LATE_H = 3.0
LOOKBACK_D = 7
LOG_KEEP = 2000
SID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TASK_RE = re.compile(r"^b[a-z0-9]+$")
PR_NAMED = re.compile(r"(?:^|[^0-9A-Za-z])(?:pr-?|#)([0-9]{2,6})(?![0-9])", re.I)
FLEET = "_fleet"
SHELLS = {"zsh", "bash", "sh", "dash", "fish"}


def now():
    fixed = os.environ.get("AGENT_SUPERVISOR_NOW")
    return float(fixed) if fixed else time.time()


def state_dir() -> Path:
    return Path(os.environ.get("AGENT_SUPERVISOR_STATE") or HOME / ".agents" / "state" / "supervisor")


def tasks_roots() -> list:
    """Where Claude Code writes background shell output: <tmp>/claude-<uid>."""
    if os.environ.get("AGENT_SUPERVISOR_TASKS_ROOT"):
        return [Path(os.environ["AGENT_SUPERVISOR_TASKS_ROOT"])]
    uid = os.getuid()
    seen, out = set(), []
    for base in ("/private/tmp", "/tmp", "/var/tmp", os.environ.get("TMPDIR", "")):
        if base:
            p = Path(base) / f"claude-{uid}"
            if p.is_dir() and os.path.realpath(p) not in seen:
                seen.add(os.path.realpath(p))
                out.append(p)
    return out


def capacity_dir() -> Path:
    return Path(os.environ.get("AGENT_SUPERVISOR_CAPACITY_DIR") or HOME / ".agents" / "state" / "local-capacity")


def claude_sessions_dir() -> Path:
    return Path(os.environ.get("AGENT_CLAUDE_SESSIONS_DIR") or HOME / ".claude" / "sessions")


def projects_dir() -> Path:
    return Path(os.environ.get("AGENT_SUPERVISOR_PROJECTS") or HOME / ".claude" / "projects")


# ------------------------------------------------------------------------------------------ observation
def run(cmd, timeout=20, **kwargs):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, **kwargs)
        return r.returncode, r.stdout
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def parse_ps(text: str) -> dict:
    """`ps -A -o pid=,ppid=,pgid=,tpgid=,comm=` -> {pid: {pid, ppid, pgid, tpgid, name}}; name is the basename."""
    out = {}
    for line in (text or "").splitlines():
        m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(-?\d+)\s+(.+?)\s*$", line)
        if m:
            pid = int(m.group(1))
            out[pid] = {"pid": pid, "ppid": int(m.group(2)), "pgid": int(m.group(3)), "tpgid": int(m.group(4)),
                        "name": m.group(5).split("/")[-1]}
    return out


def ps_table() -> dict:
    return parse_ps(run(["ps", "-A", "-o", "pid=,ppid=,pgid=,tpgid=,comm="])[1])


def parse_lsof(text: str) -> dict:
    """`lsof -F pn` -> {path: [pid, ...]}."""
    out, pid = {}, None
    for line in (text or "").splitlines():
        if line.startswith("p"):
            pid = int(line[1:]) if line[1:].isdigit() else None
        elif line.startswith("n") and pid:
            out.setdefault(line[1:], [])
            if pid not in out[line[1:]]:
                out[line[1:]].append(pid)
    return out


def holders_of(paths: list):
    """{path: pids that hold it open}, None when nobody could look."""
    if not paths:
        return {}
    rc, text = run(["lsof", "-F", "pn", "--", *[str(p) for p in paths]], timeout=30)
    return parse_lsof(text) if rc in (0, 1) else None


def cwd_of(pid: int) -> str:
    rc, text = run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-F", "n"])
    for line in text.splitlines():
        if line.startswith("n"):
            return line[1:]
    return ""


def task_files(t: float) -> list:
    """[{path, sid, task, changed}] for each background shell output file of the last LOOKBACK_D days."""
    out = []
    for root in tasks_roots():
        for path in root.glob("*/*/tasks/*.output"):
            sid, task = path.parent.parent.name, path.stem
            if not SID_RE.match(sid) or not TASK_RE.match(task):
                continue
            try:
                changed = path.stat().st_mtime
            except OSError:
                continue
            if t - changed <= LOOKBACK_D * 86400:
                out.append({"path": os.path.realpath(path), "sid": sid, "task": task, "changed": changed})
    return out


def live_beacons(procs: dict, t: float) -> dict:
    """{pid: beacon} of wait beacons whose process runs and whose beat is newer than 2 x every + 60 s."""
    d = Path(os.environ.get("HERDR_WAITS_DIR") or HOME / ".local/state/herdr/waits")
    out = {}
    for f in d.glob("*.json") if d.is_dir() else []:
        try:
            w = json.loads(f.read_text())
            pid, beat, every = int(w["pid"]), float(w["beat"]), float(w.get("every") or 60)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if pid in procs and t - beat <= 2 * every + 60:
            out[pid] = w
    return out


def lease_guard() -> tuple:
    """(pids and pgids holding a heavy lease, workspaces with a stack lease). Unreadable leases protect nothing
    extra; a pass never fails on them."""
    pids, workspaces = set(), []
    d = capacity_dir()
    for f in list(d.glob("lease*.json")) if d.is_dir() else []:
        try:
            lease = json.loads(f.read_text() or "null")
        except (OSError, ValueError):
            continue
        if isinstance(lease, dict):
            for v in (lease.get("pid"), (lease.get("child") or {}).get("pid"), (lease.get("child") or {}).get("pgid")):
                if isinstance(v, int):
                    pids.add(v)
    try:
        stacks = json.loads((d / "stacks.json").read_text() or "{}")
        workspaces = [os.path.realpath(w) for w in stacks] if isinstance(stacks, dict) else []
    except (OSError, ValueError):
        pass
    return pids, workspaces


def live_sessions() -> dict:
    """{session id: claude pid} from ~/.claude/sessions/<pid>.json whose pid still runs."""
    out = {}
    d = claude_sessions_dir()
    for f in d.glob("*.json") if d.is_dir() else []:
        try:
            pid = int(f.stem)
            sid = json.loads(f.read_text()).get("sessionId", "")
            os.kill(pid, 0)
        except (ValueError, OSError, AttributeError):
            continue
        if sid:
            out[sid] = pid
    return out


# ------------------------------------------------------------------------------------------ the rules
def group_members(procs: dict, pgid: int) -> list:
    return [p for p in procs.values() if p["pgid"] == pgid]


def descendants(procs: dict, root: int) -> list:
    kids = {}
    for p in procs.values():
        kids.setdefault(p["ppid"], []).append(p)
    out, stack, seen = [], list(kids.get(root, [])), {root}
    while stack:
        p = stack.pop()
        if p["pid"] in seen:
            continue
        seen.add(p["pid"])
        out.append(p)
        stack.extend(kids.get(p["pid"], []))
    return out


def owned_group(holders: list, procs: dict) -> dict:
    """The process group a stop may signal, or {} with no provable owner.
    Owned: the holder's ancestor that is a direct child of a `claude` process, leads its own group, and is not in
    claude's group. Orphan: no claude above it, the topmost ancestor below pid 1 leads its own group."""
    for pid in holders:
        p, hops = procs.get(pid), 0
        while p and hops < 64:
            parent = procs.get(p["ppid"])
            if parent and parent["name"] == "claude":
                if p["pgid"] == p["pid"] and p["pgid"] != parent["pgid"]:
                    return {"pgid": p["pgid"], "leader": p["pid"], "name": p["name"], "parent": parent["pid"],
                            "orphan": False, "tpgid": p["tpgid"]}
                break
            if p["ppid"] == 1:
                # an orphan: Claude Code ran the task through the user's shell, and that shell outlived claude.
                # Any other process under launchd/init (the Herdr app, a login item) is never one.
                if p["pgid"] == p["pid"] and p["name"].lstrip("-") in SHELLS:
                    return {"pgid": p["pgid"], "leader": p["pid"], "name": p["name"], "parent": p["ppid"], "orphan": True,
                            "tpgid": p["tpgid"]}
                break
            p, hops = parent, hops + 1
    return {}


def classify(item: dict, holders: dict, procs: dict, beacons: dict, t: float, ttl_min: float = None) -> dict:
    """Adds phase finished|working|queued|stale, age_min and group to one task file record."""
    ttl = (TTL_MIN if ttl_min is None else ttl_min) * 60
    held = holders.get(item["path"], [])
    out = dict(item, age_min=round((t - item["changed"]) / 60, 1), group={}, beacon=None)
    if not held:
        return dict(out, phase="finished")
    group = owned_group(held, procs)
    out["group"] = group
    tree = set(held)
    for pid in held:
        tree |= {p["pid"] for p in descendants(procs, pid)}
    if group:
        tree |= {p["pid"] for p in group_members(procs, group["pgid"])}
    beacon = next((beacons[p] for p in sorted(tree) if p in beacons), None)
    if beacon:
        until = float(beacon.get("until") or 0)
        since = float(beacon.get("since") or t)
        if (not until or t < until) and t - since < QUEUED_MAX_H * 3600:
            return dict(out, phase="queued", beacon={"what": beacon.get("what", ""), "reason": beacon.get("reason", "")})
    return dict(out, phase="stale" if t - item["changed"] > ttl else "working")


def decide(item: dict, session: str, live: dict, procs: dict, lease_pids: set, stack_ws: list, cwd=cwd_of) -> str:
    """'stop' (propose it to this session) or the reason a stale task is left alone (`due`, `orphan`, `kept`)."""
    g = item.get("group") or {}
    if not g:
        return "kept: no process group provably owned by the task"
    if g["tpgid"] == g["pgid"]:
        return "kept: foreground of a terminal (interactive)"
    members = {p["pid"] for p in group_members(procs, g["pgid"])} | {g["pgid"]}
    if members & lease_pids:
        return "kept: holds a heavy lease"
    if stack_ws:
        where = os.path.realpath(cwd(g["leader"]) or "/")
        if any(where == w or where.startswith(w.rstrip("/") + "/") for w in stack_ws):
            return "kept: inside a leased stack workspace"
    if g["orphan"]:
        return ("kept: owner session is live" if item["sid"] in live else
                "orphan: an ended session's task; reported, never stopped by the supervisor")
    if session and item["sid"] == session:
        return "stop"
    return "due: owner session is live; its next turn stops it"


def still_owned(g: dict, procs: dict) -> bool:
    """Right before a signal: the leader still runs under the same parent, as the same program, leading the group."""
    p = procs.get(g["leader"])
    return bool(p and p["pgid"] == g["pgid"] == p["pid"] and p["name"] == g["name"]
                and (p["ppid"] == g["parent"] or g["orphan"]))


def stop_group(g: dict, grace_s: float = None, observe=ps_table, kill=os.killpg, sleep=time.sleep) -> str:
    """SIGTERM the group, wait up to grace_s, then SIGKILL what is left. Returns stopped|killed|gone|changed."""
    grace_s = GRACE_S if grace_s is None else grace_s
    if not still_owned(g, observe()):
        return "changed"
    try:
        kill(g["pgid"], signal.SIGTERM)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "changed"
    waited = 0.0
    while waited < grace_s:
        sleep(0.5)
        waited += 0.5
        if not group_members(observe(), g["pgid"]):
            return "stopped"
    if not group_members(observe(), g["pgid"]):
        return "stopped"
    try:
        kill(g["pgid"], signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return "stopped"
    return "killed"


# ------------------------------------------------------------------------------------------ (d) queue workers
def hc(*args, timeout=20):
    import machine_allocator
    done = machine_allocator.run_hc(["hc", *args], lambda argv: run(argv, timeout))
    rc, text = done if isinstance(done, tuple) else (done.returncode, "")
    try:
        return rc, json.loads(text)
    except ValueError:
        return rc, None


def transcript_age_min(pid, t: float):
    """Minutes since the worker's session transcript last changed, or None."""
    try:
        sid = json.loads((claude_sessions_dir() / f"{int(pid)}.json").read_text()).get("sessionId", "")
    except (OSError, ValueError, TypeError):
        return None
    if not SID_RE.match(str(sid)):
        return None
    for f in projects_dir().glob(f"*/{sid}.jsonl"):
        try:
            return (t - f.stat().st_mtime) / 60
        except OSError:
            return None
    return None


def pr_open(number: int, cwd: str) -> bool:
    slug = repo_slug(cwd) if cwd and os.path.isdir(cwd) else ""
    rc, text = run(["gh", *(["-R", slug] if slug else []), "pr", "view", str(number), "--json", "state", "-q", ".state"],
                   timeout=30)
    return rc == 0 and text.strip() == "OPEN"


def repo_slug(cwd: str) -> str:
    rc, url = run(["git", "-C", cwd, "remote", "get-url", "origin"])
    m = re.search(r"github\.com[:/]([^/]+)/([^/\s]+?)(?:\.git)?/?$", url.strip()) if rc == 0 else None
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def restarts(label: str, t: float) -> int:
    return sum(1 for e in read_log() if e.get("kind") == "worker" and e.get("action") == "requeued"
               and e.get("target") == label and t - float(e.get("ts", 0)) < RESTART_PERIOD_H * 3600)


def change_row(label: str, worker: str, change) -> str:
    """change(row) on the queue's list as it stands now, under the lock that every writer of it takes: a list read earlier would take back
    what a round of the queue wrote since. Returns why nothing was written, or ""."""
    import work_queue as queue
    try:
        with queue.queue_lock(timeout=queue.LOCK_WAIT_S):
            rows = queue.alloc.read_parked()
            row = next((r for r in rows if r.get("label") == label and r.get("worker") == worker), None)
            why = "changed" if row is None else change(row)
            if not why:
                queue.write(rows)
            return why or ""
    except BlockingIOError:
        return "the queue is busy"


def stalled_workers(t: float, dry: bool, beacons: dict, procs: dict, session: str = "", terminal: str = "", hc_get=hc,
                    is_open=pr_open) -> list:
    """Propose a re-queue for each stalled queue worker of this session's terminal with an open PR; past the restart
    intensity, move its row to the dead set (a queue-state change: no process is touched)."""
    if not session or not terminal:
        return []  # only the owning session's turn pass looks at its own workers
    try:
        import machine_allocator as alloc
        rows = alloc.read_parked()
    except Exception:  # noqa: BLE001 - no queue on this machine
        return []
    out = []
    for r in rows:
        addr = str(r.get("worker") or "")
        if r.get("state") != "running" or not addr or "/" in addr:
            continue  # not a supervised local worker
        rc, info = hc_get("get", addr, "--json")
        if rc or not isinstance(info, dict) or str(info.get("status")) != "working":
            continue
        if str(info.get("parent") or "") != terminal:
            continue  # another session's worker: never ours to restart
        pid = (info.get("foreground") or {}).get("pid") or info.get("pid")
        age = transcript_age_min(pid, t)
        if age is None or age < STALL_MIN:
            continue
        if pid and any(int(pid) == b or b in {p["pid"] for p in descendants(procs, int(pid))} for b in beacons):
            continue  # a live beacon in its tree: it waits on purpose
        text = " ".join(str(x or "") for x in (r.get("label"), r.get("brief"), info.get("name")))
        nums = sorted({int(n) for n in PR_NAMED.findall(text)})
        cwd = str(info.get("cwd") or "")
        open_prs = [n for n in nums if is_open(n, cwd)]
        if not open_prs:
            continue
        label = str(r.get("label"))
        entry = {"kind": "worker", "target": label, "sid": session, "worker": addr, "pr": open_prs[0],
                 "stalled_min": round(age), "proof": {"worker": addr, "parent": terminal, "pid": pid, "cwd": cwd}}
        if restarts(label, t) >= RESTART_MAX:
            entry.update(action="dead", reason=f"re-queued {RESTART_MAX} times in {RESTART_PERIOD_H:g} h")
            if not dry and not change_row(label, addr, lambda row: row.update(state="dead")):
                append(state_dir() / "dead.jsonl", dict(entry, ts=t))
        else:
            entry.update(action="proposed",
                         reason=f"no transcript line for {round(age)} min with PR #{open_prs[0]} open")
        out.append(entry)
    return out


def requeue_worker(prop: dict, t: float, kill_term=None) -> str:
    """apply for a worker proposal: end the terminal, put its row back to queued with a continue-brief."""
    proof = prop["proof"]
    rc, info = hc("get", proof["worker"], "--json")
    if rc or not isinstance(info, dict) or str(info.get("status")) != "working" or \
            str(info.get("parent") or "") != proof["parent"]:
        return "changed"
    age = transcript_age_min(proof.get("pid"), t)
    if age is None or age < STALL_MIN:
        return "changed"

    def again(row):
        if (kill_term or (lambda a: hc("kill", a)[0]))(proof["worker"]) not in (0, None):
            return "hc kill failed"
        row.update(state="queued", worker=None, at=t,
                   brief=f"Continue PR #{prop['pr']}: the previous worker {proof['worker']} stalled {prop['stalled_min']} "
                         f"min in {proof.get('cwd') or 'its checkout'}; pick up its checkout and branch. "
                         + str(row.get("brief") or ""))
    return change_row(prop["target"], proof["worker"], again) or "requeued"


# ------------------------------------------------------------------------------------------ (f) config landers
# Simon, 2026-12-10: "you can do all of this yourself, so fix the config so that you do everything yourself...
# follow best practices, maybe some of these don't need to get killed". Ten old-code config land checks held or
# queued on the suite lock for 1-2 h, each yielding to load while holding it, and the kill waited on a
# per-kill human approval. Policy, the merge-queue shape (one serial owner; a duplicate or a stuck holder leaves):
#   - a lander that also has its branch in the marshal queue is a duplicate: the marshal lands it; propose its stop;
#   - the suite-lock holder with under LANDER_MIN_CPU_S of CPU in LANDER_STALL_MIN while another lander or the
#     marshal's queue waits is stuck: propose its stop; a suite at work on another machine is not stuck;
#   - anything making progress, the marshal and the marshal's own lander are kept; another live session's lander
#     is logged `due` for that session's own turn; an ended session's lander is reported, never stopped.
# The owning session's agent runs `supervisor.py apply <id>` visibly; the permission system reviews that kill.
LANDER_STALL_MIN = 15.0
LANDER_MIN_CPU_S = 2.0
LAND_LOCKS = ("agent-config-suite.lock*", "agent-config-land.lock")  # one suite lock per machine
INTERPRETERS = re.compile(r"^(?:Python|python3?(?:\.\d+)?)$")


def config_git() -> Path:
    return Path(os.environ.get("AGENT_SUPERVISOR_CONFIG_GIT") or HOME / ".agents" / ".git")


def parse_cputime(text: str) -> float:
    """ps TIME ([[dd-]hh:]mm:ss[.xx]) -> seconds."""
    text = text.strip()
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        days = int(d) if d.isdigit() else 0
    secs = 0.0
    for part in text.split(":"):
        try:
            secs = secs * 60 + float(part)
        except ValueError:
            return 0.0
    return days * 86400 + secs


def cpu_seconds(pids) -> float:
    pids = [str(p) for p in pids]
    if not pids:
        return 0.0
    rc, text = run(["ps", "-o", "time=", "-p", ",".join(pids)])
    return sum(parse_cputime(x) for x in text.splitlines() if x.strip())


def branch_of(cwd: str) -> str:
    rc, out = run(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"]) if cwd else (1, "")
    return out.strip() if rc == 0 else ""


def lander_group(pid: int, procs: dict) -> dict:
    """The group a lander stop signals: the session task group above it (owned_group), else a lander started
    detached whose session is gone: an ancestor (or itself) under pid 1, a shell or Python leading its own group."""
    g = owned_group([pid], procs)
    if g:
        return g
    p, hops = procs.get(pid), 0
    while p and hops < 64:
        if p["ppid"] == 1:
            if p["pgid"] == p["pid"] and (p["name"].lstrip("-") in SHELLS or INTERPRETERS.match(p["name"])):
                return {"pgid": p["pgid"], "leader": p["pid"], "name": p["name"], "parent": 1, "orphan": True,
                        "tpgid": p["tpgid"]}
            return {}
        p, hops = procs.get(p["ppid"]), hops + 1
    return {}


def read_json(path: Path):
    try:
        return json.loads(path.read_text() or "null")
    except (OSError, ValueError):
        return None


def works_elsewhere(info: dict, t: float) -> bool:
    """The suite runs on another machine and its processor time there grew in the last LANDER_STALL_MIN (config-land-check.py)."""
    with contextlib.suppress(KeyError, TypeError, ValueError):
        return t - dt.datetime.fromisoformat(info["remote"]).timestamp() < LANDER_STALL_MIN * 60
    return False


def landers(t: float, session: str, live: dict, procs: dict, dry: bool, holders_fn=None, cwd=None, cpu=None,
            branch=None) -> list:
    holders_fn, cwd, cpu, branch = holders_fn or holders_of, cwd or cwd_of, cpu or cpu_seconds, branch or branch_of
    g = config_git()
    paths = [str(path) for name in LAND_LOCKS for path in sorted(g.glob(name))]
    open_by = holders_fn(paths) if paths else {}
    pids = sorted({p for path in paths for p in open_by.get(os.path.realpath(path), open_by.get(path, []))
                   if p in procs})
    samples_path = state_dir() / "landers.json"
    if not pids:
        if not dry:
            samples_path.unlink(missing_ok=True)
        return []
    # {holder's pid: (its lock's record, everyone who has that lock open)}
    suites = {info.get("pid"): (info, open_by.get(os.path.realpath(path), open_by.get(path, [])))
              for path in paths if "suite" in Path(path).name and isinstance(info := read_json(Path(path)), dict)}
    marshal = read_json(g / "agent-config-marshal.lock")
    marshal_tree = set()
    if isinstance(marshal, int) and marshal in procs:
        marshal_tree = {marshal} | {p["pid"] for p in descendants(procs, marshal)}
    queued = {str((read_json(f) or {}).get("branch") or "") for f in (g / "agent-config-land-queue").glob("*.json")} \
        if (g / "agent-config-land-queue").is_dir() else set()
    queued.discard("")
    old = read_json(samples_path) or {}
    samples = {}
    for pid in pids:
        key = f"{pid}:{procs[pid]['name']}"
        tree = [pid] + [p["pid"] for p in descendants(procs, pid)]
        rows = [r for r in old.get(key, []) if t - r[0] <= 2 * 3600] + [[t, cpu(tree)]]
        samples[key] = rows
    if not dry:
        samples_path.parent.mkdir(parents=True, exist_ok=True)
        samples_path.write_text(json.dumps(samples))
    sessions_by_pid = {v: k for k, v in live.items()}
    out = []
    for pid in pids:
        if pid in marshal_tree:
            continue  # the marshal and its own lander: the queue's owner
        b = branch(cwd(pid))
        reason = ""
        if b and b in queued:
            reason = f"duplicate: {b} is in the marshal queue, which lands it"
        elif pid in suites:
            info, at_it = suites[pid]
            rows = samples[f"{pid}:{procs[pid]['name']}"]
            then = [r for r in rows if t - r[0] >= LANDER_STALL_MIN * 60]
            waiting = [p for p in pids if p != pid and p in at_it] or (queued and marshal_tree)
            if then and waiting and rows[-1][1] - then[-1][1] < LANDER_MIN_CPU_S and not works_elsewhere(info, t):
                reason = (f"holds the suite lock with {rows[-1][1] - then[-1][1]:.1f} CPU s in "
                          f"{round((t - then[-1][0]) / 60)} min while another lander waits")
        if not reason:
            continue
        grp = lander_group(pid, procs)
        row = {"kind": "lander", "target": b or f"pid {pid}", "pid": pid, "reason": reason,
               "pgid": grp.get("pgid"), "sid": sessions_by_pid.get(grp.get("parent"), ""),
               "proof": {"pid": pid, "group": grp, "branch": b}}
        if not grp:
            row["action"] = "kept"
            row["reason"] += "; no process group provably owned"
        elif grp["tpgid"] == grp["pgid"]:
            row["action"] = "kept"
            row["reason"] += "; foreground of a terminal"
        elif grp["orphan"]:
            row["action"] = "orphan"
            row["reason"] += "; an ended session's lander: reported, never stopped by the supervisor"
        elif session and row["sid"] == session:
            row["action"] = "proposed"
        else:
            row["action"] = "due"
            row["reason"] += "; its owner session's own turn proposes the stop"
        out.append(row)
    return out


# ------------------------------------------------------------------------------------------ (e) log and reports
def append(path: Path, row: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def read_log(path: Path = None) -> list:
    path = path or state_dir() / "actions.jsonl"
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError):
                out.append(json.loads(line))
    except OSError:
        pass
    return out


def trim_log():
    path = state_dir() / "actions.jsonl"
    rows = read_log(path)
    if len(rows) > LOG_KEEP:
        path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows[-LOG_KEEP:]), encoding="utf-8")


def report_line(e: dict) -> str:
    """One line for the owner's next prompt (applied actions, dead set, orphans). Proposals print from proposed.json."""
    if e["kind"] in ("task", "lander") and e.get("action") in ("stopped", "killed", "gone"):
        return (f"Supervisor: you stopped {e['kind']} {e['target']} (process group {e.get('pgid')}, "
                f"{e['action']}): {e.get('reason', '')}".rstrip(": ") + ".")
    if e.get("action") == "orphan":
        return (f"Supervisor: {e['kind']} {e['target']} belongs to an ended session and is stale "
                f"({e.get('reason', '')}); the supervisor does not stop it. Stop it yourself only after checking it.")
    if e["kind"] == "worker" and e.get("action") == "dead":
        return (f"Supervisor gave up on {e['target']} (PR #{e['pr']}): {e['reason']}; it is in the dead set, "
                f"look at its worker {e['worker']}.")
    if e["kind"] == "worker" and e.get("action") == "requeued":
        return (f"Supervisor: you re-queued {e['target']} (PR #{e['pr']}); the next idle worker continues it "
                f"(bin/work_queue.py).")
    return ""


def proposals_path() -> Path:
    return state_dir() / "proposed.json"


def read_proposals() -> dict:
    data = read_json(proposals_path())
    return data if isinstance(data, dict) else {}


def write_proposals(data: dict):
    path = proposals_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps(data, sort_keys=True))


def proposal_id(row: dict) -> str:
    import hashlib
    key = json.dumps([row["kind"], row["sid"], row["target"], row.get("pgid") or row.get("worker")], sort_keys=True)
    return hashlib.sha1(key.encode()).hexdigest()[:10]


PROPOSAL_TTL_S = 3600


def proposal_lines(sid: str, t: float = None) -> list:
    t = now() if t is None else t
    mine = [p for p in read_proposals().values() if p.get("sid") == sid and t - p.get("created", 0) < PROPOSAL_TTL_S]
    if not mine:
        return []
    lines = [f"SUPERVISOR: {len(mine)} stop(s) proposed for this session's own work. Run each as its own visible "
             f"command; it re-checks ownership first:"]
    for p in sorted(mine, key=lambda x: x["created"]):
        what = "re-queue worker" if p["kind"] == "worker" else f"stop {p['kind']}"
        lines.append(f"  python3 ~/.agents/bin/supervisor.py apply {p['id']}   # {what} {p['target']}: {p['reason']}")
    return lines


def inbox(sid: str) -> Path:
    return state_dir() / "inbox" / f"{sid}.jsonl"


def take_inbox(sid: str) -> list:
    path = inbox(sid)
    try:
        tmp = path.with_suffix(f".{os.getpid()}.read")
        os.replace(path, tmp)
    except OSError:
        return []
    lines = [json.loads(x).get("line", "") for x in tmp.read_text().splitlines() if x.strip()]
    tmp.unlink(missing_ok=True)
    return [x for x in lines if x]


# ------------------------------------------------------------------------------------------ the pass
def reaper_turn(cwd: str, sid: str):
    """(b): the reaper's debounced run for this session's repo: finished worker terminals end, gone spaces close."""
    if not cwd or not os.path.isdir(cwd):
        return "skipped: no cwd"
    rc, top = run(["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"])
    if rc:
        return "skipped: not a repo"
    root = os.path.dirname(top.strip())
    subprocess.Popen([sys.executable, str(HERE / "session-reaper.py"), "run", "--event", "Supervisor", "--sid", sid,
                      "--repo", root, "--exclude", cwd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    return "started"


@contextlib.contextmanager
def pass_lock(name="pass.lock"):
    state_dir().mkdir(parents=True, exist_ok=True)
    fh = open(state_dir() / name, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        yield False
        return
    try:
        yield True
    finally:
        fh.close()


# A pass starts from whichever chat was typed in; what it launches must not act or write as that chat.
CHAT_IDENTITY = ("HC_TERMINAL_ID", "AGENT_DELEGATED_WORKER", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE")
ASKS_EVERY_S = 30 * 60  # how often this pass offers the check a run; the check itself decides when it is due
PROJECT_ASKS_EVERY_H = 24  # a project's run reads some 900 messages: 22 runs took 180 million tokens in three days (27 Dec 2026)


QUEUE_AUTO_START = False  # Enable only in a later reviewed commit after the first ten launches are checked manually.


WATCH_EVERY_S = 55 * 60  # the server's tick comes once an hour


def watch_pass(t: float, dry: bool, start=subprocess.Popen) -> str:
    """Start the config's own checks in a child of its own, once an hour, on every machine (bin/config_checks.py: watch only).
    It rides on this pass, so it needs no timer; the runner's own lock keeps two runs apart."""
    try:
        import config_checks
        if dry or not (HOME / ".agents" / ".git").exists():
            return "not here"
        kept = config_checks.state() / "started"
        with contextlib.suppress(OSError):
            if 0 <= t - kept.stat().st_mtime < WATCH_EVERY_S:
                return "not due"
        kept.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        kept.touch()
        os.utime(kept, (t, t))
        import config_home
        # A Mac that others own has no timer, and its chats start nothing while none runs: the home machine carries its hour.
        for what in (['config_checks.py', 'run'], *([['session-reaper.py', 'fleet', '--event', 'Hourly', '--no-timer']] if config_home.is_home()[0] else [])):
            start(['nice', '-n', '15', sys.executable, str(HERE / what[0]), *what[1:]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                  stderr=subprocess.DEVNULL, start_new_session=True, env={k: v for k, v in os.environ.items() if k not in CHAT_IDENTITY}, cwd=str(HOME / ".agents"))
    except Exception as error:  # noqa: BLE001 - a watch that can't start never stops the pass
        return type(error).__name__
    return "started"


def repair_pass(dry: bool, start=subprocess.Popen) -> str:
    """A config repair that found no room looks again 10 minutes on (bin/config_repair.py again.json), on these same events and not only on
    the hour. Here only that time is read; the look, with its reading of room, runs in a child of its own."""
    try:
        import config_repair
        if dry or not config_repair.again_due():
            return "not due"
        start(['nice', '-n', '15', sys.executable, str(HERE / 'config_repair.py'), 'work', '--again'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, start_new_session=True, env={k: v for k, v in os.environ.items() if k not in CHAT_IDENTITY}, cwd=str(HERE.parent))
    except Exception as error:  # noqa: BLE001 - a repair that can't start never stops the pass
        return type(error).__name__
    return "started"


ASKS_DOWN_ALARM_S = 6 * 3600  # this long without a good run of the ask check, and its profile's Orchestrator is told


def paying_login(root: str, own: str) -> str:
    """The Claude login folder the ask and plan checks start on: the folder's own. At its soft stop, another plan of the balancer's
    list that is signed in here, whose login is listed for the folder's own profile, with its use read and below its stop. A login
    listed nowhere is unknown and never moved to. With none, its own, and the run says why it failed."""
    try:
        import boundaries
        return other_plan([boundaries.folder_profile(root)], own)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return own


def other_plan(names, own: str) -> str:
    """`own`, or at its soft stop the login folder of another plan that each of these profiles lists (bin/ask_audit.py pays asks here too)."""
    try:
        import boundaries, quota_resume, subscription_balance as balance
        people = boundaries.profiles()
        listed = set.intersection(*({a.casefold() for a in people.get(name, {}).get('emails') or []} for name in names))
        if not listed or not quota_resume.soft_stop('claude', folder=own):
            return own
        for sub in balance.load_subs():
            if sub['provider'] != 'anthropic':
                continue
            folder = balance.sub_folder(sub)
            address = str(quota_resume.login_address(folder) or '').casefold()
            if (address in listed and balance.signed_in_here(sub)
                    and quota_resume.claude_windows(folder) and not quota_resume.soft_stop('claude', folder=folder)):
                return folder
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return own


def asks_alarm(root, t: float, send) -> None:
    """Once per outage, its Orchestrator is told that the ask check of this folder has failed for six hours with no good run
    between, or has not run at all: its last good run is over a day old and six hours after a pass offered it nothing has run.
    Failures count from the first one: the check runs hours apart, so one failed run after a quiet stretch is no outage."""
    import auditor
    runs = auditor.check_runs(root)
    if not runs:
        return
    good = max((r['at'] for r in runs if r.get('ok')), default=None)
    failed = not runs[-1].get('ok')
    if not failed and t - good < auditor.STALE_S:
        return
    stamp = state_dir() / 'asks-alarm.json'
    told, key = read_json(stamp) or {}, str(Path(root).resolve())  # by folder: one profile can have two, each with its own outage
    if key in told and (good is None or told[key] > good):
        return
    day = lambda at: time.strftime('%d %b %H:%M', time.localtime(at))  # noqa: E731
    if failed:
        since = min((r['at'] for r in runs if good is None or r['at'] > good), default=t)
        if t - since < ASKS_DOWN_ALARM_S:
            return
        what = f"every run of the check has failed since {day(since)} ({runs[-1].get('error') or 'some model calls failed'})"
    else:  # the first pass after a quiet stretch starts the check; only one that changed nothing is an outage
        seen = f'offered:{root}'
        if told.get(seen, [None])[0] != good:
            atomic_file.write_text(stamp, json.dumps({**told, seen: [good, t]}))
            return
        if t - told[seen][1] < ASKS_DOWN_ALARM_S:
            return
        what = f"no run of the check has finished since {day(good)}, no good run for over a day"
    text = (f"His asks are not being checked: {what}. Nothing is closed or hidden by this. "
            'The runs: python3 ~/.agents/bin/ask_audit.py report')
    if send(Path(root), text) is not False:  # nobody there: the next pass tries again
        atomic_file.write_text(stamp, json.dumps({**told, key: t}))


def asks_pass(t: float, cwd: str, dry: bool, start=subprocess.Popen, kind='asks', send=None) -> str:
    """Offer an existing detached project check after the machine-wide pass lock is released; home only.
    kind 'config' is the ask and plan check of the config repo itself, which needs no project folder and writes a row per missed ask."""
    import config_home
    config = HOME / ".agents"
    if dry or not (cwd or kind == 'config') or not config_home.is_home()[0]:
        return "not here"
    if kind == 'config':
        root = config if config.is_dir() else None
    else:
        top = run(["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"])[1].strip()
        root = Path(top).parent if top.endswith("/.git") else None
    if not root or kind == 'asks' and root.resolve() == config.resolve():
        return "not here"
    stamp = state_dir() / ('queue-pass.json' if kind == 'queue' else 'asks-pass.json')
    stamp.parent.mkdir(parents=True, exist_ok=True)
    with stamp.with_suffix('.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 'not due'
        kept = read_json(stamp) or {}
        if 0 <= t - kept.get(str(root), 0) < ASKS_EVERY_S:
            return "not due"
        checks={'asks':('ask_audit.py','auditor.py'),'config':('ask_audit.py','auditor.py'),'queue':('supervisor.py',)}[kind]
        env={k:v for k,v in os.environ.items() if k not in CHAT_IDENTITY}
        if kind != 'queue':  # the folder's own login pays, whoever's chat had its turn; ask_audit.py names the login of each ask itself
            import boundaries
            if profile := boundaries.folder_profile(str(root)):
                env.pop('CLAUDE_CONFIG_DIR', None)
                env.update(v.split('=', 1) for v in boundaries.login_env(profile, 'claude'))
            for key in boundaries.KEY_ENV['claude']:  # a key or token would pay instead of the folder's login
                env.pop(key, None)
            own = env.get('CLAUDE_CONFIG_DIR', '')
            if (login := paying_login(str(root), own)) != own:
                env.pop('CLAUDE_CONFIG_DIR', None)
                env.update({'CLAUDE_CONFIG_DIR': login} if login else {})
            try:
                asks_alarm(root, t, send or overdue_send)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
                pass  # the check still starts; the next pass tries the alarm again
        try:
            for check in checks:
                command=[sys.executable,str(HERE/check),'queue-check' if kind=='queue' else 'tick']
                more={'config':['--file'],'asks':['--every',str(PROJECT_ASKS_EVERY_H)]}.get(kind,[]) if check=='ask_audit.py' else []
                start(['nice','-n','15',*command,*more,'--root',str(root)],stdin=subprocess.DEVNULL,
                      stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True,env=env,cwd=str(root))
        except OSError as error:
            return type(error).__name__
        atomic_file.write_text(stamp,json.dumps({**kept,str(root):t}))
    return 'started'


def queue_result_path(root):
    return state_dir() / 'queue-results' / (hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()+'.json')


def queue_result(root):
    """Read the queue in a detached child, then notify the session that works it about changed actionable work only: the
    standing Sub-orchestrator, else the project's Orchestrator; for the config repository its own Sub-orchestrator and nobody else."""
    import config_home
    if not config_home.is_home()[0]:
        return {'status':'not here'}
    import agent_roles
    import obligations
    import worker_liveness
    root = str(Path(root).resolve())
    path = queue_result_path(root)
    previous = read_json(path) or {}
    env = {k:v for k,v in os.environ.items() if k != 'HC_TERMINAL_ID'}
    rc, output = run([sys.executable,str(HERE/'work_queue.py'),'check','--json','--root',root],
                     timeout=120,env=env,cwd=root)
    row = dict(root=root,at=now(),status='error', **{k:previous[k] for k in ('last_told','last_target','last_birth','last_version','generation') if k in previous})
    try:
        report = json.loads(output)
        if rc not in (0,1) or not isinstance(report.get('findings'),list) or not isinstance(report.get('actionable'),list) or not isinstance(report.get('actionable_keys'),list):
            raise ValueError('invalid read-only queue report')
        row.update(report=report, **{k:previous[k] for k in ('last_told','last_target','last_birth','generation') if k in previous})
        actionable = report['actionable']
        if not actionable:
            row['status']='idle'
        else:
            generation = previous.get('generation',0) + int(previous.get('status')=='idle')
            row['generation']=generation
            version = hashlib.sha256(json.dumps([generation,QUEUE_AUTO_START,report['actionable_keys']],sort_keys=True).encode()).hexdigest()[:12]
            mode = ('From your own native terminal, run `'+shlex.join([sys.executable,str(HERE/'work_queue.py'),'check','--apply','--root',root])+'`; retain every existing hold.' if QUEUE_AUTO_START else
                    'Automatic starts are off. Check the first ten launches manually before a later reviewed enablement.')
            body = ('[from supervisor queue audit] Review the changed queue audit for '+Path(root).name+'.\n- '+str(actionable[0])[:200]+
                    '\n- '+str(len(actionable))+' actionable finding(s); full report '+str(path)+' (version '+version+').\n- '+mode)
            profile,owner = agent_roles.profile_here(root)
            roles = agent_roles.load()
            lead = roles.get(agent_roles.SUB) or {}
            standing = lead.get('standing_area') if lead.get('takes_rows',True) else ''
            config = obligations.config_repo(root)
            target = (agent_roles.find(roles,obligations.CONFIG_CONTACT,cwd=root,scope='config') if config else
                      standing and agent_roles.find(roles,agent_roles.SUB,profile=profile,owner=owner,cwd=root,area=standing)
                      or agent_roles.find(roles,'orchestrator',profile=profile,owner=owner,cwd=root))
            who = 'config Sub-orchestrator' if config else 'project Orchestrator'
            import scheduled_tasks
            if target:
                target = scheduled_tasks.native_parent(target['address'],target.get('created_ms'))
            if not target:
                row.update(status='waiting',waiting='No live '+who+' for '+root+'; queue stays unchanged and no worker starts.')
            elif previous.get('last_version')==version and previous.get('last_target')==target['address'] and previous.get('last_birth')==target['created_ms']:
                row['status']='unchanged'
            else:
                result = worker_liveness.dispatch(target['address'],body)
                if result.get('delivered'):
                    row.update(status='told',last_told=body,last_target=target['address'],last_birth=target['created_ms'],last_version=version)
                else:
                    row.update(status='pending' if result.get('pending') else 'waiting',
                               waiting=who[0].upper()+who[1:]+' '+target['address']+' has not received this queue audit; retry next pass.')
    except (OSError,ValueError,KeyError,TypeError) as error:
        row.update(waiting='Queue audit could not be read or delivered: '+type(error).__name__)
    path.parent.mkdir(parents=True,exist_ok=True)
    atomic_file.write_text(path,json.dumps(row))
    return row


NOTICE_AGAIN_S = 86400  # the same words to the same chat, or a second notice while it never took the first


def notice(text, role, send, **where):
    """The one door of every list and notice a program sends to a lead. True: it has it. False: nothing was typed, the next pass builds a fresh
    one. 'pending': typed, not yet taken. The same words reach a chat once a day, a chat that has not taken its last notice gets no second one, and
    one whose plan is used up gets none before its reset. 31 Dec 2026 to 2 Jan 2027: one note of four lines was typed 92 times into a chat with an
    empty plan, because a send without a receipt ended in an error and nobody noted that it had been typed."""
    import agent_roles, boundaries, merge_record, obligations, quota_resume, worker_liveness
    roles, t = agent_roles.load(), now()
    chat = agent_roles.find(roles,role,**where) or {}
    address, path = str(chat.get('address') or role), state_dir()/'notices.json'
    key = f"{address}@{chat.get('created_ms') or ''}"
    told = {k: kept for k, v in (read_json(path) or {}).items() if (kept := {d: x for d, x in v.items() if t-x['at'] < NOTICE_AGAIN_S})}
    mine, words = told.get(key) or {}, hashlib.sha256(' '.join(text.split()).encode()).hexdigest()[:16]
    waits = {d: x for d, x in mine.items() if not x['taken']}
    session = waits and '/' not in address and merge_record.terminal_session(address,[home/'sessions' for home in worker_liveness.login_folders()])
    for one in waits.values():
        one['taken'] = bool(session) and worker_liveness.taken(address,one['text'],one['at'],session)
    # a chat of another machine or program shows nobody what it took: there the usual gap between two summaries decides
    mine = {d: x for d, x in mine.items() if x['taken'] or session or t-x['at'] < obligations.ALERT_GAP_S}
    unread = [d for d, x in mine.items() if not x['taken']]
    runtime = 'codex' if 'codex' in str(chat.get('agent') or '') else 'claude'
    profile = where.get('profile') or (chat.get('labels') or {}).get('profile') or agent_roles.profile_here(where['cwd'])[0]
    if words in mine or unread:
        got = 'pending' if words in unread else True if words in mine else False
    elif quota_resume.soft_stop(runtime,folder=boundaries.login_home(profile,runtime) if runtime == 'claude' else None,model=''):
        got = False
    else:
        try:
            code = send()[0]
        except SystemExit:  # typed, and no receipt came: the chat's own file says later whether it took it
            code = 2
        got = 'pending' if code in (2,agent_roles.KEPT) else code == 0
        if got:
            mine[words] = dict(at=t,text=text,taken=got is True)
    if mine:
        told[key] = mine
    path.parent.mkdir(parents=True,exist_ok=True)
    atomic_file.write_text(path,json.dumps(told),mode=0o600)
    return got


def overdue_send(root, text, target=None):
    """Resolve the receiver at send time: a Sub-orchestrator for area:<profile>:<area>, else the Orchestrator of the
    target profile or the project's own; start nobody unattended.
    True: delivered. False: nothing was typed. 'pending': typed, not yet confirmed."""
    import agent_roles, obligations
    rc, native = run(['git','-C',str(root),'rev-parse','--show-toplevel'])
    if rc or Path(native.strip()).resolve() != Path(root).resolve(): return False
    roles = agent_roles.load()
    if str(target or '').startswith(obligations.AREA_TARGET):
        profile, area = target[len(obligations.AREA_TARGET):].split(':', 1)
        facts = agent_roles.boundaries.profiles().get(profile) or {}
        if not agent_roles.find(roles,agent_roles.SUB,profile=profile,owner=bool(facts.get('owner')),cwd=str(root),area=area): return False
        return notice(text,agent_roles.SUB,cwd=str(root),profile=profile,area=area,
                      send=lambda: agent_roles.send(roles,agent_roles.SUB,str(root),text,area=area,target_profile=profile,wake=False))
    if target == obligations.CONFIG_LEAD:  # what a program made never reaches an Orchestrator: with no config lead it waits
        if not agent_roles.find(roles,obligations.CONFIG_CONTACT,cwd=str(root),scope='config'): return False
        return notice(text,obligations.CONFIG_CONTACT,cwd=str(root),scope='config',
                      send=lambda: agent_roles.send(roles,obligations.CONFIG_CONTACT,str(root),text,scope='config',wake=False))
    if target == obligations.AFTER_MERGE_OWNER:  # by role; with none live the Orchestrator is told to start one, not to do it
        profile, owner = agent_roles.profile_here(str(root))
        area = obligations.AFTER_MERGE_AREA
        if agent_roles.find(roles,'sub-orchestrator',profile=profile,owner=owner,cwd=str(root),area=area):
            return notice(text,'sub-orchestrator',cwd=str(root),profile=profile,owner=owner,area=area,
                          send=lambda: agent_roles.send(roles,'sub-orchestrator',str(root),text,area=area,wake=False))
        text = ('[from obligation safety net] No after-merge Sub-orchestrator is live (role sub-orchestrator, area after-merge). Start it: python3 '
                '~/.agents/bin/agent_roles.py start sub-orchestrator --area after-merge --cwd <repo> "<brief>"\n' + text)
        target = None
    if obligations.config_repo(root) and not target:  # no Orchestrator lives there as a rule: two rows were tried 116 times on the morning of 24 Dec 2026, never told
        profile, owner = agent_roles.profile_here(str(root))
        if not agent_roles.find(roles,'orchestrator',profile=profile,owner=owner,cwd=str(root)): target = obligations.CONFIG_CONTACT
    if target == obligations.CONFIG_CONTACT:  # nobody there: config work is every profile's, so any Orchestrator hears it
        if agent_roles.find(roles,target,cwd=str(root),scope='config'):
            return notice(text,target,cwd=str(root),scope='config',
                          send=lambda: agent_roles.send(roles,target,str(root),text,scope='config',wake=False))
        target = next((name for name,facts in agent_roles.boundaries.profiles().items()
                       if name in agent_roles.boundaries.pass_profiles() and agent_roles.find(roles,'orchestrator',profile=name,owner=bool(facts.get('owner')),cwd=str(root))),None)
        if not target: return False
    if target:
        profile, owner = target, bool(agent_roles.boundaries.profiles()[target].get('owner'))
    else:
        profile, owner = agent_roles.profile_here(str(root))
    if not agent_roles.find(roles,'orchestrator',profile=profile,owner=owner,cwd=str(root)): return False
    return notice(text,'orchestrator',cwd=str(root),profile=profile,owner=owner,
                  send=lambda: agent_roles.send(roles,'orchestrator',str(root),text,**({'target_profile':target} if target else {})))


def overdue_pass(t, cwd='', dry=False, send=overdue_send):
    """A separate empty mutex serializes notifications, never the main pass or a project's journal. The chat that started the pass is the
    sender, so it handles its own profiles alone (27 Dec 2026: a work project's list came from a personal chat). Any other list is neither
    built nor marked as told: it waits for a chat of its profile. The config's ledger is every profile's, so each takes its own rows there."""
    import boundaries, config_home, obligations
    if dry or not config_home.is_home()[0]: return dict(status='not here')
    with pass_lock('overdue.lock') as got:
        if not got: return dict(status='alerts in flight')
        roots = obligations.named_roots()
        roots.update(Path(p) for p in (read_json(state_dir()/'asks-pass.json') or {}))
        roots.add(HOME/'.agents')
        if cwd:
            rc, common = run(['git','-C',cwd,'rev-parse','--path-format=absolute','--git-common-dir'])
            if not rc and common.strip().endswith('/.git'): roots.add(Path(common.strip()).parent)
        result = dict(status='checked',roots=0,due=0,sent=0,waiting=0,unknown=0,messages=0,attempts=0,held=0,settled=0,typed=0,others=0)
        mine, went = boundaries.pass_profiles(), []
        def out(root, text, *target):  # what really went out is measured here, whatever chose it
            got = send(root, text, *target)
            if got is not False:
                went.append(obligations.receiver_profile(root, *target) in mine)
            return got
        for root in sorted(roots):
            if not (root/obligations.STORE).is_file(): continue
            try:
                if not (obligations.config_repo(root) or obligations.receiver_profile(root) in mine):
                    result['others'] += 1
                    continue
                result['roots'] += 1
                for key,value in obligations.alert_overdue(root,out,t,mine).items(): result[key] += value
            except (Exception,SystemExit) as error:  # agent_roles ends with SystemExit; one project never stops the rest
                result['unknown'] += 1
                result.setdefault('reasons',[]).append(f'{root.name}: {failure(error)}')
        if went:
            import orchestrator_log
            orchestrator_log.signal('obligation-lists',sent=len(went),crossed=went.count(False))
        return result


def failure(error):
    from config_events import scrub
    return scrub(f'{type(error).__name__}: {error}',limit=160)


def run_pass(session: str = "", cwd: str = "", event: str = "tick", dry: bool = False, terminal: str = "") -> dict:
    """Observe, decide, and write proposals for `session` only. Never signals a process or ends a terminal."""
    t = now()
    dry = dry or os.environ.get("AGENT_SUPERVISOR") == "off"
    with pass_lock() as got:
        if not got:
            return {"event": event, "skipped": "another pass is running"}
        files = task_files(t)
        procs = ps_table()
        candidates = [f for f in files if t - f["changed"] > 60]  # a file written this minute is working
        holders = holders_of([f["path"] for f in candidates]) or {}
        beacons = live_beacons(procs, t)
        live = live_sessions()
        lease_pids, stack_ws = lease_guard()
        items = [classify(f, holders, procs, beacons, t) for f in candidates]
        result = {"event": event, "session": session, "ts": t, "stale": [], "queued": [], "actions": []}
        for it in items:
            if it["phase"] == "queued":
                result["queued"].append({"task": it["task"], "sid": it["sid"], **(it["beacon"] or {})})
            if it["phase"] != "stale":
                continue
            result["stale"].append({"task": it["task"], "sid": it["sid"], "age_min": it["age_min"]})
            verdict = decide(it, session, live, procs, lease_pids, stack_ws)
            row = {"kind": "task", "target": it["task"], "sid": it["sid"], "age_min": it["age_min"],
                   "pgid": (it["group"] or {}).get("pgid"), "reason": f"no output for {round(it['age_min'])} min",
                   "proof": {"path": it["path"], "group": it["group"]}}
            if verdict == "stop":
                row["action"] = "proposed"
            else:
                row["action"] = verdict.split(":")[0]
                row["reason"] += "; " + verdict.split(":", 1)[1].strip()
            result["actions"].append(row)
        result["actions"] += stalled_workers(t, dry, beacons, procs, session, terminal)
        result["actions"] += landers(t, session, live, procs, dry)
        result["cleanup"] = reaper_turn(cwd, session) if event == "turn" and not dry else "reaper tick"
        over = [x for x in result["stale"] if x["age_min"] >= KPI_STALE_H * 60]
        result["kpi_stale_over_1h"] = len(over)
        if dry:
            for row in result["actions"]:
                if row["action"] == "proposed":
                    row["action"] = "would propose"
            return result
        props = {k: v for k, v in read_proposals().items()
                 if v.get("sid") != session and t - v.get("created", 0) < PROPOSAL_TTL_S}
        hour = {(e.get("target"), e.get("action")) for e in read_log() if t - float(e.get("ts", 0)) < 3600}
        for row in result["actions"]:
            if row["action"] == "proposed":
                row["id"] = proposal_id(row)
                props[row["id"]] = dict(row, created=t)
            if row["action"] == "kept" or (row["target"], row["action"]) in hour:
                continue
            append(state_dir() / "actions.jsonl", {k: v for k, v in dict(row, ts=t, event=event).items() if k != "proof"})
            line = report_line(row)
            if line:
                append(inbox(row.get("sid") or FLEET), {"ts": t, "line": line})
        write_proposals(props)
        (state_dir() / "kpi.json").write_text(json.dumps({"ts": t, "event": event, "stale_over_1h": len(over),
                                                          "items": over[:10]}))
        trim_log()
    checked_at = now()
    try:
        result["overdue_rows"] = overdue_pass(checked_at,cwd,dry)
    except (Exception, SystemExit) as error:  # the pass row and the later checks still run
        result["overdue_rows"] = dict(status="failed", unknown=1, reasons=[failure(error)])
    try:
        import orchestrator_log
        # Another pass holds the alerts: it writes the row. One pass in 27 did, and a check that waits for "checked" failed on it.
        if result["overdue_rows"].get("status") != "alerts in flight":
            orchestrator_log._append([dict(t='supervisor-pass',at=now(),checked_at=checked_at,overdue_rows=result["overdue_rows"])],orchestrator_log.log_path())
    except OSError:
        pass  # Missing telemetry never blocks the existing pass or makes an unknown period look verified.
    result["watch"] = watch_pass(t, dry)
    result["repair"] = repair_pass(dry)
    if not dry:
        import host_platform
        result["room"] = host_platform.room().get("text")  # a server paces itself also while no other machine reads it
    result["asks"] = asks_pass(t, cwd, dry)
    result["config_asks"] = asks_pass(t, cwd, dry, kind="config")
    result["queue_check"] = asks_pass(t, cwd, dry, kind="queue")
    return result


def apply(pid_: str, t: float = None, observe=None, stop=None, kill_term=None) -> tuple:
    """The owner's visible action on one proposal: re-verify the proof on a fresh process table, then act.
    Returns (exit code, line)."""
    t = now() if t is None else t
    if os.environ.get("AGENT_SUPERVISOR") == "off":
        return 1, "supervisor is off (AGENT_SUPERVISOR=off): nothing applied"
    props = read_proposals()
    prop = props.get(pid_)
    if not prop or t - prop.get("created", 0) >= PROPOSAL_TTL_S:
        return 1, f"no live proposal {pid_}: run `supervisor.py proposals` for the current list"
    observe, stop = observe or ps_table, stop or stop_group
    if prop["kind"] == "worker":
        outcome = requeue_worker(prop, t, kill_term)
    else:
        g = prop["proof"]["group"]
        procs = observe()
        ok = still_owned(g, procs)
        if ok and prop["kind"] == "task":
            path = prop["proof"]["path"]
            try:
                ok = t - os.stat(path).st_mtime > TTL_MIN * 60
            except OSError:
                ok = False
            members = {p["pid"] for p in group_members(procs, g["pgid"])}
            held = set((holders_of([path]) or {}).get(path, []))
            ok = ok and bool(held & (members | {d["pid"] for m in members for d in descendants(procs, m)}))
        if ok and prop["kind"] == "lander":
            ok = prop["proof"]["pid"] in procs and procs[prop["proof"]["pid"]]["pgid"] == g["pgid"]
        outcome = stop(g, observe=observe) if ok else "changed"
    props.pop(pid_, None)
    write_proposals(props)
    row = {k: v for k, v in prop.items() if k not in ("proof", "id", "created")}
    row.update(action=outcome, ts=t, event="apply")
    append(state_dir() / "actions.jsonl", row)
    if outcome == "changed":
        return 1, f"not applied: {prop['kind']} {prop['target']} changed since it was proposed (finished, moved or no longer stale)"
    return (0 if outcome in ("stopped", "killed", "gone", "requeued") else 1), (report_line(row) or f"{outcome}")


# ------------------------------------------------------------------------------------------ hook and readouts
def hook(payload: dict) -> str:
    """UserPromptSubmit/SessionStart: start a detached pass at most every DEBOUNCE_S for this session; on a prompt, return
    this session's report lines (and the fleet's, in a session that is not a delegated worker) and its pending
    proposals, each with the `apply` command its agent runs in quiet context."""
    if payload.get("hook_event_name") not in ("UserPromptSubmit", "SessionStart") or os.environ.get("AGENT_SUPERVISOR") == "off":
        return ""
    sid = str(payload.get("session_id") or "")
    if not SID_RE.match(sid):
        return ""
    stamp = state_dir() / "stamps" / sid
    try:
        fresh = now() - stamp.stat().st_mtime < DEBOUNCE_S
    except OSError:
        fresh = False
    if not fresh:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "pass", "--event", "turn", "--session", sid,
                          "--cwd", str(payload.get("cwd") or ""), "--terminal", os.environ.get("HC_TERMINAL_ID", "")],
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    if payload.get("hook_event_name") != "UserPromptSubmit":
        return ""
    lines = take_inbox(sid)
    if os.environ.get("AGENT_DELEGATED_WORKER") != "1":
        lines += take_inbox(FLEET)
    import obligations
    text = obligations.quiet_context(obligations._root(payload.get("cwd")), sid, "supervisor", lines[:8] + proposal_lines(sid)[:9])
    return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}) if text else ""


def summary(t: float = None) -> str:
    """The day's line for the orchestrator's status."""
    t = now() if t is None else t
    day = [e for e in read_log() if t - float(e.get("ts", 0)) < 86400]
    applied = sum(1 for e in day if e.get("event") == "apply" and e.get("action") in ("stopped", "killed", "gone"))
    proposed = sum(1 for e in day if e.get("action") == "proposed")
    due = sum(1 for e in day if e.get("action") == "due")
    orphans = sum(1 for e in day if e.get("action") == "orphan")
    requeued = sum(1 for e in day if e.get("kind") == "worker" and e.get("action") == "requeued")
    dead = sum(1 for e in day if e.get("kind") == "worker" and e.get("action") == "dead")
    ended = closed = 0
    reaper_log = HOME / ".agents" / "state" / "session-reaper" / "log.jsonl"
    import obligations
    for e in read_log(Path(os.environ.get("AGENT_SUPERVISOR_REAPER_LOG") or reaper_log)):
        if t - (obligations._local(e.get("at")) or 0) < 86400:  # session-reaper.py writes ISO times
            ended += len((e.get("workers") or {}).get("ended") or [])
            closed += len((e.get("spaces") or {}).get("closed") or [])
    k = kpi_state()
    over = k.get("stale_over_1h", 0) if k else "unknown"
    waits = [read_json(p) or {} for p in (state_dir()/'queue-results').glob('*.json')]
    pending = ' '.join(row.get('waiting','') for row in waits if row.get('status') in ('waiting','pending','error'))
    return (f"Supervisor (24 h): {proposed} stop(s) proposed, {applied} applied by their owner, {due} left for their "
            f"live owner, {orphans} orphan(s) reported, {requeued} worker(s) re-queued, {dead} in the dead set, {ended} "
            f"finished worker(s) ended, {closed} space(s) closed; stale items over 1 h now: {over} (SLO 0)."
            + (" Queue audit: " + pending if pending else "") + noticed_line(t))


def noticed_line(t: float) -> str:
    """Yesterday's misses in what reached Simon (bin/noticed.py); an unreadable record never costs the day's line."""
    try:
        import noticed
        said = noticed.line(t)
        return " " + said if said else ""
    except Exception:  # noqa: BLE001
        return ""


def kpi_state() -> dict:
    try:
        return json.loads((state_dir() / "kpi.json").read_text())
    except (OSError, ValueError):
        return {}


def session_line(t: float = None) -> str:
    t = now() if t is None else t
    k = kpi_state()
    if not k:
        return ""
    if t - float(k.get("ts", 0)) > SESSION_LINE_LATE_H * 3600:
        return (f"SUPERVISOR: no supervisor pass for {round((t - float(k['ts'])) / 3600)} h, so stale tasks are not "
                f"being stopped; run `python3 ~/.agents/bin/supervisor.py pass` once and check its output.")
    n = int(k.get("stale_over_1h") or 0)
    if not n:
        return ""
    return (f"SUPERVISOR KPI MISSED: {n} stale item(s) older than 1 h (SLO 0, KPIS.md). Each belongs to a live "
            f"session whose next prompt lists the proposed stop; `python3 ~/.agents/bin/supervisor.py proposals` "
            f"shows them all.")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pass")
    p.add_argument("--session", default="")
    p.add_argument("--cwd", default="")
    p.add_argument("--terminal", default="")
    p.add_argument("--event", default="tick")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")
    q = sub.add_parser("queue-check")
    q.add_argument("--root",required=True)
    sub.add_parser("hook")
    ap_ = sub.add_parser("apply")
    ap_.add_argument("id")
    pr = sub.add_parser("proposals")
    pr.add_argument("--session", default="")
    sub.add_parser("summary")
    k = sub.add_parser("kpi")
    k.add_argument("--json", action="store_true")
    sub.add_parser("session-line")
    a = ap.parse_args(argv)
    if a.cmd == "queue-check":
        print(json.dumps(queue_result(a.root)))
        return 0
    if a.cmd == "hook":
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            return 0
        text = hook(payload if isinstance(payload, dict) else {})
        if text:
            print(text)
        return 0
    if a.cmd == "pass":
        with contextlib.suppress(OSError):
            os.nice(10)
        r = run_pass(a.session, a.cwd, a.event, a.dry_run, a.terminal)
        if a.json or a.dry_run:
            print(json.dumps(r, indent=2, default=str))
        return 0
    if a.cmd == "apply":
        code, line = apply(a.id)
        print(line)
        return code
    if a.cmd == "proposals":
        rows = [p for p in read_proposals().values() if not a.session or p.get("sid") == a.session]
        for p in sorted(rows, key=lambda x: x.get("created", 0)):
            print(f"{p['id']}  {p['sid'][:8]}  {p['kind']} {p['target']}: {p['reason']}")
        return 0
    if a.cmd == "summary":
        print(summary())
        return 0
    if a.cmd == "kpi":
        k = kpi_state()
        print(json.dumps(k) if a.json else f"stale items older than 1 h: {k.get('stale_over_1h', 'unknown')}")
        return 1 if k.get("stale_over_1h") else 0
    line = session_line()
    if line:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
