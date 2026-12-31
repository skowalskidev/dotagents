#!/usr/bin/env python3
"""One merge-queue owner for config landings: agents enqueue a reviewed branch and exit; one marshal lands.

Before (2026-12-10): every session ran its own `config-land-check.py --reviewed` and waited on the suite and
landing locks for hours; ten finished branches waited 2-3 h, each lander a live process holding a turn.
After: the mainstream merge-queue shape (GitHub merge queue, bors/homu, Zuul gate pipeline): one serial
owner of the queue takes each entry, derived priority first, FIFO within a priority, runs the land
check, records the result and keeps going until the queue is empty, so an agent hands off in one command and its session can end.
LANDINGS_AT_ONCE entries are checked at the same time; each lands when its own check is green, one push at a time (the landing lock).

  --root <worktree> enqueue --reviewed <sha256>
            the reviewed `config-land-check.py --diff` hash of a clean config-update/* worktree. Writes one entry
            (branch, worktree, head, hash, finished and enqueued times) to <git-common-dir>/agent-config-land-queue/,
            marks the branch `queued` in bin/config_branches.py (so the owner's Stop gate lets it go) and starts
            the marshal, detached, when none runs. Prints the queue position and the marshal log.
  withdraw --branch config-update/NAME --reason TEXT
            refuses only while this branch has an active operation; otherwise records and removes its queued attempt;
            preserves its branch/worktree. Never unlink an entry or edit its handed-off worktree to cancel it.
  marshal   the serial owner (one per machine: a non-blocking flock on agent-config-marshal.lock; a second start
            exits 0). Per entry: refuse a head that moved since review (blocked: re-run --diff, enqueue again),
            run the branch's own bin/config-land-check.py --reviewed with a long lock wait, then on exit 0 record
            the landed sha and remove the merged worktree and branch; exit 75 (lock or load) goes back in the
            queue up to MAX_ATTEMPTS; any other exit records `config_branches.py block` with the log path, and the
            marshal moves on. Every outcome appends to agent-config-land-history.jsonl.
            Post-merge is coalesced: each landing only records its sha as pending a full suite, and the marshal
            runs ONE `config-land-check.py --post-merge-pending` for all of them, when nothing is queued or one waited 10 min.
            It runs beside the next landings, so none waits for it.
  kick      start the marshal, detached, when entries or pending post-merge landings wait and none runs (after a
            reboot); prints its pid.
  status    the marshal pid, the queue in landing order, the landings pending a post-merge and the last landings.
  lag       the KPI (KPIS.md): finished (last commit) to landed, minutes, p50/p90 over --days, SLO p90 <= 30.
  numbers   start to live and tokens per landing, open branches, wait, quick-check breaks, full-run breaks and full runs per landing over --days.
  waiting   unlanded config-update/* branches whose last commit is over --minutes old (default 60), with their
            queue state; hooks/config-status.sh prints them as a SessionStart warning.

AGENT_MARSHAL_LAND_CMD and AGENT_MARSHAL_POST_MERGE_CMD replace the land-check and post-merge commands (tests);
AGENT_MARSHAL_FOREGROUND=1 makes enqueue run the marshal in-process instead of detached (tests).
"""
import argparse
import base64
import concurrent.futures
import re
import tempfile
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import atomic_file  # noqa: E402
import config_branches as cb  # noqa: E402
import nightly_landing  # noqa: E402

QUEUE = "agent-config-land-queue"
HISTORY = "agent-config-land-history.jsonl"
MARSHAL_LOCK = "agent-config-marshal.lock"
MARSHAL_LOG = "agent-config-marshal.log"
EXIT_RETRY = 75
MAX_ATTEMPTS = 3
LANDINGS_AT_ONCE = 2  # the account runs 20 jobs at once at GitHub, one check takes 8 and so does the follow-up run
RETRY_AFTER_S = 300
LAND_TIMEOUT_S = 6 * 3600
POST_MERGE_TIMEOUT_S = 4 * 3600
LOCK_WAIT_S = 4 * 3600
LAG_SLO_MIN = 30
WAIT_WARN_MIN = 60
FULL_RUN_WAIT_S = 600  # a landing waits at most this long for the full run while others are queued
NOTICE_S = 5  # while landings run: how soon the marshal sees a new entry
WAIT_POLL_S = 15  # wait's re-read of the local queue files; local and cheap, never a remote call


_LANDCHECK = None


def landcheck():
    """bin/config-land-check.py as a module: it owns the pending post-merge list and the policy for when to run it."""
    global _LANDCHECK
    if _LANDCHECK is None:
        spec = importlib.util.spec_from_file_location("config_land_check", HERE / "config-land-check.py")
        _LANDCHECK = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_LANDCHECK)
    return _LANDCHECK


def git(root, *args):
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def common(root):
    return Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def live_root(root):
    return common(root).parent


def qdir(root):
    return common(root) / QUEUE


def entry_path(root, branch):
    return qdir(root) / (branch.replace("/", "__") + ".json")


