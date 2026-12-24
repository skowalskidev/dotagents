#!/usr/bin/env python3
"""Pins bin/repo_freshness.py: a clean main checkout on its default branch is fast-forwarded at session
start and before work, every other state is skipped with one line naming why, uncommitted work is never
touched, and the hook never blocks on the network.

The first case replays 8 Dec 2026: the Herdr repo's main checkout sat behind origin/main with a clean
tree and nothing pulled it ("herdr repo is behind update the config to keep repos updated ie main pulled")."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parent / "repo_freshness.py"
FAILURES: list[str] = []


def check(ok: bool, msg: str) -> None:
    if not ok:
        FAILURES.append(msg)
        print("FAIL:", msg)


def env_for(home: Path, **extra: str) -> dict:
    e = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    e.update(HOME=str(home), XDG_STATE_HOME=str(home / ".state"), AGENT_HOME=str(home / ".agents"),
             GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
             GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com", REPO_FRESHNESS_INTERVAL="0",
             AGENT_ORCHESTRATOR_LOG=str(home / "events.jsonl"))
    e.pop("AGENT_REPO_FRESHNESS", None)
    e.update(extra)
    return e


def sh(env: dict, *args: str, cwd: Path | None = None) -> str:
    r = subprocess.run(list(args), cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"{args}: {r.stderr}")
    return r.stdout.strip()


def setup(home: Path, name: str, branch: str = "main") -> tuple[Path, Path, dict]:
    env = env_for(home)
    origin = home / "remotes" / f"{name}.git"
    sh(env, "git", "init", "-q", "--bare", "-b", branch, str(origin))
    work = home / "dev" / name
    sh(env, "git", "clone", "-q", str(origin), str(work))
    sh(env, "git", "-C", str(work), "checkout", "-q", "-b", branch)
    (work / "a.txt").write_text("one\n")
    sh(env, "git", "-C", str(work), "add", "a.txt")
    sh(env, "git", "-C", str(work), "commit", "-q", "-m", "init")
    sh(env, "git", "-C", str(work), "push", "-q", "-u", "origin", branch)
    sh(env, "git", "-C", str(work), "remote", "set-head", "origin", branch)
    return origin, work, env


def push_commits(home: Path, origin: Path, n: int, env: dict, branch: str = "main") -> None:
    other = home / "pushers" / origin.stem
    if not other.exists():
        sh(env, "git", "clone", "-q", "-b", branch, str(origin), str(other))
    for i in range(n):
        (other / f"p{i}-{time.time_ns()}.txt").write_text("x\n")
        sh(env, "git", "-C", str(other), "add", "-A")
        sh(env, "git", "-C", str(other), "commit", "-q", "-m", f"remote {i}")
    sh(env, "git", "-C", str(other), "push", "-q", "origin", branch)


def behind(work: Path, env: dict, branch: str = "main") -> int:
    return int(sh(env, "git", "-C", str(work), "rev-list", "--count", f"{branch}..origin/{branch}"))


def hook(cwd: Path, env: dict, event: str = "SessionStart") -> tuple[str, float]:
    log = Path(env["XDG_STATE_HOME"]) / "agents" / "repo-freshness" / "log.jsonl"
    size = lambda: log.stat().st_size if log.exists() else 0  # noqa: E731
    before = size()
    t0 = time.monotonic()
    r = subprocess.run([sys.executable, str(ENGINE), "hook"], input=json.dumps({"cwd": str(cwd), "hook_event_name": event}),
                       capture_output=True, text=True, env=env, timeout=30)
    took = time.monotonic() - t0
    check(r.returncode == 0, f"hook exits 0 (got {r.returncode}: {r.stderr[-300:]})")
    # Its background refresh logs when it ends. Left running, it fetches and fast-forwards into the next case.
    check(wait_for(lambda: size() > before), "the hook's background refresh finished")
    return r.stdout, took


def wait_for(pred, seconds: float = 20) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.2)
    return pred()


def test_a_named_repo_is_brought_live_after_each_move(home: Path) -> None:
    """24 Dec 2026: a merged look stayed uninstalled for hours, because nothing on the computer ran its installer."""
    origin, work, env = setup(home, "look")
    other = setup(home, "other")[1]
    command = work / "live.sh"
    command.write_text('echo "ran $(git rev-parse --short HEAD)" >> "$HOME/calls"; echo "said $(cat "$HOME/exit")"; exit "$(cat "$HOME/exit")"\n')
    sh(env, "git", "-C", str(work), "add", "live.sh")
    sh(env, "git", "-C", str(work), "commit", "-q", "-m", "command")
    sh(env, "git", "-C", str(work), "push", "-q")
    calls = lambda: (home / "calls").read_text().splitlines() if (home / "calls").exists() else []
    refresh = lambda: sh(env, sys.executable, str(ENGINE), "refresh", str(work), str(other))
    ask = lambda sha: json.loads(sh(env, sys.executable, "-c", "import sys,json;from pathlib import Path;sys.path.insert(0,sys.argv[1]);"
                                    "import repo_freshness as r;print(json.dumps(r.installed(Path(sys.argv[2]),sys.argv[3])))",
                                    str(ENGINE.parent), str(work), sha))
    head = lambda: sh(env, "git", "-C", str(work), "rev-parse", "HEAD")
    prompt = lambda: subprocess.run([sys.executable, str(ENGINE), "hook"], env=env, capture_output=True, text=True, timeout=30,
                                    input=json.dumps({"cwd": str(home), "hook_event_name": "UserPromptSubmit"})).stdout
    (home / "exit").write_text("0")
    refresh()
    check(calls() == [], "without the private file nothing runs")
    (home / ".config/agents").mkdir(parents=True)
    (home / ".config/agents/after-update.json").write_text(json.dumps({"dev/look": ["bash", "live.sh"]}))
    first = head()
    (home / "exit").write_text("75")
    refresh()
    check(len(calls()) == 1 and ask(first) == {}, "not now is no install")
    rows = (home / ".state/agents/repo-freshness/after-update.jsonl").read_text()
    check([json.loads(row)["code"] for row in rows.splitlines()] == [75], f"the first result is kept, of the named repo alone: {rows}")
    check("not live" not in prompt(), "not now is no failure")
    (home / "exit").write_text("0")
    refresh()
    seen = [json.loads(text) for text in (home / "events.jsonl").read_text().splitlines()]
    check([(row["t"], row["code"]) for row in seen] == [("repo-live", 0)], f"one result row, none for not now: {seen}")
    check(ask(first).get("sha") == first, f"proven live: {ask(first)}")
    push_commits(home, origin, 1, env)
    refresh()
    check(behind(work, env) == 0 and ask(head()).get("sha") == head() != first, "a newer main is brought live by itself")
    check(ask(first).get("sha") == first, "an older commit keeps its first proof")
    push_commits(home, origin, 1, env)
    (home / "exit").write_text("1")
    refresh()
    said = prompt()
    check("dev/look" in said and "not live here (exit 1): said 1" in said, f"a failure is told: {said!r}")
    check("not live" not in prompt(), "and told once")
    check(ask(head()) == {}, "a failure proves nothing")
    (home / "exit").write_text("0")
    before = len(calls())
    sh(env, "git", "-C", str(work), "commit", "-q", "--allow-empty", "-m", "local only")
    refresh()
    check(len(calls()) == before, "a commit that is not on the remote is never installed")
    sh(env, "git", "-C", str(work), "checkout", "-q", "-b", "wip")
    refresh()
    check(len(calls()) == before, "somebody's branch is never installed")


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        (home / ".agents").mkdir()

        # 1. The Herdr incident: clean main, behind origin. SessionStart fetches in the background and
        #    fast-forwards; the next hook (or the background child) leaves it at 0 behind.
        origin, work, env = setup(home, "herdr")
        push_commits(home, origin, 3, env)
        sh(env, "git", "-C", str(work), "fetch", "-q")
        check(behind(work, env) == 3, "precondition: main is 3 behind")
        out, took = hook(work, env)
        check("fast-forwarded 3 commit(s)" in out, f"clean main is fast-forwarded with one line (got {out!r})")
        check(behind(work, env) == 0, "clean main ends 0 behind")
        check(took < 2.0, f"hook returns within 2 s (took {took:.2f})")

        # 1b. Not fetched yet: the hook's background refresh fetches and fast-forwards on its own.
        push_commits(home, origin, 2, env)
        out, _ = hook(work, env)
        check(wait_for(lambda: sh(env, "git", "-C", str(work), "rev-parse", "HEAD")
                       == sh(env, "git", "-C", str(origin), "rev-parse", "main")),
              "background refresh fetches and fast-forwards main without a prompt")

        # 2. Uncommitted work: skipped with a reason; the edit and the stash list are untouched.
        push_commits(home, origin, 1, env)
        sh(env, "git", "-C", str(work), "fetch", "-q")
        (work / "a.txt").write_text("my wip\n")
        out, _ = hook(work, env, )
        check("1 behind origin/main; skipped: uncommitted changes" in out, f"dirty main: one skip line (got {out!r})")
        check((work / "a.txt").read_text() == "my wip\n", "uncommitted edit preserved")
        check(sh(env, "git", "-C", str(work), "stash", "list") == "", "nothing stashed")
        out, _ = hook(work, env, "UserPromptSubmit")
        check(out == "", f"UserPromptSubmit stays silent on a skip (got {out!r})")
        sh(env, "git", "-C", str(work), "checkout", "-q", "--", "a.txt")

        # 3. Feature branch checked out: skipped, branch untouched.
        sh(env, "git", "-C", str(work), "checkout", "-q", "-b", "feature")
        head = sh(env, "git", "-C", str(work), "rev-parse", "HEAD")
        out, _ = hook(work, env)
        check("skipped: checkout is on feature, not main" in out, f"feature branch: skip line (got {out!r})")
        check(sh(env, "git", "-C", str(work), "rev-parse", "HEAD") == head, "feature branch HEAD unchanged")
        sh(env, "git", "-C", str(work), "checkout", "-q", "main")

        # 4. Local commits not on origin (diverged): skipped, the local commit survives.
        (work / "local.txt").write_text("l\n")
        sh(env, "git", "-C", str(work), "add", "local.txt")
        sh(env, "git", "-C", str(work), "commit", "-q", "-m", "local")
        local = sh(env, "git", "-C", str(work), "rev-parse", "HEAD")
        out, _ = hook(work, env)
        check("skipped: 1 local commit(s) not on origin/main" in out, f"diverged: skip line (got {out!r})")
        check(sh(env, "git", "-C", str(work), "rev-parse", "HEAD") == local, "local commit kept")

        # 5. A session inside a Herdr worktree fast-forwards that repo's main checkout; a non-main
        #    default branch (origin/HEAD -> dev) is honoured; discovery finds both and skips ~/.agents.
        o2, w2, _ = setup(home, "app", branch="dev")
        wt = home / ".herdr" / "worktrees" / "app" / "space"
        sh(env, "git", "-C", str(w2), "worktree", "add", "-q", "-b", "space", str(wt))
        push_commits(home, o2, 4, env, branch="dev")
        sh(env, "git", "-C", str(w2), "fetch", "-q")
        out, _ = hook(wt, env)
        check("dev fast-forwarded 4 commit(s)" in out, f"worktree session updates its main checkout (got {out!r})")
        listed = subprocess.run([sys.executable, str(ENGINE), "status"], env=env, capture_output=True, text=True).stdout
        check("~/dev/app" in listed and "~/dev/herdr" in listed, f"discovery lists both repos (got {listed!r})")
        check(".agents" not in listed, "discovery leaves ~/.agents to config-land-check")

        # 6. Unreachable remote: the hook still returns inside the 2 s budget (fetch is backgrounded).
        sh(env, "git", "-C", str(w2), "remote", "set-url", "origin", str(home / "missing-remote.git"))
        logs = home / ".state/agents/repo-freshness/log.jsonl"
        _, took = hook(w2, env)
        check(took < 2.0, f"hook does not wait on the network (took {took:.2f})")

        # 7. Kill switch.
        r = subprocess.run([sys.executable, str(ENGINE), "hook"], input=json.dumps({"cwd": str(work)}),
                           env={**env, "AGENT_REPO_FRESHNESS": "off"}, capture_output=True, text=True)
        check(r.stdout == "" and r.returncode == 0, "AGENT_REPO_FRESHNESS=off is silent")

        # The hook returns before the final background Git operations. Its completion record
        # follows both fixture refreshes, so temporary repositories are safe to remove.
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            events = [json.loads(line) for line in logs.read_text().splitlines()] if logs.exists() else []
            if any(e.get('repo') == str(w2.resolve()) and e.get('fetch') for e in events):
                break
            time.sleep(.05)
        else:
            check(False, "unreachable fixture remote produced no background completion")

    with tempfile.TemporaryDirectory() as tmp:
        test_a_named_repo_is_brought_live_after_each_move(Path(tmp).resolve())

    print("FAIL" if FAILURES else "ok: repo_freshness")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
