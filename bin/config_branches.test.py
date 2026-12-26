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

HOOK = HERE.parent / "hooks" / "config-branch-gate.py"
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


def hook(config, event, session, state, **extra):
    if event == "Stop":
        extra.setdefault("last_assistant_message", ARCHIVE)
    payload = dict(hook_event_name=event, session_id=session, cwd=str(config), **extra)
    env = dict(os.environ, AGENT_HOME=str(config), AGENT_CONFIG_STATE=str(state), HOME=str(config.parent / "home"))
    env.pop("AGENT_DELEGATED_WORKER", None)
    r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True,
                       capture_output=True, env=env)
    return r.stdout.strip()


def test_claim_from_worktree_add_and_stop_gate():
    with tempfile.TemporaryDirectory() as tmp:
        config, state = make_repo(tmp), Path(tmp) / "state"
        draft(config, "alpha")
        cmd = "git -C ~/.agents worktree add ~/x/wt -b config-update/alpha origin/main"
        hook(config, "PostToolUse", "s1", state, tool_name="Bash", tool_input={"command": cmd})
        check(cb.load(config, "config-update/alpha").get("session") == "s1", "claim: worktree add did not claim the branch")
        check(hook(config, "Stop", "s1", state, last_assistant_message="Built the importer.") == "",
              "gate: a task turn was blocked for a branch committed under LAND_AFTER_MIN ago")
        out = hook(config, "UserPromptSubmit", "s1", state)
        check('"additionalContext"' in out and "config-update/alpha" in out, f"gate: owner was not blocked: {out!r}")
        check(hook(config, "Stop", "s2", state) == "", "gate: another session was blocked")
        try:
            cb.block(config, "config-update/alpha", "s1", "later")
            check(False, "block: a blocker with no next action was accepted")
        except ValueError:
            pass
        cb.block(config, "config-update/alpha", "s1", "suite queued behind load; rerun when idle")
        check(hook(config, "Stop", "s1", state) == "", "gate: a recorded blocker did not release the owner")
        cb.claim(config, "config-update/alpha", "s1")
        cb.supersede(config, "config-update/alpha", "landed abc1234 replaces this draft")
        check(hook(config, "Stop", "s1", state) == "", "gate: a supersede record did not release the owner")


def test_guidance_is_deduplicated_and_releases_on_landing():
    with tempfile.TemporaryDirectory() as tmp:
        config, state = make_repo(tmp), Path(tmp) / "state"
        draft(config, "beta")
        cb.claim(config, "config-update/beta", "s1")
        check(hook(config, "Stop", "s1", state) == "", "Stop must never refuse branch bookkeeping")
        blocks = [bool(hook(config, "UserPromptSubmit", "s1", state)) for _ in range(5)]
        check(blocks == [True, False, False, False, False], f"bounded: expected one quiet digest, got {blocks}")
        git(config, "push", "-q", "origin", "config-update/beta:main")
        git(config, "fetch", "-q", "origin")
        check(hook(config, "Stop", "s1", state) == "", "landed: a landed branch still blocked its owner")


def test_delegated_worker_is_never_blocked():
    with tempfile.TemporaryDirectory() as tmp:
        config, state = make_repo(tmp), Path(tmp) / "state"
        draft(config, "gamma")
        cb.claim(config, "config-update/gamma", "s1")
        payload = json.dumps({"hook_event_name": "Stop", "session_id": "s1", "last_assistant_message": ARCHIVE})
        env = dict(os.environ, AGENT_HOME=str(config), AGENT_CONFIG_STATE=str(state), AGENT_DELEGATED_WORKER="1")
        r = subprocess.run([sys.executable, str(HOOK)], input=payload, text=True, capture_output=True, env=env)
        check(r.stdout.strip() == "", f"worker: a delegated worker was blocked: {r.stdout!r}")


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
    blocks the owner's next task turn with the land command; a fresh, dirty, live, blocked or other-owner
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
        out = hook(config, "UserPromptSubmit", "s1", state, last_assistant_message="Built the importer.")
        check('"additionalContext"' in out and "config-update/done" in out and os.path.realpath(done) in out
              and "config-land-check" in out,
              f"turn boundary: the owner's finished branch was not flagged with its land command: {out!r}")
        git(config, "push", "-q", "origin", "config-update/done:main")
        git(config, "fetch", "-q", "origin")
        check(hook(config, "Stop", "s1", state, last_assistant_message="Built the importer.") == "",
              "turn boundary: a landed branch still blocked the owner's turn")
        cli = subprocess.run([sys.executable, str(HERE / "config_branches.py"), "--root", str(config),
                              "landable", "--minutes", "20"], capture_output=True, text=True)
        check("config-update/theirs" in cli.stdout and "config-update/fresh" not in cli.stdout,
              f"cli: landable list wrong: {cli.stdout!r}")


def test_a_refused_landing_reaches_its_owner_at_the_next_turn():
    """2026-12-12: the marshal refused a branch (contract criteria red) and its owner heard nothing for 95 min,
    because landable() skips blocked branches. A marshal refusal blocks the owner's next turn once, with the
    note; the owner's own blocker does not; re-enqueueing clears it."""
    with tempfile.TemporaryDirectory() as tmp:
        config, state = make_repo(tmp), Path(tmp) / "state"
        draft(config, "refused", minutes_ago=30)
        draft(config, "parked", minutes_ago=30)
        for b in ("refused", "parked"):
            cb.claim(config, f"config-update/{b}", "s1")
        cb.block(config, "config-update/parked", "s1", "waiting on main suite fix first")
        cb.block(config, "config-update/refused", "marshal", "land check exit 1: criteria failed; fix it", by="marshal")
        check(cb.failed_lands(config, "s1") == [("config-update/refused", "land check exit 1: criteria failed; fix it")],
              f"failed_lands: expected only the marshal refusal, got {cb.failed_lands(config, 's1')}")
        check(cb.failed_lands(config, "s2") == [], "failed_lands: another session's refusal leaked")
        out = hook(config, "UserPromptSubmit", "s1", state, last_assistant_message="Waiting on the queue.")
        check('"additionalContext"' in out and "config-update/refused" in out and "criteria failed" in out
              and "config-update/parked" not in out,
              f"turn boundary: the refusal was not surfaced to its owner: {out!r}")
        data = cb.load(config, "config-update/refused")
        cb.save(config, "config-update/refused", dict(data, status="queued"))
        check(cb.failed_lands(config, "s1") == [], "a re-enqueued branch still reads as refused")
        cb.block(config, "config-update/refused", "s1", "owner parked it for a main fix")
        check(cb.failed_lands(config, "s1") == [], "the owner's own blocker still reads as a marshal refusal")


def main():
    tests = [test_claim_from_worktree_add_and_stop_gate, test_guidance_is_deduplicated_and_releases_on_landing,
             test_delegated_worker_is_never_blocked, test_adoptable_after_idle_window_and_adopt_transfers,
             test_a_finished_branch_is_flagged_and_landed_at_the_next_turn_boundary,
             test_a_refused_landing_reaches_its_owner_at_the_next_turn]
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