@contextlib.contextmanager
def entry_lock(root, branch, wait=False):
    """Serialize an enqueue, landing or withdrawal of one branch, without waiting on an active lander."""
    folder = qdir(root) / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (branch.replace("/", "__") + ".lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"{branch} has an active queue operation; nothing changed") from error
        yield
    finally:
        os.close(fd)


def now_iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t or time.time()))


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps(data, indent=1))


def entries(root):
    rows = []
    for p in sorted(qdir(root).glob("*.json")) if qdir(root).exists() else []:
        try:
            rows.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            continue
    # Old queued entries are classified lazily too, so a deployment changes their order immediately.
    for e in rows:
        if e.get('priority_head') != e.get('head') or 'priority' not in e:
            e.update(derive_priority(e['root']) if e.get('root') else
                     dict(priority=3, priority_reason='legacy entry without checkout metadata', priority_head=e.get('head')))
    now = time.time()
    retry = float(os.environ.get('AGENT_MARSHAL_RETRY_AFTER_S', RETRY_AFTER_S))
    return sorted(rows, key=lambda e: (bool(e.get('attempts') and e.get('not_before', 0) + retry > now),
                                       e['priority'], e.get('enqueued_at', 0), e['branch']))


LIVE_DOMAINS = (
    ('chat hooks', ('hooks/', 'bin/agent_runtime', 'bin/skill_', 'bin/routing_', 'bin/supervisor'),
     r'\b(?:stop|prompt|hook|chat|visible errors?)\b'),
    ('machine overload', ('bin/worker_launch', 'bin/machine_allocator', 'bin/local-capacity', 'bin/work_queue'),
     r'\b(?:machine|mac|asus|load balancing|overload|paging|thrash|slammed)\b'),
    ('landing blockage', ('bin/config_land_queue', 'bin/config-land-check'),
     r'\b(?:queue|landing|landings|marshal|pipeline)\b'),
)


def derive_priority(root):
    """Derive severity from required correction evidence plus the actual changed paths, never a CLI rank.

    A dated current-session report of a live fault is P1; standing instructions/orders are P2;
    other maintenance is P3. Evidence and path must agree; merely naming a branch 'urgent' buys nothing.
    This is scheduling only: review, ownership, native approval and secret checks are unchanged.
    """
    import datetime as dt
    import re
    head = git(root, 'rev-parse', 'HEAD')
    base = git(root, 'merge-base', 'HEAD', 'origin/main')
    paths = git(root, 'diff', '--name-only', base, 'HEAD').splitlines() if base else []
    bodies = git(root, 'log', '--no-merges', '--format=%B', f'{base}..HEAD') if base else ''
    evidence = '\n'.join(re.findall(r'^Evidence:[^\n]*\n(?:(?!^[A-Z][A-Za-z -]*:).*(?:\n|$))*', bodies, re.M))
    branch = git(root, 'rev-parse', '--abbrev-ref', 'HEAD')
    claimed = cb.load(root, branch).get('claimed_at')
    # An `Evidence:` paragraph names days, not hours; old incidents alone cannot claim live priority.
    since = dt.datetime.fromtimestamp(float(claimed or time.time())).astimezone().date()
    dates = re.findall(r'\b20\d{2}-\d{2}-\d{2}\b', evidence)
    def current_date(day):
        try:
            return since <= dt.date.fromisoformat(day) <= dt.datetime.now().astimezone().date()
        except ValueError:
            return False
    current = any(current_date(day) for day in dates)
    reported = re.search(r'\b(?:Simon|direct correction|reported|live (?:chat|symptom)|this session)\b', evidence, re.I)
    fault = re.search(r'\b(?:errors?|noise|failed|failure|blocked|overload|paging|thrash|slammed|idle|bypass|wait(?:ed|ing)?|refus\w*)\b', evidence, re.I)
    if current and reported and fault:
        for domain, prefixes, words in LIVE_DOMAINS:
            if any(path.startswith(prefixes) for path in paths) and re.search(words, evidence, re.I):
                return dict(priority=1, priority_reason='live reported ' + domain, priority_head=head)
        if paths:
            return dict(priority=1, priority_reason='live reported symptom', priority_head=head)
    if (any(path.startswith(('rules/', 'references/', 'skills/')) or path.startswith('bin/decision_ledger') for path in paths)
            or re.search(r'\bstanding (?:orders?|rules?|instructions?)\b', evidence, re.I)):
        return dict(priority=2, priority_reason='standing instructions or orders', priority_head=head)
    return dict(priority=3, priority_reason='other maintenance', priority_head=head)


def code_digest(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def live_script(repo):
    """The marshal's own script in the live checkout: what main holds after the last landing."""
    script = Path(repo) / "bin" / "config_land_queue.py"
    return script if script.is_file() else Path(__file__).resolve()


def history(root):
    path = common(root) / HISTORY
    try:
        return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]
    except (OSError, ValueError):
        return []


