#!/usr/bin/env python3
"""
Keep the main checkout of every repo agents work in fast-forwarded to its remote default branch, so a
session never starts from a stale main (and worktrees cut from it never start stale either).

WHY: on 8 Dec 2026 Simon found the Herdr repo's main checkout behind origin ("herdr repo is behind
update the config to keep repos updated ie main pulled"); a server project main was 320 behind.
Nothing pulled a main checkout unless someone typed `git pull`.

PRACTICE (primary sources, checked 8 Dec 2026):
  - git-merge(1) --ff-only: "resolve the merge as a fast-forward when possible. When not possible,
    refuse to merge and exit with a non-zero status" (git-scm.com/docs/git-merge). It is git's own
    safe automatic update; we also require a clean tree because the same page discourages merging
    with uncommitted changes.
  - git-maintenance(1) prefetch writes only refs/prefetch/ "to avoid disrupting the remote-tracking
    branches" (git-scm.com/docs/git-maintenance), so it alone never makes @{u} current; a real
    `git fetch` is needed.
  - VS Code git.autofetch fetches in the background and "doesn't pull or push"
    (code.visualstudio.com/docs/sourcecontrol/repos-remotes). Background fetch is the mainstream
    default; the fast-forward on top is Simon's explicit ask, made safe by the gates below.

WHAT IT DOES
  hook      SessionStart and UserPromptSubmit. Local only, no network, bounded at ~2 s: fast-forwards
            the session repo's main checkout to the already-fetched origin/<default>, prints one line
            when it moved, and on SessionStart one line when it is behind and was skipped (and why).
            Then it starts ONE detached background `refresh` (fetch with a 60 s timeout, then the same
            fast-forward) for every due repo; a repo is due at most every REPO_FRESHNESS_INTERVAL s.
  refresh   PATH...  fetch + fast-forward each repo (used by the hook's background child).
  sync      fetch + fast-forward every discovered repo now, in the foreground, and print one line each.
  status    local only: one line per discovered repo.

  after     a repo named in ~/.config/agents/after-update.json ({"dev/look": ["python3", "scripts/update.py"]}, private to
            one computer, path under the home folder) has its own command run after each refresh that leaves it current:
            the running copy follows main. The command decides what to do and must be cheap when nothing is new. Exit 0:
            this commit is live. Exit 75 (EX_TEMPFAIL): not now, the next refresh asks again. Anything else: failed; the
            next hook says so in one line, once per commit. `installed()` answers which commit was proven live.

GATES (any failing one skips the repo and says why; nothing is ever stashed, reset or rebased):
  on the remote default branch (origin/HEAD, else main/master); no tracked changes; no merge, rebase,
  cherry-pick, revert or bisect in progress and no index.lock; no local commits missing from origin;
  `git merge --ff-only` itself accepts it (it refuses when an untracked file would be overwritten).

DISCOVERY (derived, never a stored list): main checkouts under ~/dev at depth 1-2 used in the last
REPO_FRESHNESS_DAYS days (.git/HEAD, index or FETCH_HEAD mtime), plus the main checkout behind every
linked worktree under ~/.herdr/worktrees/<repo>/<name>. ~/.agents is excluded: bin/config-land-check.py
owns its main. The same settings.json runs on every machine, so the server is covered too.

AGENT_REPO_FRESHNESS=off disables it. Fails open: any error prints nothing and exits 0.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_platform  # noqa: E402

HOOK_BUDGET_S = 1.5
FETCH_TIMEOUT_S = 60
AFTER_TIMEOUT_S = 900
NOT_NOW = 75  # sysexits EX_TEMPFAIL
INTERVAL_S = int(os.environ.get("REPO_FRESHNESS_INTERVAL", "300"))
RECENT_DAYS = int(os.environ.get("REPO_FRESHNESS_DAYS", "14"))
IN_PROGRESS = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD",
               "BISECT_LOG", "index.lock")
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=10"}


def home() -> Path:
    return Path(os.environ.get("HOME", str(Path.home())))


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(home() / ".local" / "state")
    return Path(base) / "agents" / "repo-freshness"


def git(repo: Path, *args: str, timeout: float = HOOK_BUDGET_S) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          timeout=timeout, env={**os.environ, **GIT_ENV})


def out(repo: Path, *args: str, timeout: float = HOOK_BUDGET_S) -> str:
    r = git(repo, *args, timeout=timeout)
    return r.stdout.strip() if r.returncode == 0 else ""


def main_root(path: Path) -> Path | None:
    """The main checkout (not a linked worktree) of the repo holding `path`; None for a bare repo."""
    common = out(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return None
    common_p = Path(common)
    if common_p.name != ".git":
        return None
    return common_p.parent


def default_branch(repo: Path) -> str:
    head = out(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if head.startswith("origin/"):
        return head[len("origin/"):]
    for name in ("main", "master"):
        if git(repo, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{name}").returncode == 0:
            return name
    return ""


def count(repo: Path, rng: str) -> int:
    try:
        return int(out(repo, "rev-list", "--count", rng) or 0)
    except ValueError:
        return 0


def fast_forward(repo: Path, timeout: float = HOOK_BUDGET_S, dry: bool = False) -> dict:
    """Fast-forward `repo` to origin/<default> when every gate passes. Never touches WIP."""
    res = {"repo": str(repo), "branch": "", "behind": 0, "status": "skip", "reason": ""}
    db = default_branch(repo)
    if not db:
        res["reason"] = "no origin default branch"
        return res
    res["branch"] = db
    upstream = f"refs/remotes/origin/{db}"
    local = f"refs/heads/{db}"
    has_local = git(repo, "rev-parse", "--verify", "--quiet", local).returncode == 0
    res["behind"] = count(repo, f"{local if has_local else 'HEAD'}..{upstream}")
    if res["behind"] == 0:
        res["status"] = "current"
        return res
    current = out(repo, "branch", "--show-current")
    gitdir = Path(out(repo, "rev-parse", "--absolute-git-dir") or repo / ".git")
    if current != db:
        res["reason"] = f"checkout is on {current or 'a detached HEAD'}, not {db}"
    elif any((gitdir / name).exists() for name in IN_PROGRESS):
        res["reason"] = "a git operation is in progress"
    elif git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        res["reason"] = "uncommitted changes"
    elif (ahead := count(repo, f"{upstream}..HEAD")) > 0:
        res["reason"] = f"{ahead} local commit(s) not on origin/{db}"
    elif dry:
        res["status"], res["reason"] = "due", "clean, on the default branch: the next hook fast-forwards it"
    else:
        r = git(repo, "merge", "--ff-only", "--quiet", upstream, timeout=max(timeout, 10))
        if r.returncode == 0:
            res["status"] = "updated"
        else:
            first = (r.stderr.strip().splitlines() or ["merge --ff-only refused"])[0]
            res["reason"] = f"fast-forward refused: {first[:120]}"
    return res


def line(res: dict) -> str:
    name = res["repo"].replace(str(home()), "~", 1)
    if res["status"] == "updated":
        return f"repo-freshness: {name} {res['branch']} fast-forwarded {res['behind']} commit(s) to origin/{res['branch']}"
    if res["status"] in ("skip", "due") and res["behind"]:
        return f"repo-freshness: {name} is {res['behind']} behind origin/{res['branch']}; skipped: {res['reason']}"
    if res["status"] == "skip":
        return f"repo-freshness: {name} skipped: {res['reason']}"
    return f"repo-freshness: {name} {res['branch']} is current"


def recently_used(gitdir: Path, now: float) -> bool:
    for name in ("HEAD", "index", "FETCH_HEAD"):
        try:
            if now - (gitdir / name).stat().st_mtime < RECENT_DAYS * 86400:
                return True
        except OSError:
            continue
    return False


def checkout_roots(recent_only):
    dev = home() / "dev"
    for gitdir in (*dev.glob("*/.git"), *dev.glob("*/*/.git")):
        if gitdir.is_dir() and (not recent_only or recently_used(gitdir,time.time())):
            yield gitdir.parent.resolve()
    for wt in (home() / ".herdr" / "worktrees").glob("*/*"):
        if (wt / ".git").is_file():
            root = main_root(wt)
            if root:
                yield root.resolve()


def discover() -> list[Path]:
    agents = Path(os.environ.get("AGENT_HOME", str(home() / ".agents"))).resolve()
    return sorted(set(checkout_roots(True)) - {agents})


def locate(slug):
    """Resolve the native Git maintenance registry and established checkout inventory without fetching."""
    import monitoring_only
    if not monitoring_only.SLUG_RE.fullmatch(slug):
        raise ValueError('expected a GitHub owner/repository')
    registered = git(home(),'config','--global','--null','--get-all','maintenance.repo')
    if registered.returncode not in (0,1):
        raise ValueError('Git checkout inventory unavailable')
    candidates = set(checkout_roots(False))
    for value in registered.stdout.split('\0'):
        if value and Path(value).expanduser().is_absolute():
            root = main_root(Path(value).expanduser())
            if root:
                candidates.add(root.resolve())
    hits = [root for root in candidates if (monitoring_only.repo_slug(out(root,'remote','get-url','origin')) or '').casefold()==slug.casefold()]
    if len(hits)!=1:
        raise ValueError('expected one checkout of the registered origin')
    return hits[0]


def stamp(repo: Path) -> Path:
    return state_dir() / (hashlib.sha1(str(repo).encode()).hexdigest()[:16] + ".stamp")


def claim_due(repos: list[Path]) -> list[Path]:
    """Repos not refreshed in the last INTERVAL_S; stamps them now so a parallel hook skips them."""
    due, now = [], time.time()
    state_dir().mkdir(parents=True, exist_ok=True)
    for repo in repos:
        s = stamp(repo)
        try:
            if now - s.stat().st_mtime < INTERVAL_S:
                continue
        except OSError:
            pass
        s.touch()
        due.append(repo)
    return due


def refresh_one(repo: Path) -> dict:
    try:
        f = git(repo, "fetch", "--quiet", "origin", timeout=FETCH_TIMEOUT_S)
        if f.returncode != 0:
            first = (f.stderr.strip().splitlines() or ["fetch failed"])[0]
            res = fast_forward(repo, timeout=10)
            res.setdefault("fetch", first[:120])
            return res
        return fast_forward(repo, timeout=10)
    except subprocess.TimeoutExpired:
        return {"repo": str(repo), "branch": "", "behind": 0, "status": "skip", "reason": "fetch timed out"}


def after_file() -> Path:
    return home() / ".config" / "agents" / "after-update.json"


def after_command(repo: Path) -> list[str]:
    """What this computer runs once `repo` moved; [] when nobody named it here."""
    try:
        named = json.loads(after_file().read_text())
        found = next((c for path, c in named.items() if (home() / path).resolve() == repo.resolve()), [])
    except (OSError, ValueError, AttributeError):
        return []
    return found if isinstance(found, list) and all(isinstance(word, str) for word in found) else []


def after_log() -> Path:
    return state_dir() / "after-update.jsonl"


def after_rows(repo: Path) -> list[dict]:
    try:
        rows = [json.loads(text) for text in after_log().read_text().splitlines()]
    except (OSError, ValueError):
        return []
    return [r for r in rows if r.get("repo") == str(repo.resolve())]


def run_after(repo: Path, res: dict) -> None:
    """Only on a checkout the refresh left on the remote default branch's commit: anything else is somebody's work."""
    command = after_command(repo)
    if not command or res["status"] not in ("updated", "current") or out(repo, "branch", "--show-current") != res["branch"]:
        return
    sha = out(repo, "rev-parse", "HEAD")
    if sha != out(repo, "rev-parse", f"refs/remotes/origin/{res['branch']}"):
        return
    try:
        done = subprocess.run(command, cwd=repo, capture_output=True, text=True, timeout=AFTER_TIMEOUT_S, stdin=subprocess.DEVNULL)
        code, said = done.returncode, (done.stdout.strip() or done.stderr.strip())
    except (OSError, subprocess.TimeoutExpired) as exc:
        code, said = 1, str(exc)
    row = {"repo": str(repo.resolve()), "sha": sha, "code": code, "said": (said.splitlines() or [""])[-1][:400]}
    last = (after_rows(repo) or [{}])[-1]
    if {k: last.get(k) for k in ("sha", "code")} != {"sha": sha, "code": code}:
        state_dir().mkdir(parents=True, exist_ok=True)
        with after_log().open("a") as fh:
            fh.write(json.dumps({"at": time.time(), **row}) + "\n")
        if code != NOT_NOW:
            import orchestrator_log  # the one log every observation reads: the result, never the text or the repo
            orchestrator_log._append([{"t": "repo-live", "at": time.time(), "code": code}], orchestrator_log.log_path())


def installed(repo: Path, sha: str) -> dict:
    """The first commit proven live on this computer that holds `sha`, as {"sha", "at"}; {} when none is."""
    for row in after_rows(repo):
        if row["code"] == 0 and git(repo, "merge-base", "--is-ancestor", sha, row["sha"]).returncode == 0:
            return {"sha": row["sha"], "at": row["at"]}
    return {}


def after_failures() -> list[str]:
    """One line per commit whose command failed, told once on this computer."""
    lines = []
    try:
        names = list(json.loads(after_file().read_text()))
    except (OSError, ValueError):
        return []
    for name in names:
        repo = home() / name
        last = (after_rows(repo) or [{}])[-1]
        told = stamp(repo).with_suffix(".told")
        if last.get("code") in (None, 0, NOT_NOW) or (told.exists() and told.read_text() == last["sha"]):
            continue
        told.write_text(last["sha"])
        lines.append(f"repo-freshness: {name} {last['sha'][:8]} is on main and not live here (exit {last['code']}): {last['said']}")
    return lines


def refresh(repos: list[Path]) -> list[dict]:
    if not repos:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(repos))) as pool:
        results = list(pool.map(refresh_one, repos))
    try:
        with (state_dir() / "log.jsonl").open("a") as fh:
            for r in results:
                fh.write(json.dumps({"at": int(time.time()), **r}) + "\n")
    except OSError:
        pass
    for repo, res in zip(repos, results):
        run_after(repo, res)
    return results


def spawn_refresh(repos: list[Path]) -> None:
    if not repos:
        return
    subprocess.Popen(host_platform.apart([sys.executable, str(Path(__file__).resolve()), "refresh", *map(str, repos)]),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def hook(event_arg: str) -> None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except (ValueError, OSError):
        payload = {}
    event = str(payload.get("hook_event_name") or event_arg or "SessionStart")
    cwd = Path(str(payload.get("cwd") or os.getcwd()))
    root = main_root(cwd)
    agents = Path(os.environ.get("AGENT_HOME", str(home() / ".agents"))).resolve()
    if root and root.resolve() == agents:
        root = None
    lines: list[str] = []
    if root:
        res = fast_forward(root)
        if res["status"] == "updated" or (res["status"] == "skip" and res["behind"] and event == "SessionStart"):
            lines.append(line(res))
    repos = ([root] if root else []) + ([] if event != "SessionStart" else [r for r in discover() if r != root])
    spawn_refresh(claim_due(repos))
    lines += after_failures()
    if lines:
        print("\n".join(lines))


def main(argv: list[str]) -> int:
    if argv[1:2]==["locate"] and len(argv)==3:
        try:
            print(locate(argv[2]))
            return 0
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            print(str(exc),file=sys.stderr)
            return 1
    if os.environ.get("AGENT_REPO_FRESHNESS", "on") == "off":
        return 0
    cmd = argv[1] if len(argv) > 1 else "hook"
    try:
        if cmd == "hook":
            hook(argv[2] if len(argv) > 2 else "")
        elif cmd == "refresh":
            refresh([Path(p) for p in argv[2:]])
        elif cmd == "sync":
            for res in refresh(discover()):
                print(line(res) + (f" (fetch: {res['fetch']})" if res.get("fetch") else ""))
        elif cmd == "status":
            for repo in discover():
                print(line(fast_forward(repo, dry=True)))
        else:
            print("usage: repo_freshness.py hook|refresh PATH...|sync|status", file=sys.stderr)
            return 2
    except Exception:  # noqa: BLE001 - a hook must never break a session
        return 0 if cmd in ("hook", "refresh") else 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
