#!/usr/bin/env python3
"""Event-driven safety net that removes what finished sessions leave behind, and nothing else.

Wired on SessionStart, SessionEnd and PostToolUse(Bash) (`hook`): it returns at once and starts ONE detached,
one-shot `run`: the simulator lifecycle (6 below) every time, and the repo sweep at most once an hour per repo.
One pass works on the machine at a time (`machine_turn`). Three events skip the hourly debounce, because work becomes done with them:
  - a `gh pr merge` / `gh pr close` command (PostToolUse; any other command starts nothing);
  - a merge or close another hook observed (`kick`, event PRDone): bin/decision_ledger.py when a followed PR
    reads MERGED or CLOSED, bin/obligations.py `event merged`;
  - a SessionEnd whose cwd was a task worktree (worker hand-back): that worktree skips the idle window and, within the hour after a whole pass,
    is the only one judged.
Events alone miss a days-long orchestrator session and work merged by someone else, so `tick` sweeps every repo of the machine with no
event: the nightly LaunchAgent on macOS (bin/nightly_learning.py), an hourly systemd user timer on a Linux agent box (`install-timer`;
Simon, 2026-12-10, asked for cleanup to happen automatically on both machines), and `fleet`, started by every orchestrator wake, on every
registry machine at most every 30 min; another Mac also gets it from this machine's hourly check (`fleet --no-timer`). A merge or close here starts the same sweep on every remote machine (`trigger_remotes`), once more
after a merge queue's lag (MERGE_LAG_S).
The Linux timer is part of the net, so the net watches it: a `run` or `tick` starts it again when it is enabled,
stopped and equal to `timer_units()`, unless the machine is ruled out or quiet on a sleep order (`heal_timer`).

A sweep looks only at repos of the config's owner and of the work org (ended_sessions.in_scope); nothing of another owner's project is
touched. It removes ONLY:
  1. an ordinary git worktree when nobody uses it (`in_use`), GitHub has all of it (`only_here`), and both still hold right before it goes
     (`remove`). A reading that fails keeps it: not knowing is never a yes. It stays while
       - it is the main or the session's own checkout, locked (a lock whose recorded pid is gone no longer counts) or named in
         `cleanupKeep` of the identity file; it was worked in within IDLE_HOURS (`newest_activity`; no wait for the worktree whose session
         just ended); a program, live chat, lease, running container or another worktree is in it or needs it, or a chat parked in the last
         7 days comes back to it (`ended_sessions.waiting_folders`);
       - its commit is in no branch and no pull request on GitHub (`on_github`); it has uncommitted or untracked files, a stash of its branch,
         an ignored file that neither a tool nor the project's own ignore file calls generated, a picture or video that no commit and no build has,
         a test's output included, except in .context once its own branch's pull request is merged (`pictures`), or a clone inside with anything of its own (`clone_holds`).
     A commit that only its HEAD log names is first kept under `refs/keep/` in the repository (`keep_commits`). Its machine-local
     files (.env*, *.xcconfig), ledger and .context text are archived first; then `git worktree remove` WITHOUT
     --force, and its local branch when that is merged or its pull request is finished.
  1a. a copy of the code beside a worker's report, named after its commit, once that commit's work is finished (`code_copies`); the
     report and its pictures stay. Out of a worktree that stays for its work only the CLEARED caches go;
  1b. a temporary ref (bin/task_refs.py receipt) whose recorded session is proven ended, while a branch, remote
     branch or tag still holds its commit;
  2. a branch-only `worktree-agent-*` ref (Agent-tool isolation) whose tip is an ancestor of origin/<default>,
     and any branch-only local ref whose tip is PR-proven done and backs no open PR;
  3. an empty ~/.claude/session-env/<sid> dir older than a day whose session is covered;
  4. per-session config state via `session_learning.py prune-state` (age AND covered), and the repo's
     ledgers, plans, generated .context caches and machine scratch via bin/state_retention.py compact;
  5. Docker leftovers per `docker_sweep` (the one owner of that policy); a finished stack's volumes go with its folder;
  6. a simulator that appeared while a session ran (absent from its SessionStart snapshot, present at SessionEnd), once that session is
     learned from and nobody used the device for IDLE_HOURS (`sim_keep_reason`), unless it is the shared `agent` device, one of the set
     Xcode makes itself, named "<purpose> for <person>", running, or claimed or leased in local-capacity;
  7. a finished worker terminal of this machine with no open work, task or lease (`worker_verdict`): `hc kill`, which keeps it in
     `hc ls --all`. One with an OPEN item is parked instead (bin/session_park.py), one whose own stack sits quiet is asked about first
     (`stack_hold_reason`), and under pressure the idle line drops (`pressure_idle_hours`);
  8. a Herdr space whose folder no longer exists and in which no agent is working or blocked: `space.close`.
  9. a receipt-bound orphan of an ended native terminal, after explicit final task completion and learning,
     with no live adopter, open task, obligation, lease or unmerged work: one birth-checked SIGTERM attempt.
Before judging, PR evidence media under .context goes per state_retention.prune_evidence; media with no PR is kept and listed. Under 15%
free disk (state_retention.FLOOR_FREE) a run or tick sweeps past the debounce, through every gate, and tells the config lead once a day
when it freed under 1 GB. Each sweep logs `free_gb` and `folders`, before and after, and `stays`: how many stay for each reason.
Never a remote, never `--force`.
Each `tick` also closes the test-browser tabs of ended owners, lists what code can't decide in STATE/unclear.json (`unclear` prints it;
nothing goes by being listed), logs `numbers` (`tick_numbers`) and runs the supervisor pass (bin/supervisor.py), which only reports.
`sweep --dry-run` prints the verdict for every candidate and changes nothing.
"""
import argparse
import collections
import contextlib
import fcntl
import filecmp
import functools
import datetime
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_platform  # noqa: E402
import session_learning as learning  # noqa: E402

HOME = Path(os.path.expanduser("~"))
STATE = Path(os.environ.get("AGENT_SESSION_REAPER_STATE") or HOME / ".agents" / "state" / "session-reaper")
SESSION_ENV = Path(os.environ.get("CLAUDE_SESSION_ENV_DIR") or HOME / ".claude" / "session-env")
WORKTREE_ROOT = HOME / ".herdr" / "worktrees"  # <repo>/<branch-slug>: references/parallelization.md § Worktrees
IDLE_HOURS = float(os.environ.get("AGENT_SESSION_REAPER_IDLE_HOURS", "6"))  # THE limit: unused this long, a folder may go (Simon, 30 Dec 2026)
DEBOUNCE_S = 3600
# One cleanup pass works on a machine at a time; one that is owed (a merge or close, a worktree's hand-back, the tick) waits this long.
MACHINE_WAIT_S = 1800
PRESSURE_AGAIN_S = 300  # a pressured machine parks a repo's idle agents at most this often, not on every session event
# machine_health.py gives its tick 125 s, so that one asks for its turn briefly and leaves the work to the pass at it.
TICK_WAIT_S = {"MachineHealth": 60}
DONE_IDLE_HOURS = float(os.environ.get("AGENT_SESSION_REAPER_DONE_IDLE_HOURS", "2"))
# A finished worker with no PR (research, review) has no merge to prove it done: idle this long with nothing open is its proof.
NO_PR_IDLE_HOURS = float(os.environ.get("AGENT_SESSION_REAPER_NO_PR_IDLE_HOURS", "24"))
PR_CACHE_S = 600
PR_LIMIT = 2000
ENDED_WAIT_S = float(os.environ.get("AGENT_SESSION_REAPER_ENDED_WAIT", "15"))
PR_DONE_CMD = re.compile(r"(^|[;&|(\s])gh\s+pr\s+(merge|close)\b(?:\s+#?([0-9]+))?")
MERGE_LAG_S = float(os.environ.get("AGENT_SESSION_REAPER_MERGE_LAG", "900"))
# work just became done, so the sweep skips the hourly debounce: a merge/close command, or one another hook observed (PRDone)
PR_EVENTS = ("PostToolUse", "PRDone")
LEARNING_DIR = Path(os.environ.get("AGENT_SESSION_LEARNING_DIR") or HOME / ".agents" / "state" / "session-learning")
BUDGET_S = 900
HEADS_S = 120  # what GitHub has is asked again before a removal once the last answer is this old
UNREAD = "can't read"  # a reason that starts so: not knowing is never a yes
GENERATED_DIRS = {"node_modules", ".next", "out", "dist", "build", ".turbo", "coverage", "test-results",
                  "playwright-report", "blob-report", ".fallow", "__pycache__", ".pytest_cache", ".mypy_cache",
                  ".ruff_cache", "DerivedData", ".build", ".wrangler", ".swc", ".parcel-cache", ".vercel",
                  ".svelte-kit", ".expo", "Pods", ".gradle", ".mcp-widget", ".cxx", ".dart_tool"}
GENERATED_FILES = re.compile(r"(^|/)(next-env\.d\.ts|[^/]*\.tsbuildinfo|\.DS_Store|[^/]*\.pyc)$")
# exact repo-relative paths: a port-slot claim file (bin/port-slot.sh) and the Supabase CLI's temp dir
GENERATED_PATHS = {".claude-slot.json", "supabase/.temp", "supabase/.branches"}
# The config repo's runtime store: a worktree's `state/` is what its scripts and tests wrote; the main checkout's is the real one.
CONFIG_REPO = os.path.realpath(os.environ.get("AGENT_CONFIG_REPO") or HOME / ".agents")
CONFIG_RUNTIME_PATHS = {"state"}
LOG_KEEP = 1000
# Machine-local config with values of its own (a copied .env.local, a Local.xcconfig): one that differs from the main checkout's is
# archived mode 600 under LOCAL_ARCHIVE before its worktree goes, never dropped and never logged by value.
LOCAL_FILES = re.compile(r"(^|/)(\.env(\.[\w-]+)?|\.dev\.vars(\.[\w-]+)?|[\w.-]*\.xcconfig|CLAUDE\.local\.md|"
                         r"local\.properties)$")
LOCAL_ARCHIVE = Path(os.environ.get("AGENT_LOCAL_ARCHIVE") or HOME / ".agents" / "state" / "local-archive")
# `git worktree lock --reason` as Claude Code's agent isolation writes it: "claude agent <id> (pid N start <lstart>)"
LOCK_OWNER = re.compile(r"\(pid (\d+) start ([^)]+)\)")


def check_failed(e: Exception) -> str:
    """The reason a check that broke keeps its item, with the place: a bare "FileNotFoundError" hid which read lost its file."""
    import traceback
    at = (traceback.extract_tb(e.__traceback__) or [None])[-1]
    return f"check failed: {type(e).__name__}" + (f" in {at.name} ({Path(at.filename).name}:{at.lineno})" if at else "")


def git(cwd, *args, timeout=60):
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout.strip()


def log(event: dict):
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / "log.jsonl"
    event = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **event}
    try:
        lines = path.read_text().splitlines()[-(LOG_KEEP - 1):] if path.exists() else []
        path.write_text("\n".join(lines + [json.dumps(event)]) + "\n")
    except OSError:
        pass


def project_dir(path: str) -> Path:
    """Claude Code's transcript folder for a cwd: every non-alphanumeric character becomes '-'."""
    return learning.PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", path)


def repo_root(cwd: str) -> str:
    rc, common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc or not common:
        return ""
    common = Path(common)
    return str(common.parent) if common.name == ".git" else ""


def worktrees(root: str) -> list:
    rc, out = git(root, "worktree", "list", "--porcelain")
    if rc:
        return []
    rows, cur = [], {}
    for line in out.splitlines() + [""]:
        if not line:
            if cur:
                rows.append(cur)
            cur = {}
            continue
        key, _, val = line.partition(" ")
        cur[key] = val or True
    return rows