def append_history(root, row):
    with open(common(root) / HISTORY, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def marshal_pid(root):
    """The running marshal's pid, or 0. Reads the lock holder without taking the lock."""
    path = common(root) / MARSHAL_LOCK
    if not path.exists():
        return 0
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return 0
    except BlockingIOError:
        try:
            return int(path.read_text().strip() or 0) or -1
        except (OSError, ValueError):
            return -1
    finally:
        os.close(fd)


def start_marshal(root):
    if marshal_pid(root):
        return marshal_pid(root)
    repo = live_root(root)
    if os.environ.get("AGENT_MARSHAL_FOREGROUND") == "1":
        marshal(repo)
        return os.getpid()
    log = open(common(root) / MARSHAL_LOG, "a", encoding="utf-8")
    cmd = [sys.executable, str(live_script(repo)), "--root", str(repo), "marshal"]
    runtime = Path(repo) / "bin" / "node-runtime.zsh"
    if sys.platform == "darwin" and runtime.is_file():
        cmd = ["/bin/zsh", "-f", "-c", 'source "$1" && shift && exec "$@"',
               "config-marshal", str(runtime), *cmd]
    proc = subprocess.Popen(cmd,
                            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, cwd=str(repo))
    return proc.pid


def unchecked(root):
    """What stops this branch before it waits, or '': a private detail; for one that waits for the human, also checks that never passed.
    Any other is checked once, by its landing, on the tree that lands: a run before the queue as well was half of what a fix waited for."""
    import importlib.util
    script = Path(root) / "bin" / "config-land-check.py"
    if not script.exists() or "def check_branch(" not in script.read_text():
        return ""  # a branch drafted before --check existed: the landing runs everything, as before
    spec = importlib.util.spec_from_file_location("config_land_check", script)
    lc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lc)
    base = git(root, "merge-base", "HEAD", "refs/remotes/origin/main")
    bodies = git(root, "log", "--no-merges", "--format=%B", f"{base}..HEAD")
    problems = lc.receipt_problems(bodies, str(root), lc.changed_files(str(root), base, "HEAD"), base, "HEAD")
    lc.record_receipts(problems)
    if problems:
        return "; ".join(problems)
    if not git(root, "rev-parse", "--abbrev-ref", "HEAD").startswith(cb.BY_HAND):
        return ""
    tree, now = lc.tree_of(str(root)), time.time()  # the yes may come days later, so the pass on this tree counts longer
    now = min(now, max((float(e.get("epoch", 0)) for e in lc._read_passes(os.path.join(lc.common_dir(str(root)), lc.AFFECTED_PASS))
                        if e.get("tree") == tree and now - float(e.get("epoch", 0)) < getattr(lc, "BY_HAND_PASS_S", lc.SUITE_PASS_MAX_AGE_S)), default=now))
    if not lc.affected_pass(str(root), tree, *lc.scope_of(str(root), base, "HEAD", bodies), now=now):
        return "no recorded pass of the criteria it affects on this exact head"
    return ""


def enqueue(root, reviewed, by=""):
    root = Path(root).resolve()
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch.startswith(cb.PREFIX):
        raise ValueError(f"{root} is on {branch or 'no branch'}, not a {cb.PREFIX}* branch")
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError(f"{root} has uncommitted tracked changes; commit them, run --diff again, then enqueue")
    if len(reviewed) != 64 or any(c not in "0123456789abcdef" for c in reviewed):
        raise ValueError("--reviewed takes the 64-hex sha256 that `config-land-check.py --diff` printed")
    started_by, reasons = nightly_landing.gate(root)  # before anything of the branch's own code runs
    if reasons:
        raise ValueError(f"landing refused (started by: {started_by}): " + "; ".join(reasons))
    why = unchecked(root)
    if why:
        raise ValueError(f"not queued: {why}. Run `python3 {root}/bin/config-land-check.py --root {root} --check` in the "
                         "background, fix everything it names in one batch, then enqueue")
    now = time.time()
    head = git(root, "rev-parse", "HEAD")
    with entry_lock(root, branch):
        write_json(entry_path(root, branch), {
            "branch": branch, "root": str(root), "head": head, "reviewed": reviewed, "by": by,
            "finished_at": float(git(root, "log", "-1", "--format=%ct", "HEAD") or now), "enqueued_at": now,
            "attempts": 0, "not_before": 0, "started_by": started_by, **derive_priority(root)})
        data = cb.load(root, branch)
        cb.save(root, branch, dict(data, session=data.get("session") or by, queued_by=by, heartbeat=now, status="queued",
                                   note=f"in the land queue since {now_iso(now)} at {head[:12]}"))
    pid = start_marshal(root)
    order = [e["branch"] for e in entries(root)]
    pos = order.index(branch) + 1 if branch in order else 0
    return branch, pos, len(order), pid


def land_cmd(entry):
    override = os.environ.get("AGENT_MARSHAL_LAND_CMD", "")
    if override:
        return [*shlex.split(override), entry["root"], entry["reviewed"]]
    own = Path(entry["root"]) / "bin" / "config-land-check.py"
    script = own if own.exists() else HERE / "config-land-check.py"
    return ["/usr/bin/python3", str(script), "--root", entry["root"], "--reviewed", entry["reviewed"],
            "--lock-wait", str(LOCK_WAIT_S)]


