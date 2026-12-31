#!/usr/bin/env python3
"""Offline branch tracking and deduplicated next-prompt landing guidance tests."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import config_branches as cb  # noqa: E402

FAILS = []


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


def git(cwd, *args, env=None):
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env)
    if r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


def make_repo(tmp):
    origin, config = Path(tmp) / "origin.git", Path(tmp) / "config"
    config.mkdir()
    git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
    git(config, "init", "-q", "-b", "main")
    for k, v in (("user.email", "t@example.invalid"), ("user.name", "t"), ("commit.gpgsign", "false")):
        git(config, "config", k, v)
    (config / "a.txt").write_text("seed\n")
    git(config, "add", "-A")
    git(config, "commit", "-q", "-m", "chore: seed")
    git(config, "remote", "add", "origin", str(origin))
    git(config, "push", "-q", "origin", "main")
    git(config, "fetch", "-q", "origin")
    return config


def draft(config, slug, days_ago=0, minutes_ago=0):
    git(config, "branch", f"config-update/{slug}", "origin/main")
    wt = config.parent / slug
    git(config, "worktree", "add", "-q", str(wt), f"config-update/{slug}")
    (wt / f"{slug}.txt").write_text(slug)
    git(wt, "add", "-A")
    when = f"{int(time.time() - days_ago * 86400 - minutes_ago * 60)} +0000"
    env = dict(os.environ, GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
    subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", f"fix({slug}): draft"], env=env, check=True)
    return wt


ARCHIVE = "Done.\n\nYou can archive this session: everything here is done."










def test_adoptable_after_idle_window_and_adopt_transfers():
    with tempfile.TemporaryDirectory() as tmp:
        config = make_repo(tmp)
        draft(config, "old", days_ago=2)
        draft(config, "fresh", days_ago=0)
        draft(config, "gone", days_ago=3)
        cb.claim(config, "config-update/old", "dead", now=time.time() - 2 * 86400)
        cb.supersede(config, "config-update/gone", "landed abc1234 replaces this draft")
        names = [r[0] for r in cb.adoptable(config)]
        check(names == ["config-update/old"], f"adoptable: expected only the idle owned branch, got {names}")
        cb.heartbeat(config, "dead")
        check([r[0] for r in cb.adoptable(config)] == [], "adoptable: a fresh heartbeat did not keep the claim")
        cb.claim(config, "config-update/old", "heir", how="adopted")
        check(cb.load(config, "config-update/old")["session"] == "heir", "adopt: ownership did not transfer")
        cli = subprocess.run([sys.executable, str(HERE / "config_branches.py"), "--root", str(config),
                              "adoptable", "--hours", "0"], capture_output=True, text=True)
        check("config-update/fresh" in cli.stdout and "config-update/gone" not in cli.stdout,
              f"cli: adoptable list wrong: {cli.stdout!r}")


def test_a_finished_branch_is_flagged_and_landed_at_the_next_turn_boundary():
    """Continuous delivery (Simon, 2026-12-10: finished repairs waited hours for the session's end). A branch
    whose last commit is over LAND_AFTER_MIN old, in a clean worktree, with no lander or process working in it,
    appears in the landing inventory; a fresh, dirty, live, blocked or other-owner
    branch does not; once it lands, the turn ends."""
    with tempfile.TemporaryDirectory() as tmp:
        config, state = make_repo(tmp), Path(tmp) / "state"
        done = draft(config, "done", minutes_ago=15)
        draft(config, "fresh", minutes_ago=2)
        dirty = draft(config, "dirty", minutes_ago=30)
        (dirty / "a.txt").write_text("edit in progress\n")
        draft(config, "parked", minutes_ago=40)
        draft(config, "theirs", minutes_ago=50)
        for b in ("done", "fresh", "dirty", "parked"):
            cb.claim(config, f"config-update/{b}", "s1")
        cb.block(config, "config-update/parked", "s1", "suite red on main; fix main first")
        cb.claim(config, "config-update/theirs", "s2")
        for listed in (lambda: cb.landable(config, minutes=0, live=lambda path: False), lambda: cb.adoptable(config, hours=0)):
            before = [r[0] for r in listed()]
            git(config, "branch", cb.BY_HAND + "x", "config-update/done")
            check([r[0] for r in listed()] == before, "a branch that waits for the human is offered to agents")
            git(config, "branch", "-D", cb.BY_HAND + "x")
        names = [r[0] for r in cb.landable(config, "s1", live=lambda path: False)]
        check(names == ["config-update/done"], f"landable: expected only the finished owned branch, got {names}")
        check(cb.landable(config, "s1", live=lambda path: os.path.realpath(path) == os.path.realpath(done)) == [],
              "landable: a branch with a lander running was flagged again")
        cb.claim(config, "config-update/theirs", "s2", now=time.time() - 3600)
        names = [r[0] for r in cb.landable(config, "s1", live=lambda path: False)]
        check(names == ["config-update/theirs", "config-update/done"],
              f"landable: another owner idle past the window is not flagged oldest first: {names}")
        cli = subprocess.run([sys.executable, str(HERE / "config_branches.py"), "--root", str(config),
                              "landable", "--minutes", "20"], capture_output=True, text=True)
        check("config-update/theirs" in cli.stdout and "config-update/fresh" not in cli.stdout,
              f"cli: landable list wrong: {cli.stdout!r}")





def test_existing_stop_hook_keeps_the_owner_alive_silently():
    import contextlib
    import io
    from unittest.mock import patch
    import obligations
    with tempfile.TemporaryDirectory() as tmp:
        config=make_repo(tmp)
        draft(config,"still-owned",days_ago=2)
        cb.claim(config,"config-update/still-owned","s1",now=time.time()-2*86400)
        check(bool(cb.adoptable(config)),"stale heartbeat fixture was not adoptable")
        out=io.StringIO()
        with patch.dict(os.environ,dict(AGENT_HOME=str(config),AGENT_ROLE="",AGENT_DELEGATED_WORKER="",XDG_STATE_HOME=tmp)), contextlib.redirect_stdout(out):
            answer=obligations.hook(dict(hook_event_name="Stop",session_id="s1",cwd=tmp))
        check(answer=="" and out.getvalue()=="","ownership heartbeat emitted Stop text")
        check(cb.adoptable(config)==[],"the existing Stop program did not keep the live owner")

def test_many_branches_ask_git_once_where_the_records_are():
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as tmp:
        config = make_repo(tmp)
        for n in range(6):
            git(config, "branch", f"config-update/b{n}", git(config, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", f"b{n}"))
        cb.claim(config, "config-update/b3", "s1", now=1)
        cb.block(config, "config-update/b4", "s1", "red", by="marshal")
        asked, real = [], cb.git
        cb.records_dir.cache_clear()
        with patch.object(cb, "git", side_effect=lambda root, *args: asked.append(args[0]) or real(root, *args)):
            cb.heartbeat(config, "s1", now=5)
            failed = cb.failed_lands(config, "s1")
        check(asked == ["for-each-ref", "rev-parse", "for-each-ref"], f"git was asked {asked}")
        check((cb.load(config, "config-update/b3")["heartbeat"], cb.load(config, "config-update/b0")) == (5, {}), "the heartbeat went to the wrong branch")
        check(failed == [("config-update/b4", "red")], f"failed landings: {failed}")
        late = Path(tmp) / "late"
        late.mkdir()
        check(cb.load(late, "config-update/x") == {}, "a folder without git has no record")
        git(late, "init", "-q")
        cb.claim(late, "config-update/x", "s2")
        check(cb.load(late, "config-update/x").get("session") == "s2", "git's missing answer was kept")


def main():
    tests = [test_many_branches_ask_git_once_where_the_records_are, test_existing_stop_hook_keeps_the_owner_alive_silently, test_adoptable_after_idle_window_and_adopt_transfers,
             test_a_finished_branch_is_flagged_and_landed_at_the_next_turn_boundary]
    for t in tests:
        try:
            t()
        except Exception as e:
            FAILS.append(f"{t.__name__} crashed: {e!r}")
    if FAILS:
        print("\n".join(f"FAIL: {f}" for f in FAILS))
        return 1
    print(f"config-branches: {len(tests)} cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