def cwd_snapshot():
    """Every process cwd, or None when lsof is unavailable or named none, not even our own (then nothing is removed)."""
    try:
        r = subprocess.run(["lsof", "-nP", "-d", "cwd", "-Fn"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode not in (0, 1):
        return None
    return {os.path.realpath(line[1:]) for line in r.stdout.splitlines() if line.startswith("n/")} or None


def inside(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip("/") + "/")


def built_dirs(path: str) -> set:
    """The folders the project's own committed ignore file says a command writes: the comment right above the rule names the command
    ("written by `...`") or says "on every run". Any other ignored folder may hold somebody's own files."""
    said, out = "", set()
    for line in git(path, "show", "HEAD:.gitignore")[1].splitlines():
        if re.fullmatch(r"/?[\w.-]+(/[\w.-]+)*/", line) and re.search(r"\b(written|generated|copied|built) by `[^`]+`|\bon every run\b", said, re.I):
            out.add(line.strip("/"))
        said = f"{said} {line}" if line.startswith("#") and said else line if line.startswith("#") else ""
    return out


def newest_activity(path: str, gitdir: str) -> float:
    """When somebody last worked here: the last entry INSIDE git's HEAD log, the newest file no build writes, the day the worktree was made.
    Never the change time of a file of git's own: its housekeeping rewrites logs/HEAD of every worktree at once (30 Dec 2026: 179 of 202
    read "active today" for ever) and a `git status` rewrites the index. What can't be read counts as now."""
    def unread(error):
        raise error
    try:
        last = re.findall(r"> (\d+) [+-]\d{4}", (Path(gitdir, "logs", "HEAD").read_text(errors="replace").splitlines() or [""])[-1])
        newest, built = max([os.lstat(os.path.join(path, ".git")).st_mtime, *map(float, last[:1])]), built_dirs(path)
        for base, dirs, files in os.walk(path, onerror=unread):
            dirs[:] = [d for d in dirs if d not in GENERATED_DIRS and d != ".git" and os.path.relpath(os.path.join(base, d), path) not in built]
            newest = max([newest, *(os.lstat(os.path.join(base, f)).st_mtime for f in files if not GENERATED_FILES.search(f))])
        return newest
    except OSError:
        return time.time()


def ignored_verdict(path: str, main: str, archive: list) -> str:
    """'' when every ignored path is disposable, else the first path that is not. A machine-local file that differs from the main
    checkout's is appended to `archive`; the text of .context is archived on removal and pictures anywhere are judged by `pictures`."""
    r = subprocess.run(["git", "-C", path, "--no-optional-locks", "status", "--porcelain", "--ignored", "-z"], capture_output=True, timeout=120)
    if r.returncode:
        return f"{UNREAD} its ignored files"
    built = built_dirs(path)
    for entry in r.stdout.decode(errors="replace").split("\0"):
        if not entry.startswith("!! "):
            continue
        rel = entry[3:].rstrip("/")
        if rel.split("/")[-1] in GENERATED_DIRS or GENERATED_FILES.search(rel) or rel in GENERATED_PATHS | built | {".context"}:
            continue
        if rel.endswith(".xcodeproj") and (Path(path) / rel).parent.joinpath("project.yml").is_file():
            continue  # XcodeGen regenerates an ignored .xcodeproj from the project.yml beside it
        if rel in CONFIG_RUNTIME_PATHS and os.path.realpath(main) == CONFIG_REPO:
            continue
        src, twin = Path(path) / rel, Path(main) / rel
        if src.is_file() and twin.is_file() and filecmp.cmp(src, twin, shallow=False):
            continue
        if not (LOCAL_FILES.search(rel) and src.is_file() and not src.is_symlink()):
            return f"unclassified ignored path {rel}"
        archive.append(rel)
    return ""


OUTPUT_DIRS = {"out", "build", "dist"}  # a build's copies, and where a tool may also put a film
EVIDENCE_DIRS = {"test-results", "playwright-report", "blob-report", "coverage"}  # may hold a report's pictures


def own_pictures(path: str):
    """The pictures and videos in this checkout that are neither in its commit nor made by its build (built_dirs, and a build's copies of
    both): evidence, wherever it lies, in a test's or a build's output too. A checkout inside is asked by itself."""
    import state_retention
    known, found = {}, []

    def unread(error):
        raise error
    for line in git(path, "ls-tree", "-r", "-l", "-z", "HEAD", timeout=120)[1].split("\0"):
        if line:
            known.setdefault(line.split(None, 4)[3], set()).add(line.split(None, 4)[2])

    def blob(full):
        data = Path(full).read_bytes()
        return str(len(data)), hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
    built = [os.path.join(path, d) for d in built_dirs(path)]
    for base, dirs, files in os.walk(path, onerror=unread):
        dirs[:] = [d for d in dirs if d != ".git" and d not in GENERATED_DIRS - EVIDENCE_DIRS - OUTPUT_DIRS and not os.path.exists(os.path.join(base, d, ".git"))]
        for full in (os.path.join(base, f) for f in files if state_retention.MEDIA.search(f)):
            if os.path.islink(full):
                continue
            if any(inside(full, b) for b in built):
                size, oid = blob(full)
                known.setdefault(size, set()).add(oid)
            else:
                found.append(full)
    for full in found:
        same = known.get(str(os.path.getsize(full)))
        if not same or blob(full)[1] not in same:
            yield full


def pictures(path: str, posted: bool) -> str:
    """Why removing this checkout would lose evidence, '' when it would not. POSTED: its own pull request is merged, so what lies in
    .context for over an hour is on it (state_retention.prune_evidence). That proves nothing for a film in a test's or build's output."""
    for full in own_pictures(path):
        rel = os.path.relpath(full, path)
        if not (posted and rel.startswith(".context/")) or time.time() - os.lstat(full).st_mtime < 3600:
            return f"evidence media with no proof it is on a PR ({rel})"
    return ""


def tip_merged(root: str, tip: str, default: str) -> bool:
    if git(root, "merge-base", "--is-ancestor", tip, default)[0] == 0:
        return True
    # Content landed: merging the tip into the default changes nothing (a branch whose only new commits merge
    # main, or whose change landed as another commit). Its unique work is already on the default.
    rc, out = git(root, "merge-tree", "--write-tree", default, tip)
    rc2, base_tree = git(root, "rev-parse", f"{default}^{{tree}}")
    return rc == 0 and rc2 == 0 and out.splitlines()[:1] == [base_tree]


_HEADS = {}


def ls_remote(repo: str):
    """What the remote of this repo has right now, None when it does not answer."""
    try:
        rc, out = git(repo, "ls-remote", "origin", "refs/heads/*", "refs/pull/*/head", timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {line.split("\t")[0] for line in out.splitlines()} if rc == 0 else None


def github_heads(root: str):
    """The newest commit of every branch and of every pull request on the remote, asked there; None when it does not answer. GitHub keeps
    each pull request's head, merged and closed ones too. A remote-tracking ref here proves nothing: its branch may be gone there."""
    at, heads = _HEADS.get(root, (0, None))
    if time.time() - at >= HEADS_S:
        heads = ls_remote(root)
        _HEADS[root] = time.time(), heads
    return heads or None


def on_github(path: str, tip: str, heads):
    """THE question before anything goes: does GitHub have this commit? None when nobody can tell."""
    import ended_sessions
    if not heads or git(path, "cat-file", "-e", tip + "^{commit}")[0]:
        return None
    missing = ended_sessions.beyond(path, [tip], heads, "--max-count=1")
    return None if missing is None else not missing


def pr_list(root: str):
    """Every PR of the repo's GitHub origin as dicts (number, state, headRefName, headRefOid), cached 10 min;
    None when gh cannot answer (then only ancestry proves a tip done, as before). A list as long as PR_LIMIT was cut at its
    newest rows, so the open ones are asked for by themselves: an old open PR is never taken for none."""
    fake = os.environ.get("AGENT_SESSION_REAPER_PRS")
    if fake:
        try:
            return json.loads(Path(fake).read_text())
        except (OSError, ValueError):
            return None
    cache = STATE / f"{hashlib.sha1(root.encode()).hexdigest()[:16]}.prs.json"
    try:
        if time.time() - cache.stat().st_mtime < PR_CACHE_S:
            return json.loads(cache.read_text())
    except (OSError, ValueError):
        pass
    def ask(state):
        try:
            r = subprocess.run(["gh", "pr", "list", "--state", state, "--limit", str(PR_LIMIT), "--json",
                                "number,state,headRefName,headRefOid"], cwd=root, capture_output=True, text=True,
                               timeout=120, stdin=subprocess.DEVNULL)
            rows = json.loads(r.stdout) if r.returncode == 0 else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        return rows if isinstance(rows, list) else None
    rows = ask("all")
    if rows is not None and len(rows) >= PR_LIMIT:
        opened, known = ask("open"), {r.get("number") for r in rows}
        rows = None if opened is None else rows + [r for r in opened if r.get("number") not in known]
    if rows is None:
        return None
    STATE.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(rows))
    return rows


def pr_index(rows) -> dict:
    idx = {"done": {}, "done_by_branch": {}, "open_numbers": set(),
           "state": {}, "by_branch": {}, "open_by_branch": {}, "open_by_oid": {}}
    for r in rows or []:
        state, oid = str(r.get("state", "")).upper(), str(r.get("headRefOid", ""))
        idx["state"][int(r.get("number", 0))] = state
        idx["by_branch"].setdefault(str(r.get("headRefName", "")), set()).add(int(r.get("number", 0)))
        if state == "OPEN":
            idx["open_numbers"].add(int(r.get("number", 0)))
            idx["open_by_branch"][str(r.get("headRefName", ""))] = int(r.get("number", 0))
            idx["open_by_oid"][oid] = int(r.get("number", 0))
        elif state in ("MERGED", "CLOSED") and oid:
            hit = (int(r.get("number", 0)), state)
            idx["done"].setdefault(oid, hit)
            idx["done_by_branch"].setdefault(str(r.get("headRefName", "")), []).append((oid, hit))
    return idx


def open_named(name: str, prs: dict) -> list:
    """The open PRs whose number stands in this name of a folder or a worker."""
    return [int(n) for n in re.findall(r"(?:(?<![0-9A-Za-z])|(?<=pr))([0-9]{3,6})(?![0-9])", name) if int(n) in prs["open_numbers"]]


MADE_HERE = re.compile(r"(\S+) (?:commit|cherry-pick|revert|am|rebase[^:]*\((?:pick|reword|edit|squash|fixup|continue)\))(?=[: ])|(\S+) .*Merge made by")


def open_prs_at(path: str, prs: dict):
    """(own, read): the open PRs that hold this worktree's commits, None when git cannot say. A worker often commits on a branch of its own
    name and pushes to the PR's (`git push origin HEAD:<branch>`), so the branch names differ and only the commits tell (30 Dec 2026).
    A PR is its own when this checkout made one of the PR's commits (its own reflog); a reader only checked them out. The PR's author
    cannot tell: every agent pushes with the same account."""
    rc, tip = git(path, "rev-parse", "HEAD")
    if rc:
        return None
    rc, line = git(path, "rev-list", "--first-parent", "--max-count=300", "HEAD", "--not", "origin/HEAD")
    if rc:
        return None
    line = line.split()
    upto = {prs["open_by_oid"][c]: c for c in reversed([tip, *line]) if c in prs["open_by_oid"]}  # {PR: its newest commit here}
    if not upto and line:  # a checkout that adds nothing to the default branch is part of every PR, so of none
        rc, refs = git(path, "for-each-ref", "--contains", "HEAD", "--format=%(refname:short)", "refs/remotes/origin")
        if rc:
            return None
        upto = {prs["open_by_branch"][b]: tip for b in (ref.removeprefix("origin/") for ref in refs.split()) if b in prs["open_by_branch"]}
    if not upto:
        return set(), set()
    rc, log = git(path, "reflog", "show", "--format=%H %gs", "HEAD")
    if rc:
        return None
    made, own = {m[1] or m[2] for m in map(MADE_HERE.match, log.splitlines()) if m}, set()
    for number, commit in upto.items():
        rc, held = git(path, "rev-list", "--first-parent", "--max-count=300", commit, "--not", "origin/HEAD")
        if rc:
            return None
        if made & set(held.split()):
            own.add(number)
    return own, set(upto) - own


def backs_open_pr(branch: str, tip: str, prs: dict) -> bool:
    return branch in prs["open_by_branch"] or tip in prs["open_by_oid"]


def pr_done(root: str, tip: str, prs: dict, branch: str = "") -> str:
    """'#N MERGED' when the whole tip is in a merged or closed PR's head (the same commit, or an ancestor of
    a head of this branch's own PRs), else ''."""
    hit = prs["done"].get(tip)
    if hit:
        return f"#{hit[0]} {hit[1]}"
    for oid, (num, state) in prs["done_by_branch"].get(branch, []) if branch else []:
        if git(root, "merge-base", "--is-ancestor", tip, oid)[0] == 0:
            return f"#{num} {state}"
    return ""


def pr_body(root: str, number: int) -> str:
    """The PR body, cached 10 min; '' when gh cannot answer (then nothing on an open PR counts as attached)."""
    fake = os.environ.get("AGENT_SESSION_REAPER_PR_BODIES")
    if fake:
        try:
            return str(json.loads(Path(fake).read_text()).get(str(number), ""))
        except (OSError, ValueError):
            return ""
    cache = STATE / f"{hashlib.sha1(root.encode()).hexdigest()[:16]}.body-{number}.txt"
    try:
        if time.time() - cache.stat().st_mtime < PR_CACHE_S:
            return cache.read_text()
    except OSError:
        pass
    try:
        r = subprocess.run(["gh", "pr", "view", str(number), "--json", "body", "-q", ".body"], cwd=root,
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if r.returncode:
        return ""
    STATE.mkdir(parents=True, exist_ok=True)
    cache.write_text(r.stdout)
    return r.stdout


def evidence_pr(wt: dict, ctx: dict) -> tuple:
    """(state, number) of the PR this worktree's branch or tip backs: OPEN first, then MERGED/CLOSED; ('', 0)."""
    branch = str(wt.get("branch", "")).removeprefix("refs/heads/")
    tip = str(wt.get("HEAD", ""))
    prs = ctx["prs"]
    n = prs["open_by_branch"].get(branch) if branch else None
    n = n or prs["open_by_oid"].get(tip)
    if n:
        return "OPEN", n
    # Only the PR's own branch: a detached or other-branch checkout at a merged head (a verify or walk tree) may
    # hold new captures that were never posted.
    done = pr_done(ctx["root"], tip, prs, branch) if tip and branch else ""
    if done and int(done.lstrip("#").split()[0]) in prs["by_branch"].get(branch, set()):
        num, state = done.lstrip("#").split()
        return state, int(num)
    return "", 0


def evidence_pass(all_wt: list, ctx: dict, dry: bool) -> dict:
    """Prune PR evidence media in every task worktree before judging (bin/state_retention.py prune_evidence), so a
    merged worktree drops under the .context cap in the same sweep. Media with no matching PR is kept and listed."""
    import state_retention
    out = {"removed": 0, "bytes": 0, "unmatched": []}
    for wt in all_wt:
        path = wt.get("worktree", "")
        real = os.path.realpath(path)
        if not path or not os.path.isdir(path) or wt.get("bare") or \
                any(inside(x, real) for x in ctx["exclude"]):
            continue
        if wt.get("locked") and not lock_owner_gone(wt["locked"]):
            continue  # a held worktree (a human or live-agent lock) keeps every file until its lock clears
        if real == ctx["main"]:
            main_evidence(path, ctx, dry, out)
            continue
        else:
            try:
                state, n = evidence_pr(wt, ctx)
            except Exception:  # noqa: BLE001 - an unreadable candidate keeps its files
                continue
        if not state:
            size = state_retention.media_bytes(Path(path))
            if size:
                out["unmatched"].append({"worktree": path, "bytes": size})
            continue
        body = pr_body(ctx["root"], n) if state == "OPEN" else ""
        r = state_retention.prune_evidence(Path(path), state, body, ctx["cwds"], dry)
        out["removed"] += r["removed"]
        out["bytes"] += r["bytes"]
    out["unmatched"].sort(key=lambda r: -r["bytes"])
    out["unmatched"] = out["unmatched"][:10]
    return out


# A main-checkout evidence folder named for one PR ("pr1968-final-mac"); "load1784-next" names none, its number doesn't stand apart.
FOLDER_PR = re.compile(r"(?:^|[^0-9A-Za-z]|(?<=pr)|(?<=pr-))([0-9]{3,6})(?![0-9])", re.I)


def main_evidence(path: str, ctx: dict, dry: bool, out: dict) -> None:
    """The main checkout's .context has no branch: each top-level folder naming exactly one PR is judged by that PR;
    a folder naming none, or several, is kept and listed."""
    import state_retention
    base = Path(path) / ".context"
    if base.is_symlink() or not base.is_dir():
        return
    for d in sorted(base.iterdir()):
        if not d.is_dir() or d.is_symlink() or (d / ".git").exists():
            continue
        nums = {int(n) for n in FOLDER_PR.findall(d.name) if int(n) in ctx["prs"]["state"]}
        state = ctx["prs"]["state"].get(next(iter(nums))) if len(nums) == 1 else ""
        if not state:
            size = state_retention.media_bytes_dir(d)
            if size:
                out["unmatched"].append({"worktree": str(d), "bytes": size})
            continue
        n = next(iter(nums))
        body = pr_body(ctx["root"], n) if state != "MERGED" else ""
        r = state_retention.prune_evidence_dir(d, d, state, body, ctx["cwds"], dry)
        out["removed"] += r["removed"]
        out["bytes"] += r["bytes"]


def archive_ledger(path: str) -> None:
    ledger = Path(path) / ".context" / "intent-ledger.md"
    if ledger.is_file():
        dest = LEARNING_DIR / "ledgers"
        dest.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha1(os.path.realpath(path).encode()).hexdigest()[:12]
        (dest / f"{Path(path).name}-{key}.md").write_bytes(ledger.read_bytes())


def _epoch(text: str):
    """`ps -o lstart` / Date.toString start text ("Sat Dec  5 22:00:12 2026") as local epoch, None if unparseable."""
    try:
        return time.mktime(time.strptime(" ".join(text.split()), "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


def lock_owner_gone(reason) -> bool:
    """True only when the lock reason names a pid and that process is provably gone: no such pid, or a pid
    reused by a process with another start time. No reason, an unparseable one or any doubt keeps the lock."""
    m = LOCK_OWNER.search(reason) if isinstance(reason, str) else None
    if not m:
        return False
    pid, start = int(m.group(1)), _epoch(m.group(2))
    if start is None:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False  # alive, owned by someone else
    try:
        r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10,
                           env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):
        return False
    now_start = _epoch(r.stdout) if r.returncode == 0 else None
    return now_start is not None and abs(now_start - start) > 2  # pid reused by a later process


def kept_names():
    """`cleanupKeep` of the untracked identity file: folders no clean-up removes, by path or by name. None when the file is broken."""
    try:
        said = json.loads(Path(os.environ.get("AGENT_IDENTITY_FILE") or HOME / ".agents" / "identity.local.json").read_text())
        return [os.path.expanduser(name) for name in said.get("cleanupKeep") or []]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def containers():
    """[(stack id, what it mounts)] of every running container; [] with no Docker or no daemon here, None when Docker can't say."""
    try:
        r = subprocess.run(["docker", "ps", "--no-trunc", "--format", '{{.Label "com.supabase.cli.project"}}\t{{.Mounts}}'],
                           capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        return []
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode:
        return [] if re.search(r"Cannot connect to the Docker daemon|daemon (is )?running", r.stderr) else None
    return [tuple(line.split("\t", 1)) for line in r.stdout.splitlines() if "\t" in line]


def package_links(top: str, depth: int = 2) -> list:
    """The `node_modules` of this checkout that are links: a worktree often borrows another one's packages."""
    try:
        dirs = [e.path for e in os.scandir(top) if depth and e.is_dir(follow_symlinks=False) and e.name not in GENERATED_DIRS | {".git"}]
    except OSError:
        return []  # a folder that is gone borrows nothing
    here = os.path.join(top, "node_modules")
    return [here] * os.path.islink(here) + [p for d in dirs for p in package_links(d, depth - 1)]


def readings(root: str) -> dict:
    """What can change while a sweep runs: read at its start and once more right before each removal. None: it could not be read."""
    import ended_sessions
    import session_park
    cwds, opened = cwd_snapshot(), ended_sessions.open_paths()
    try:
        held = {os.path.realpath(w) for w in session_park.capacity_holds()[1]}
    except Exception:  # noqa: BLE001 - whatever broke, nobody knows who holds what
        held = None
    trees = worktrees(root)
    return {"now": time.time(), "all": trees, "cwds": None if cwds is None or opened is None else cwds | opened, "held": held,
            "chats": ended_sessions.live_sessions(), "parked": ended_sessions.waiting_folders(time.time()),
            "stacks": containers(), "keep": kept_names(), "heads": github_heads(root),
            "links": [(p, os.path.realpath(p)) for w in trees for p in package_links(w["worktree"])]}


def kept_out(path: str, ctx: dict) -> str:
    """Why nothing at this path may go, whatever it is: a reading that failed, the keep list, or a program inside."""
    real = os.path.realpath(path)
    for name, what in (("keep", "the keep list"), ("cwds", "the process list"), ("chats", "the list of live chats"), ("parked", "the parked chats"),
                       ("stacks", "the running containers"), ("held", "the leases"), ("heads", "what GitHub has")):
        if ctx[name] is None:
            return f"{UNREAD} {what}"
    if any(inside(real, os.path.realpath(k)) if "/" in k else k == Path(path).name for k in ctx["keep"]):
        return "on the keep list"
    if any(inside(folder, real) for folder in ctx["parked"]):
        return "a parked chat comes back to it"
    return "a program runs or has a file open inside" if any(inside(c, real) for c in ctx["cwds"]) else ""


def in_use(wt: dict, ctx: dict) -> str:
    """Why somebody still needs this worktree, '' when nobody does."""
    path = wt["worktree"]
    real = os.path.realpath(path)
    if real == ctx["main"]:
        return "main checkout"
    if any(inside(x, real) for x in ctx["exclude"]):
        return "current session checkout"
    if wt.get("bare"):
        return "bare"
    if wt.get("locked"):
        if not lock_owner_gone(wt["locked"]):
            return "locked"
        wt["stale_lock"] = True  # its recorded owner is gone; every other gate still applies
    if wt.get("prunable") or not os.path.isdir(path):
        return "missing directory"
    if why := kept_out(path, ctx):
        return why
    rc, gitdir = git(path, "rev-parse", "--absolute-git-dir")
    if rc:
        return f"{UNREAD} its git folder"
    ended = any(inside(x, real) for x in ctx.get("ended", []))
    if not ended and ctx["now"] - newest_activity(path, gitdir) < IDLE_HOURS * 3600:
        return f"active in the last {IDLE_HOURS:g} h"
    if any(p.stem in ctx["chats"] for p in project_dir(real).glob("*.jsonl")):
        return "a live chat works inside"
    if any(inside(h, real) for h in ctx["held"]):
        return "a lease holds it"
    repo, mine = {Path(ctx["root"]).name.lower()}, {slug(Path(path).name)}
    if any(folder_stands(pid, repo, mine) or any(inside(m, real) for m in mounts.split(",")) for pid, mounts in ctx["stacks"]):
        return "a running container uses it"
    if any(inside(target, real) and not inside(link, real) for link, target in ctx["links"]):
        return "another worktree uses its packages"
    if any(o != real and inside(o, real) for o in (os.path.realpath(w["worktree"]) for w in ctx["all"])) or \
            any(Path(path).glob(".context/*/.git")) or any(Path(path).glob(".claude/worktrees/*/.git")):
        return "another worktree nests inside"
    return ""


def only_here(wt: dict, ctx: dict) -> str:
    """What of this worktree exists nowhere else, '' when nothing does."""
    path, tip = wt["worktree"], str(wt.get("HEAD", ""))
    branch = str(wt.get("branch", "")).removeprefix("refs/heads/")
    there = on_github(path, tip, ctx["heads"]) if tip else None
    if not there:
        return "commits GitHub does not have" if there is False else f"{UNREAD} whether GitHub has its commit"
    rc, status = git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal", timeout=120)
    if rc or status:
        return "uncommitted or untracked changes" if status else f"{UNREAD} its changes"
    rc, stashes = git(path, "stash", "list", "--format=%gs")
    if rc or re.search(rf"^(?:WIP on|On) {re.escape(branch) if branch else re.escape('(no branch)')}:", stashes, re.M):
        return f"{UNREAD} its stashes" if rc else "a stash of its branch"
    import ended_sessions
    wt["archive"], wt["left"] = [], ended_sessions.left_behind(path, ctx["heads"])
    if wt["left"] is None:
        return f"{UNREAD} which commits only its log names"
    # only the pull request of its own branch proves its pictures: a detached checkout at a merged head took new ones nobody posted
    why = ignored_verdict(path, ctx["main"], wt["archive"]) or pictures(path, evidence_pr(wt, ctx)[0] == "MERGED")
    for repo in () if why else ended_sessions.checkouts(path):  # a clone at any depth, build folders included, goes with the worktree
        if os.path.realpath(repo) != os.path.realpath(path) and (left := clone_holds(repo, path, ctx, wt["archive"])):
            return f"a clone inside holds {left}: {os.path.relpath(repo, path)}"
    return why


def clone_holds(repo: str, path: str, ctx: dict, archive: list) -> str:
    """What this clone inside the worktree at PATH has that exists nowhere else; its machine-local files join ARCHIVE."""
    import ended_sessions
    if left := ended_sessions.unsaved(repo):
        return left
    if ended_sessions.left_behind(repo, ls_remote(repo) or ()) != []:
        return "commits only its log names"
    if git(repo, "rev-parse", "--is-bare-repository")[1] == "true":
        return ""
    own = []
    left = ignored_verdict(repo, ctx["main"], own) or pictures(repo, False)
    archive += [os.path.join(os.path.relpath(repo, path), rel) for rel in own]
    return left


def keep_commits(root: str, path: str, oids: list) -> bool:
    """Each commit only this worktree's log names gets a ref in the repository before the folder goes: `refs/keep/<folder>-<commit>`."""
    for oid in oids:
        ref = f"refs/keep/{slug(Path(path).name)}-{oid[:12]}"
        git(root, "update-ref", "-m", "session-reaper: only in the log of a removed worktree", ref, oid)
        if git(root, "rev-parse", "-q", "--verify", ref) != (0, oid):
            return False
    return True


def judge(wt: dict, ctx: dict) -> str:
    """'' when removable, else the reason it is retained."""
    return in_use(wt, ctx) or only_here(wt, ctx)


def archive_local_files(path: str, rels: list) -> bool:
    """Copy each differing machine-local file to LOCAL_ARCHIVE/<worktree>-<key>/<rel>: dirs 700, files 600."""
    if not rels:
        return True
    key = hashlib.sha1(os.path.realpath(path).encode()).hexdigest()[:12]
    dest = LOCAL_ARCHIVE / f"{Path(path).name}-{key}-{time.strftime('%Y%m%d%H%M%S')}"  # never overwrites one
    try:
        for rel in rels:
            target = dest / rel
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            d = target.parent
            while True:  # mkdir's mode is masked by umask and skips existing dirs: set each level explicitly
                os.chmod(d, 0o700)
                if d == LOCAL_ARCHIVE or LOCAL_ARCHIVE not in d.parents:
                    break
                d = d.parent
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write((Path(path) / rel).read_bytes())
            os.chmod(target, 0o600)
    except OSError:
        return False
    log({"local_archive": str(dest), "files": len(rels)})  # names and counts only, never values
    return True


def remove(wt: dict, ctx: dict) -> str:
    """'' once it is gone, else why it stays. It is judged again on what is true now: minutes may lie between the look and the removal."""
    path = wt["worktree"]
    ctx = {**ctx, **readings(ctx["root"])}
    wt = next((w for w in ctx["all"] if w.get("worktree") == path), None)
    why = judge(wt, ctx) if wt else "changed since it was judged"
    if why:
        return why
    branch, tip = str(wt.get("branch", "")).removeprefix("refs/heads/"), wt["HEAD"]
    learning.record_ledger(Path(path) / ".context" / "intent-ledger.md")
    archive_ledger(path)
    if not archive_local_files(path, wt["archive"]):
        return "local-file archive failed"
    if not keep_commits(ctx["root"], path, wt["left"]):
        return "a commit only its log names could not be kept"
    try:
        import record_sync
        if record_sync.left_in(path):  # its chats' work rows go to the database while their file is still there
            return "its work rows did not reach the config database yet"
        import state_retention
        state_retention.archive_context(Path(path), Path(ctx["root"]))
    except Exception:  # noqa: BLE001 - an unarchived .context keeps the worktree
        return ".context archive failed"
    if wt.get("stale_lock"):
        git(ctx["root"], "worktree", "unlock", path)
    rc, out = git(ctx["root"], "worktree", "remove", path, timeout=900)
    if rc:
        if wt.get("stale_lock"):  # a refused removal leaves it exactly as found
            git(ctx["root"], "worktree", "lock", "--reason", str(wt["locked"]), path)
        return f"git worktree remove refused: {out[:120]}"
    if branch and branch != ctx["default_name"] and not backs_open_pr(branch, tip, ctx["prs"]) \
            and git(ctx["root"], "rev-parse", f"refs/heads/{branch}") == (0, tip) \
            and (pr_done(ctx["root"], tip, ctx["prs"], branch) or git(ctx["root"], "merge-base", "--is-ancestor", tip, ctx["default"])[0] == 0):
        git(ctx["root"], "branch", "-D", branch)
    return ""


REPORTS = Path(os.environ.get("AGENT_WORKER_REPORTS") or HOME / ".local" / "state" / "agents" / "worker-reports")


def copy_stays(path: str, tip: str, ctx: dict) -> str:
    """Why this copy of the code stays beside its report, '' when its commit's work is finished and every file in it is in that commit."""
    if why := kept_out(path, ctx):
        return why
    if not ctx["prs_read"]:
        return f"{UNREAD} the pull requests"
    if not on_github(ctx["root"], tip, ctx["heads"]) or not on_github(ctx["root"], tip, {ctx["default"], *ctx["prs"]["done"]}):
        return "its pull request or branch is not finished"
    rc, tree = git(ctx["root"], "ls-tree", "-r", tip)
    there, newest, own = {line.split()[2] for line in tree.splitlines()}, os.lstat(path).st_mtime, 0
    for base, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in GENERATED_DIRS - EVIDENCE_DIRS]
        for full in (os.path.join(base, f) for f in [*files, *(d for d in dirs if os.path.islink(os.path.join(base, d)))]):
            data = os.fsencode(os.readlink(full)) if os.path.islink(full) else Path(full).read_bytes()
            if os.path.basename(full) not in GENERATED_DIRS and hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() not in there:
                return "holds files that are not in its commit"
            newest, own = max(newest, os.lstat(full).st_mtime), own + 1
    if rc or not own:
        return "no code in it"
    return f"active in the last {IDLE_HOURS:g} h" if ctx["now"] - newest < IDLE_HOURS * 3600 else ""


def code_copies(ctx: dict, dry: bool) -> dict:
    """The copies of this repo's code that workers unpacked beside their reports, each named after its commit (`src-<commit>`). The
    reports, their pictures and every folder with a file of its own stay."""
    out = {"removed": [], "retained": {}}
    for base, dirs, _ in os.walk(REPORTS):
        for name in list(dirs):
            path, commit = os.path.join(base, name), re.search(r"(?:^|-)([0-9a-f]{7,40})$", name)
            rc, tip = git(ctx["root"], "rev-parse", "-q", "--verify", commit[1] + "^{commit}") if commit else (1, "")
            if rc == 0 or name in GENERATED_DIRS or name == ".git":
                dirs.remove(name)
            if rc or os.path.islink(path):
                continue
            try:
                why = copy_stays(path, tip, ctx) or ("" if dry else copy_stays(path, tip, {**ctx, **readings(ctx["root"])}))
                if not why and not dry:
                    shutil.rmtree(path)
            except (OSError, subprocess.SubprocessError) as e:
                why = check_failed(e)
            if why:
                out["retained"][path] = why
            else:
                out["removed"].append(path)
    return out


def done_refs(root: str, default_name: str, checked_out: set, prs: dict) -> list:
    """Branch-only local heads whose tip is PR-proven done and backs no open PR. The config lands without pull requests: there a head
    of over a day that main holds already is done too."""
    config = os.path.realpath(root) == os.path.realpath(HOME / ".agents")
    heads = lambda *held: [tuple(line.split(" ")) for line in git(
        root, "for-each-ref", "--format=%(refname:short) %(objectname)", *held, "refs/heads")[1].splitlines()]
    on_origin, here, rows = heads(f"--merged=origin/{default_name}"), heads(f"--merged={default_name}") if config else [], []
    for name, tip in heads():
        if name in checked_out or name == default_name:
            continue
        if name.startswith("worktree-agent-"):  # the Agent tool's own checkout: no pull request ever names it
            rows += [(name, tip)] * ((name, tip) in on_origin)
        elif (name, tip) in here:
            moved = re.search(r"@\{(\d+)", git(root, "log", "-g", "-1", "--format=%gd", "--date=unix", f"refs/heads/{name}")[1])
            if moved and time.time() - int(moved[1]) > 86400:
                rows.append((name, tip))
        elif not backs_open_pr(name, tip, prs) and pr_done(root, tip, prs, name):
            rows.append((name, tip))
    return rows


def loose_refs(root: str, dry: bool) -> list:
    """Temporary refs without a receipt: reported, never deleted, since their maker is unknown. The orchestrator log gets
    how many are new since the last pass, so a helper nobody uses shows (24 Dec 2026)."""
    try:
        import orchestrator_log
        import task_refs
        names = task_refs.unrecorded(root)
        if not dry:
            path = STATE / "refs-without-receipt.json"
            seen = json.loads(path.read_text()) if path.is_file() else {}
            added = len(set(names) - set(seen.get(root, names)))
            path.write_text(json.dumps({**seen, root: names}))
            orchestrator_log._append([dict(t="leftover-refs", at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), epoch=time.time(),
                                           count=len(names), added=added)], orchestrator_log.log_path())
        return names
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return [f"unread: {type(exc).__name__}"]


def task_ref_pass(root: str, dry: bool) -> dict:
    """Retire the temporary refs (bin/task_refs.py receipts) of a session proven ended, each only while a branch,
    remote branch or tag still holds its commit, so nothing unique goes. Every other one without a live owner is
    listed."""
    out = {"removed": [], "unclear": []}
    try:
        import ended_sessions
        import task_refs
        with task_refs.receipts(root) as (data, _save):
            rows = dict(data["refs"])
        if not rows:
            return out
        live, paused = ended_sessions.live_sessions(), ended_sessions.paused_sessions()
        if live is None or paused is None:
            return out
        known = ended_sessions.transcripts()

        def held(oid):
            found = git(root, "for-each-ref", "--count=1", "--contains", oid, "refs/heads", "refs/remotes",
                        "refs/tags")
            return "" if found[0] == 0 and found[1] else "holds commits no branch or tag has"

        def unclear(ref, owner, why):
            out["unclear"].append({"class": "ref", "item": f"{ref} in {root}", "owner": owner, "why": why})

        ended = {}
        for ref, row in rows.items():
            sid = str(row.get("session") or row.get("owner") or "")
            if sid in live | paused:
                continue
            if ended_sessions.UUID.fullmatch(sid) and sid in known:
                ended.setdefault(row.get("owner"), set()).add(ref)
            else:
                unclear(ref, str(row.get("owner")), "its receipt names no session that can be proven ended")
        for owner, refs in ended.items():
            if any(r.get("owner") == owner and ref not in refs for ref, r in rows.items()):
                continue  # the same owner also has a ref whose session is not proven ended
            if dry:
                out["removed"] += [f"would delete {ref} {rows[ref]['oid']}" for ref in refs if not held(rows[ref]["oid"])]
                continue
            for result in task_refs.cleanup(root, owner, hold=held):
                if result["result"] == "deleted":
                    out["removed"].append(f"{result['ref']} {result['oid']}")  # `git update-ref <ref> <oid>` restores it
                elif result["result"] != "absent":
                    unclear(result["ref"], owner, result["result"])
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        out["skipped"] = type(exc).__name__
    return out


def sweep_session_env(now: float, dry: bool) -> dict:
    kept = removed = 0
    if not SESSION_ENV.is_dir():
        return {"removed": 0, "unlearned": 0}
    for d in SESSION_ENV.iterdir():
        try:
            if not d.is_dir() or any(d.iterdir()) or now - d.stat().st_mtime < 86400:
                continue
        except OSError:
            continue
        if not (learning.covered(d.name) if dry else learning.classify(d.name, unrecoverable_ok=True)):
            kept += 1
            continue
        if not dry:
            try:
                d.rmdir()
            except OSError:
                continue
        removed += 1
    return {"removed": removed, "unlearned": kept}


# ---------------------------------------------------------------- Docker leftovers
DOCKER_EVERY_S = 6 * 3600
SUPA_ID_RE = re.compile(r"^(?P<prefix>[a-z0-9]+(?:-[a-z0-9]+)*?)-(?P<slug>[a-z0-9][a-z0-9-]*)-(?P<slot>\d+)$")


def slug(name: str) -> str:
    """The folder part of a per-worktree Supabase project id, uncut: lowercase, non-alphanumeric runs to '-', trimmed."""
    return re.sub(r"^-|-$", "", re.sub(r"[^a-z0-9]+", "-", name.lower())) or "local"


def folder_stands(pid: str, repos, slugs) -> bool:
    """Whether this stack id can belong to one of these folders. Each project cuts the folder's name at a length of its own, so the id only
    has to begin like the name; two folders that begin alike both keep it."""
    parts = [pid[len(r) + 1:pid.rfind("-")] for r in repos if SUPA_ID_RE.match(pid) and pid.startswith(r + "-")]
    return any(s.startswith(part) for part in parts for s in slugs)


def docker(*args, timeout=60):
    try:
        r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return r.returncode, r.stdout.strip()


FIREWALL = Path(__file__).resolve().parent.parent / "dotfiles" / "agents-docker-firewall.sh"
PUBLIC_BIND = re.compile(r"(?:0\.0\.0\.0|\[::\]|::):(\d+)->")


def public_binds() -> list:
    """`name:port` for every running container port published on all interfaces (0.0.0.0 or ::)."""
    rc, listing = docker("ps", "--format", "{{.Names}}\t{{.Ports}}", timeout=10)
    out = []
    for line in listing.splitlines() if rc == 0 else []:
        name, _, ports = line.partition("\t")
        out += [f"{name}:{p}" for p in dict.fromkeys(PUBLIC_BIND.findall(ports))]
    return out


def docker_firewall(now: float) -> dict:
    """THE owner of the Docker host firewall on a Linux box (references/remote-machine-setup.md § Host platform):
    every tick runs `sudo -n agents-docker-firewall.sh ensure` from this checkout, so the DOCKER-USER rule is back
    within 10 minutes of a boot (the timer's OnBootSec) and an hour of anything removing it, with no service of
    its own. Without passwordless sudo it applies nothing and warns when a container port binds 0.0.0.0 or ::.
    Writes STATE/docker-firewall.json, which the fleet health probe reads. Never fails the tick."""
    if not sys.platform.startswith("linux") or os.environ.get("AGENT_DOCKER_FIREWALL") == "off":
        return {}
    if docker("info", "--format", "{{.ServerVersion}}", timeout=5)[0]:
        return {"skipped": "Docker daemon not running"}
    out = {"public_binds": public_binds()}
    try:
        r = subprocess.run(["sudo", "-n", "bash", str(FIREWALL), "ensure"], capture_output=True, text=True,
                           timeout=30, stdin=subprocess.DEVNULL)
        out["rule"] = (r.stdout.strip() or "failed") if r.returncode == 0 else \
            "no-passwordless-sudo" if re.search(r"password|authentication is required", r.stderr) else "failed"
    except (OSError, subprocess.TimeoutExpired):
        out["rule"] = "failed"
    if out["rule"] not in ("present", "applied") and out["public_binds"]:
        out["warning"] = "Docker ports published on all interfaces with no host firewall: " + ", ".join(out["public_binds"])
        print("WARNING: " + out["warning"], file=sys.stderr)
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / "docker-firewall.json").write_text(json.dumps({"at": now, **out}) + "\n")
    except OSError:
        pass
    return out


def known_repos(swept: str) -> dict:
    """{lowercased folder name: root} of every repo this machine sweeps (machine_repos) plus the swept repo."""
    return {Path(root).name.lower(): root for root in [*machine_repos(), swept]}


def live_folder_slugs(roots: list, gone: list = ()) -> set:
    """Slugs of every folder but GONE a per-worktree stack could belong to: each known repo's worktrees and
    `.claude/worktrees/*`, and every folder up to two levels under WORKTREE_ROOT, `.context/*` included."""
    names = set()
    for root in roots:  # paths, not folder names: two repos can share a name
        trees = [Path(w["worktree"]) for w in worktrees(root)]
        if not trees:
            raise OSError(f"{root} lists no worktree, not even its own")
        names |= {p.name for t in trees for p in (t, *(t.parent.iterdir() if t.parent.is_dir() else ())) if str(p) not in gone}  # a clone beside them too
        names |= {p.name for p in Path(root).glob(".claude/worktrees/*") if p.is_dir() and str(p) not in gone}
    for pattern in ("*", "*/*", "*/*/*", "*/*/.context/*"):
        names |= {p.name for p in WORKTREE_ROOT.glob(pattern) if p.is_dir() and str(p) not in gone}
    return {slug(n) for n in names}


def stack_volumes(swept: str, dry: bool, gone: list) -> dict:
    """The databases and volumes of a stack whose folder is gone go in the same run, with its stopped containers; a local start builds
    them again. One a running container uses stays, and so does every one when Docker can't say. GONE: what a preview would remove."""
    out = {"removed": [], "retained": {}}
    rc, listing = docker("volume", "ls", "--filter", "label=com.supabase.cli.project",
                         "--format", '{{.Name}}\t{{.Label "com.supabase.cli.project"}}')
    repos, live = known_repos(swept), None
    for line in listing.splitlines() if rc == 0 else []:
        name, _, pid = line.partition("\t")
        prefix = next((r for r in repos if SUPA_ID_RE.match(pid) and pid.startswith(r + "-")), "")
        if not prefix:
            out["retained"][name] = "project id is not a per-worktree id of a known repo"
            continue
        try:
            live = live or live_folder_slugs([*machine_repos(), swept], gone)
        except OSError:
            out["retained"][name] = f"{UNREAD} which folders stand"
            continue
        if folder_stands(pid, repos, live):
            continue  # its folder still exists
        (rc, running), (rc2, stopped) = (docker("ps", *every, "-q", "--filter", f"volume={name}") for every in ((), ("-a",)))
        if rc or rc2 or running:
            out["retained"][name] = "a running container uses it" if running else f"{UNREAD} its containers"
        elif not dry and (stopped and docker("rm", *stopped.split())[0] or docker("volume", "rm", name)[0]):
            out["retained"][name] = "docker refused"
        else:
            out["removed"].append(name)
    return out


STACK_IMAGE_RE = re.compile(r"^(?:public\.ecr\.aws/)?supabase/")
IMAGE_KEEP_S = 7 * 86400  # as long as the build cache


def image_name(name: str, start: bool = False) -> str:
    """A repository as `docker image ls` lists it, without Docker Hub's prefixes. `start`: the image as a container's start wrote
    it. No tag means `:latest`, a digest beside a tag says nothing more, and a digest alone names each tag here (`repo@`)."""
    name, digest, _ = name.partition("@")
    for prefix in ("docker.io/", "index.docker.io/", "library/"):
        name = name.removeprefix(prefix)
    if not start or name.startswith("sha256:") or ":" in name.rsplit("/", 1)[-1]:
        return name
    return name + ("@" if digest else ":latest")


def images_read(now: float) -> "tuple | None":
    """(image rows, ids a container uses now, {id: last seen in use}), or None when one of Docker's answers fails. Docker keeps no
    last use of an image, so every sweep notes it in STATE/docker-images.json: a container that exists now, or one Docker's short
    event memory still names (a test's `--rm` container is gone within minutes). An image met for the first time, and every one when
    the note cannot be read, counts as used now. A container that starts and ends between two sweeps, longer ago than that memory,
    leaves no trace."""
    answers = []
    for ask in (("ps", "-a", "-q"),
                ("image", "ls", "--no-trunc", "--format", "{{.Repository}}\t{{.Tag}}\t{{.ID}}\t{{.CreatedAt}}"),
                ("events", "--since", str(int(now - 2 * 3600)), "--until", str(int(now)), "--filter", "type=container",
                 "--filter", "event=create", "--format", "{{.Actor.Attributes.image}}")):
        rc, out = docker(*ask, timeout=20)
        if rc:
            return None  # cannot prove which images are in use: remove none, and ask a hanging Docker no more
        answers.append(out)
    ids, listing, events = answers
    rc, out = docker("inspect", "--format", "{{.Image}}", *ids.split(), timeout=20) if ids else (0, "")
    if rc:
        return None
    used = set(out.split())
    rows = [line.split("\t") for line in listing.splitlines() if line.count("\t") == 3]
    named = {image_name(name, True) for name in events.split()}
    try:
        seen = {k: float(v) for k, v in json.loads((STATE / "docker-images.json").read_text()).items()}
    except (OSError, ValueError, TypeError, AttributeError):
        seen = {}
    fresh = used | {iid for repo, tag, iid, _ in rows if named & {f"{image_name(repo)}:{tag}", iid, f"{image_name(repo)}@"}}
    return rows, used, {iid: now if iid in fresh else min(now, seen.get(iid, now)) for _, _, iid, _ in rows}


def images_note(seen: dict) -> bool:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        part = STATE / f"docker-images.{os.getpid()}.part"
        part.write_text(json.dumps(seen))
        os.replace(part, STATE / "docker-images.json")
        return True
    except OSError:
        return False


def images_noted(now: float):
    """images_read with its note saved: every sweep, also the ones between two Docker cleanups. None when it cannot be saved: a
    use nobody could note is no proof of disuse."""
    read = images_read(now)
    return read if read and images_note(read[2]) else None


def image_sweep(dry: bool, now: float, read) -> tuple:
    """(images removed, stack images kept). Plain `docker image rm` (no -f), so Docker itself still refuses an
    image a container uses; the used set is also excluded up front."""
    if not read:
        return [], []
    rows, used, seen = read
    newest = {}
    for repo, tag, iid, created in rows:
        if STACK_IMAGE_RE.match(repo) and tag != "<none>" and created > newest.get(repo, ("", ""))[0]:
            newest[repo] = (created, iid)
    keep_ids = {iid for _, iid in newest.values()} | used | {iid for iid, at in seen.items() if now - at < IMAGE_KEEP_S}
    removed, kept = [], sorted(f"{r}:{t}" for r, t, i, _ in rows if i in keep_ids and STACK_IMAGE_RE.match(r))
    for repo, tag, iid, _ in rows:
        if iid in keep_ids:
            continue
        ref = iid if tag == "<none>" or repo == "<none>" else f"{repo}:{tag}"
        if dry or docker("image", "rm", ref, timeout=120)[0] == 0:
            removed.append(ref)
            seen.pop(iid, None)
    if removed and not dry:
        images_note(seen)  # downloaded again before the next sweep, it is a new image, not the unused one
    return removed, kept


def images_told(removed: list, rows: list, now: float) -> None:
    """One row a cleanup in the config's log: how many images went, and how many tags that went in the last 7 days are here again:
    downloaded or built a second time."""
    note = STATE / "docker-images-gone.json"
    try:
        gone = json.loads(note.read_text())
    except (OSError, ValueError):
        gone = {}
    try:
        here = {f"{repo}:{tag}" for repo, tag, _, _ in rows}
        gone = {ref: at for ref, at in gone.items() if now - at < IMAGE_KEEP_S}
        back = sorted(here & set(gone))
        note.write_text(json.dumps({**{r: at for r, at in gone.items() if r not in back}, **{r: now for r in removed}}))
        import orchestrator_log
        orchestrator_log.signal("docker-images", removed=len(removed), back=len(back), names=back[:5])
    except Exception as why:  # noqa: BLE001 - a reading never costs the sweep
        print(f"docker image reading not written: {why}", file=sys.stderr)


def docker_sweep(swept: str, dry: bool, now: float, gone: list = ()) -> dict:
    """THE Docker cleanup policy (the one owner). Delete what is rebuildable and idle, never the working set of the next local start:
      - a named per-worktree Supabase volume with its folder, in every sweep (stack_volumes);
      - at most every 6 h, and only when the daemon already runs: unused ANONYMOUS volumes (`docker volume prune -f`; never `-a`), build
        cache unused for 7 days, and images no sweep saw in use for 7 days (images_read), except the current stack image set (the newest
        tag per `supabase/*` or `public.ecr.aws/supabase/*` repository); an image any container uses is never removed.
    Never `system prune -a --volumes`, never a named volume of a live folder. Nothing at all while docker.stamp lies in the future."""
    stamp = STATE / "docker.stamp"
    with contextlib.suppress(OSError):
        if stamp.stat().st_mtime > now + 60:  # `touch -t <when>` on it holds all of this until then
            return {"skipped": "on hold until " + time.strftime("%d %b %H:%M", time.localtime(stamp.stat().st_mtime))}
    if docker("info", "--format", "{{.ServerVersion}}", timeout=5)[0]:
        return {"skipped": "Docker daemon not running"}
    out = {"stack_volumes": stack_volumes(swept, dry, gone)}
    read = images_read(now) if dry else images_noted(time.time())
    try:
        if not dry and now - stamp.stat().st_mtime < DOCKER_EVERY_S:
            return {**out, "skipped": "ran in the last 6 h"}
    except OSError:
        pass
    if not dry:
        STATE.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        out["volume_prune"] = docker("volume", "prune", "-f", timeout=180)[1].splitlines()[-1:]  # anonymous only
        out["builder_prune"] = docker("builder", "prune", "-f", "--filter", "until=168h", timeout=180)[1].splitlines()[-1:]
        now = time.time()
        read = read and images_noted(now)  # the two above can take minutes: a use in them counts
    out["images_removed"], out["images_kept_stack"] = image_sweep(dry, now, read)
    if not dry and read:
        images_told(out["images_removed"], read[0], now)
    return out


CLEARED = {".fallow"}  # a cache that also goes out of a worktree that stays for its work; add "node_modules" or ".next" here to widen it


def clear_caches(wt: dict, ctx: dict, dry: bool) -> list:
    """The CLEARED folders that git ignores in a worktree nobody uses, whose own work keeps it."""
    status = git(wt["worktree"], "--no-optional-locks", "status", "--porcelain", "--ignored", "-z", timeout=120)[1]
    found = [os.path.join(wt["worktree"], e[3:].rstrip("/")) for e in status.split("\0") if e.startswith("!! ")]
    found = [f for f in found if os.path.basename(f) in CLEARED and os.path.isdir(f) and not os.path.islink(f)]
    if dry or not found or in_use(wt, {**ctx, **readings(ctx["root"])}):
        return found if dry else []
    for folder in found:
        shutil.rmtree(folder, ignore_errors=True)
    return found


def sweep(root: str, exclude: list, dry: bool, ended: list = (), small: bool = False) -> dict:
    """One pass over a repo. A `small` one judges only the worktrees the `ended` session was in, and none of them is its end."""
    import ended_sessions
    root = os.path.realpath(root)
    if not ended_sessions.in_scope(root):
        return {"repo": root, "removed": [], "retained": {}, "dry": dry, "skipped": "another owner's project: nothing of it is touched"}
    rc, default = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    report = {"repo": root, "removed": [], "retained": {}, "dry": dry, "unclear": []}
    started, cpu, free = time.time(), cpu_seconds(), shutil.disk_usage(root).free
    own = lambda w: (at := os.path.realpath(w["worktree"])) != root and any(inside(os.path.realpath(x), at) for x in ended)  # noqa: E731
    if small and not any(map(own, worktrees(root))):
        return dict(report, skipped="that session was in no worktree, and the repo had its pass within the hour")
    if rc or not default:
        report["skipped"] = "no origin/HEAD"
    else:
        if not dry:  # what GitHub has must be here to compare with; a failed fetch only keeps more
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                git(root, "fetch", "--quiet", "--no-auto-maintenance", "origin", timeout=300)
        rows = pr_list(root)
        ctx = {"root": root, "main": root, "default": default, "default_name": default.split("/", 1)[1],
               "exclude": [os.path.realpath(x) for x in exclude if x], "prs": pr_index(rows), "prs_read": rows is not None,
               "ended": [os.path.realpath(x) for x in ended if x and os.path.realpath(x) != root], "dry": dry, **readings(root)}
        all_wt = list(filter(own, ctx["all"])) if small else ctx["all"]
        folders = sum(os.path.isdir(w["worktree"]) for w in all_wt)
        live = session_ids_alive()
        report["pr_proof"] = "unavailable" if rows is None else len(rows)
        try:
            report["evidence"] = evidence_pass(all_wt, ctx, dry)
        except Exception as e:  # noqa: BLE001 - evidence pruning never stops the sweep
            report["evidence"] = {"error": type(e).__name__}
        for wt in all_wt:
            if time.time() - started > BUDGET_S:
                report["retained"][wt["worktree"]] = "sweep budget reached"
                continue
            try:
                used = in_use(wt, ctx)
                why = used or only_here(wt, ctx)
                if not why and not dry:
                    why = remove(wt, ctx)
                elif why and not used and UNREAD not in why:
                    report.setdefault("caches", []).extend(clear_caches(wt, ctx, dry))
            except Exception as e:  # one bad candidate never stops the sweep
                why = check_failed(e)
            if why:
                report["retained"][wt["worktree"]] = why
                try:
                    row = unclear_worktree(wt, why, ctx, live)
                except Exception:  # noqa: BLE001 - a row that can't be built never stops the sweep
                    row = None
                if row:
                    report["unclear"].append(row)
            else:
                report["removed"].append(wt["worktree"])
                if wt.get("left"):  # refs/keep/ holds them now
                    report.setdefault("kept_commits", {})[wt["worktree"]] = len(wt["left"])
        if small:
            return dict(report, cpu_s=round(cpu_seconds() - cpu, 2))
        report["code_copies"] = code_copies(ctx, dry)
        stays = [*report["retained"].values(), *report["code_copies"]["retained"].values()]
        report["stays"] = dict(collections.Counter(re.split(r" \(|: | path ", why)[0] for why in stays).most_common())
        report["folders"] = [folders, folders - len(report["removed"])]
        checked = {str(w.get("branch", "")).removeprefix("refs/heads/") for w in worktrees(root)}
        done = done_refs(root, ctx["default_name"], checked, ctx["prs"])
        if not dry:
            for name, tip in done:
                if git(root, "rev-parse", f"refs/heads/{name}")[1] == tip:
                    git(root, "branch", "-D", name)
        report["done_refs"] = [n for n, _ in done]
        report["refs_without_receipt"] = loose_refs(root, dry)
        report["task_refs"] = task_ref_pass(root, dry)
    now = time.time()
    report["session_env"] = sweep_session_env(now, dry)
    # classifying writes learning records and reads transcripts for up to 60 s: never in a preview
    report["state_classified"] = "skipped: dry run" if dry else learning.classify_state(now)
    report["state"] = {} if dry else learning.prune_state(now)
    if os.environ.get("AGENT_STATE_RETENTION") != "off":  # bin/state_retention.py owns the windows and caps
        try:
            import state_retention
            report["retention"] = state_retention.compact(Path(root), cwd_snapshot(), dry, machine_wide=True)
        except Exception as e:  # noqa: BLE001 - retention never stops the sweep
            report["retention"] = {"error": type(e).__name__}
    report["docker"] = docker_sweep(root, dry, now, report["removed"] if dry else ()) if os.environ.get("AGENT_SESSION_REAPER_DOCKER") != "off" else {}
    report["unlearned_sessions"] = len(learning.pending())
    if not dry and "skipped" not in report:
        import state_retention
        state_retention.record_sweep(True, report.get("evidence"), report["stays"].get("unclassified ignored", 0))
    report["free_gb"] = [round(b / 1e9, 1) for b in (free, shutil.disk_usage(root).free)]
    report["cpu_s"] = round(cpu_seconds() - cpu, 2)
    return report


# ---------------------------------------------------------------- what code can't decide: one list per machine
UNCLEAR = "unclear.json"
PLAIN_OWNER = re.compile(r"^(main checkout|current session checkout|bare|on the keep list|active in the last|a program runs|a live chat|"
                         r"a lease|a running container|a parked chat|another worktree uses|sweep budget reached|can't read)")
LEFTOVER_S = 86400


def cpu_seconds() -> float:
    """This process and the children it has waited for."""
    return sum(os.times()[:4])


def session_ids_alive() -> set:
    """Live and paused session ids; empty when unreadable (a row only ever lists, it removes nothing)."""
    try:
        import ended_sessions
        return (ended_sessions.live_sessions() or set()) | (ended_sessions.paused_sessions() or set())
    except Exception:  # noqa: BLE001
        return set()


def unclear_worktree(wt: dict, why: str, ctx: dict, live: set):
    """This kept worktree as a row of the list, or None when its owner is plain (PLAIN_OWNER, a live or paused session, a write within
    IDLE_HOURS, a lock whose recorded process lives)."""
    path = wt["worktree"]
    if PLAIN_OWNER.match(why) or why == "locked" and LOCK_OWNER.search(str(wt.get("locked"))):
        return None
    since = newest_activity(path, git(path, "rev-parse", "--absolute-git-dir")[1] or path) if os.path.isdir(path) else None
    if since and ctx["now"] - since < IDLE_HOURS * 3600:
        return None
    # transcript folder names only: reading the ledger would write learning records, and a preview writes none
    logs = sorted(project_dir(os.path.realpath(path)).glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    if any(p.stem in live for p in logs):
        return None
    owner = f"ended session {logs[-1].stem}" if logs else "unknown"
    return {"class": "worktree", "item": path, "owner": owner, "why": why, "since": since}


def unclear_rows(reports: list) -> tuple:
    """(rows, the sources that reported) from one tick's reports. A source that did not run keeps its old rows."""
    rows, ran = [], set()

    def add(source, kind, item, owner, why, since=None):
        rows.append({"source": source, "class": kind, "item": item, "owner": owner, "why": why, "since": since})

    for report in reports:
        root = report.get("repo")
        if root and "skipped" not in report:
            source = "repo:" + root
            ran.add(source)
            for r in report.get("unclear", []):
                add(source, r["class"], r["item"], r["owner"], r["why"], r.get("since"))
            for name in report.get("refs_without_receipt", []):
                if not name.startswith("unread:"):
                    add(source, "ref", f"{name} in {root}", "unknown", "no receipt says who made it")
            for r in (report.get("task_refs") or {}).get("unclear", []):
                add(source, r["class"], r["item"], r["owner"], r["why"])
            for pid, why in (report.get("orphan_workers") or {}).get("kept", {}).items():
                if why.startswith("no launch receipt"):
                    add(source, "agent", f"process {pid}", "unknown", why)
        ended = report.get("ended_sessions") or {}
        if "after" in ended:
            import ended_sessions
            ran.add("ended")
            plain = (ended_sessions.NAMED, "a program runs", "another folder of this session",
                     "written to during", "holding or recent-write")

            def age(path):
                try:
                    return os.lstat(path).st_mtime
                except OSError:
                    return None
            owners = ended.get("retained_owners", {})
            waits = {**ended.get("kept", {}), **(ended.get("tool_temp") or {}).get("waits", {})}
            for path, why in waits.items():
                if not why.startswith(plain):
                    add("ended", "folder", path, owners.get(path, {}).get("session", "unknown"), why, age(path))
            for pid, what in (ended.get("programs") or {}).get("unknown_owner", {}).items():
                add("ended", "program", f"process {pid}: {what}", "unknown", "nothing says which session started it")
        browsers = (report.get("test_browser") or {}).get("ports")
        if browsers is not None and not any("skipped" in b for b in browsers.values()):
            ran.add("browser")
            for found in browsers.values():
                for r in found.get("unclear", []):
                    add("browser", "tab" if r["item"].startswith("tab ") else "browser", r["item"], r["owner"], r["why"])
    return rows, ran


def write_unclear(rows: list, ran: set, repos: list, now: float) -> list:
    import atomic_file
    path = STATE / UNCLEAR
    try:
        old = json.loads(path.read_text())["items"]
    except (OSError, ValueError, KeyError, TypeError):
        old = []
    first = {(r["class"], r["item"]): r["first_seen"] for r in old}
    there = {"repo:" + r for r in repos}
    kept = [r for r in old if r["source"] not in ran and (not r["source"].startswith("repo:") or r["source"] in there)]
    items = kept + [{**r, "first_seen": first.get((r["class"], r["item"]), now)} for r in rows]
    STATE.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps({"at": int(now), "items": items}, indent=1), mode=0o600)
    return items


def put_back_count(now: float) -> int:
    """Folders returned from holding in the holding window: the removals that turned out wrong."""
    import ended_sessions
    try:
        lines = (STATE / ended_sessions.PUT_BACKS).read_text().splitlines()
        return sum(now - json.loads(line)["at"] <= ended_sessions.HOLD_D * 86400 for line in lines)
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def tick_numbers(reports: list, repos: list, now: float) -> dict:
    """Write this machine's list and count what the cleanup is measured by."""
    rows, ran = unclear_rows(reports)
    items = write_unclear(rows, ran, repos, now)
    over = {}
    for r in items:
        if now - (r.get("since") or r["first_seen"]) > LEFTOVER_S:
            over[r["class"]] = over.get(r["class"], 0) + 1
    return {"unclear": len(items), "over_24h": sum(over.values()), "over_24h_by_class": over,
            "wrongly_removed": put_back_count(now)}


def unclear_text(now: float) -> str:
    try:
        items = json.loads((STATE / UNCLEAR).read_text())["items"]
    except (OSError, ValueError, KeyError, TypeError):
        return "no list yet: it is written by the next tick"
    lines = [f"{len(items)} item(s) code can't decide; none is removed by being listed"]
    for r in sorted(items, key=lambda r: r.get("since") or r["first_seen"]):
        hours = int((now - (r.get("since") or r["first_seen"])) // 3600)
        lines.append(f"{hours} h | {r['class']} | {r['item']} | owner: {r['owner']} | {r['why']}")
    return "\n".join(lines)


def test_browser_pass() -> dict:
    """Every test browser here: close ended owners' tabs (bin/test-browser-tabs.py ended_pass). A run with its own
    reaper state (a test) never touches the machine's browser."""
    given = os.environ.get("AGENT_TEST_BROWSER_SWEEP_PORTS")
    if given is None and os.environ.get("AGENT_SESSION_REAPER_STATE"):
        return {}
    try:
        spec = importlib.util.spec_from_file_location("_test_browser_tabs",
                                                      Path(__file__).resolve().with_name("test-browser-tabs.py"))
        tabs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tabs)
        ports = [int(p) for p in given.split(",") if p] if given is not None else tabs.test_browsers()
        if ports is None:
            return {"skipped": "listening ports unreadable"}
        return {"ports": {str(p): tabs.ended_pass(p) for p in sorted(ports)}}
    except Exception as e:  # noqa: BLE001 - one failed pass never stops the tick
        return {"skipped": type(e).__name__}


def lock(root: str):
    STATE.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(root.encode()).hexdigest()[:16]
    fh = open(STATE / f"{key}.lock", "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None, key
    return fh, key


_turn = False  # this process holds the machine's turn


@contextlib.contextmanager
def machine_turn(wait_s: float = 0, parks: bool = False):
    """True while this process holds the machine's one cleanup turn; False when another still holds it after wait_s. On the Mac Simon
    works at a pass first waits for his share, before it takes the turn and within the same wait_s, and one that may not wait leaves
    the work to a later pass. A pass that parks agents (`parks`) gives him memory back, so it waits for nothing."""
    global _turn
    if _turn:
        yield True
        return
    STATE.mkdir(parents=True, exist_ok=True)
    until = time.monotonic() + wait_s
    if not parks and not host_platform.step_aside("clean-up", wait_s) and not wait_s:
        yield False
        return
    with open(STATE / "machine.lock", "a") as fh:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= until:
                    yield False
                    return
                time.sleep(1)
        _turn = True
        try:
            yield True
        finally:
            _turn = False


def age_s(path: Path) -> float:
    """Seconds since this file was written; one that is not there was never."""
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return float("inf")


# ---------------------------------------------------------------- simulators that appeared while a session ran
SIM_DEVICES = Path(os.environ.get("AGENT_SIM_DEVICES_DIR") or
                   HOME / "Library" / "Developer" / "CoreSimulator" / "Devices")
CAPACITY_STATE = Path(os.environ.get("AGENT_LOCAL_CAPACITY_STATE") or HOME / ".agents" / "state" / "local-capacity")
SHUTDOWN = 1
HUMAN_NAMED = re.compile(r"\bfor\b", re.I)  # "<purpose> for <person>" (references/ios-simulator.md) is kept


def sims() -> dict:
    """{UDID: (name, state, last use, one of Xcode's own set)} read from each device.plist, so no simulator service is started to read it.
    Last use is the later of Apple's lastUsedAt (UTC, written at a boot) and the file's own time (a creation, a shutdown); None is not known."""
    import plistlib
    plain = lambda text: re.sub(r"[^a-z0-9]", "", str(text).lower())  # noqa: E731
    out = {}
    try:
        for plist in SIM_DEVICES.glob("*/device.plist"):
            try:
                d, used = plistlib.loads(plist.read_bytes()), plist.stat().st_mtime
            except Exception:
                continue
            booted = d.get("lastUsedAt")
            if isinstance(booted, datetime.datetime):
                used = max(used, booted.replace(tzinfo=datetime.timezone.utc).timestamp())
            elif booted is not None:
                used = None
            if d.get("UDID") and not d.get("isDeleted"):  # Xcode names its own after their type: "iPad (A16)", …SimDeviceType.iPad-A16
                out[d["UDID"]] = (str(d.get("name", "")), d.get("state"), used, plain(str(d.get("deviceType")).rsplit(".", 1)[-1]).startswith(plain(d.get("name"))))
    except OSError:
        pass
    return out


def sim_keep_reason(udid: str, name: str, state, used, xcodes: bool) -> str:
    """Why a device stays, or "". That it appeared while a session ran proves no owner (another chat's phone went that way three seconds
    after its walk, 31 Dec 2026), so only a device nobody used for IDLE_HOURS goes."""
    if name.startswith("agent"):
        return "the shared warmed agent device"
    if xcodes:
        return "the shared set Xcode made"
    if HUMAN_NAMED.search(name):
        return "named for a person"
    if state != SHUTDOWN:
        return "not shut down"
    try:
        for f in CAPACITY_STATE.glob("*.json"):
            if udid in f.read_text(errors="replace"):
                return "claimed or leased in local-capacity"
    except OSError:
        return "local-capacity state unreadable"
    if used is None:
        return f"{UNREAD} when it was last used"
    return f"used in the last {IDLE_HOURS:g} h" if time.time() - used < IDLE_HOURS * 3600 else ""


def sim_lifecycle(event: str, sid: str, dry: bool = False) -> dict:
    """SessionStart snapshots the devices; SessionEnd records the ones that appeared since, so what stood here before is never touched.
    Every run deletes recorded devices once their session is learned from and each passes sim_keep_reason, read again right before it goes."""
    d = STATE / "sims"
    out = {"deleted": [], "retained": {}}
    if not SIM_DEVICES.is_dir():
        return out
    d.mkdir(parents=True, exist_ok=True)
    if sid and learning.SID_RE.match(sid):
        start = d / f"{sid}.start.json"
        if event == "SessionStart" and not start.exists():
            start.write_text(json.dumps(sorted(sims())))
        elif event == "SessionEnd" and start.exists():
            before = set(json.loads(start.read_text() or "[]"))
            made = sorted(set(sims()) - before)
            if made:
                (d / f"{sid}.created.json").write_text(json.dumps(made))
            start.unlink()
    for rec in d.glob("*.created.json"):
        owner = rec.name.split(".", 1)[0]
        left = []
        for udid in json.loads(rec.read_text() or "[]"):
            device = sims().get(udid)
            if not device:
                continue
            name, why = device[0], sim_keep_reason(udid, *device)
            if not why and not learning.classify(owner):
                why = "unlearned: its session awaits end-of-session learning"
            if why:
                out["retained"][f"{name} ({udid})"] = why
                if not why.startswith(("the shared", "named for")):
                    left.append(udid)
                continue
            if dry:
                out["deleted"].append(f"{name} ({udid})")
                continue
            try:
                r = subprocess.run(["xcrun", "simctl", "delete", udid], capture_output=True, timeout=120)
                ok = r.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                ok = False
            (out["deleted"] if ok else left).append(f"{name} ({udid})" if ok else udid)
        if not dry:
            if left:
                rec.write_text(json.dumps(left))
            else:
                rec.unlink()
    for old in d.glob("*.start.json"):  # a session that never ended cleanly: its snapshot expires in 14 days
        try:
            if time.time() - old.stat().st_mtime > 14 * 86400:
                old.unlink()
        except OSError:
            pass
    return out


def ruled_out_here() -> bool:
    """True on a machine Simon ruled out: no cleanup runs, not from its own timer or sessions either. The home machine
    reads its registry; another machine has the file `settings_split.py stop-cleanup` put there, which the first
    landing after he allows the machine removes. No registry (the normal state of a server) rules nothing out; one that
    is there and cannot be read stops the cleanup."""
    if RULED_OUT.exists():
        return True
    try:
        import machine_allocator
        return any(m.get("local") and machine_allocator.is_ruled_out(m)
                   for m in machine_allocator.read_registry().get("machines", []))
    except Exception:  # noqa: BLE001 - what it says is unknown, so nothing is removed
        return True


def hook() -> int:
    """SessionStart/SessionEnd: start one detached `run` for this session, return at once."""
    if os.environ.get("AGENT_SESSION_REAPER") == "off":
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    event = str(payload.get("hook_event_name", ""))
    pr = ""
    if event == "PostToolUse":
        m = PR_DONE_CMD.search(str((payload.get("tool_input") or {}).get("command", "")))
        if not m:
            over = pressed()  # any session's next command is the "at once" of a machine that filled up
            if over:
                detach([sys.executable, str(Path(__file__).resolve()), "ended", "--event", json.dumps(over)])
            return 0
        pr = m.group(3) or "0"
    cwd = payload.get("cwd") or os.getcwd()
    argv = [sys.executable, str(Path(__file__).resolve()), "run", "--event", event,
            "--sid", str(payload.get("session_id", "")), "--exclude", cwd] + (["--pr", pr] if pr else [])
    root = repo_root(cwd) if os.path.isdir(cwd) else ""
    if root:
        argv += ["--repo", root]
    STATE.mkdir(parents=True, exist_ok=True)
    detach(argv)
    return 0


def detach(argv: list) -> None:
    subprocess.Popen(host_platform.apart(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def remotes() -> list:
    """ssh aliases of the other machines that may hold worktrees of the same repo."""
    if "AGENT_SESSION_REAPER_REMOTES" in os.environ:
        return [a for a in os.environ["AGENT_SESSION_REAPER_REMOTES"].split(os.pathsep) if a]
    try:
        import machine_allocator
        return [m["ssh"] for m in machine_allocator.read_registry().get("machines", [])
                if not m.get("local") and m.get("ssh") and not machine_allocator.closed(m)]
    except Exception:  # noqa: BLE001 - no registry: this machine only
        return []


def trigger_remotes(repo: str) -> dict:
    """Start the merge/close one-shot on each remote machine; returns {alias: exit code}."""
    real, home = os.path.realpath(repo), os.path.realpath(str(HOME))
    where = ('"$HOME"/' + shlex.quote(os.path.relpath(real, home))) if inside(real, home) else shlex.quote(real)
    remote_cmd = ('p=' + where + '; [ -d "$p/.git" ] || exit 0; '
                  'nohup python3 "$HOME/.agents/bin/session-reaper.py" run --event PostToolUse --repo "$p" '
                  '>/dev/null 2>&1 </dev/null &')
    out = {}
    for alias in remotes():
        try:
            import machine_allocator
            r = subprocess.run(machine_allocator.ssh_argv(alias) + [remote_cmd],
                               capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            out[alias] = r.returncode
        except (OSError, ValueError, subprocess.TimeoutExpired):
            out[alias] = -1
    return out


def pr_still_open(root: str, number: str) -> bool:
    """True too when the list cannot be read: the caller then waits and looks again, where "closed" would end its look."""
    if not number or number == "0":
        return False
    rows = pr_list(root)
    return rows is None or any(str(r.get("number")) == number and str(r.get("state", "")).upper() == "OPEN" for r in rows)


def pressure_idle_hours():
    """The lower idle line (park_idle_min) while this machine is over the allocator's memory or load-per-core
    threshold (bin/session_park.py pressure_reason), else None (the normal DONE_IDLE_HOURS line)."""
    try:
        import session_park
        if session_park.pressure_reason():
            import machine_allocator
            return min(DONE_IDLE_HOURS, float(machine_allocator.thresholds()["park_idle_min"]) / 60)
    except Exception:  # noqa: BLE001 - an unreadable reading keeps the normal line
        pass
    return None


FLOOR_ALERT_S = 86400
# Under the floor the hourly debounce shrinks to this, not to zero: a disk that no sweep can lift would re-sweep on every session event.
FLOOR_DEBOUNCE_S = 600


def floor_check() -> list:
    """[(path, free fraction)] under bin/state_retention.py FLOOR_FREE; [] when fine or unreadable."""
    try:
        import state_retention
        return state_retention.below_floor()
    except Exception:  # noqa: BLE001 - a failed reading never blocks the normal sweep
        return []


def floor_alert(low: list, reports: list) -> dict:
    """A run that left the disk under the floor and freed under 1 GB tells the config lead, once a day: what is left needs a person's look."""
    import agent_roles
    import socket
    import state_retention
    (path, before), stamp = low[0], STATE / "disk-floor.stamp"
    after = state_retention.free_fraction(path)
    freed = (after - before) * shutil.disk_usage(path).total
    if after >= state_retention.FLOOR_FREE or freed >= 1e9 or age_s(stamp) < FLOOR_ALERT_S:
        return {"told": False, "free": round(after, 4)}
    stays = sum((collections.Counter(r.get("stays")) for r in reports), collections.Counter())
    line = (f"disk floor: {socket.gethostname()} {after * 100:.1f}% free, this clean-up freed {max(0, freed) / 1e6:.0f} MB. "
            "What stays: " + ("; ".join(f"{n} {why}" for why, n in stays.most_common(6)) or "no worktree") + ". Full list: "
            "python3 ~/.agents/bin/session-reaper.py sweep --dry-run --repo <repo>")
    code, answer = agent_roles.send(agent_roles.load(), agent_roles.SUB, str(Path(__file__).resolve().parent), line, scope="config", wake=False)
    if code == 0:  # nobody there: the next run says it
        stamp.touch()
    return {"told": code == 0, "line": line, "answer": answer}


def fixture_repo(root: str) -> bool:
    """A repo under the system temp dir is a test fixture: a real checkout never lives there. Unless the run isolates
    its own reaper state (AGENT_SESSION_REAPER_STATE, as bin/session-reaper.test.py does with a shim `hc`), it never
    judges this machine's live terminals or processes (2026-12-21: a config-suite test's PRDone kick on a temp repo
    ended a real terminal, and the nightly tick swept leftover suite repos from the log)."""
    if os.environ.get("AGENT_SESSION_REAPER_STATE"):
        return False
    real = os.path.realpath(root)
    temps = {os.path.realpath(tempfile.gettempdir()), "/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp",
             "/var/folders", "/private/var/folders"}
    return any(inside(real, t) for t in temps)


def run_once(repo: str, exclude: list, event: str, sid: str, pr: str = "") -> None:
    """The detached body of the hook: simulator lifecycle every time, the repo sweep at most hourly, except
    right after a PR merge/close command and at the hand-back of a session that worked in a task worktree. One pass
    works on this machine at a time: those two wait their turn, any other leaves its repo due for a later event."""
    asked = time.time()
    if repo and fixture_repo(repo):
        repo = ""  # a test fixture: simulators only, never this machine's terminals
    report = {"event": event, "sims": sim_lifecycle(event, sid) if event not in PR_EVENTS else {}}
    if repo:
        real = os.path.realpath(repo)
        # SessionEnd: the ending session's own worktree is the hand-back target, not an exclusion
        ended = [x for x in exclude if x and os.path.realpath(x) != real] if event == "SessionEnd" else []
        if ended:
            exclude = []
            time.sleep(ENDED_WAIT_S)  # let the ending session's process leave its cwd
        key = hashlib.sha1(real.encode()).hexdigest()[:16]
        stamp = STATE / f"{key}.stamp"
        low = floor_check()
        floor_stamp = STATE / f"{key}.floor-stamp"
        merged_stamp = STATE / f"{key}.merge-stamp"  # when the last merge or close pass of this repo started
        parked_stamp = STATE / f"{key}.pressure-stamp"  # per repo: a pass parks only the workers of its own repo
        passed = lambda: age_s(floor_stamp if low else stamp) < (FLOOR_DEBOUNCE_S if low else DEBOUNCE_S)  # noqa: E731
        fresh = passed()
        if event in PR_EVENTS:
            (STATE / f"{key}.prs.json").unlink(missing_ok=True)  # the PR list just changed
        owed = event in PR_EVENTS or bool(ended)  # this pass has no later event to do its work
        swept = small = turned_away = seen = False
        lagging = pr and pr_still_open(real, pr)
        if pr and not lagging:  # the merging machine reaches the machines holding worktrees, before it waits for its own turn
            report["remotes"] = trigger_remotes(real)
        if not fresh or owed:
            with machine_turn(MACHINE_WAIT_S if owed else 0) as mine:
                turned_away = not mine
                # a merge pass that started after this command has seen its PR: no second one for the same merge
                seen = event in PR_EVENTS and age_s(merged_stamp) < time.time() - asked
                fh = lock(real)[0] if mine and not seen else None
                if fh is not None:
                    small = bool(ended) and passed()  # the repo had its whole pass within the hour: only what this session leaves is new
                    if event in PR_EVENTS:
                        (STATE / f"{key}.prs.json").unlink(missing_ok=True)  # one written while this one waited
                        merged_stamp.touch()
                    swept = True
                    report.update(sweep(repo, exclude, False, ended, small))
                    if not small:  # after it: a pass that broke off is none
                        stamp.touch()
                        if low:
                            floor_stamp.touch()
                    parked_stamp.touch()
                    report["workers"] = finished_workers(real, False, pressure_idle_hours())
                    report["spaces"] = stale_spaces(False)
                    fh.close()
            if turned_away:
                report["skipped"] = "another cleanup pass holds this machine, or Simon needs it"
                if owed:  # its turn never came: the next event of this repo sweeps it, however recent the last pass
                    stamp.unlink(missing_ok=True)
                    floor_stamp.unlink(missing_ok=True)
        elif age_s(parked_stamp) >= PRESSURE_AGAIN_S:
            pressured = pressure_idle_hours()
            if pressured is not None:  # a pressured machine parks idle agents between sweeps too
                with machine_turn(parks=True) as mine:
                    fh = lock(real)[0] if mine else None
                    if fh is not None:  # another pass holds the repo: it is parking already
                        parked_stamp.touch()
                        report["workers"] = finished_workers(real, False, pressured)
                        fh.close()
        if low and swept and not small:
            report["disk_floor"] = floor_alert(low, [report])
        # Under the floor, due, and still not swept (the repo lock was held): a real miss. A repo left for a later
        # event while another pass works is none, unless its turn was owed and never came, and neither is a merge the
        # pass before it has swept.
        elif low and not (fresh or seen or swept) and (owed or not turned_away):
            import state_retention
            state_retention.record_sweep(False)
        if lagging:  # wait once for a merge queue
            time.sleep(MERGE_LAG_S)
            (STATE / f"{key}.prs.json").unlink(missing_ok=True)
            report["remotes"] = trigger_remotes(real)
            with machine_turn(MACHINE_WAIT_S) as mine:
                fh = lock(real)[0] if mine else None
                if fh is not None:
                    report["after_merge_lag"] = sweep(repo, exclude, False, ended)["removed"]
                    fh.close()
    log(report)


# ---------------------------------------------------------------- finished worker terminals and Herdr spaces
AGENT_SESSIONS_DIR = Path(os.environ.get("AGENT_CLAUDE_SESSIONS_DIR") or HOME / ".claude" / "sessions")
FINISHED = ("done", "idle")             # hc: the agent ended its turn and waits at its prompt
BUSY = ("working", "blocked")
PR_LINK = re.compile(r"github\.com/([^/\s]+)/([^/\s]+?)/pull/([0-9]+)")
PR_NAMED = re.compile(r"(?:^|[^0-9A-Za-z])(?:pr-?|#)([0-9]{2,6})(?![0-9])", re.I)


def hc(*args, timeout=30):
    """(exit code, parsed JSON or text) of one hc call; (-1, None) when hc is missing or hangs."""
    try:
        import machine_allocator
        r = machine_allocator.run_hc(["hc", *args], capture_output=True, text=True, timeout=timeout,
                                     stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return -1, None
    try:
        return r.returncode, json.loads(r.stdout)
    except ValueError:
        return r.returncode, r.stdout


def origin_slug(root: str) -> str:
    """'owner/repo' of the GitHub origin, lowercased, or ''."""
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", git(root, "remote", "get-url", "origin")[1])
    return f"{m.group(1)}/{m.group(2)}".lower() if m else ""


FACTS_WAIT_S = 600  # a first read of a transcript over 1 GB, or another pass's first read of it


def facts_init() -> dict:
    return {"cwds": [], "branches": [], "links": []}


def facts_step(state: dict, e: dict, _out=None) -> dict:
    """One transcript entry into what the worker touched: every cwd and branch, the PR links of its last reply."""
    def add(name, value):
        if value and value not in state[name]:
            state[name].append(value)

    # Codex stores metadata/turn context and messages under payload. Read all
    # open rollout files, including helpers, without inspecting process argv.
    if e.get("type") in ("session_meta", "turn_context"):
        payload = e.get("payload") or {}
        add("cwds", str(payload.get("cwd") or ""))
        add("branches", (payload.get("git") or {}).get("branch"))
    if e.get("type") == "response_item":
        payload = e.get("payload") or {}
        if payload.get("type") == "message" and payload.get("role") == "assistant":
            said = "\n".join(str(c.get("text") or "") for c in payload.get("content") or [] if isinstance(c, dict))
            if said:
                state["links"] = PR_LINK.findall(said)
    add("cwds", str(e.get("cwd") or ""))
    add("branches", str(e.get("gitBranch") or ""))
    if e.get("type") == "assistant":
        content = (e.get("message") or {}).get("content")
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"] \
            if isinstance(content, list) else [str(content or "")]
        if any(t.strip() for t in texts):
            state["links"] = PR_LINK.findall("\n".join(texts))
    return state


def transcript_facts(path: Path) -> dict:
    """What a worker's transcript says it touched. Each call parses only what was appended since the last one
    (bin/transcript_index.py): one worker's transcript passed 1 GB and was parsed whole on every pass. A read that
    runs out of time raises ValueError, so both callers keep the terminal or process."""
    import transcript_index
    try:
        open(path, "rb").close()  # the index answers "touched nothing" for a file that is not there
        try:
            state, _ = transcript_index.fold(str(path), "reaper-facts", 1, facts_init, facts_step,
                                             checkpoint_bytes=4 * transcript_index.CHUNK, budget_s=FACTS_WAIT_S)
        except OSError:  # no place for the index, or no transcript: read it in memory
            state = transcript_index.fold_memory(str(path), facts_init, facts_step)[0]
        # a last line with no newline is not in the index yet; adding it twice changes nothing
        for line in transcript_index.reverse_lines(str(path)):
            try:
                entry = json.loads(line)
            except ValueError:
                break
            if isinstance(entry, dict):
                facts_step(state, entry)
            break
    except OSError as exc:  # both callers keep what they cannot read; an empty answer would say it touched nothing
        raise ValueError("transcript could not be read") from exc
    except transcript_index.Deferred as exc:
        raise ValueError("transcript not read to its end yet") from exc
    return {"cwds": {os.path.realpath(c) for c in state["cwds"]}, "branches": set(state["branches"]),
            "links": [tuple(link) for link in state["links"]]}


def worker_transcripts(info: dict, agent: str) -> list:
    """Process-bound durable evidence, never a newest-by-cwd guess or process arguments."""
    pid = (info.get("foreground") or {}).get("pid") or info.get("pid")
    if not isinstance(pid, int) or pid <= 1:
        return []
    if agent == "claude-code":
        # Herdr may foreground the native Python launcher. Claude's session
        # record then belongs to its child, not that launcher PID. Bind only
        # through live ancestry, never a cwd or newest-transcript guess.
        import session_park
        found = set()
        for candidate in [pid, *session_park.descendants(pid)]:
            try:
                sid = json.loads((AGENT_SESSIONS_DIR / f"{candidate}.json").read_text()).get("sessionId", "")
            except (OSError, ValueError, TypeError):
                continue
            if re.fullmatch(r"[0-9a-f-]{36}", str(sid)):
                found.update(learning.PROJECTS.glob(f"*/{sid}.jsonl"))
        return sorted(found)
    # Linux /proc is the exact process-to-rollout binding. lsof provides the same
    # metadata on macOS. A missing binding retains the terminal.
    paths = set()
    fds = Path(f"/proc/{pid}/fd")
    if fds.is_dir():
        for fd in fds.iterdir():
            try:
                paths.add(os.readlink(fd))
            except OSError:
                pass
    else:
        try:
            r = subprocess.run(["lsof", "-nP", "-p", str(pid), "-Fn"], capture_output=True, text=True, timeout=10)
            paths = {ln[1:] for ln in r.stdout.splitlines() if ln.startswith("n/")} if r.returncode == 0 else set()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return sorted(Path(p) for p in paths if Path(p).name.startswith("rollout-") and p.endswith(".jsonl")
                  and Path(p).is_file())


def worker_open_obligations(root: str, address: str, sessions: set) -> bool:
    """An unreadable obligation source fails closed. Other workers' work is not this terminal's hold."""
    import obligations
    rows, _ = obligations.collect(root, obligations._ledger_text(root))
    owners = {address, *sessions}
    return any(str(r.get("owner") or "") in owners for r in rows)


def worker_owner_reason(info: dict) -> str:
    import session_park  # the one owner of the protected-role rule
    return session_park.owner_reason(info)


def process_birth(pid: int) -> str:
    """PID-reuse guard using metadata only, never argv or environment."""
    try:
        if Path('/proc').is_dir():
            return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
        r = subprocess.run(['ps', '-p', str(pid), '-o', 'lstart='], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ''
    except (OSError, IndexError, subprocess.TimeoutExpired):
        return ''


def child_receipts(pid: int) -> dict:
    """Snapshot only descendants of the completed owner before hc kills its program."""
    import supervisor
    return {p['pid']: birth for p in supervisor.descendants(supervisor.ps_table(), pid)
            if (birth := process_birth(p['pid']))}


def stop_owned_children(receipts: dict) -> dict:
    """Graceful stop for per-session MCP/browser descendants that outlived hc kill.

    Changed/reused PIDs are never signalled. No broad name matching and no SIGKILL.
    """
    out = {'signalled': [], 'changed_or_gone': []}
    for pid, birth in receipts.items():
        if pid <= 1 or pid == os.getpid() or process_birth(pid) != birth:
            out['changed_or_gone'].append(pid)
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            out['signalled'].append(pid)
        except OSError:
            out['changed_or_gone'].append(pid)
    return out


def orphan_receipt_dir() -> Path:
    return HOME / '.agents' / 'state' / 'worker-launches'


def completed_transcript(path: Path) -> tuple:
    """Explicit task completion and stable file identity, never words such as 'done' in prose."""
    sid, complete = '', False
    try:
        with path.open(encoding='utf-8') as source:
            for line in source:
                row = json.loads(line)
                if not isinstance(row, dict):
                    return '', False, None
                payload = row.get('payload') or {}
                if not isinstance(payload, dict):
                    return '', False, None
                if row.get('type') == 'session_meta':
                    sid = str(payload.get('id') or '')
                sid = str(row.get('sessionId') or sid)
                if row.get('type') == 'event_msg':
                    if payload.get('type') in ('task_started', 'turn_started', 'user_message',
                                                'task_failed', 'turn_aborted', 'error'):
                        complete = False
                    elif payload.get('type') == 'task_complete':
                        complete = True
                if row.get('type') == 'user':
                    content = (row.get('message') or {}).get('content')
                    if isinstance(content, str) or any(c.get('type') == 'text' for c in content or [] if isinstance(c, dict)):
                        complete = False
                if row.get('type') == 'response_item' and payload.get('role') == 'user':
                    complete = False
                if row.get('type') == 'assistant':
                    content = (row.get('message') or {}).get('content')
                    tools = [c for c in content if isinstance(c, dict) and c.get('type') == 'tool_use'] \
                        if isinstance(content, list) else []
                    if tools:
                        complete = any(c.get('name') == 'SubagentHandback' for c in tools)
        stat = path.stat()
        return sid, complete, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    except (OSError, ValueError, TypeError):
        return '', False, None


def transcript_process_holders(paths):
    """Exact open-file ownership detects a session adopted outside Herdr; failed reads stay unknown."""
    import supervisor
    rc, output = supervisor.run(['lsof', '-t', '--', *[str(p) for p in paths]], timeout=10)
    rows = output.split()
    if rc not in (0, 1) or any(not row.isdigit() for row in rows):
        return None
    return {int(row) for row in rows}


def orphan_worker_verdict(root, pid, receipt, procs, inventory):
    """A launch binding plus an ended task proves ownership; PPID 1 alone never does."""
    import machine_status
    import session_park
    import supervisor
    process = procs.get(pid) or {}
    birth = machine_status.process_birth(pid)
    expected_births = receipt.get('process_births') or {}
    if not birth or not isinstance(expected_births, dict) or expected_births.get(str(pid)) != birth:
        return 'missing or changed process birth in launch receipt'
    if pid <= 1 or pid == os.getpid() or process.get('ppid') != 1:
        return 'process has a live parent or is this reaper'
    address = str(receipt.get('address') or '')
    if not address or '/' in address:
        return 'no local native owner address in launch receipt'
    rc, native = hc('get', address, '--json')
    if rc or not isinstance(native, dict):
        return 'native owner evidence unavailable'
    if not receipt.get('created_ms') or native.get('created_ms') != receipt['created_ms']:
        return 'native owner identity changed'
    if native.get('state') not in ('finished', 'exited', 'ended', 'dead') or worker_owner_reason(native):
        return 'native owner is live or protected'
    family = {pid, *[p['pid'] for p in supervisor.descendants(procs, pid)]}
    for terminal in inventory:
        if not isinstance(terminal, dict):
            return 'native terminal ownership unavailable'
        addr = str(terminal.get('address') or '')
        if not addr:
            return 'live terminal ownership unavailable'
        if '/' in addr or terminal.get('state') in ('finished', 'exited', 'ended', 'dead'):
            continue
        rc, owner = hc('get', addr, '--json')
        if rc or not isinstance(owner, dict):
            return 'live terminal ownership unavailable'
        leader = (owner.get('foreground') or {}).get('pid') or owner.get('pid')
        if not isinstance(leader, int) or leader <= 1:
            return 'live terminal process identity unavailable'
        owned = {leader, *[p['pid'] for p in supervisor.descendants(procs, leader)]}
        if family & owned:
            return 'process adopted by a live terminal'
    paths = [Path(p) for p in receipt.get('transcripts') or []]
    if not paths:
        return 'no process-bound transcript in launch receipt'
    holders = transcript_process_holders(paths)
    if holders is None:
        return 'transcript process ownership unavailable'
    if holders - family:
        return 'task session adopted by another live process'
    sessions, cwds = set(), set()
    for path in paths:
        sid, complete, _ = completed_transcript(path)
        if not sid or not complete:
            return 'explicit final task completion unavailable'
        if not learning.covered(sid):
            return 'session learning not recorded'
        sessions.add(sid)
        facts = transcript_facts(path)
        cwds.update(facts.get('cwds') or [])
    listed = [os.path.realpath(w['worktree']) for w in worktrees(root)]
    if not cwds or not all(any(inside(cwd, base) for base in [root, *listed]) for cwd in cwds):
        return 'task workspaces are unknown or outside this repo'
    leases, held = session_park.capacity_holds()
    if family & leases or any(inside(cwd, hold) for cwd in cwds for hold in held):
        return 'holds a heavy lease, simulator or stack'
    if worker_open_obligations(root, address, sessions):
        return 'has an open obligation'
    if any(t.get('sid') in sessions for t in supervisor.task_files(time.time())):
        return 'has a registered background task'
    for cwd in cwds:
        if not os.path.isdir(cwd):
            continue  # removed worktree; transcript and learning remain durable
        rc, status = git(cwd, '--no-optional-locks', 'status', '--porcelain')
        if rc or status:
            return 'task workspace is unreadable or has uncommitted work'
        rc, head = git(cwd, 'rev-parse', 'HEAD')
        if rc or not head or not tip_merged(root, head, 'origin/HEAD'):
            return 'task workspace has unmerged or unknown work'
    return ''


def orphan_workers(root: str, dry: bool) -> dict:
    """Reap only receipt-bound completed agents on this machine. Unknown evidence retains every candidate."""
    import machine_status
    import supervisor
    root = os.path.realpath(root)
    rc, native = hc('ls', '--json')
    if rc or not isinstance(native, dict) or not isinstance(native.get('terminals'), list):
        return {'skipped': 'native terminal inventory unavailable'}
    procs = supervisor.ps_table()
    if not procs:
        return {'skipped': 'process inventory unavailable'}
    receipts = {}
    for path in orphan_receipt_dir().glob('*.json'):
        try:
            receipt = json.loads(path.read_text())
            for raw in receipt.get('process_births') or {}:
                if str(raw).isdigit():
                    receipts[int(raw)] = receipt
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    candidates = {pid for pid, process in procs.items() if process.get('ppid') == 1 and
                  (pid in receipts or process.get('name') in ('codex', 'claude'))}
    out = {'eligible': [], 'signalled': [], 'kept': {}}
    for pid in sorted(candidates):
        receipt = receipts.get(pid)
        if not receipt:
            out['kept'][str(pid)] = 'no launch receipt binds this orphan to an ended task'
            continue
        try:
            why = orphan_worker_verdict(root, pid, receipt, procs, native['terminals'])
            if not why:
                out['eligible'].append(pid)
            if not why and not dry:
                # Recheck the native owner, process birth and file identities immediately before signals.
                identities = {p: completed_transcript(Path(p)) for p in receipt.get('transcripts') or []}
                fresh_procs = supervisor.ps_table()
                rc, fresh = hc('ls', '--json')
                why = ('native terminal inventory unavailable' if rc or not isinstance(fresh, dict)
                       or not isinstance(fresh.get('terminals'), list) else
                       orphan_worker_verdict(root, pid, receipt, fresh_procs, fresh['terminals']))
                if not why and identities != {p: completed_transcript(Path(p)) for p in identities}:
                    why = 'task transcript changed during cleanup'
                if not why:
                    family = [p['pid'] for p in supervisor.descendants(fresh_procs, pid)] + [pid]
                    births = {child: machine_status.process_birth(child) for child in family}
                    expected = (receipt.get('process_births') or {}).get(str(pid))
                    if births[pid] != expected:
                        why = 'process birth changed before signal'
                    for child in family if not why else []:
                        current = supervisor.ps_table()
                        descendants = {p['pid'] for p in supervisor.descendants(current, pid)}
                        if (machine_status.process_birth(pid) == expected and
                                (child == pid or child in descendants) and births[child] and
                                machine_status.process_birth(child) == births[child]):
                            os.kill(child, signal.SIGTERM)
                            out['signalled'].append(child)
                        else:
                            out['kept'][str(child)] = 'process identity changed or ended before signal; no signal sent'
        except PermissionError as exc:
            why = f'PermissionError errno={exc.errno}; request authorization for this exact cleanup; no retry'
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            why = f'cleanup evidence unavailable: {type(exc).__name__}'
        if why:
            out['kept'][str(pid)] = why
    return out


def worker_verdict(term: dict, root: str, prs: dict, listed: list, slug_: str, now: float) -> str:
    """'' when the finished worker terminal may be ended, else why it stays. The gates: its agent ended its turn
    over DONE_IDLE_HOURS ago, its transcript is on disk (the evidence the learning reads), it worked in this
    repo, and its work has durable completion evidence. A clean merged worktree can
    remain: requiring its deletion first deadlocks with the process-cwd removal gate."""
    if str(term.get("status")) not in FINISHED:
        return f"agent is {term.get('status') or 'not an agent'}"
    rc, info = hc("get", str(term["address"]), "--json")
    if rc or not isinstance(info, dict):
        return "hc get failed"
    why = worker_owner_reason(info)
    if why:
        return why
    current = (info.get("status") or {}).get("state") if isinstance(info.get("status"), dict) else info.get("status")
    if current and current not in FINISHED:
        return "agent became active"
    status_ms = float(info.get("status_ms") or 0)
    if not status_ms or now - status_ms / 1000 < DONE_IDLE_HOURS * 3600:
        return f"finished less than {DONE_IDLE_HOURS:g} h ago"
    if LOGIN_HELPER.match(str(term.get("name") or info.get("name") or "")):
        home = os.path.realpath(str((info.get("foreground") or {}).get("cwd") or term.get("cwd") or "/"))
        if not (inside(home, os.path.realpath(root)) or any(inside(home, w) for w in listed)):
            return "not this repo's worker"
        # bin/claude_login.py's visible login tab: no conversation to learn from or resume, so idle past the line it
        # ends (one sat 121 h kept as "transcript not on disk", 2026-12-21).
        term["_proof_status_ms"] = info.get("status_ms")
        term["_proof_pid"] = (info.get("foreground") or {}).get("pid") or info.get("pid")
        return ""
    found = worker_transcripts(info, str(term.get("agent")))
    if not found:
        return "transcript not on disk"
    facts = {"cwds": set(), "branches": set(), "links": []}
    for path in found:
        f = transcript_facts(path)
        for k in facts:
            facts[k] = facts[k] | f.get(k, set()) if isinstance(facts[k], set) else facts[k] + f.get(k, [])
    cwds = facts.get("cwds", set()) | {os.path.realpath(str(term.get("cwd") or "/"))}
    if not any(inside(c, root) or any(inside(c, w) for w in listed) for c in cwds):
        return "not this repo's worker"
    live = sorted({w for w in listed for c in cwds if inside(c, w)})
    # Holds and background children are owned state, not inferred from age.
    import session_park
    pid = (info.get("foreground") or {}).get("pid") or info.get("pid")
    children = session_park.descendants(pid) if pid else []
    lease_pids, held = session_park.capacity_holds()
    if set([pid, *children]) & lease_pids:
        return "holds a heavy lease"
    sessions = {p.stem[-36:] for p in found}
    term["_sessions"] = sorted(sessions)
    import supervisor
    tasks = [f for f in supervisor.task_files(now) if f.get("sid") in sessions]
    holders = supervisor.holders_of([f["path"] for f in tasks])
    if holders is None:
        return "its background tasks could not be read"
    if any(holders.values()):
        return "has a live background task"
    labels = info.get("labels") or {}
    if "walk" in str(labels.get("queue.role") or labels.get("role") or "").lower():
        return "walk owner"
    # A walk owner and a live background job outrank the stack check, so neither ever gets a hand-off label.
    touched = sorted({h for c in cwds for h in held if inside(c, h)})
    if touched:
        why = stack_hold_reason(term, info, touched, sessions, session_park.stack_holds(now), now)
        if why:
            return why
    term["_proof_status_ms"] = status_ms
    term["_proof_pid"] = pid
    # From here on every reason is an OPEN ITEM, not a hold: the agent waits on an event (a merge word, CI, a reply).
    # Idle past the line, it is parked (bin/session_park.py park: resume note, queue row, hc kill) rather than kept;
    # its conversation stays on disk and resumes from the note (Simon, 17 Dec 2026: "the config should be auto
    # managing the agents"; 40 of 54 agents on one box sat idle while the Mac reached load 271).
    # An open obligation or a report nobody answered is work, not idleness: the worker stays (Orchestrator, 23 Dec 2026).
    step = "has an open obligation" if worker_open_obligations(root, str(term["address"]), sessions) else \
        session_park.open_step(str(term["address"]), info, found)
    if step:
        return step
    nums = {int(n) for n in PR_NAMED.findall(str(term.get("name") or ""))}
    for b in facts.get("branches", ()):
        nums |= prs["by_branch"].get(b, set())
    nums |= {int(n) for o, r, n in facts.get("links", ()) if not slug_ or f"{o}/{r}".lower() == slug_}
    if str(labels.get("queue.pr") or "").isdigit():
        nums.add(int(labels["queue.pr"]))
    nums |= set(open_named(str(term.get("name") or ""), prs))
    if any(n not in prs["state"] for n in nums):
        return "PR state unavailable"
    reads = set()
    if not any(prs["state"][n] == "OPEN" for n in nums):
        for path in filter(os.path.isdir, live):
            found_here = open_prs_at(path, prs)
            if found_here is None:
                return f"its worktree could not be read: {path}"
            nums, reads = nums | found_here[0], reads | found_here[1]
    reads -= nums
    if not nums and not reads and labels.get("queue.state") != "done" and now - status_ms / 1000 < NO_PR_IDLE_HOURS * 3600:
        return PARK + f"no PR of this repo found; finished less than {NO_PR_IDLE_HOURS:g} h ago"
    still = sorted(n for n in nums if prs["state"][n] == "OPEN")
    helper_done = labels.get("queue.role") in ("helper", "capture", "verifier", "reviewer") and \
        labels.get("queue.state") in ("done", "superseded")
    if still:
        # Only explicitly completed helpers or a source with a live replacement
        # may leave an open PR. Unknown/source owners are its resume point.
        replacement = labels.get("queue.resume") or labels.get(f"owner_{still[0]}")
        replaced = False
        if replacement and replacement != term["address"] and labels.get("queue.state") == "superseded":
            rc, owner = hc("get", str(replacement), "--json")
            replaced = rc == 0 and isinstance(owner, dict) and owner.get("state") == "live"
        if not helper_done and not replaced:
            return PARK + f"PR #{still[0]} is open; this terminal is its resume point"
    for path in live:
        rc, status = git(path, "--no-optional-locks", "status", "--porcelain")
        if rc:
            return f"its worktree could not be read: {path}" if os.path.isdir(path) else PARK + f"its worktree is gone: {path}"
        if status:
            return PARK + f"its worktree has uncommitted work: {path}"
        tip = git(path, "rev-parse", "HEAD")[1]
        branch = git(path, "branch", "--show-current")[1]
        if not pr_done(root, tip, prs, branch) and not tip_merged(root, tip, "origin/HEAD") and \
                not ((still or reads) and on_github(path, tip, github_heads(root))):  # an open PR keeps only what was pushed
            return PARK + f"its worktree has unmerged work: {path}"
    if reads and not still and not helper_done and labels.get("queue.state") != "done":
        return PARK + "reads PR %s, which is open and not its own" % ", ".join("#%d" % n for n in sorted(reads))
    return ""


PARK = "PARK: "  # a worker_verdict reason with this prefix is an open item: park (note + queue row), never just keep
HANDOFF = "HANDOFF: "  # a worker_verdict reason with this prefix opens the stack hand-off check (a terminal label)
LOGIN_HELPER = re.compile(r"^(claude|codex)-login(-|$)")
# How long a parent has, after the fleet pass relayed the stack hand-off check, to keep the preview.
HANDOFF_WAIT_S = float(os.environ.get("AGENT_SESSION_REAPER_HANDOFF_WAIT", "3600"))


def stack_hold_reason(term: dict, info: dict, touched: list, sessions: set, stacks: dict, now: float) -> str:
    """'' when no held workspace the finished worker touched still needs it. A simulator claim or a stack in use (a
    keep marker, or a change within the watchdog's STACK_HELD_QUIET_MIN) keeps it. Another session's quiet stack does
    not. Its OWN quiet stack is a preview nobody uses: it is stopped with the worker (term['_stacks']) after a
    hand-off check with its parent (the Reviewer or Orchestrator that launched it): this pass labels the terminal
    cleanup.handoff, the orchestrator's `fleet` pass sends the parent one line and labels cleanup.notified, and a pass
    HANDOFF_WAIT_S later proceeds unless the parent ran stack-keep or labelled it cleanup.keep. Before, any stack lease
    kept its idle owner forever, and the owner's live terminal kept the stack (2026-12-21: two Reviewer children idle
    90 h beside a preview stack quiet 95 h on a server at 8/8 GiB swap)."""
    owned = []
    for ws in touched:
        s = stacks.get(ws)
        if s is None:
            return f"holds a simulator claim in {ws}"
        if s["kept"]:
            return f"its stack in {ws} is kept (stack-keep)"
        if s["quiet_min"] < s["quiet_line_min"]:
            return f"holds a stack in use: {ws} changed {s['quiet_min']} min ago"
        if s["owner"] in sessions:
            owned.append(ws)
    if not owned:
        return ""
    labels = info.get("labels") or {}
    if labels.get("cleanup.keep"):
        return "its parent kept its stack (label cleanup.keep)"
    if not labels.get("cleanup.handoff"):
        term["_handoff"] = owned
        return HANDOFF + "stack hand-off check opened with its parent: " + ", ".join(owned)
    try:
        notified = float(labels.get("cleanup.notified") or 0)
        if not notified and not info.get("parent"):
            notified = float(labels["cleanup.handoff"])  # no parent to ask: the wait alone is the check
    except ValueError:
        return "unreadable cleanup labels"
    if not notified:
        return "stack hand-off check waiting for the fleet pass to reach its parent"
    if now - notified < HANDOFF_WAIT_S:
        return "stack hand-off check with its parent open until %s" % time.strftime(
            "%H:%M UTC", time.gmtime(notified + HANDOFF_WAIT_S))
    term["_stacks"] = {ws: stacks[ws]["owner"] for ws in owned}
    return ""


def stop_worker_stacks(term: dict) -> list:
    """Stop each quiet stack the ended or parked worker owned, as its owner would (local-capacity.py stack-stop)."""
    out = []
    for ws, owner in (term.get("_stacks") or {}).items():
        try:
            r = subprocess.run([sys.executable, str(Path(__file__).resolve().with_name("local-capacity.py")),
                                "stack-stop", "--workspace", ws, "--owner", owner],
                               capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
            out.append((r.stdout or r.stderr).strip() or f"stack-stop exit {r.returncode}")
        except (OSError, subprocess.TimeoutExpired) as e:
            out.append(f"stack-stop {ws} failed: {type(e).__name__}")
    return out


def finished_workers(root: str, dry: bool, idle_hours: float = None) -> dict:
    """End each finished worker terminal of this machine whose work is done (worker_verdict). `hc kill` only ends
    the program: Herdr keeps the terminal in `hc ls --all`, and the transcript stays for the learning."""
    began = cpu_seconds()
    rc, data = hc("ls", "--json")
    if rc or not isinstance(data, dict):
        return {"skipped": "hc unavailable"}
    rows = pr_list(root)
    if rows is None:
        return {"skipped": "PR list unavailable"}
    prs, slug_, now = pr_index(rows), origin_slug(root), time.time()
    listed = [os.path.realpath(w["worktree"]) for w in worktrees(root) if os.path.realpath(w["worktree"]) != root]
    out = {"ended": [], "kept": {}, "parked": []}
    global DONE_IDLE_HOURS
    saved, DONE_IDLE_HOURS = DONE_IDLE_HOURS, (idle_hours if idle_hours is not None else DONE_IDLE_HOURS)
    try:
        _finished_workers(data, root, dry, prs, slug_, now, listed, out)
    finally:
        DONE_IDLE_HOURS = saved
    if not dry:
        import session_park
        session_park.record_pass(out, cpu_seconds() - began)
    return out


def _finished_workers(data, root, dry, prs, slug_, now, listed, out) -> None:
    import session_park
    for term in data.get("terminals") or []:
        addr = str(term.get("address") or "")
        if not addr or "/" in addr or term.get("agent") not in ("claude-code", "codex") or term.get("state") != "live":
            continue  # another machine's terminal: its own sweep ends it
        try:
            why = worker_verdict(term, root, prs, listed, slug_, now)
        except Exception as e:  # noqa: BLE001 - one bad terminal never stops the sweep
            why = check_failed(e)
        if why.startswith(HANDOFF):
            why = why[len(HANDOFF):]
            if not dry and hc("label", addr, "cleanup.handoff=%d" % int(now),
                              "cleanup.stack=" + ",".join(term.get("_handoff") or []))[0] != 0:
                why = "stack hand-off label failed"
        item = why[len(PARK):] if why.startswith(PARK) else ""
        if item:
            why = "" if not dry else f"would park: {item}"
        if not why and not dry:
            # Revalidate after slow Git/obligation reads, so a newly resumed turn
            # is never killed using stale done evidence.
            rc, fresh = hc("get", addr, "--json")
            status = fresh.get("status") if isinstance(fresh, dict) else None
            state = status.get("state") if isinstance(status, dict) else status
            pid = (fresh.get("foreground") or {}).get("pid") if isinstance(fresh, dict) else None
            if rc or state not in FINISHED or fresh.get("status_ms") != term.get("_proof_status_ms") or \
                    pid != term.get("_proof_pid") or worker_owner_reason(fresh):
                why = "terminal changed during cleanup"
            else:
                children = child_receipts(pid)
                # Snapshotting descendants can take time; repeat the status proof.
                rc, latest = hc('get', addr, '--json')
                if rc or not isinstance(latest, dict) or latest.get('status_ms') != term.get('_proof_status_ms'):
                    why = 'terminal changed during child snapshot'
                elif item:
                    try:
                        why = park_worker(term, latest, item, children)
                    except Exception as e:  # noqa: BLE001 - one failed park never stops the pass
                        why = f"park failed: {type(e).__name__}"
                    if not why:
                        out['children'] = out.get('children', {})
                        out['children'][addr] = stop_owned_children(children)
                        if term.get('_stacks'):
                            out.setdefault('stacks', {})[addr] = stop_worker_stacks(term)
                elif hc("kill", addr)[0] != 0:
                    why = 'hc kill failed'
                else:
                    session_park.mark_ended(addr, "closed", "its work is finished", name=str(term.get("name") or ""),
                                            parent=str(latest.get("parent") or ""))
                    out.setdefault('children', {})[addr] = stop_owned_children(children)
                    if term.get('_stacks'):
                        out.setdefault('stacks', {})[addr] = stop_worker_stacks(term)
        label = f"{addr} {term.get('name') or ''}".strip()
        if why:
            out["kept"][label] = why
        elif item:
            out["parked"].append(f"{label}: {item}")
        else:
            out["ended"].append(label)


INIT_NAMES = {"systemd", "launchd", "init"}  # the user manager adopts an orphan as a child subreaper
AGENT_NAMES = {"claude", "codex", "hc", "herdr", "herdr-app"}
ORPHAN_SERVER_QUIET_H = float(os.environ.get("AGENT_SESSION_REAPER_ORPHAN_SERVER_H", "48"))  # an unanswered preview's wait


def pid_cwds():
    """{pid: real cwd} from one `lsof -d cwd` snapshot, or None when lsof is unavailable (then nothing is stopped)."""
    try:
        r = subprocess.run(["lsof", "-nP", "-d", "cwd", "-Fpn"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode not in (0, 1):
        return None
    out, pid = {}, None
    for line in r.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:]) if line[1:].isdigit() else None
        elif line.startswith("n/") and pid:
            out[pid] = os.path.realpath(line[1:])
    return out


def orphan_server_groups(root: str, procs: dict, cwds: dict, listed: list, held: set, lease_pids: set,
                         activity, now: float) -> tuple:
    """Pure decision: ([{pgid, worktree, members}], {pgid: why kept}). A process group is an orphaned dev server when
    every top process of the group was adopted by init or the user's systemd/launchd (its owner session ended), no
    member is an agent or a terminal's foreground, one member's cwd is inside a task worktree of this repo (never the
    main checkout), no process outside the group works in that worktree, it holds no lease or leased stack, and the
    worktree had no real write for ORPHAN_SERVER_QUIET_H."""
    groups = {}
    for p in procs.values():
        groups.setdefault(p["pgid"], []).append(p)
    orphans = {}  # pgid -> (members, pids, worktree)
    for pgid, members in groups.items():
        pids = {p["pid"] for p in members}
        if pgid == os.getpgrp() or any(p["name"].lstrip("-") in AGENT_NAMES for p in members):
            continue
        tops = [p for p in members if p["ppid"] not in pids]
        if not tops or not all(p["ppid"] == 1 or (procs.get(p["ppid"]) or {}).get("name") in INIT_NAMES for p in tops):
            continue
        homes = {w for p in members for w in listed if p["pid"] in cwds and inside(cwds[p["pid"]], w)}
        if homes:
            orphans[pgid] = (members, pids, sorted(homes)[0])
    stop, kept = [], {}
    for pgid, (members, pids, w) in orphans.items():
        # Another orphan group in the same worktree is left over too (a dev server and its watcher), never an owner.
        siblings = {pid for g, (_, ps, ww) in orphans.items() if ww == w for pid in ps}
        if any(p["tpgid"] == pgid for p in members):
            kept[pgid] = f"{w}: foreground of a terminal"
        elif pids & lease_pids or any(inside(w, h) or inside(h, w) for h in held):
            kept[pgid] = f"{w}: holds a lease or leased stack"
        elif any(inside(c, w) for pid, c in cwds.items() if pid not in siblings):
            kept[pgid] = f"{w}: another process works in it"
        elif now - activity(w) < ORPHAN_SERVER_QUIET_H * 3600:
            kept[pgid] = f"{w}: written to under {ORPHAN_SERVER_QUIET_H:g} h ago"
        else:
            stop.append({"pgid": pgid, "worktree": w, "members": sorted(pids),
                         "names": sorted({p["name"] for p in members})})
    return stop, kept


def orphan_servers(root: str, dry: bool) -> dict:
    """Stop dev servers and shells an ended session left in a task worktree (2026-12-21: wrangler dev servers 11 and
    19 days old on a server, adopted by systemd, still bound to ports and keeping their worktrees from removal).
    SIGTERM the group, then SIGKILL only the members with the same birth after grace_s; ports close with them."""
    import supervisor
    import session_park
    procs, cwds = supervisor.ps_table(), pid_cwds()
    if not procs or cwds is None:
        return {"skipped": "process or cwd inventory unavailable"}
    try:
        lease_pids, held = session_park.capacity_holds()
    except Exception as e:  # noqa: BLE001 - unreadable capacity state stops nothing
        return {"skipped": f"capacity state unreadable: {type(e).__name__}"}
    listed = [os.path.realpath(w["worktree"]) for w in worktrees(root) if os.path.realpath(w["worktree"]) != root]

    def activity(w):
        gitdir = git(w, "rev-parse", "--absolute-git-dir")[1].strip()
        return newest_activity(w, gitdir) if gitdir else time.time()  # unknown counts as active
    stop, kept = orphan_server_groups(root, procs, cwds, listed, held, lease_pids, activity, time.time())
    if stop:
        import ended_sessions
        ports, phones = ended_sessions.listening(), ended_sessions.phone_ports()
        if ports is None or phones is None:
            return {"skipped": "port or preview list unavailable"}
        for g in [g for g in stop if any(ports.get(p, set()) & phones for p in g["members"])]:
            stop.remove(g)
            kept[g["pgid"]] = f"{g['worktree']}: a phone preview"
    return stop_groups(stop, kept, dry)


TEST_OVER_H = 4.0  # a landing suite with its retry and its waiting takes 2.5 h at most


def program_ages():
    """{pid: seconds since it started} of this user's programs; {} when ps gives no answer."""
    try:
        text = subprocess.run(["ps", "-u", str(os.getuid()), "-o", "pid=,etime="], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out = {}
    for pid, age in (line.split() for line in text.splitlines() if len(line.split()) == 2):
        days, _, clock = age.rpartition("-")
        parts = [int(x) for x in clock.split(":")]
        out[int(pid)] = int(days or 0) * 86400 + sum(n * 60 ** i for i, n in enumerate(reversed(parts)))
    return out


@functools.cache
def test_folder_name():
    """Matches exactly the folder names our own test files make: a prefix one of them names, then the random end of mkdtemp (8 characters) or
    mktemp (6). One of small letters only may be a word, as in flow-test-server, so it doesn't count: 1 random end in 16 looks like that."""
    import state_retention
    ours = sorted(p for p in state_retention.temp_prefixes() if "test" in p or p == "cfgsuite-")
    return re.compile(f"(?:{'|'.join(map(re.escape, ours))})[.-]?(?![a-z]+$)(?:\\w{{6}}|\\w{{8}})")


def test_folder_of(cwd: str) -> str:
    """The folder of a config test this path lies in, "" for any other path. A deleted one counts too."""
    path = Path(cwd.removesuffix(" (deleted)"))  # Linux says so behind the name
    for base in (Path(os.path.realpath(d)) for d in (tempfile.gettempdir(), "/tmp")):
        if path.is_relative_to(base) and path != base and test_folder_name().fullmatch(first := path.relative_to(base).parts[0]):
            return str(base / first)
    return ""


def orphan_test_groups(procs: dict, cwds: dict, lease_pids: set, ages: dict, previews=frozenset()) -> tuple:
    """Pure decision, like orphan_server_groups: a group whose run is over. Every top process was adopted (whoever started the test is gone), is older
    than TEST_OVER_H and stands in a folder of a config test; no member stands elsewhere, and no program that stays works in those folders.
    What a top one starts may be a second old, or gone before its folder is read: a loop has a new `sleep` at each look."""
    groups, left, kept = {}, {}, {}
    for p in procs.values():
        groups.setdefault(p["pgid"], []).append(p)
    for pgid, members in groups.items():
        pids = {p["pid"] for p in members}
        tops = [p for p in members if p["ppid"] not in pids]
        homes = {test_folder_of(cwds.get(p["pid"], "")) for p in tops} | {test_folder_of(cwds[pid]) for pid in pids if pid in cwds}
        if pgid == os.getpgrp() or "" in homes or any(p["name"].lstrip("-") in AGENT_NAMES for p in members) \
                or not tops or not all(p["ppid"] == 1 or (procs.get(p["ppid"]) or {}).get("name") in INIT_NAMES for p in tops):
            continue
        folder = " and ".join(sorted(homes))
        if pids & lease_pids or any(p["tpgid"] == pgid for p in members):
            kept[pgid] = f"{folder}: holds a lease or a terminal"
        elif pids & previews:
            kept[pgid] = f"{folder}: a phone preview"
        elif any(ages.get(p["pid"], 0) < TEST_OVER_H * 3600 for p in tops):
            kept[pgid] = f"{folder}: younger than {TEST_OVER_H:g} h, or its age is unread"
        elif any(pid not in cwds and ages.get(pid, 0) >= 60 for pid in pids):  # one that ended since has no age any more
            kept[pgid] = f"{folder}: the folder of one of its programs is unread"
        elif any(p["ppid"] in pids and p["pgid"] != pgid for p in procs.values()):
            kept[pgid] = f"{folder}: another program was started by it"
        else:
            left[pgid] = (members, pids, homes, folder)
    while True:  # who stays protects the folder it works in, so one that stays can make the next one stay
        going = {pid for _, pids, _, _ in left.values() for pid in pids}
        # One that started after the process list was read is a child of a loop: whoever else works there stands in the list.
        used = {test_folder_of(cwd) for pid, cwd in cwds.items() if pid in procs and pid not in going}
        stays = [pgid for pgid, (_, _, homes, _) in left.items() if homes & used]
        if not stays:
            break
        for pgid in stays:
            kept[pgid] = f"{left.pop(pgid)[3]}: another program works in it"
    return [{"pgid": pgid, "worktree": folder, "members": sorted(pids), "names": sorted({p["name"] for p in members})}
            for pgid, (members, pids, _, folder) in left.items()], kept


def orphan_tests(dry: bool) -> dict:
    """End what a killed test of the config left running (28 Dec 2026: five loops, 6 to 20 days old, their folders long gone)."""
    import session_park
    import supervisor
    procs, cwds, ages = supervisor.ps_table(), pid_cwds(), program_ages()
    if not procs or cwds is None or not ages:
        return {"skipped": "process, folder or age list unavailable"}
    try:
        lease_pids, _ = session_park.capacity_holds()
    except Exception as e:  # noqa: BLE001 - unreadable capacity state stops nothing
        return {"skipped": f"capacity state unreadable: {type(e).__name__}"}
    stop, kept = orphan_test_groups(procs, cwds, lease_pids, ages)
    if stop:
        import ended_sessions
        ports, phones = ended_sessions.listening(), ended_sessions.phone_ports()
        if ports is None or phones is None:
            return {"skipped": "port or preview list unavailable"}
        stop, kept = orphan_test_groups(procs, cwds, lease_pids, ages, {pid for pid, held in ports.items() if held & phones})
    return stop_groups(stop, kept, dry)


def stop_groups(stop: list, kept: dict, dry: bool, grace_s: float = 10.0) -> dict:
    """Stop each process group a decision above chose, unless it changed since; {stopped, kept}."""
    import supervisor
    out = {"stopped": [], "kept": {str(k): v for k, v in kept.items()}}
    for g in stop:
        label = f"pgid {g['pgid']} {'/'.join(g['names'])} in {g['worktree']}"
        if dry:
            out["stopped"].append("would stop " + label)
            continue
        births = {pid: process_birth(pid) for pid in g["members"]}
        fresh = supervisor.ps_table()
        if any(fresh.get(pid, {}).get("pgid") != g["pgid"] or process_birth(pid) != b for pid, b in births.items() if b):
            out["kept"][str(g["pgid"])] = "group changed before signal"
            continue
        try:
            os.killpg(g["pgid"], signal.SIGTERM)
        except ProcessLookupError:
            continue
        except PermissionError:
            out["kept"][str(g["pgid"])] = "PermissionError; not retried"
            continue
        deadline = time.time() + grace_s
        while time.time() < deadline and any(p["pgid"] == g["pgid"] for p in supervisor.ps_table().values()):
            time.sleep(0.5)
        left = [pid for pid, b in births.items() if b and process_birth(pid) == b]
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        out["stopped"].append(label + (" (killed after grace)" if left else ""))
    return out


def park_worker(term: dict, info: dict, item: str, children) -> str:
    """'' once the open-item worker is parked by bin/session_park.py park (resume note, waiting queue row, hc kill)."""
    import session_park
    pid = (info.get("foreground") or {}).get("pid") or info.get("pid")
    row = {"address": term["address"], "where": str(info.get("name") or term.get("name") or ""),
           "cwd": (info.get("foreground") or {}).get("cwd") or term.get("cwd") or "",
           "idle_s": int(time.time() - float(info.get("status_ms") or 0) / 1000), "agent": term.get("agent"),
           "tree": [pid, *children] if pid else [], "item": item, "status_ms": info.get("status_ms"),
           "parent": info.get("parent") or "",
           "session": (term.get("_sessions") or [None])[-1] if len(term.get("_sessions") or []) == 1 else None}
    return "" if session_park.park([row]) else "park failed"


def stale_spaces(dry: bool) -> dict:
    """Close each Herdr space whose folder no longer exists (its worktree was removed) and in which no agent is
    working or blocked. Runs where the Herdr app runs; a remote space's folder is checked on its machine."""
    try:
        r = subprocess.run(["herdr-app", "ls"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        spaces = json.loads(r.stdout).get("spaces") or [] if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        spaces = None
    if spaces is None:
        return {"skipped": "herdr-app unavailable"}
    try:
        import machine_allocator
        asleep = machine_allocator.left_alone()
    except (Exception, SystemExit):  # noqa: BLE001 - who may be asked is unknown: only this machine's own spaces are looked at
        asleep = {str(sp.get("machine")) for sp in spaces}
    out = {"closed": [], "kept": {}}
    for sp in spaces:
        folder, machine = str(sp.get("folder") or ""), sp.get("machine")
        if not folder or os.path.realpath(folder) in (os.path.realpath(str(HOME)), "/"):
            continue
        if machine:
            if str(machine) in asleep:
                continue
            rc, _ = hc("exec", "--on", str(machine), "test", "-d", folder)
            gone = rc == 1
        else:
            gone = not os.path.isdir(folder)
        if not gone:
            continue
        busy = [t.get("terminal") for tab in sp.get("tabs") or [] for t in tab.get("terminals") or []
                if str(t.get("status")) in BUSY]
        name = f"{sp.get('id')} {sp.get('name') or ''}".strip()
        if busy:
            out["kept"][name] = f"folder gone but {busy[0]} is working"
            continue
        if not dry:
            c = subprocess.run(["herdr-app", "do", "space.close", json.dumps({"id": sp.get("id"), "confirmed": True})],
                               capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            if c.returncode:
                out["kept"][name] = "space.close failed"
                continue
        out["closed"].append(name)
    return out


# ---------------------------------------------------------------- the timer and the nightly job: no event needed
def machine_repos() -> list:
    """Every repo this machine sweeps: AGENT_SESSION_REAPER_REPOS, else the repos earlier event runs swept (this
    log) and the main checkouts behind WORKTREE_ROOT. Another owner's project is none of them."""
    if os.environ.get("AGENT_SESSION_REAPER_REPOS"):
        return [r for r in os.environ["AGENT_SESSION_REAPER_REPOS"].split(os.pathsep) if os.path.isdir(r)]
    import ended_sessions
    roots = set()
    try:
        for line in (STATE / "log.jsonl").read_text().splitlines():
            try:
                repo = json.loads(line).get("repo")
            except ValueError:
                continue
            if repo:
                roots.add(repo)
    except OSError:
        pass
    for wt in WORKTREE_ROOT.glob("*/*"):
        if (wt / ".git").is_file():
            r = repo_root(str(wt))
            if r:
                roots.add(r)
    return sorted(r for r in {os.path.realpath(x) for x in roots}
                  if os.path.isdir(os.path.join(r, ".git")) and not fixture_repo(r) and ended_sessions.in_scope(r))


def sweep_ended() -> dict:
    """What ended sessions left in the temp folders (bin/ended_sessions.py), one pass at a time; {} when another runs."""
    import ended_sessions
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "ended-sessions.lock", "a") as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {}
        (STATE / "ended-sessions.stamp").touch()
        with machine_turn(MACHINE_WAIT_S) as mine:
            if not mine:
                return {"skipped": "another cleanup pass holds this machine"}
            try:
                return ended_sessions.sweep(sys.modules[__name__])
            except Exception as e:  # noqa: BLE001 - one failed pass never stops the tick
                return {"skipped": f"{type(e).__name__}: {e}"[:200]}


def pressed() -> dict:
    """The readings over 80% (memory, swap, a memory-backed temp folder), read at most once a minute; {} while a
    sweep ran in the last FLOOR_DEBOUNCE_S."""
    def age(name):
        try:
            return time.time() - (STATE / name).stat().st_mtime
        except OSError:
            return float("inf")
    if age("pressure-look.stamp") < 60:
        return {}
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / "pressure-look.stamp").touch()  # contracts/bash_after.json starts this program again only when it is a minute old
    if age("ended-sessions.stamp") < FLOOR_DEBOUNCE_S:
        return {}
    import ended_sessions
    return {} if ended_sessions.held() else ended_sessions.over_line()


PASS_WEIGHT = 1000  # as much as the chats' own unit (dotfiles/herdr-chats-first.conf); test runs have 100 or less


def own_scope(event: str, argv: list, run=subprocess.run, start=os.execvp) -> bool:
    """Move a pass into a systemd scope of its own. The timer's unit is a oneshot: when its command returns, systemd ends every process
    it left (KillMode=control-group), and until 27 Dec 2026 that ended the hourly check and every other background step on both servers.
    A pass that a chat's hook starts sits in the chats' unit, where its low priority gave it 2 s of processor in 42 minutes while it
    held the machine's one turn and the disk filled up (31 Dec 2026); so each pass has the share of one unit. False: carry on here."""
    if not sys.platform.startswith("linux") or os.environ.get("AGENT_TICK_SCOPE") or event == "Timer" and not os.environ.get("INVOCATION_ID"):
        return False
    scope = ["systemd-run", "--user", "--scope", "-q", "--collect", "-p", f"CPUWeight={PASS_WEIGHT}"]
    try:
        if run([*scope, "true"], capture_output=True, timeout=20).returncode:
            return False
        os.environ["AGENT_TICK_SCOPE"] = "1"
        start(scope[0], [*scope, sys.executable, os.path.abspath(__file__), *argv])
    except (OSError, subprocess.TimeoutExpired):
        return False
    return True


def tick(event: str = "Timer") -> list:
    """One gated sweep of every repo of this machine, then its finished workers and stale spaces: what the
    systemd timer (Linux) and the nightly job (macOS) run, so cleanup never waits for a session to end.
    Whoever starts it, it asks for a new Herdr release first (once a day, bin/herdr_update.py): a Mac that others own has neither
    timer nor night run, only the hourly pass the home machine starts there, and was reported as never checked (31 Dec 2026)."""
    import herdr_update
    print("Herdr update: " + json.dumps(herdr_update.scheduled(), sort_keys=True))
    try:
        fw = docker_firewall(time.time())
        if fw:
            log({"event": event, "docker_firewall": fw})
    except Exception as e:  # noqa: BLE001 - the firewall step never stops the sweep
        log({"event": event, "docker_firewall": {"error": type(e).__name__}})
    reports = []
    STATE.mkdir(parents=True, exist_ok=True)
    stamp = STATE / "tick.pressure-stamp"
    if age_s(stamp) >= PRESSURE_AGAIN_S:  # every tick, also beside one that waits for its turn: it gives a full machine its memory back
        stamp.touch()
        if parked := pressure_park(event):
            log({"event": event, "repo": "", "pressure_park": parked})
    with open(STATE / "tick.lock", "a") as one:
        try:
            fcntl.flock(one, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log({"event": event, "repo": "", "skipped": "a tick is already at work or waiting for its turn"})
            return reports
        with machine_turn(TICK_WAIT_S.get(event, MACHINE_WAIT_S)) as mine:
            if mine:
                reports = tick_passes(event)
            else:
                log({"event": event, "repo": "", "skipped": "another cleanup pass holds this machine"})
    supervise(event)
    return reports


def tick_passes(event: str) -> list:
    """The tick's own passes, run while it holds the machine's turn."""
    reports = []
    started, cpu = time.time(), cpu_seconds()
    low = floor_check()
    for root in machine_repos():
        fh, key = lock(root)
        if fh is None:
            continue  # another sweep of this repo is running
        (STATE / f"{key}.prs.json").unlink(missing_ok=True)  # a merge since the last run must be seen
        report = {"event": event, **sweep(root, [], False)}
        (STATE / f"{key}.stamp").touch()
        report["workers"] = finished_workers(root, False, pressure_idle_hours())
        report['orphan_workers'] = orphan_workers(root, False)
        try:
            report["orphan_servers"] = orphan_servers(root, False)
        except Exception as e:  # noqa: BLE001 - one failed pass never stops the tick
            report["orphan_servers"] = {"skipped": type(e).__name__}
        fh.close()
        reports.append(report)
    ended = sweep_ended()
    if ended:
        reports.append({"event": event, "repo": "", "ended_sessions": ended})
    browsers = test_browser_pass()
    if browsers.get("ports") or browsers.get("skipped"):
        reports.append({"event": event, "repo": "", "test_browser": browsers})
    spaces = stale_spaces(False)
    abandoned = abandoned_stacks()
    if abandoned:
        reports.append({"event": event, "repo": "", "stack_sweep": abandoned})
    if low:
        reports.append({"event": event, "repo": "", "disk_floor": floor_alert(low, reports)})
    for report in reports or [{"event": event, "repo": ""}]:
        report.setdefault("spaces", spaces)
        log(report)
    try:
        # a look that found no browser logs no row, yet its old rows on the list are over
        gone = [{"test_browser": browsers}] if browsers.get("ports") == {} else []
        numbers = tick_numbers(reports + gone, machine_repos(), time.time())
        numbers.update(cpu_s=round(cpu_seconds() - cpu, 1), wall_s=round(time.time() - started, 1))
        log({"event": event, "repo": "", "numbers": numbers})
    except Exception as e:  # noqa: BLE001 - the list and its numbers never fail the tick
        log({"event": event, "repo": "", "numbers": {"error": type(e).__name__}})
    return reports


# The registry lives on the home machine, so a remote learns from this file that it is not ruled out: the sweep of
# bin/ended_sessions.py runs there only while the last wake refreshed it (ended_sessions.PASS_S). It arrives on stdin
# and lists every temp folder a session, plan, brief or report here names, so the remote keeps those too.
# Its first line is the yes: `yes <when, by the home machine's clock> <the receiving machine's own id>`, so a file that
# was copied, restored or only touched says nothing (ended_sessions.said_yes).
SWEEP_PASS = ('; mkdir -p "$HOME/.config/agents" && cd "$HOME/.config/agents" && '
              '{ echo "yes %(now)d $(cat /etc/machine-id 2>/dev/null || hostname)"; cat; } > ended-sessions-sweep.new && '
              'mv ended-sessions-sweep.new ended-sessions-sweep.pass')
FLEET_DEBOUNCE_S = float(os.environ.get("AGENT_SESSION_REAPER_FLEET_DEBOUNCE", "1800"))
# `hc exec` ends its whole session when it returns, a `nohup ... &` child included (2026-12-21: the first fleet kick
# started no remote tick). A Linux box starts the oneshot service of its own installed cleanup timer (`install-timer`:
# one instance at a time, the unit's PATH; nothing new is installed); a host without it falls back to nohup, which a Mac gets over ssh.
# The braces keep the start in the foreground: a bare trailing `&` backgrounds the whole `a || b` list, so `sh` exits
# at once and `hc exec` ends the job before the start runs (2026-12-21: a forced kick started nothing).
REMOTE_TICK = ('systemctl --user start --no-block %(unit)s.service 2>/dev/null || '
               '{ nohup python3 "$HOME/.agents/bin/session-reaper.py" tick --event %(event)s >/dev/null 2>&1 & }')


def sweep_names(now: float) -> str:
    """A file listing every temp folder this machine's sessions, plans, briefs and reports name; '' when one of them
    is unreadable, and then no pass goes out."""
    import ended_sessions
    from types import SimpleNamespace
    here, path = SimpleNamespace(machine_repos=machine_repos, worktrees=worktrees), STATE / "sweep-names.txt"
    try:
        path.write_text("\n".join(sorted({"none", *ended_sessions.named_here(here, now)})) + "\n")
        return str(path)
    except Exception:  # noqa: BLE001
        return ""


def fleet(event: str = "Wake", now: float = None, popen=subprocess.Popen, others: bool = False, no_timer: bool = False) -> dict:
    """The orchestrator's periodic trigger, started detached by every `machine_allocator.py rebalance --event wake`
    and `work_queue.py check --apply` (kick_cleanup): relay open stack hand-off checks to their parents, then start one
    detached `tick` on each registry machine whose last fleet kick is over FLEET_DEBOUNCE_S old: locally, and over
    `hc exec --on` on a remote. The nightly job and the Linux hourly timer stay; this adds the wake cadence, so a
    machine is swept within 30 min of an orchestrator wake instead of once a night (2026-12-21: the Mac swept only
    nightly while stale workers and shells sat for hours). No daemon: it returns once the ticks are started.
    others: only the other machines, for the nightly run, which sweeps this one itself.
    no_timer: only the other Macs, once an hour (bin/supervisor.py watch_pass): a server has its own timer, a Mac there has only its chats."""
    now = time.time() if now is None else now
    out = {"kicked": [], "skipped": {}, "handoffs": relay_handoffs(now), "ended": relay_ended(now), "lost": relay_lost(now)}
    try:
        import machine_allocator
        machines = machine_allocator.read_registry().get("machines") or []
    except (Exception, SystemExit):  # noqa: BLE001 - an unreadable registry still sweeps this machine
        machines = []
    out_of_bounds = machine_allocator.ruled_out({"machines": machines}) if machines else set()
    if not any(m.get("local") for m in machines):
        machines = [*machines, {"name": "local", "local": True}]
    names = None
    STATE.mkdir(parents=True, exist_ok=True)
    for m in machines:
        name = str(m.get("name") or "")
        if (others or no_timer) and m.get("local") or no_timer and (m.get("audit") or {}).get("os") != "macos":
            continue
        if name in out_of_bounds:
            out["skipped"][name] = "ruled out in the registry"
            continue
        if not m.get("local") and machine_allocator.quiet_active(m.get("_quiet_order")):
            out["skipped"][name] = "quiet on his order"  # no tick and no yes, so its own timer moves nothing either
            continue
        stamp = STATE / ("fleet-%s.stamp" % re.sub(r"[^A-Za-z0-9_.-]", "_", name))
        try:
            age = now - stamp.stat().st_mtime
        except OSError:
            age = None
        if age is not None and age < FLEET_DEBOUNCE_S:
            out["skipped"][name] = "kicked %d min ago" % (age // 60)
            continue
        if m.get("local"):
            argv = [sys.executable, str(Path(__file__).resolve()), "tick", "--event", event]
        else:
            names = sweep_names(now) if names is None else names
            what = REMOTE_TICK % {"unit": UNIT, "event": shlex.quote(event)} + (SWEEP_PASS % {"now": now} if names else "")
            argv = ["hc", "exec", "--on", str(m.get("herdr") or name), *(["-i"] if names else []), "sh", "-c", what]
            if (m.get("audit") or {}).get("os") == "macos":  # no unit there, and hc exec ends what it leaves behind; ssh lets it run on
                argv = [*machine_allocator.ssh_argv(m), "sh -c " + shlex.quote(what)]
        try:
            with open(names if names and not m.get("local") else os.devnull, "rb") as given:
                machine_allocator.run_hc(argv, popen, start_new_session=True, stdin=given, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            out["skipped"][name] = "start failed: %s" % type(e).__name__
            continue
        stamp.touch()
        out["kicked"].append(name)
    log({"event": event, "fleet": out})
    return out


def handoff_message(addr: str, info: dict, wait_s: float, now: float) -> str:
    labels = info.get("labels") or {}
    idle_h = (now - float(info.get("status_ms") or now * 1000) / 1000) / 3600
    return ("[from cleanup] Cleanup check: worker %s (%s) is %s and idle %.0f h; its preview stack in %s has had no change for over "
            "2 h. It is parked and the stack stopped after %s unless you keep it: hc label %s cleanup.keep=1"
            % (addr, info.get("name") or "unnamed", ((info.get("status") or {}).get("state")
                                                     if isinstance(info.get("status"), dict) else info.get("status")),
               idle_h, labels.get("cleanup.stack") or "its workspace",
               time.strftime("%H:%M UTC", time.gmtime(now + wait_s)), addr))


def relay_handoffs(now: float) -> dict:
    """Send each open stack hand-off check (label cleanup.handoff, set by the worker's own machine) to the parent that
    launched the worker, then label it cleanup.notified. Runs where the parents live: the orchestrator's machine, which
    sees every machine's terminals. A failed send leaves it unlabelled, so the next pass retries."""
    rc, data = hc("ls", "--json")
    if rc or not isinstance(data, dict):
        return {"skipped": "hc unavailable"}
    out = {"sent": [], "failed": []}
    for term in data.get("terminals") or []:
        addr = str(term.get("address") or "")
        if term.get("agent") not in ("claude-code", "codex") or term.get("state") != "live":
            continue
        rc, info = hc("get", addr, "--json")
        labels = (info.get("labels") or {}) if isinstance(info, dict) else {}
        if rc or not labels.get("cleanup.handoff") or labels.get("cleanup.notified") or labels.get("cleanup.keep"):
            continue
        parent = info.get("parent")
        if not parent:
            continue  # no parent to ask: the reaper counts the wait from the hand-off label itself
        if hc("send", str(parent), handoff_message(addr, info, HANDOFF_WAIT_S, now))[0] == 0 and \
                hc("label", addr, "cleanup.notified=%d" % int(now))[0] == 0:
            out["sent"].append(f"{addr} -> {parent}")
        else:
            out["failed"].append(addr)
    return out


def live_parent(info: dict) -> str:
    """The first live terminal up the chain of who leads this one (its label `lead`, set when its lead was replaced) or started it, or ""."""
    parent = (info.get("labels") or {}).get("lead") or info.get("parent")
    for _ in range(5):
        if not parent:
            break
        rc, up = hc("get", str(parent), "--json")
        if rc == 0 and isinstance(up, dict) and up.get("state") == "live":
            return str(parent)
        parent = up.get("parent") if isinstance(up, dict) else None
    return ""


def lead(cwd: str, profile: str = "", role: str = "orchestrator", scope: str = "project", area: str = "") -> str:
    """The live Orchestrator (or other role) of the project a worker ran in, or of this profile when one is named, or "". The one of scope
    config is every profile's; a project lead is named by its area."""
    try:
        import agent_roles
        roles = agent_roles.load()
        here, owner = agent_roles.profile_here(cwd)
        if profile and profile != here:
            here, owner = profile, bool((agent_roles.boundaries.profiles().get(profile) or {}).get("owner"))
        return str((agent_roles.find(roles, role, profile=here, owner=owner, cwd=cwd, scope=scope, area=area) or {}).get("address") or "")
    except (Exception, SystemExit):  # noqa: BLE001 - no Orchestrator found: the report stays marked for the next pass
        return ""


def labelled(name: str, value: str):
    """[(address, record, labels)] of every terminal, live or ended, that carries this label; None when that cannot be read.
    A terminal on a machine Simon ruled out is left out before any call about it, so its label waits until he allows it."""
    try:
        import machine_allocator
        out_of_bounds = machine_allocator.ruled_out()
    except (OSError, ValueError, SystemExit):
        return None
    rc, data = hc("ls", "--all", "--label", name + "=" + value, "--json")
    if rc or not isinstance(data, dict):
        return None
    found = []
    for addr in (str(t.get("address") or "") for t in data.get("terminals") or []):
        if addr.rpartition("/")[0] in out_of_bounds:
            continue
        rc, info = hc("get", addr, "--json")
        labels = (info.get("labels") or {}) if isinstance(info, dict) else {}
        if not rc and labels.get(name) == value:
            found.append((addr, info, labels))
    return found


ARRIVED_BYTES, SURE_LENGTH, ARRIVED_EARLY_S = 32 << 20, 40, 600


def arrived(addr: str, text: str, since: float) -> bool:
    """True when the terminal ADDR was given TEXT after SINCE: its own transcript holds it as input. Its machine looks; one that
    does not answer has shown nothing.
    WHY (24 Dec 2026): hc called a report refused that had been read and answered 2 minutes earlier. A short text proves nothing."""
    import transcript_index
    words = json.dumps(text.strip(), ensure_ascii=False)[1:-1].encode()
    if len(words) < SURE_LENGTH:
        return False
    machine, _, there = addr.rpartition("/")
    if machine:
        import machine_allocator
        try:
            if machine in machine_allocator.left_alone():
                return False
            said = machine_allocator.run_hc(["hc", "exec", "--on", machine, "--timeout", "15", "-i", "bash", "-c",
                                             'python3 ~/.agents/bin/session-reaper.py arrived "$0" "$1"', there, repr(since)],
                                            capture_output=True, text=True, timeout=20, input=text)
        except (OSError, ValueError, subprocess.SubprocessError, SystemExit):
            return False
        return said.returncode == 0 and said.stdout.strip() == "arrived"
    rc, info = hc("get", addr)
    if rc or not isinstance(info, dict) or info.get("state") != "live":
        return False
    for path in worker_transcripts(info, str(info.get("agent") or "")):
        for line in transcript_index.reverse_lines(str(path), max_bytes=ARRIVED_BYTES):
            if words not in line:
                continue
            try:
                entry = json.loads(line)
                at = datetime.datetime.fromisoformat(str(entry["timestamp"]).replace("Z", "+00:00")).timestamp()
            except (ValueError, KeyError, TypeError):
                continue
            if entry.get("type") in ("user", "queue-operation", "attachment") and at >= since:
                return True
    return False


CLAIM_S = 3         # longer than another machine needs from reading a label to writing it, so two that claim at once see it
CLAIM_KEEP_S = 600  # a claim this old with nothing sent is of a pass that ended: the text is free again


def text_mark(entry: dict) -> str:
    """The label of this one text on its sender's terminal: "sent", or who claims it and since when. Every machine reads it before it
    hands the text over, and as each text has its own, no machine writes over what another one marked."""
    return "report.sent." + hashlib.sha256(("%s %s" % (float(entry["at"]), entry["text"])).encode()).hexdigest()[:10]


def claim(addr: str, entries: list, now: float) -> list:
    """The entries this pass alone may hand over, marked before anything is sent. Home and the sender's own machine both look: each
    writes its mark, waits and reads it back (Fischer's mutual exclusion), and the one whose mark stands sends."""
    def marks():
        rc, info = hc("get", addr, "--json")
        return (info.get("labels") or {}) if rc == 0 and isinstance(info, dict) else None

    def taken(mark):
        since = re.fullmatch(r"\w+ (\d+)", str(mark or ""))
        return mark == "sent" or bool(since) and now - int(since[1]) < CLAIM_KEEP_S
    was, mine = marks(), "%s %d" % (uuid.uuid4().hex[:8], now)
    free = [] if was is None else [e for e in entries if not taken(was.get(text_mark(e)))]
    if not free or hc("label", addr, *(text_mark(e) + "=" + mine for e in free))[0]:
        return []
    time.sleep(CLAIM_S)
    stands = marks() or {}
    return [e for e in free if stands.get(text_mark(e)) == mine]


LOST_LOOK_S = 20    # a look starts no further send after this; the next one goes on
LOST_LATE_S = 3600  # undelivered this long, the chat that owns the watch hears of it
LEAD_AWAY_S = 600   # a text for a lead waits this long for the next holder of that role, then the Orchestrator gets it
START_S = 60        # a chat that starts in its terminal has its input box by then
MAIL_S = 3600       # what waits in the database for a role is read there once an hour; between two reads this machine remembers it


def receiver(entry: dict, addr: str, info: dict, now: float) -> str:
    """Who gets a kept text now, "" for nobody yet. One written to a role goes to who holds it, and waits while nobody does: its starter
    did not ask for it. For a lead who can't be reached for LEAD_AWAY_S the Orchestrator of the sender's profile gets it. A sender of this machine reaches the
    terminal it wrote to when that one lives. Else its live lead gets it, else the Orchestrator of its project. A text waits while a dialog
    is open there, while a shell stands in front (its agent ended) and for the first minute of the program in front (its agent starts).
    A chat that was restarted says nothing until its next turn, so a missing status alone holds nothing back."""
    def closed(there):
        state, front = there.get("status"), there.get("foreground") or {}
        if state or not front:
            return (state.get("state") if isinstance(state, dict) else state) == "blocked"
        import agent_roles
        import ended_sessions
        return (front.get("name") or "unnamed") in agent_roles.SHELLS or "/" not in str(there.get("address")) and ended_sessions.etimes().get(front.get("pid"), START_S) < START_S

    def awake(given):
        rc, there = hc("get", given, "--json") if given else (1, None)
        return "" if rc == 0 and isinstance(there, dict) and closed(there) else given
    if "/" not in addr and not entry.get("role"):
        rc, there = hc("get", str(entry["to"]), "--json")
        if rc == 0 and isinstance(there, dict) and there.get("state") == "live":
            return "" if closed(there) else str(entry["to"])
    cwd, profile = str(info.get("cwd") or ""), str(entry.get("profile") or "")
    if entry.get("role"):
        given = awake(lead(cwd, profile, entry["role"], entry.get("scope") or "project", entry.get("area") or ""))
        if not given and entry["role"] == "sub-orchestrator" and now - entry["at"] > LEAD_AWAY_S:
            given = lead(cwd, profile)
    else:
        given = live_parent(info) or lead(cwd, profile)
    return awake(given)


def relay_lost(now: float) -> dict:
    """Hand over each message that did not get through (bin/worker_liveness.py keep_texts): marked on a terminal of any machine, or kept
    on this one. Unread or unsent, it stays and the next pass tries again. What was sent is remembered here, so a label that could not
    be changed never sends the same text twice. `late`: one line for each sender whose texts wait over LOST_LATE_S. `again_s`: a text
    waits for its reader, and when a next look is worth it.
    A text for a role is the home machine's to hand over: it waits in the shared database until somebody holds the role, one queue by name
    whoever reads it (https://docs.temporal.io/task-queue)."""
    import worker_liveness as wl
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "relay-lost.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"skipped": "another pass hands them over"}
        out = _relay_lost(now, wl, wl.take_over_kept())
    if out.get("sent") or out["late"]:
        try:
            import orchestrator_log
            orchestrator_log._append([dict(t="lost-messages", at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), epoch=now,
                                           sent=len(out.get("sent", [])), late=len(out["late"]))], orchestrator_log.log_path())
        except Exception:  # noqa: BLE001 - a count never costs a hand-over
            pass
    return out


def role_of_row(name: str) -> dict:
    """The role a message in the database is for: `config`, a role's own name, else a project lead's area."""
    import agent_roles
    return (dict(role=name) if name in agent_roles.ROLE_NAMES else dict(role=agent_roles.SUB, scope="config") if name == "config"
            else dict(role=agent_roles.SUB, area=name))


def _relay_lost(now: float, wl, late: list) -> dict:
    import config_feed
    rows = labelled(wl.LOST, "1")
    if rows is None:
        return {"skipped": "hc or the registry unavailable", "late": late}
    out, memory, began = {"sent": [], "failed": [], "late": late}, STATE / "lost-reports-sent.json", time.monotonic()
    try:
        told = {k: at for k, at in json.loads(memory.read_text()).items() if now - at < wl.LOST_KEEP_S}
    except (OSError, ValueError, AttributeError, TypeError):
        told = {}

    def key(addr, entry):
        return "%s %s" % (addr, float(entry["at"]))

    def remember(name):
        told[name] = now
        try:
            memory.write_text(json.dumps(told))
        except OSError:
            pass  # the label still stops a second one
    work = []
    for addr, info, labels in rows:
        machine, path = addr.rpartition("/")[0], str(labels.get(wl.LOST_FILE) or "")
        rc, data = (hc("file", "read", *(["--on", machine] if machine else []), path) if wl.is_lost_file(path) else (1, None))
        work.append((addr, info, wl.lost_rows(data) if rc == 0 else None if path or labels.get(wl.IN_DATABASE) != "1" else [], path))
    marked, nobody = {addr for addr, *_ in work}, []
    import config_home
    home = config_home.is_home()[0]
    for machine in [name for name, why in config_home.others().items() if not why]:  # no terminal there carries the mark of a program's text
        path = f".agents/state/worker-liveness/lost-reports/{wl.PROGRAM}.json"
        rc, data = hc("file", "read", "--on", machine, path, timeout=10)
        addr = f"{machine}/{wl.PROGRAM}"
        with contextlib.suppress(KeyError, TypeError, ValueError, AttributeError):
            entries = [e for e in wl.lost_rows(data) if e.get("role") and now - e["at"] < wl.LOST_KEEP_S and key(addr, e) not in told]
            if rc == 0 and entries:
                work.append((addr, {}, entries, f"{machine}: {path}"))
    for path in sorted(wl.lost_dir().glob("*.json")):  # a text kept without a mark: its terminal is of this machine, or none at all
        try:
            entries = [e for e in wl.lost_rows(json.loads(path.read_text(encoding="utf-8"))) if e.get("from") and e["from"] not in marked]
            entries = [e for e in entries if now - e["at"] < wl.LOST_KEEP_S and key(e["from"], e) not in told
                       and (home or e["from"] != wl.PROGRAM or not e.get("role"))]  # the home machine reads and sends those
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if entries:
            rc, info = hc("get", entries[0]["from"], "--json")
            if rc == 3 and entries[0]["from"] != wl.PROGRAM:  # hc knows no such terminal, not even as ended. With an unknown receiver too, a text is nobody's
                lost = [e for e in entries if not e.get("role") and hc("get", str(e.get("to")), "--json")[0] == 3]
                nobody += [str(e.get("text") or "") for e in lost]
                entries = [e for e in entries if e not in lost]
            if entries:
                work.append((entries[0]["from"], info if rc == 0 and isinstance(info, dict) else {}, entries, str(path)))
    with contextlib.suppress(OSError):  # a count never costs a hand-over
        wl.note_nobody(nobody)
    box, mail, waiting, stored, unread = STATE / "role-mail.json", dict(at=0, rows=[]), [], {}, False

    def hand(profile, row, by):
        """True once whoever holds the role has the text. `by`: its sender as this machine names it, or "" when that is not known."""
        if row["id"] in told:
            return True
        given = time.monotonic() - began < LOST_LOOK_S and receiver(dict(role_of_row(row["role"]), profile=profile, at=row["at"]), "", {}, now)
        if not given:
            return False
        if not arrived(given, row["body"], row["at"] - ARRIVED_EARLY_S) and hc("send", given, "[from role-mail] %s to %s at %s.%s\n\n%s" % (
                by or row["sender"], row["role"], time.strftime("%H:%M %Z", time.localtime(row["at"])),
                " Answer it there with `hc send %s`:" % by.split()[0] if by else "", row["body"]))[0]:
            return False
        remember(row["id"])
        return True

    def broken(error, at):
        """A fault of ours, never of the text: it waits, and bin/config_health.py reads the line, one a day for each fault."""
        line = "%s: %s" % (type(error).__name__, error)
        if told.get(line, 0) < now - 86400:
            remember(line)
            with open(STATE / "relay-lost.log", "a") as faults:
                faults.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), line))
        return at if isinstance(at, (int, float)) else now

    def called(addr, info):
        return "%s (%s)" % (addr, info.get("name") or "unnamed") if info else ""
    if home:
        with contextlib.suppress(OSError, ValueError):
            mail = json.loads(box.read_text())
        stored = {addr: called(addr, info) for addr, info, labels in rows if labels.get(wl.IN_DATABASE) == "1"}
        if stored or now - mail["at"] > MAIL_S:
            found = config_feed.role_messages()
            unread = found is None
            known = {row["id"]: by for _, row, by in mail["rows"] if by}  # one read before its sender's mark came is looked up again
            for _, row in found or ():
                senders = [by for addr, by in stored.items() if addr.rpartition("/")[2] == row["sender"].split()[0]]
                known.setdefault(row["id"], senders[0] if len(senders) == 1 else "")
            mail = dict(mail, at=now - MAIL_S + 300) if unread else dict(at=now, rows=[[profile, row, known[row["id"]]] for profile, row in found])
        left = []
        for profile, row, by in mail["rows"]:
            try:
                given = hand(profile, row, by)
            except (ValueError, KeyError, TypeError) as error:
                given = bool(broken(error, 0))
            if given:
                config_feed.role_message(profile, row, read_at=now)  # refused now: the next read shows the row again, and it is only noted then
            else:
                left.append([profile, row, by])
                waiting.append((row["at"], by or row["sender"], "the database, for whoever holds the role " + row["role"]))
        import atomic_file
        atomic_file.write_text(box, json.dumps(dict(mail, rows=left)), mode=0o600)
    for addr, info, entries, path in work:
        to, left, ready, marks = "sent before", [], [], info.get("labels") or {}

        def over(entry):
            """The text is with its reader: said here, and on the sender's terminal for every other machine."""
            remember(key(addr, entry))
            if addr in marked:
                hc("label", addr, text_mark(entry) + "=sent")
        for entry in entries or []:
            try:
                if marks.get(text_mark(entry)) == "sent" or key(addr, entry) in told:
                    continue
                if entry.get("role"):
                    row, to = config_feed.role_row(entry, addr.rpartition("/")[2]), "the role it names"
                    over(entry) if home and hand(entry["profile"], row, called(addr, info)) else left.append(entry["at"])
                    continue
                if arrived(str(entry["to"]), str(entry["text"]), float(entry["at"]) - ARRIVED_EARLY_S):
                    over(entry)  # it got there after all: only the label is left to put right
                    continue
                given = receiver(entry, addr, info, now) if time.monotonic() - began < LOST_LOOK_S else ""
                if given and given != addr:
                    ready.append((entry, given))
                else:
                    left.append(entry["at"])
            except (ValueError, KeyError, TypeError) as error:
                left.append(broken(error, entry.get("at")))
        mine = [e for e, _ in ready]
        if ready and addr in marked:  # one kept without a mark is seen by this machine alone
            mine = claim(addr, mine, now)
        for entry, given in ready:
            who, answer = (("A program without a terminal", "") if addr.rpartition("/")[2] == wl.PROGRAM else
                           ("%s (%s)" % (addr, info.get("name") or "unnamed"), " Answer it there with `hc send %s`:" % addr))
            text = "[from lost-report] %s could not deliver this to %s at %s.%s\n\n%s" % (
                who, entry["to"], time.strftime("%H:%M %Z", time.localtime(entry["at"])), answer, entry["text"])
            if entry in mine and hc("send", given, text)[0] == 0:
                over(entry)
                to = given
            else:
                left.append(entry["at"])
                if entry in mine and addr in marked:
                    hc("label", addr, text_mark(entry) + "=")  # not sent: free for the next look
        done = entries is not None and not left and not (unread and addr in stored)
        if done and addr in marked:
            done = hc("label", addr, "%s=%d" % (wl.LOST, int(now)), wl.IN_DATABASE + "=0")[0] == 0
            since = (hc("get", addr, "--json")[1] or {}).get("labels") or {}
            if since.get(wl.LOST_AT) != marks.get(wl.LOST_AT):  # it kept another text meanwhile, and its mark was just cleared
                hc("label", addr, wl.LOST + "=1", wl.IN_DATABASE + "=1")
        out["sent" if done else "failed"].append(addr + (" -> " + to if done else ""))
        waiting += [(at, addr, path) for at in left]
    for addr, path in dict.fromkeys((addr, path) for at, addr, path in waiting if now - at > LOST_LATE_S):
        out["late"].append("messages of %s, the first of %s, have not reached anyone; they stay in %s"
                           % (addr, time.strftime("%d %b %H:%M", time.localtime(min(at for at, *of in waiting if of == [addr, path]))), path))
    if waiting:
        out["again_s"] = min(60, max(10, (now - max(at for at, *_ in waiting)) / 10))
    return out


def relay_ended(now: float) -> dict:
    """The retry of session_park.mark_ended's own message: one per parent, naming each worker cleanup parked or closed
    whose machine could not reach it (label told=no). Runs beside relay_handoffs, where the parents live.
    A parent that is gone passes it to its own parent. A failed send stays untold, so the next pass retries."""
    import session_park as sp
    rows = labelled(sp.TOLD, "no")
    if rows is None:
        return {"skipped": "hc or the registry unavailable"}
    out, groups = {"sent": [], "failed": []}, {}
    for addr, info, labels in rows:
        if info.get("state") == "live":
            continue
        parent = live_parent(info)
        line = sp.notice_line(addr, info.get("name"), labels.get(sp.ENDED) or "ended", labels.get(sp.WHY) or "",
                              labels.get(sp.RESUME) or "", labels.get(sp.NOTE) or "")
        if parent:
            groups.setdefault(str(parent), []).append((addr, line))
        else:
            out["failed"].append(addr)
    for parent, rows in groups.items():
        sent = hc("send", parent, sp.NOTICE + "\n".join(line for _, line in rows))[0] == 0
        for addr, _ in rows:
            if sent and hc("label", addr, sp.TOLD + "=%d" % int(now))[0] == 0:
                out["sent"].append(f"{addr} -> {parent}")
            else:
                out["failed"].append(addr)
    return out


def pressure_park(event: str) -> dict:
    """Under memory pressure (session_park.pressure_reason: under the allocator's free-RAM floor, swap paging, PSI)
    park the lowest-priority idle sessions first with `session_park.py auto`, which measures and tunes itself."""
    try:
        import session_park
        why = session_park.pressure_reason()
    except Exception as e:  # noqa: BLE001 - an unreadable reading parks nothing
        return {"skipped": type(e).__name__}
    if not why:
        return {}
    try:
        r = subprocess.run([sys.executable, str(Path(__file__).resolve().with_name("session_park.py")), "auto"],
                           capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
        return {"pressure": why, "auto": [line for line in r.stdout.splitlines() if line.strip()][-12:]}
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"pressure": why, "auto": ["failed: %s" % type(e).__name__]}


def abandoned_stacks() -> list:
    """Stop the LEASED dev stacks local-capacity proves abandoned (`stack-sweep --apply --leased-only`: its lease
    holder ended, no live session in the workspace, quiet STACK_IDLE_MIN, no keep marker; an unleased stack may serve a
    live worker whose cwd is elsewhere, so it stays with the session-start sweep), on every tick instead of only at a session start
    or a heavy-step deferral (2026-12-21: a preview stack whose owner was killed outside the reaper kept running).
    A run with its own reaper state (a test) never touches the machine's stacks."""
    if os.environ.get("AGENT_SESSION_REAPER_STATE"):
        return []
    try:
        r = subprocess.run([sys.executable, str(Path(__file__).resolve().with_name("local-capacity.py")), "stack-sweep",
                            "--apply", "--leased-only"], capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
        return [line for line in r.stdout.splitlines() if line.strip() and line.strip() != "no idle stacks"]
    except (OSError, subprocess.TimeoutExpired) as e:
        return ["stack sweep failed: %s" % type(e).__name__]


def supervise(event: str) -> None:
    """The sessionless supervisor pass (bin/supervisor.py) on every tick: it signals nothing and proposes nothing;
    it logs stale tasks, reports orphans and refreshes the KPI record. It never fails the tick."""
    if os.environ.get("AGENT_SUPERVISOR") == "off":
        return
    try:
        import supervisor
        supervisor.run_pass(event=f"tick:{event}")
    except Exception as e:  # noqa: BLE001 - the supervisor is a pass of its own; the sweep already logged
        log({"event": event, "supervisor": f"failed: {type(e).__name__}"})


def kick(repo: str, pr: str) -> None:
    """Start the PR-done one-shot for repo in the background (decision_ledger.py on MERGED or CLOSED,
    obligations.py `event merged`): the same run a `gh pr merge` command starts, remotes included."""
    if os.environ.get("AGENT_SESSION_REAPER") == "off" or not repo:
        return
    root = repo_root(repo) if os.path.isdir(repo) else ""
    if not root or fixture_repo(root):
        return
    STATE.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(host_platform.apart([sys.executable, str(Path(__file__).resolve()), "run", "--event", "PRDone", "--repo", root,
                                          "--pr", str(pr or "0")]), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


RULED_OUT = HOME / ".config" / "agents" / "ruled-out"
SYSTEMD_DIR = Path(os.environ.get("AGENT_SYSTEMD_USER_DIR") or HOME / ".config" / "systemd" / "user")
UNIT = "agents-session-reaper"
TIMER_MINUTES = 60


def timer_units() -> dict:
    """The systemd user service + timer a Linux agent box runs the hourly tick from (no launchd there). Simon asked
    for automatic cleanup on every machine (2026-12-10), the ask rules/process.md requires for this job."""
    script = Path(__file__).resolve()
    return {
        f"{UNIT}.service": ("[Unit]\nDescription=Agent session reaper: gated cleanup of finished worktrees, refs "
                            "and worker terminals\n\n[Service]\nType=oneshot\nNice=10\nIOSchedulingClass=idle\n"
                            f"Environment=PATH={HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin\n"
                            f"ExecStart=/usr/bin/env python3 {script} tick --event Timer\n"),
        f"{UNIT}.timer": ("[Unit]\nDescription=Run the agent session reaper hourly\n\n[Timer]\n"
                          "OnBootSec=10min\nOnCalendar=hourly\nPersistent=true\n\n"
                          "[Install]\nWantedBy=timers.target\n"),
    }


def install_timer() -> str:
    if sys.platform == "darwin" and "AGENT_SYSTEMD_USER_DIR" not in os.environ:
        return "skip: macOS runs the tick from the nightly LaunchAgent (bin/nightly_learning.py)"
    SYSTEMD_DIR.mkdir(parents=True, exist_ok=True)
    for name, text in timer_units().items():
        (SYSTEMD_DIR / name).write_text(text)
    for args in (["daemon-reload"], ["enable", "--now", f"{UNIT}.timer"]):
        r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60)
        if r.returncode:
            return f"systemctl --user {' '.join(args)} failed: {(r.stderr or r.stdout).strip()[:200]}"
    return f"installed {UNIT}.timer (every {TIMER_MINUTES} min)"


def asleep_here() -> bool:
    """True while this machine is quiet on his sleep order: the copy the home machine pushed beside the heavy hold, or
    this machine's own registry row. One that is there and cannot be read counts as quiet."""
    try:
        import machine_allocator
        orders = [machine_allocator.read_quiet(machine_allocator.heavy_hold_file().with_name("sleep-order.json"))]
        orders += [m.get("_quiet_order") for m in machine_allocator.read_registry().get("machines", []) if m.get("local")]
        return any(machine_allocator.quiet_active(o) for o in orders)
    except Exception:  # noqa: BLE001 - what he ordered is unknown, so nothing is started
        return True


def timer_state() -> dict:
    """The cleanup timer this config installed, read and never changed: {"state", "why"}. state is running, stopped
    (enabled, not running, the installed units equal timer_units()), changed (the same, but a unit differs, so nothing
    starts it), skip (not ours to start now) or unknown (systemd gave no answer)."""
    def said(state, why=""):
        return {"state": state, "why": why}
    if sys.platform == "darwin" and "AGENT_SYSTEMD_USER_DIR" not in os.environ:
        return said("skip", "macOS has no systemd timer")
    if not (SYSTEMD_DIR / f"{UNIT}.timer").is_file():
        return said("skip", "the cleanup timer is not installed here")
    if ruled_out_here():
        return said("skip", "this machine is ruled out")
    if asleep_here():
        return said("skip", "this machine is quiet on his sleep order")
    answers = []
    for verb in ("is-enabled", "is-active"):
        try:
            r = subprocess.run(["systemctl", "--user", verb, f"{UNIT}.timer"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            return said("unknown", f"systemctl {verb}: {type(e).__name__}")
        if not r.stdout.strip():
            return said("unknown", f"systemctl {verb} gave no answer: {r.stderr.strip()[:160]}")
        answers.append(r.stdout.strip())
    if not answers[0].startswith("enabled"):
        return said("skip", "the cleanup timer is switched off: " + answers[0])
    if answers[1] == "active":
        return said("running")
    differs = []
    for name, text in timer_units().items():
        try:
            same = (SYSTEMD_DIR / name).read_text() == text
        except OSError:
            same = False
        if not same:
            differs.append(name)
    if differs:
        return said("changed", "the installed " + ", ".join(differs) + " differs from the template; run install-timer")
    return said("stopped", answers[1])


def heal_timer(event: str) -> dict:
    """Start again the enabled cleanup timer that something stopped, such as for a sleep order that has ended
    (25 Dec 2026: stopped by hand, the order ended that afternoon, nothing started it). Every tick and session event
    of the machine asks, so a failed start is tried again at the next one. Switched off (disabled) stays off."""
    got = timer_state()
    if got["state"] not in ("stopped", "changed"):
        return got
    log({"event": event, "repo": "", "timer": {"found": got["state"], "why": got["why"]}})
    if got["state"] == "changed":
        return got
    try:
        r = subprocess.run(["systemctl", "--user", "start", f"{UNIT}.timer"], capture_output=True, text=True, timeout=60)
        failed = (r.stderr or r.stdout).strip()[:200] or f"exit {r.returncode}" if r.returncode else ""
    except (OSError, subprocess.TimeoutExpired) as e:
        failed = type(e).__name__
    log({"event": event, "repo": "", "timer": {"started": not failed, **({"failed": failed} if failed else {})}})
    return got if failed else {"state": "running", "why": "started"}


def uninstall_timer() -> str:
    subprocess.run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], capture_output=True, timeout=60)
    for name in timer_units():
        (SYSTEMD_DIR / name).unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=60)
    return f"removed {UNIT}.timer"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("hook")
    r = sub.add_parser("run")
    r.add_argument("--repo", default="")
    r.add_argument("--exclude", action="append", default=[])
    r.add_argument("--event", default="")
    r.add_argument("--sid", default="")
    r.add_argument("--pr", default="")
    e = sub.add_parser("ended")
    e.add_argument("--event", default="Manual")
    sub.add_parser("unclear")
    sub.add_parser("relay-lost")
    was = sub.add_parser("arrived", help="whether a terminal here was given the text on stdin since an epoch")
    was.add_argument("terminal")
    was.add_argument("since", type=float)
    t = sub.add_parser("tick")
    t.add_argument("--event", default="Timer")
    f = sub.add_parser("fleet")
    f.add_argument("--event", default="Wake")
    f.add_argument("--others", action="store_true", help="not this machine: its own sweep runs anyway")
    f.add_argument("--no-timer", action="store_true", help="only the other Macs, which have no hourly timer")
    k = sub.add_parser("kick")
    k.add_argument("--repo", required=True)
    k.add_argument("--pr", default="0")
    for name in ("timer-units", "timer-state", "install-timer", "uninstall-timer"):
        sub.add_parser(name)
    o = sub.add_parser("orphan-tests")
    o.add_argument("--dry-run", action="store_true")
    s = sub.add_parser("sweep")
    s.add_argument("--repo", required=True)
    s.add_argument("--exclude", action="append", default=[])
    s.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if os.environ.get("AGENT_SESSION_REAPER_TRACE"):  # debugging aid: dump the stack if a sweep stalls
        import faulthandler
        faulthandler.dump_traceback_later(int(os.environ["AGENT_SESSION_REAPER_TRACE"]), exit=True)
    if a.cmd == "hook":
        return hook()
    if a.cmd == "unclear":
        print(unclear_text(time.time()))
        return 0
    if a.cmd in ("run", "ended", "tick", "sweep", "orphan-tests") and not getattr(a, "dry_run", False) and ruled_out_here():
        log({"event": getattr(a, "event", "") or a.cmd, "repo": "", "cleanup": "skipped: ruled out"})
        return 0
    if a.cmd == "kick":
        kick(a.repo, a.pr)
        return 0
    if a.cmd == "orphan-tests":
        out = orphan_tests(a.dry_run)
        if not a.dry_run and (out.get("stopped") or out.get("skipped")):
            log({"event": a.cmd, "repo": "", "orphan_tests": out})
        print(json.dumps(out))
        return 0
    if a.cmd == "timer-units":
        print("\n".join(f"# {n}\n{t}" for n, t in timer_units().items()), end="")
        return 0
    if a.cmd == "timer-state":
        print(json.dumps(timer_state()))
        return 0
    if a.cmd in ("install-timer", "uninstall-timer"):
        msg = install_timer() if a.cmd == "install-timer" else uninstall_timer()
        print(msg)
        return 1 if "failed" in msg else 0
    try:
        os.nice(10)
    except OSError:
        pass
    if __name__ == "__main__" and a.cmd in ("run", "ended", "tick"):  # a program that loaded this file stays what it is
        own_scope(a.event, sys.argv[1:])
    if a.cmd in ("run", "tick"):
        try:
            heal_timer(getattr(a, "event", "") or a.cmd)
        except Exception as e:  # noqa: BLE001 - a timer that can't be read never stops the cleanup
            log({"event": getattr(a, "event", "") or a.cmd, "repo": "", "timer": {"skipped": type(e).__name__}})
    if a.cmd == "run":
        run_once(a.repo, a.exclude, a.event, a.sid, a.pr)
        return 0
    if a.cmd == "ended":
        os.nice(10)
        log({"event": "Pressure", "repo": "", "over": a.event, "ended_sessions": sweep_ended()})
        return 0
    if a.cmd == "arrived":
        print("arrived" if "/" not in a.terminal and arrived(a.terminal, sys.stdin.read(), a.since) else "not shown")
        return 0
    if a.cmd == "relay-lost":
        print(json.dumps(relay_lost(time.time())))
        return 0
    if a.cmd == "tick":
        tick(a.event)
        return 0
    if a.cmd == "fleet":
        print(json.dumps(fleet(a.event, others=a.others, no_timer=a.no_timer), indent=2))
        return 0
    fh, _ = lock(os.path.realpath(a.repo))
    if fh is None:
        return 0  # another sweep of this repo is running
    report = sweep(a.repo, a.exclude, a.dry_run)
    report["sims"] = sim_lifecycle("", "", a.dry_run)
    if a.dry_run:
        print(json.dumps(report, indent=2))
    else:
        log(report)
    fh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