def note(msg):
    print(f"{now_iso()} marshal: {msg}", flush=True)


def on_main(repo, sha):
    git(repo, "fetch", "--quiet", "origin", "main")
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", sha, "origin/main"]).returncode == 0


def branch_start(root, branch):
    """When the branch was made, or None."""
    made = re.findall(r"@\{(\d+)\}", git(root, "reflog", "show", "--date=unix", "--format=%gd", branch) or "")
    return float(made[-1]) if made else None


def tokens(rows, projects=None):
    """{folder: what the helpers on this machine that worked in it used, from their first line that names it to their last}, for landed rows."""
    rows = [r for r in rows if r.get("folder") and r.get("started_at")]
    out, first = {}, min((r["started_at"] for r in rows), default=0)
    for path in Path(projects or Path.home() / ".claude/projects").glob("*/*/subagents/**/*.jsonl") if rows else ():
        try:
            lines = path.read_bytes().splitlines() if path.stat().st_mtime >= first else []
        except OSError:
            continue
        for folder in {r["folder"] for r in rows}:
            name = re.compile(re.escape(folder.encode()) + rb"(?![\w-])")
            named = [i for i, line in enumerate(lines) if folder.encode() in line and name.search(line)]
            used = {}
            for line in lines[named[0]:named[-1] + 1] if named else []:
                with contextlib.suppress(ValueError, AttributeError):
                    message = json.loads(line).get("message") or {}
                    used[message.get("id")] = message.get("usage") or {}  # one row per block of a message: the last one is whole
            if named:
                row = out.setdefault(folder, dict(helpers=0, steps=0, written=0, new=0, again=0))
                row["helpers"] += 1
                row["steps"] += sum(bool(u) for u in used.values())
                for key, field in (("written", "output_tokens"), ("new", "cache_creation_input_tokens"), ("again", "cache_read_input_tokens")):
                    row[key] += sum(int(u.get(field) or 0) for u in used.values())
    return out


def finish_landed(repo, entry, out_log, how="landed"):
    root, branch = entry["root"], entry["branch"]
    landed = git(root, "rev-parse", "HEAD") or entry["head"]
    if not on_main(repo, landed):
        return None
    now, start = time.time(), branch_start(root, branch)
    append_history(repo, {"branch": branch, "folder": str(root), "started_at": start, "by": entry.get("by", ""), "result": "landed", "how": how, "sha": landed, "finished_at": entry["finished_at"],
                          "enqueued_at": entry["enqueued_at"], "priority": entry.get("priority", 3), "landed_at": now,
                          "lag_min": round((now - entry["finished_at"]) / 60, 1), **({"start_to_live_min": round((now - start) / 60, 1)} if start else {}), "log": str(out_log)})
    removed = subprocess.run(["git", "-C", str(repo), "worktree", "remove", root], capture_output=True).returncode == 0
    if removed:
        subprocess.run(["git", "-C", str(repo), "branch", "-d", branch], capture_output=True)
    note(f"{how}: {branch} as {landed[:12]}" + ("" if removed else f"; worktree {root} kept (untracked files)"))
    return landed


def block(repo, entry, reason, out_log):
    append_history(repo, {"branch": entry["branch"], "by": entry.get("by", ""), "result": "blocked", "sha": entry["head"],
                          "finished_at": entry["finished_at"], "enqueued_at": entry["enqueued_at"],
                          "at": time.time(), "reason": reason, "log": str(out_log)})
    cb.block(repo, entry["branch"], entry.get("by") or "marshal",
             f"{reason}; fix it in {entry['root']}, run --diff, then config_land_queue.py enqueue again",
             by="marshal")
    note(f"blocked {entry['branch']}: {reason}")


def withdraw(root, branch, reason):
    """Withdraw under the branch operation lock; keep the branch and worktree."""
    if not branch.startswith(cb.PREFIX) or not reason.strip():
        raise ValueError("withdraw needs a config-update branch and its reason")
    if not git(root, "rev-parse", "--git-common-dir"):
        raise ValueError("cannot identify this repository; nothing was withdrawn")
    with entry_lock(root, branch):
        path = entry_path(root, branch)
        if not path.is_file():
            raise ValueError(f"{branch} is not queued; nothing was withdrawn")
        entry = json.loads(path.read_text())
        if entry.get("branch") != branch:
            raise ValueError("queue entry does not match the requested branch; nothing was withdrawn")
        receipt = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()[:16]
        held = qdir(root) / "held" / (path.stem + "--" + receipt + ".json")
        held.parent.mkdir(parents=True, exist_ok=True)
        if held.exists():
            raise ValueError("withdrawal receipt already exists; inspect it before changing the queue")
        os.rename(path, held)
        cb.block(root, branch, entry.get("by") or "marshal",
                 f"withdrawn: {reason}; keep {entry['root']} and enqueue again after a fresh review")
        append_history(root, dict(branch=branch, result="withdrawn", sha=entry["head"],
                                  enqueued_at=entry["enqueued_at"], at=time.time(), reason=reason,
                                  log=str(held)))
        return entry


def land_one(repo, entry):
    # A queue snapshot is not ownership. Re-read under the same lock as enqueue/withdraw, so a
    # removed or replaced attempt never starts, and re-enqueue cannot replace an active attempt. It waits: an enqueue
    # or a withdrawal holds the lock for a moment only, and refusing here would end the marshal.
    with entry_lock(repo, entry["branch"], wait=True):
        path = entry_path(repo, entry["branch"])
        try:
            current = json.loads(path.read_text())
        except FileNotFoundError:
            note(f"skipped {entry['branch']}: its queued attempt was withdrawn")
            return
        identity = ("branch", "head", "reviewed", "enqueued_at")
        if any(current.get(key) != entry.get(key) for key in identity):
            note(f"skipped {entry['branch']}: its queued attempt changed")
            return
        try:
            return _land_one(repo, current)
        except Exception as exc:  # noqa: BLE001 - its own entry fails; the landings beside it and the marshal go on
            path.unlink(missing_ok=True)
            return block(repo, current, f"the queue itself failed on it: {type(exc).__name__}: {exc}", MARSHAL_LOG)


def _land_one(repo, entry):
    branch = entry["branch"]
    path = entry_path(repo, branch)
    logs = qdir(repo) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    out_log = logs / (branch.replace("/", "__") + ".log")
    if on_main(repo, entry["head"]):  # another lander (a direct run, an older process) already landed it
        path.unlink(missing_ok=True)
        return finish_landed(repo, entry, out_log, how="landed by another lander")
    if git(entry["root"], "rev-parse", "HEAD") != entry["head"]:
        path.unlink(missing_ok=True)
        return block(repo, entry, "new commits after the review", out_log)
    if not entry.get("started_by"):
        path.unlink(missing_ok=True)
        return block(repo, entry, "no record of how the run that queued it was started", out_log)
    note(f"landing {branch} at {entry['head'][:12]} (attempt {entry['attempts'] + 1})")
    with open(out_log, "a", encoding="utf-8") as log:
        log.write(f"\n=== {now_iso()} attempt {entry['attempts'] + 1}\n")
        log.flush()
        try:
            # AGENT_LAND_BY_MARSHAL: the land check records its post-merge as pending; this marshal runs it.
            rc = subprocess.run(land_cmd(entry), cwd=entry["root"], stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, timeout=LAND_TIMEOUT_S,
                                env=dict(os.environ, AGENT_LAND_BY_MARSHAL="1")).returncode
        except subprocess.TimeoutExpired:
            rc = EXIT_RETRY
    if rc == 0:
        path.unlink(missing_ok=True)
        if finish_landed(repo, entry, out_log) is None:
            block(repo, entry, "the land check exited 0 but origin/main does not contain the head", out_log)
        return
    if rc == EXIT_RETRY and entry["attempts"] + 1 < MAX_ATTEMPTS:
        # The land check has joined main, so the head moved; the review hash still names what was read.
        write_json(path, dict(entry, head=git(entry["root"], "rev-parse", "HEAD") or entry["head"], attempts=entry["attempts"] + 1, not_before=time.time()))
        note(f"{branch} deferred (exit 75); back of the queue")
        return
    path.unlink(missing_ok=True)
    if on_main(repo, entry["head"]):
        return finish_landed(repo, entry, out_log, how="landed by another lander")
    tail = [ln for ln in out_log.read_text(errors="replace").splitlines() if ln.strip()][-1:]
    block(repo, entry, f"land check exit {rc}: {(tail or ['no output'])[0][:200]} (log {out_log})", out_log)


def post_merge_cmd(repo):
    override = os.environ.get("AGENT_MARSHAL_POST_MERGE_CMD", "")
    if override:
        return [*shlex.split(override), str(repo)]
    return ["/usr/bin/python3", str(HERE / "config-land-check.py"), "--root", str(repo), "--post-merge-pending",
            "--from-marshal"]


def start_post_merge(repo, pending):
    """One full suite covering every pending landing, beside the next landings: it judges its own commits and undoes on main as it is then."""
    note(f"post-merge for {len(pending)} pending landing(s) up to {pending[-1]['sha'][:12]}")
    with open(common(repo) / "agent-config-postmerge.log", "a", encoding="utf-8") as log:
        return subprocess.Popen(post_merge_cmd(repo), cwd=str(repo), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)


def marshal(root):
    repo = live_root(root)
    path = common(repo) / MARSHAL_LOCK
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return 0
    try:
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        note(f"started, pid {os.getpid()}")
        full = None  # the full run that goes on beside the landings
        # Speculative checks side by side (Zuul's gate, "build concurrency" of GitHub's merge queue): each landing checks its branch joined
        # with main without the landing lock, and takes that lock only to push. A red or slow one holds nobody up.
        jobs, pool = {}, concurrent.futures.ThreadPoolExecutor(LANDINGS_AT_ONCE)  # {branch: its landing}
        tried, retry_at = {}, 0  # {newest pending sha: runs}: one that could not judge them all is tried again, three times in all
        retry_after = float(os.environ.get("AGENT_MARSHAL_RETRY_AFTER_S", RETRY_AFTER_S))
        script = live_script(repo)
        loaded = code_digest(script)
        while True:
            if full and time.time() - began > POST_MERGE_TIMEOUT_S:
                full.kill()
                full.wait()
            if full and full.poll() is not None:
                note(f"post-merge exit {full.returncode} (agent-config-postmerge.jsonl has the verdict)")
                retry_at = time.time() + retry_after if full.returncode == EXIT_RETRY else 0
                full = None
            for branch in [branch for branch, job in jobs.items() if job.done()]:
                jobs.pop(branch).result()
            stale = loaded and code_digest(script) not in ("", loaded)
            if stale and not full and not jobs:
                # A landing changed this script: run the new code from the next landing on. Before this, a fixed
                # pipeline only took effect when someone restarted the marshal by hand (2026-12-12).
                note(f"{script.name} changed on main; reloading")
                os.ftruncate(fd, 0)
                os.close(fd)
                fd = -1
                os.execv(sys.executable, [sys.executable, str(script), "--root", str(repo), "marshal"])
            queue = [e for e in entries(repo) if e["branch"] not in jobs]
            pending = landcheck().read_pending(repo)
            newest = pending[-1]["sha"] if pending else ""
            open_run = pending and tried.get(newest, 0) < MAX_ATTEMPTS
            if open_run and not full and not stale and time.time() >= retry_at and (
                    not queue and not jobs or time.time() - float(pending[0].get("epoch", 0)) >= FULL_RUN_WAIT_S):
                tried[newest] = tried.get(newest, 0) + 1
                full, began = start_post_merge(repo, pending), time.time()
            if not queue and not jobs:
                if full or open_run:
                    time.sleep(1)
                    continue
                break
            ready = [e for e in queue if not e.get("attempts") or e.get("not_before", 0) + retry_after <= time.time()]
            if ready and len(jobs) < LANDINGS_AT_ONCE and (full or not stale):  # a new script waits for those that run, then takes over
                jobs[ready[0]["branch"]] = pool.submit(land_one, repo, ready[0])
            elif jobs:
                concurrent.futures.wait(jobs.values(), timeout=NOTICE_S, return_when=concurrent.futures.FIRST_COMPLETED)
            else:
                time.sleep(1)
        note("queue empty; exiting")
        return 0
    finally:
        if fd >= 0:
            os.ftruncate(fd, 0)
            os.close(fd)


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))] if values else 0.0


def lag(root, days=7, now=None):
    now = now or time.time()
    rows = [r for r in history(root) if r.get("result") == "landed" and now - r.get("landed_at", 0) <= days * 86400]
    lags = [float(r["lag_min"]) for r in rows]
    return {"landed": len(rows), "p50_min": pct(lags, 0.5), "p90_min": pct(lags, 0.9), "slo_min": LAG_SLO_MIN,
            "met": bool(lags) and pct(lags, 0.9) <= LAG_SLO_MIN}


def numbers(root, days=1, now=None):
    """What a landing costs: minutes from its start to live, tokens, wait, tries the quick check breaks, breaks and runs of the whole suite."""
    now = now or time.time()
    rows = [r for r in history(root) if now - float(r.get("landed_at") or r.get("at") or 0) <= days * 86400]
    landed = [r for r in rows if r.get("result") == "landed"]
    quick = [r for r in rows if r.get("result") == "blocked" and "criteria failed" in r.get("reason", "")]
    try:
        runs = [json.loads(x) for x in (common(root) / "agent-config-postmerge.jsonl").read_text().splitlines() if x.strip()]
    except (OSError, ValueError):
        runs = []
    runs = [r for r in runs if not r.get("reused") and now - _epoch(r.get("at")) <= days * 86400]
    full = {tuple(r.get("range") or [r.get("sha")]) for r in runs}  # two culprits of one run are two rows of one range
    waits = [float(r["lag_min"]) for r in landed]
    lives = [r["start_to_live_min"] for r in landed if "start_to_live_min" in r]
    used = tokens(landed)
    sums = [r["written"] + r["new"] + r["again"] for r in used.values()]
    return {"days": days, "landed": len(landed), "tries": len(landed) + sum(r.get("result") == "blocked" for r in rows),
            "wait_p50_min": round(pct(waits, 0.5), 1), "wait_p90_min": round(pct(waits, 0.9), 1),
            "start_to_live_p50_min": pct(lives, 0.5) or None, "start_to_live_p90_min": pct(lives, 0.9) or None, "tokens_p50": pct(sums, 0.5) or None, "tokens": used,
            "tokens_not_counted": "main chats, Codex, helpers on other machines, landings without a helper's folder: " + str(len(landed) - len(used)),
            "open_branches": len(cb.for_agents(root)), "quick_check_breaks": len(quick), "full_run_breaks": sum(r.get("result") == "fail" for r in runs),
            "full_runs": len(full), "full_runs_per_landing": round(len(full) / len(landed), 2) if landed else None}


def _epoch(stamp):
    try:
        return datetime.fromisoformat(str(stamp)).timestamp()
    except ValueError:
        return 0.0


def wait(root, branch, timeout=LAND_TIMEOUT_S, interval=WAIT_POLL_S, sleep=time.sleep, clock=time.time):
    """Block until this attempt of `branch` lands (0) or is blocked (2), the one sanctioned way to be told,
    so no session hand-writes a status loop. 3: never queued; 4: queued with no marshal; 124: timed out.
    The attempt is the entry's enqueued_at, so an older blocked row of the same branch never answers."""
    start = clock()
    attempt = None
    while True:
        queued = next((e for e in entries(root) if e["branch"] == branch), None)
        if queued:
            attempt = queued["enqueued_at"]
            if not marshal_pid(root):
                return 4, f"{branch} is queued but no marshal runs: config_land_queue.py kick"
        rows = [r for r in history(root) if r.get("branch") == branch]
        if attempt is not None:
            rows = [r for r in rows if r.get("enqueued_at") == attempt]
        if rows and not queued:
            r = rows[-1]
            if r.get("result") == "landed":
                return 0, f"landed {branch} as {r.get('sha', '')[:12]}"
            if r.get("result") == "withdrawn":
                return 2, f"withdrawn {branch}: {r.get('reason', '')} (receipt {r.get('log', '-')})"
            return 2, f"blocked {branch}: {r.get('reason', '')} (log {r.get('log', '-')})"
        if not queued and attempt is None:
            return 3, f"{branch} is not queued and has no landing record: enqueue it first"
        if clock() - start >= timeout:
            return 124, f"{branch} still {'queued' if queued else 'unrecorded'} after {int(timeout)} s"
        sleep(interval)


def waiting(root, minutes=WAIT_WARN_MIN, now=None):
    """(branch, minutes since its last commit, state) for each unlanded branch past the window."""
    now = now or time.time()
    queued = {e["branch"]: i + 1 for i, e in enumerate(entries(root))}
    rows = []
    for branch in {*cb.for_agents(root), *queued}:
        data = cb.load(root, branch)
        if data.get("status") == "superseded":
            continue
        age = (now - float(git(root, "log", "-1", "--format=%ct", branch) or now)) / 60
        if age < minutes:
            continue
        if branch in queued:
            state = f"queued #{queued[branch]}"
        elif data.get("status") == "blocked":
            state = "blocked: " + data.get("note", "")[:160]
        else:
            state = "not queued"
        rows.append((branch, age, state))
    return sorted(rows, key=lambda r: -r[1])


REMOTE_DRAFT = r"""import base64, json, pathlib, subprocess, sys, tempfile
root, branch, expected_origin = sys.argv[1:]
def git(*args):
    return subprocess.run(['git', '-C', root, *args], check=True, capture_output=True, text=True).stdout.strip()
if git('branch', '--show-current') != branch or git('status', '--porcelain'):
    raise SystemExit('remote draft must be on the named branch and fully committed')
head = git('rev-parse', 'HEAD')
origin = git('remote', 'get-url', 'origin')
if origin != expected_origin:
    raise SystemExit('remote draft origin differs from the home config; no bundle read')
with tempfile.TemporaryDirectory(prefix='config-draft-') as folder:
    bundle = pathlib.Path(folder) / 'draft.bundle'
    git('bundle', 'create', str(bundle), 'refs/heads/' + branch, '^refs/remotes/origin/main')
    if git('rev-parse', 'HEAD') != head or git('status', '--porcelain'):
        raise SystemExit('remote draft moved while its bundle was made')
    if bundle.stat().st_size > 16 * 1024 * 1024:
        raise SystemExit('remote draft bundle exceeds 16 MiB; review its tracked scope')
    print(json.dumps(dict(origin=origin, head=head, bundle=base64.b64encode(bundle.read_bytes()).decode())))
"""


def adopt(root, machine, source, branch, target, transport=None):
    """Pull a committed config draft home. Import only Git objects; review and landing remain separate."""
    import config_home
    import machine_allocator
    from worker_launch import same_origin
    if not config_home.is_home()[0]:
        raise ValueError(config_home.REFUSAL)
    if not re.fullmatch(r'config-update/[a-z0-9][a-z0-9-]*', branch):
        raise ValueError('adopt only an owned config-update/<slug> branch')
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', machine) or not Path(source).is_absolute():
        raise ValueError('adoption needs a named machine and absolute source checkout')
    target = Path(target).resolve()
    if target.exists() or git(root, 'show-ref', '--verify', 'refs/heads/' + branch):
        raise ValueError('adoption target or branch already exists; preserve its owner')
    origin = git(root, 'remote', 'get-url', 'origin')
    response = (transport or machine_allocator.run_hc)(
        ['hc', 'exec', '--on', machine, '--', 'python3', '-c', REMOTE_DRAFT, source, branch, origin],
        capture_output=True, text=True, timeout=60)
    if response.returncode:
        raise ValueError('remote draft read failed: ' + response.stderr.strip()[:200])
    try:
        data = json.loads(response.stdout)
        if not same_origin(origin, data['origin']) or not re.fullmatch(r'[0-9a-f]{40}', data['head']):
            raise ValueError('remote draft identity differs from the home config')
        bundle = base64.b64decode(data['bundle'], validate=True)
        if len(bundle) > 16 * 1024 * 1024:
            raise ValueError('remote draft bundle exceeds 16 MiB')
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError('invalid remote draft: ' + str(error)) from error
    with tempfile.TemporaryDirectory(prefix='config-adopt-') as folder:
        path = Path(folder) / 'draft.bundle'
        path.write_bytes(bundle)
        def checked(*args):
            result = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True)
            if result.returncode:
                raise ValueError('draft import failed: ' + result.stderr.strip()[:200])
            return result.stdout.strip()
        checked('bundle', 'verify', str(path))
        if checked('bundle', 'list-heads', str(path)) != data['head'] + ' refs/heads/' + branch:
            raise ValueError('bundle does not contain exactly the advertised draft head')
        checked('fetch', '--no-tags', str(path), 'refs/heads/' + branch)
        if checked('rev-parse', 'FETCH_HEAD') != data['head']:
            raise ValueError('imported draft head differs from the source')
        checked('worktree', 'add', '-b', branch, str(target), data['head'])
    return dict(branch=branch, root=str(target), head=data['head'], source_machine=machine,
                next='claim the adopted branch, review --diff, run --check, then enqueue its reviewed hash at home')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=str(Path.home() / ".agents"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("enqueue")
    p.add_argument("--reviewed", required=True)
    p.add_argument("--session", default="")
    p = sub.add_parser("withdraw")
    p.add_argument("--branch", required=True)
    p.add_argument("--reason", required=True)
    p = sub.add_parser("adopt")
    p.add_argument("--on", required=True)
    p.add_argument("--source", required=True)
    p.add_argument("--branch", required=True)
    p.add_argument("--target", required=True)
    sub.add_parser("marshal")
    sub.add_parser("kick")
    sub.add_parser("status")
    p = sub.add_parser("numbers")
    p.add_argument("--days", type=float, default=1)
    p = sub.add_parser("lag")
    p.add_argument("--days", type=float, default=7)
    p = sub.add_parser("waiting")
    p.add_argument("--minutes", type=float, default=WAIT_WARN_MIN)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("wait")
    p.add_argument("--branch", required=True)
    p.add_argument("--timeout", type=float, default=LAND_TIMEOUT_S)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "enqueue":
            branch, pos, total, pid = enqueue(a.root, a.reviewed, a.session or cb.session_from_env())
            print(f"queued {branch}: position {pos} of {total}; marshal pid {pid}; "
                  f"log {common(a.root) / MARSHAL_LOG}. Hand off and end the turn: the marshal lands it, removes "
                  f"the worktree, and records a blocker in config_branches.py if it cannot. To be told the outcome, "
                  f"run `config_land_queue.py wait --branch {branch}` in the background (0 landed, 2 blocked).")
        elif a.cmd == "withdraw":
            withdraw(a.root, a.branch, a.reason)
            print(f"withdrawn {a.branch}; branch and worktree retained for a fresh review")
        elif a.cmd == "adopt":
            print(json.dumps(adopt(a.root, a.on, a.source, a.branch, a.target)))
        elif a.cmd == "marshal":
            return marshal(a.root)
        elif a.cmd == "kick":
            busy = entries(a.root) or landcheck().read_pending(a.root)
            print(f"marshal pid {start_marshal(a.root)}" if busy else "queue empty; no marshal needed")
        elif a.cmd == "status":
            pid = marshal_pid(a.root)
            print(f"marshal: {'pid ' + str(pid) if pid else 'not running'}")
            for i, e in enumerate(entries(a.root), 1):
                print(f"{i}. P{e['priority']} ({e['priority_reason']}) {e['branch']} {e['head'][:12]} attempts {e['attempts']} enqueued {now_iso(e['enqueued_at'])}")
            for p in landcheck().read_pending(a.root):
                print(f"post-merge pending: {p.get('branch') or '?'} {p['sha'][:12]} landed {p.get('at', '?')}")
            again = {e["branch"] for e in entries(a.root)}
            for r in history(a.root)[-10:]:
                older = " (an earlier landing of a branch that waits again)" if r["branch"] in again else ""
                print(f"- {r['result']} {r['branch']} {r.get('sha', '')[:12]} lag {r.get('lag_min', '-')} min{older}")
        elif a.cmd == "wait":
            code, msg = wait(a.root, a.branch, a.timeout)
            print(msg)
            return code
        elif a.cmd == "numbers":
            print(json.dumps(numbers(a.root, a.days)))
        elif a.cmd == "lag":
            print(json.dumps(lag(a.root, a.days)))
        elif a.json:
            print(json.dumps([{"branch": b, "waiting_min": round(m, 1), "state": s} for b, m, s in waiting(a.root, a.minutes)]))
        else:
            for branch, age, state in waiting(a.root, a.minutes):
                print(f"{branch}\twaiting {age:.0f} min\t{state}")
    except ValueError as error:
        print(f"config_land_queue: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
