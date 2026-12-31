#!/usr/bin/env python3
"""Offline tests for bin/config_land_queue.py: the single config landing marshal.

Each case builds a throwaway config repo with a bare origin and a fake land command (a script that pushes HEAD to
origin main, or exits with a set code), so no contract suite runs. Covers: enqueue marks the branch queued, so the
Stop gate and the landable list let the owner go; the marshal lands entries derived priority then FIFO, records each
landed sha and lag, and removes the merged worktree and branch; a branch another lander landed is recorded
as landed, never blocked; a head that moved after review is blocked, never
landed; a land-check failure blocks that branch and the marshal goes on to the next; exit 75 retries, then blocks;
a second marshal exits at once; `waiting` lists branches past the window with their state; `lag` reports p90; a queue
of three landings gets one coalesced post-merge after the last, and the pending cap runs one mid-queue.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
os.environ["AGENT_ORCHESTRATOR_LOG"] = tempfile.mkdtemp(prefix="land-queue-log-") + "/log.jsonl"  # never the live one
import config_branches as cb  # noqa: E402
import config_land_queue as q  # noqa: E402

FAILS = []
HASH = "a" * 64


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


def draft(config, slug, minutes_ago=0):
    git(config, "branch", f"config-update/{slug}", "origin/main")
    wt = config.parent / slug
    git(config, "worktree", "add", "-q", str(wt), f"config-update/{slug}")
    (wt / f"{slug}.txt").write_text(slug)
    git(wt, "add", "-A")
    when = f"{int(time.time() - minutes_ago * 60)} +0000"
    env = dict(os.environ, GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
    subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", f"fix({slug}): draft"], env=env, check=True)
    return wt


def fake_lander(tmp, codes=None):
    """A land command: exits with codes[<branch dir name>] when set, else merges origin/main and pushes HEAD."""
    script = Path(tmp) / "fake_land.py"
    script.write_text(
        "import json, subprocess, sys\n"
        "root, reviewed = sys.argv[1], sys.argv[2]\n"
        f"codes = json.loads({json.dumps(json.dumps(codes or {}))})\n"
        "name = root.rstrip('/').split('/')[-1]\n"
        "if name in codes: print('fake failure for', name); sys.exit(codes[name])\n"
        "g = lambda *a: subprocess.run(['git', '-C', root, *a], check=True, capture_output=True)\n"
        "g('fetch', '-q', 'origin'); g('merge', '-q', '--no-edit', 'origin/main'); g('push', '-q', 'origin', 'HEAD:main')\n"
        "print('landed')\n")
    return f"{sys.executable} {script}"


def pending_lander(tmp):
    """A land command that lands like fake_lander and records the landing as pending a post-merge, as
    config-land-check.py does under the marshal (AGENT_LAND_BY_MARSHAL=1, checked here)."""
    script = Path(tmp) / "pending_land.py"
    script.write_text(
        "import importlib.util, os, subprocess, sys\n"
        "root = sys.argv[1]\n"
        "assert os.environ.get('AGENT_LAND_BY_MARSHAL') == '1', 'the marshal did not mark its land check'\n"
        f"spec = importlib.util.spec_from_file_location('lc', {str(HERE / 'config-land-check.py')!r})\n"
        "lc = importlib.util.module_from_spec(spec); spec.loader.exec_module(lc)\n"
        "g = lambda *a: subprocess.run(['git', '-C', root, *a], check=True, capture_output=True, text=True).stdout.strip()\n"
        "g('fetch', '-q', 'origin'); before = g('rev-parse', 'origin/main')\n"
        "g('merge', '-q', '--no-edit', 'origin/main'); g('push', '-q', 'origin', 'HEAD:main')\n"
        "lc.record_pending(root, g('rev-parse', 'HEAD'), before, root.rstrip('/').split('/')[-1])\n")
    return f"{sys.executable} {script}"


def fake_post_merge(tmp):
    """A post-merge command that logs how many landings it covered and the landings already landed, then clears them."""
    script = Path(tmp) / "fake_post_merge.py"
    log = Path(tmp) / "post_merge_calls"
    script.write_text(
        "import importlib.util, json, sys\n"
        "repo = sys.argv[1]\n"
        f"spec = importlib.util.spec_from_file_location('lc', {str(HERE / 'config-land-check.py')!r})\n"
        "lc = importlib.util.module_from_spec(spec); spec.loader.exec_module(lc)\n"
        "batch = lc.read_pending(repo)\n"
        f"open({str(log)!r}, 'a').write(json.dumps([b['branch'] for b in batch]) + '\\n')\n"
        "lc.clear_pending(repo, [b['sha'] for b in batch])\n")
    return f"{sys.executable} {script}", log


def run_case(fn):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = str(Path(tmp).resolve())
        os.environ["AGENT_MARSHAL_FOREGROUND"] = "0"
        os.environ["AGENT_MARSHAL_RETRY_AFTER_S"] = "0"
        q.LANDINGS_AT_ONCE = 1  # the fake landers take no landing lock, and an order shows only one by one; a case on several sets its own
        try:
            fn(tmp)
        except Exception as error:  # noqa: BLE001 - one failing case must not hide the rest
            FAILS.append(f"{fn.__name__}: {type(error).__name__}: {error}")


def test_detached_marshal_uses_the_canonical_node_runtime(tmp):
    if sys.platform != "darwin":
        return  # node-runtime.zsh is the Mac's existing shell wiring
    workspace = Path(tmp) / "workspace with spaces"
    workspace.mkdir()
    config = make_repo(workspace)
    runtime = config / "bin" / "node-runtime.zsh"
    runtime.parent.mkdir()
    shutil.copyfile(HERE / "node-runtime.zsh", runtime)
    current = Path(tmp) / "nvm" / "versions" / "node" / "v24.99.0" / "bin"
    old = Path(tmp) / "old-bin"
    for folder in (current, old):
        folder.mkdir(parents=True)
        for name in ("node", "npm", "npx"):
            path = folder / name
            path.touch()
            path.chmod(0o700)
    result = Path(tmp) / "selected-node"
    probe = Path(tmp) / "probe.py"
    probe.write_text("from pathlib import Path\nimport shutil\n"
                     f"Path({str(result)!r}).write_text(shutil.which('node') or '')\n")
    with patch.dict(os.environ, HOME=tmp, NVM_DIR=str(Path(tmp) / "nvm"),
                    PATH=str(old) + os.pathsep + os.defpath), \
         patch.object(q, "marshal_pid", return_value=0), \
         patch.object(q, "live_script", return_value=probe), \
         patch.object(q, "live_root", return_value=config):
        pid = q.start_marshal(config)
        os.waitpid(pid, 0)
    check(result.exists() and result.read_text() == str(current / "node"),
          "detached marshal inherited legacy Node instead of the canonical Node 24 runtime")


def test_enqueue_hands_off_and_marshal_lands_oldest_first(tmp):
    config = make_repo(tmp)
    newer = draft(config, "newer", minutes_ago=20)
    older = draft(config, "older", minutes_ago=90)
    cb.claim(config, "config-update/newer", "s1")
    os.environ["AGENT_MARSHAL_LAND_CMD"] = fake_lander(tmp)
    os.environ["AGENT_MARSHAL_FOREGROUND"] = "0"
    # enqueue without starting a detached marshal: hold the marshal lock so start_marshal sees one running
    lock = os.open(q.common(config) / q.MARSHAL_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    import fcntl
    fcntl.flock(lock, fcntl.LOCK_EX)
    q.enqueue(newer, HASH, "s1")
    check(cb.load(config, "config-update/newer").get("queued_by") == "s1", "the queue submitter survives a later refusal")
    q.enqueue(older, HASH, "s2")
    check(cb.load(config, "config-update/newer").get("status") == "queued", "enqueue did not mark the branch queued")
    check(not [r for r in cb.landable(config, live=lambda p: False, minutes=0) if r[0] == "config-update/newer"],
          "a queued branch is still listed as landable for an agent to land")
    check([e["branch"] for e in q.entries(config)] == ["config-update/newer", "config-update/older"],
          "equal priorities are not FIFO by enqueue time")
    check(q.marshal(config) == 0 and q.entries(config), "a second marshal did not exit at once while one holds the lock")
    os.close(lock)
    q.marshal(config)
    hist = q.history(config)
    check([h["branch"] for h in hist] == ["config-update/newer", "config-update/older"],
          f"landing order or history wrong: {hist}")
    check(all(h["result"] == "landed" and len(h["sha"]) == 40 for h in hist), "a landing has no recorded sha")
    git(config, "fetch", "-q", "origin")
    check(cb.unlanded(config) == [], "origin/main does not contain both landed branches")
    check(not older.exists() and not newer.exists(), "the marshal did not remove the merged worktrees")
    check(not git(config, "branch", "--list", "config-update/*"), "the marshal did not delete the merged branches")
    stats = q.lag(config)
    check(stats["landed"] == 2 and stats["p90_min"] >= 80, f"lag stats wrong: {stats}")


def test_moved_head_failure_and_retry_block_but_queue_continues(tmp):
    config = make_repo(tmp)
    moved = draft(config, "moved", minutes_ago=50)
    broken = draft(config, "broken", minutes_ago=40)
    flaky = draft(config, "flaky", minutes_ago=30)
    good = draft(config, "good", minutes_ago=20)
    os.environ["AGENT_MARSHAL_LAND_CMD"] = fake_lander(tmp, {"broken": 1, "flaky": 75})
    import fcntl
    lock = os.open(q.common(config) / q.MARSHAL_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    for wt in (moved, broken, flaky, good):
        q.enqueue(wt, HASH, "s1")
    os.close(lock)
    (moved / "later.txt").write_text("after review")
    git(moved, "add", "-A")
    git(moved, "commit", "-q", "-m", "fix(moved): later")
    q.marshal(config)
    results = {h["branch"].split("/")[-1]: h["result"] for h in q.history(config)}
    check(results.get("good") == "landed", f"the queue stopped at a failure instead of landing the next: {results}")
    for slug in ("moved", "broken", "flaky"):
        check(results.get(slug) == "blocked", f"{slug} was not blocked: {results}")
        check(cb.load(config, f"config-update/{slug}").get("status") == "blocked", f"{slug} has no blocker record")
    check(q.entries(config) == [], "the queue is not empty after the marshal exits")
    rows = {b.split("/")[-1]: s for b, _, s in q.waiting(config, minutes=10)}
    check(set(rows) == {"broken", "flaky"} and all(s.startswith("blocked") for s in rows.values()),
          f"waiting does not list exactly the blocked branches past the window (moved has a fresh commit): {rows}")


def test_branch_landed_by_another_lander_is_recorded_not_blocked(tmp):
    config = make_repo(tmp)
    wt = draft(config, "elsewhere", minutes_ago=30)
    os.environ["AGENT_MARSHAL_LAND_CMD"] = fake_lander(tmp, {"elsewhere": 1})
    import fcntl
    lock = os.open(q.common(config) / q.MARSHAL_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    q.enqueue(wt, HASH, "s1")
    os.close(lock)
    git(wt, "push", "-q", "origin", "HEAD:main")  # a direct lander got there first
    q.marshal(config)
    hist = q.history(config)
    check(len(hist) == 1 and hist[0]["result"] == "landed" and hist[0]["how"] == "landed by another lander",
          f"a branch another lander landed was not recorded as landed: {hist}")
    check(cb.load(config, "config-update/elsewhere").get("status") != "blocked", "a landed branch got a blocker")


def test_the_nightly_check_decides_who_enters_the_queue(tmp):
    """A refused run never gets an entry, and an entry nobody checked never lands."""
    config = make_repo(tmp)
    wt = draft(config, "night")
    os.environ["AGENT_MARSHAL_LAND_CMD"] = fake_lander(tmp)
    import fcntl
    lock = os.open(q.common(config) / q.MARSHAL_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    with patch.object(q.nightly_landing, "gate", return_value=("nightly", ["hooks/x.py: refuses less"])):
        try:
            q.enqueue(wt, HASH, "s1")
            check(False, "a refused nightly run entered the queue")
        except ValueError as error:
            check("refuses less" in str(error) and "nightly" in str(error), f"the refusal hides its reason: {error}")
    check(not q.entries(config), "a refused run left an entry behind")
    q.enqueue(wt, HASH, "s1")
    entry = q.entries(config)[0]
    check(entry.get("started_by"), f"the entry does not say how its run was started: {entry}")
    q.write_json(q.entry_path(config, entry["branch"]), {k: v for k, v in entry.items() if k != "started_by"})
    os.close(lock)
    q.marshal(config)
    last = q.history(config)[-1]
    check(last["result"] == "blocked" and "how the run that queued it was started" in last["reason"], f"an unchecked entry landed: {last}")


def test_the_hourly_check_can_ask_what_waits(tmp):
    """The command, not its function: 27 Dec 2026 a name used twice in main() broke it, and the check read "unknown"."""
    config = make_repo(tmp)
    draft(config, "old-one", minutes_ago=90)
    for more in (["--json"], []):
        done = subprocess.run([sys.executable, str(Path(q.__file__)), "--root", str(config), "waiting", *more], capture_output=True, text=True)
        check(done.returncode == 0 and "config-update/old-one" in done.stdout, f"waiting {more}: {done.stdout} {done.stderr[-300:]}")


def test_enqueue_refuses_bad_input(tmp):
    config = make_repo(tmp)
    wt = draft(config, "dirty")
    (wt / "a.txt").write_text("changed\n")
    for root, reviewed, what in ((wt, HASH, "a dirty worktree"), (config, HASH, "the main branch"),
                                 (wt, "short", "a hash that is not a sha256")):
        try:
            q.enqueue(root, reviewed)
            FAILS.append(f"enqueue accepted {what}")
        except ValueError:
            pass


def test_enqueue_takes_plain_words_and_leaves_the_checks_to_the_landing(tmp):
    """No line of a commit text and no run before the queue is needed; only a branch that waits for the human brings its pass."""
    import shutil
    config = make_repo(tmp)
    bare, held = draft(config, "bare"), draft(config, "by-hand-held")
    for wt in (bare, held):
        (wt / "bin").mkdir(exist_ok=True)
        shutil.copy(HERE / "config-land-check.py", wt / "bin" / "config-land-check.py")
    import fcntl
    lock = os.open(q.common(config) / q.MARSHAL_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        with patch.object(q.nightly_landing, "gate", return_value=("attended", [])):
            q.enqueue(held, HASH, "s1")
        FAILS.append("enqueue took a looser guard whose checks never ran")
    except ValueError as e:
        check("no recorded pass" in str(e) and "--check" in str(e), f"the refusal does not name the command to run: {e}")
    log = Path(os.environ["AGENT_ORCHESTRATOR_LOG"])
    seen = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    check([(r["t"], r["missing"]) for r in seen] == [("land-receipts", 0)], f"a try to queue left no count: {seen}")
    try:
        q.enqueue(bare, HASH, "s1")
    except ValueError as e:
        FAILS.append(f"enqueue refused a small fix: {e}")
    finally:
        os.close(lock)


def test_a_guard_that_waits_for_the_human_keeps_its_pass(tmp):
    """The yes may come days after the check: the pass on the same tree still counts, on another tree or another branch it does not."""
    import importlib.util
    config = make_repo(tmp)
    for name, days, counts in (("by-hand-one", 3, True), ("by-hand-old", 15, False), ("plain", 3, False)):
        wt = draft(config, name)
        (wt / "bin").mkdir(exist_ok=True)
        script = wt / "bin/config-land-check.py"
        script.write_text((HERE / "config-land-check.py").read_text() + "\n\ndef receipt_problems(*a, **k):\n    return []\n\n\ndef scope_of(*a):\n    return [],\n")
        spec = importlib.util.spec_from_file_location("lc_age", script)
        lc = importlib.util.module_from_spec(spec)
        with patch.object(sys, "argv", ["x"]):
            spec.loader.exec_module(lc)
        path = Path(lc.common_dir(str(wt)), lc.AFFECTED_PASS)
        for tree, holds in (("0" * 40, False), (lc.tree_of(str(wt)), counts)):
            path.write_text(json.dumps({"passes": [{"tree": tree, "key": lc._pass_key([]), "epoch": time.time() - days * 86400}]}))
            for other in range(60 if holds else 0):  # the passes of other branches never push it out
                lc.record_affected_pass(str(wt), f"{other:040d}", [])
            check((q.unchecked(wt) == "") == (holds or name == "plain"), f"{name}, {days} days old, its own tree {tree != '0' * 40}: {q.unchecked(wt)!r}")
        check(any(r[0].endswith(name) for r in q.waiting(config, minutes=0)) == (name == "plain"), f"{name}: agents are told to land it: {q.waiting(config, minutes=0)}")
        path.unlink()


def _queue_three(tmp):
    config = make_repo(tmp)
    trees = [draft(config, slug, minutes_ago=m) for slug, m in (("first", 30), ("second", 20), ("third", 10))]
    os.environ["AGENT_MARSHAL_LAND_CMD"] = pending_lander(tmp)
    cmd, log = fake_post_merge(tmp)
    os.environ["AGENT_MARSHAL_POST_MERGE_CMD"] = cmd
    import fcntl
    lock = os.open(q.common(config) / q.MARSHAL_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    for wt in trees:
        q.enqueue(wt, HASH, "s1")
    os.close(lock)
    return config, log


def test_a_queue_of_three_runs_one_post_merge_after_the_last(tmp):
    config, log = _queue_three(tmp)
    try:
        q.marshal(config)
    finally:
        os.environ.pop("AGENT_MARSHAL_POST_MERGE_CMD", None)
    hist = q.history(config)
    check([h["result"] for h in hist] == ["landed"] * 3, f"coalesce: the three entries did not all land: {hist}")
    runs = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    check(runs == [["first", "second", "third"]],
          f"coalesce: expected one post-merge covering all three after the last landing, got {runs}")
    check(q.landcheck().read_pending(config) == [], "coalesce: landings still pending after the marshal exits")


def _marshal_case(tmp):
    config = make_repo(tmp)
    os.environ["AGENT_MARSHAL_LAND_CMD"] = pending_lander(tmp)
    cmd, log = fake_post_merge(tmp)
    return config, log, patch.dict(os.environ, AGENT_MARSHAL_POST_MERGE_CMD=cmd, AGENT_MARSHAL_POLL_S="0.05")


def _runs(log):
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


def test_a_landing_that_was_not_judged_is_judged_again(tmp):
    """A full run that ran out of time, blamed nobody or could not undo exits 75 and leaves its landings pending."""
    config, log, env = _marshal_case(tmp)
    with env:
        real, once = os.environ["AGENT_MARSHAL_POST_MERGE_CMD"], Path(tmp) / "once.sh"
        once.write_text('[ -e "$0.ran" ] && exec "$@"; touch "$0.ran"; exit 75\n')
        os.environ["AGENT_MARSHAL_POST_MERGE_CMD"] = f"/bin/sh {once} {real}"
        with patch.object(q, "start_marshal", return_value=0):
            q.enqueue(draft(config, "one", 5), HASH, "s1")
        q.marshal(config)
        check(_runs(log) == [["one"]] and q.landcheck().read_pending(config) == [], f"the landing was given up: {_runs(log)}")
        os.environ["AGENT_MARSHAL_POST_MERGE_CMD"] = "/bin/sh -c 'exit 75'"
        with patch.object(q, "start_marshal", return_value=0):
            q.enqueue(draft(config, "two", 5), HASH, "s1")
        q.marshal(config)
        check([p["branch"] for p in q.landcheck().read_pending(config)] == ["two"], "a landing nobody could judge left the list")


def test_a_landing_does_not_wait_for_the_full_run_before_it(tmp):
    config, log, env = _marshal_case(tmp)
    slow = Path(tmp) / "slow.sh"
    slow.write_text('while [ ! -e "$0.go" ]; do sleep 0.05; done; exec "$@"\n')
    with env, patch.object(q, "FULL_RUN_WAIT_S", 0):
        os.environ["AGENT_MARSHAL_POST_MERGE_CMD"] = f"/bin/sh {slow} {os.environ['AGENT_MARSHAL_POST_MERGE_CMD']}"
        trees = [draft(config, slug, m) for slug, m in (("one", 50), ("two", 40))]
        with patch.object(q, "start_marshal", return_value=0):
            for wt in trees:
                q.enqueue(wt, HASH, "s1")
        import threading
        runner = threading.Thread(target=q.marshal, args=(config,))
        runner.start()
        for _ in range(1200):
            if len(q.history(config)) == 2:
                break
            time.sleep(0.05)
        check(len(q.history(config)) == 2 and _runs(log) == [], f"the second landing waited: {q.history(config)} {_runs(log)}")
        Path(f"{slow}.go").touch()
        runner.join(60)
        check(not runner.is_alive() and sorted(sum(_runs(log), [])) == ["one", "two"], f"a landing stayed without its full run: {_runs(log)}")


def test_a_landing_leaves_its_minutes_and_tokens(tmp):
    config = make_repo(tmp)
    wt = draft(config, "costed")
    folder = Path(tmp) / "projects/p/s/subagents"
    folder.mkdir(parents=True)
    def row(ident, written, text=""):
        return json.dumps({"message": {"id": ident, "content": text, "usage": {"output_tokens": written, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 100}}})
    (folder / "agent-a.jsonl").write_text("\n".join((row("before", 900), row("m1", 1, str(wt)), row("m1", 5), row("m2", 7, str(wt)), row("after", 900))))
    (folder / "agent-b.jsonl").write_text(row("other", 900))
    (folder / "agent-c.jsonl").write_text(row("next", 900, f"{wt}-2"))
    start = q.branch_start(wt, "config-update/costed")
    check(0 <= time.time() - start < 120 and q.branch_start(wt, "config-update/none") is None, f"when the branch was made: {start}")
    got = q.tokens([{"folder": str(wt), "started_at": start}, {"sha": "an older row"}], Path(tmp) / "projects")
    check(got == {str(wt): {"helpers": 1, "steps": 2, "written": 12, "new": 20, "again": 200}}, f"the cost is wrong: {got}")


def test_the_four_landing_numbers(tmp):
    config = make_repo(tmp)
    now = time.time()
    for row in ({"result": "landed", "landed_at": now, "lag_min": 4}, {"result": "landed", "landed_at": now, "lag_min": 31},
                {"result": "blocked", "at": now, "reason": "land check exit 1: the affected contract criteria failed"},
                {"result": "blocked", "at": now, "reason": "receipts missing"}, {"result": "landed", "landed_at": now - 2 * 86400, "lag_min": 99}):
        q.append_history(config, dict(row, branch="b", sha="a" * 40))
    stamp = q.datetime.fromtimestamp(now).astimezone().isoformat()
    (q.common(config) / "agent-config-postmerge.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
        {"sha": "a", "result": "pass", "range": ["a"], "at": stamp}, {"sha": "b", "result": "fail", "range": ["b", "c"], "at": stamp},
        {"sha": "c", "result": "pass", "range": ["c"], "reused": True, "at": stamp})))
    got = q.numbers(config)
    check((got["landed"], got["tries"], got["wait_p50_min"], got["wait_p90_min"], got["quick_check_breaks"], got["full_run_breaks"],
           got["full_runs_per_landing"]) == (2, 4, 4.0, 31.0, 1, 1, 1.0), f"the numbers are wrong: {got}")


def test_landings_are_checked_side_by_side(tmp):
    """Three are under way at once, never four. A red one goes back with the names of what failed, a slow one holds nobody up, and a new
    script takes over only when none runs. Each fake check waits for the others, so one after the other would end red."""
    config = make_repo(tmp)
    seen, script = Path(tmp) / "seen", Path(tmp) / "side.py"
    seen.mkdir()
    (config / "bin").mkdir()
    live = config / "bin" / "config_land_queue.py"
    live.write_text("# v1\n")
    git(config, "add", "-A")
    git(config, "commit", "-q", "-m", "chore: script")
    git(config, "push", "-q", "origin", "main")
    script.write_text(
        "import fcntl, pathlib, subprocess, sys, time\n"
        f"root, seen, live = pathlib.Path(sys.argv[1]), pathlib.Path({str(seen)!r}), pathlib.Path({str(live)!r})\n"
        "def until(*names):\n"
        "    end = time.monotonic() + 30\n"
        "    while not all((seen / n).exists() for n in names):\n"
        "        if time.monotonic() > end: sys.exit('never saw ' + ' '.join(names))\n"
        "        time.sleep(0.02)\n"
        "running = len(list(seen.glob('*.on'))) - len(list(seen.glob('*.off')))\n"
        "(seen / (root.name + '.on')).write_text(str(running + 1))\n"
        "try:\n"
        "    if root.name != 'fourth': until('red.on', 'slow.on', 'quick.on')\n"
        "    if root.name == 'red':\n"
        "        until('quick.off'); time.sleep(0.5); print('config-land-check: FAIL: the affected contract criteria failed: some-criterion'); sys.exit(1)\n"
        "    if root.name == 'slow': until('fourth.off')\n"
        "    with open(seen / 'lock', 'w') as lock:\n"
        "        fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "        for a in (['fetch', '-q', 'origin'], ['merge', '-q', '--no-edit', 'origin/main'], ['push', '-q', 'origin', 'HEAD:main']):\n"
        "            subprocess.run(['git', '-C', str(root), *a], check=True, capture_output=True)\n"
        "    if root.name == 'fourth': live.write_text('# v2\\n')\n"
        "finally:\n"
        "    (seen / (root.name + '.off')).touch()\n")
    with patch.object(q, "start_marshal", return_value=0):
        for minutes, slug in enumerate(("fourth", "quick", "slow", "red"), 1):
            q.enqueue(draft(config, slug, minutes), HASH, "s1")
        for path in q.qdir(config).glob("*.json"):  # the order they came in: red, slow, quick, fourth
            entry = json.loads(path.read_text())
            q.write_json(path, dict(entry, enqueued_at=entry["finished_at"]))

    class Reloaded(Exception):
        pass

    done = []

    def reload(*_):
        done.append(sorted(h["branch"].split("/")[1] for h in q.history(config)))
        raise Reloaded

    with patch.dict(os.environ, AGENT_MARSHAL_LAND_CMD=f"{sys.executable} {script}"), patch.object(q, "LANDINGS_AT_ONCE", 3), \
            patch.object(q, "NOTICE_S", 0.1), patch.object(q.os, "execv", reload):
        try:
            q.marshal(config)
        except Reloaded:
            pass
    rows = {h["branch"].split("/")[1]: h for h in q.history(config)}
    at_once = {p.stem: int(p.read_text()) for p in seen.glob("*.on")}
    check({n: r["result"] for n, r in rows.items()} == dict(red="blocked", quick="landed", fourth="landed", slow="landed"),
          f"side by side: {rows}")
    check("some-criterion" in rows.get("red", {}).get("reason", ""), f"side by side: the red one does not name what failed: {rows.get('red')}")
    check(max(at_once.values()) == 3, f"side by side: running at the start of each: {at_once}")
    check(done == [["fourth", "quick", "red", "slow"]], f"side by side: the new script took over while a landing ran: {done}")


def test_a_landing_that_raises_fails_alone(tmp):
    config, real = make_repo(tmp), q._land_one
    with patch.object(q, "start_marshal", return_value=0):
        for minutes, slug in ((2, "raises"), (1, "fine")):
            q.enqueue(draft(config, slug, minutes), HASH, "s1")

    def land(repo, entry):
        if entry["branch"].endswith("raises"):
            raise OSError("disk full")
        time.sleep(0.5)  # it is still under way when the other one raises
        return real(repo, entry)
    with patch.dict(os.environ, AGENT_MARSHAL_LAND_CMD=fake_lander(tmp)), patch.object(q, "LANDINGS_AT_ONCE", 2), patch.object(q, "_land_one", land):
        q.marshal(config)
    rows = {h["branch"].split("/")[1]: h for h in q.history(config)}
    check(rows.get("fine", {}).get("result") == "landed" and rows.get("raises", {}).get("result") == "blocked"
          and "disk full" in rows["raises"]["reason"], f"raised: {rows}")
    check(q.entries(config) == [] and cb.load(config, "config-update/raises").get("status") == "blocked", "raised: its owner is not told")


def test_a_landing_that_joined_main_and_was_put_back_lands_the_next_time(tmp):
    config, once = make_repo(tmp), Path(tmp) / "once.sh"
    with patch.object(q, "start_marshal", return_value=0):
        q.enqueue(draft(config, "one", 1), HASH, "s1")
    git(config, "commit", "-q", "--allow-empty", "-m", "chore: main moved")
    git(config, "push", "-q", "origin", "main")
    once.write_text('[ -e "$0.ran" ] && exec "$@"; touch "$0.ran"; git -C "$3" fetch -q origin && '
                    'git -C "$3" merge -q --no-edit origin/main; exit 75\n')
    with patch.dict(os.environ, AGENT_MARSHAL_LAND_CMD=f"/bin/sh {once} {fake_lander(tmp)}"):
        q.marshal(config)
    check([h["result"] for h in q.history(config)] == ["landed"], f"put back: {q.history(config)}")


def test_later_p1_lands_before_earlier_p3(tmp):
    config = make_repo(tmp)
    plain = draft(config, "plain", minutes_ago=30)
    fix = draft(config, "pipefix", minutes_ago=5)
    (fix / "bin").mkdir()
    (fix / "bin" / "config-land-check.py").write_text("# pipeline change\n")
    git(fix, "add", "-A")
    git(fix, "commit", "-q", "-m", "fix(land): pipeline\n\nEvidence: Direct correction " + time.strftime("%Y-%m-%d") + " this session: landing queue blocked.\n\nKPI: speed +")  # enqueue checks the body against it
    lock = os.open(q.common(config) / q.MARSHAL_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    import fcntl
    fcntl.flock(lock, fcntl.LOCK_EX)  # enqueue only: start_marshal sees one running
    try:
        q.enqueue(plain, HASH, "s1")
        q.enqueue(fix, HASH, "s2")
    finally:
        os.close(lock)
    entries = q.entries(config)
    check([e['priority'] for e in entries] == [1, 3], 'priorities were not derived from correction evidence')
    check([e['branch'] for e in entries] == ['config-update/pipefix', 'config-update/plain'],
          'later P1 did not precede earlier P3')
    # Legacy FIFO entries gain priority on read; no manual re-enqueue or P1 argument is needed.
    entry = q.entry_path(config, 'config-update/pipefix')
    data = json.loads(entry.read_text())
    for key in ('priority', 'priority_reason', 'priority_head'):
        data.pop(key)
    q.write_json(entry, data)
    check(q.entries(config)[0]['priority'] == 1, 'legacy entries were not classified')
    sparse = q.qdir(config)/'legacy-sparse.json'
    q.write_json(sparse,dict(branch='config-update/legacy',head='c'*40,enqueued_at=0))
    check(any(e['branch']=='config-update/legacy' and e['priority']==3 for e in q.entries(config)),
          'sparse legacy queue metadata disappeared instead of remaining visible at P3')
    sparse.unlink()
    os.environ['AGENT_MARSHAL_LAND_CMD'] = fake_lander(tmp)
    q.marshal(config)
    check([e['branch'] for e in q.history(config)] == ['config-update/pipefix', 'config-update/plain'],
          'the marshal did not actually land later P1 before earlier P3')


def test_priority_needs_current_correction_evidence(tmp):
    config = make_repo(tmp)
    wt = draft(config, 'standing')
    (wt/'rules').mkdir()
    (wt/'rules'/'behavior.md').write_text('Standing preference')
    git(wt, 'add', '-A')
    git(wt, 'commit', '-q', '-m', 'docs(rules): record preference')
    check(q.derive_priority(wt)['priority'] == 2, 'standing instruction did not get P2')
    (wt/'more.txt').write_text('x')
    git(wt, 'add', '-A')
    git(wt, 'commit', '-q', '-m', 'fix(rules): old incident\n\nEvidence: Direct correction 2020-01-01: prompt hook errors.')
    check(q.derive_priority(wt)['priority'] == 2, 'an old incident alone got live P1')
    (wt/'next.txt').write_text('x')
    git(wt, 'add', '-A')
    git(wt, 'commit', '-q', '-m', 'fix(rules): urgent P1 prompt hook errors ' + time.strftime('%Y-%m-%d'))
    check(q.derive_priority(wt)['priority'] == 2, 'priority words outside Evidence promoted a branch')


def test_the_marshal_reloads_when_a_landing_changes_its_script(tmp):
    config = make_repo(tmp)
    (config / "bin").mkdir()
    (config / "bin" / "config_land_queue.py").write_text("# v1\n")
    git(config, "add", "-A")
    git(config, "commit", "-q", "-m", "chore: script")
    git(config, "push", "-q", "origin", "main")
    wt = draft(config, "newcode")
    script = Path(tmp) / "land_and_change.py"
    script.write_text(
        "import pathlib, subprocess, sys\n"
        "root = sys.argv[1]\n"
        f"pathlib.Path({str(config / 'bin' / 'config_land_queue.py')!r}).write_text('# v2\\n')\n"
        "g = lambda *a: subprocess.run(['git', '-C', root, *a], check=True, capture_output=True)\n"
        "g('fetch', '-q', 'origin'); g('merge', '-q', '--no-edit', 'origin/main'); g('push', '-q', 'origin', 'HEAD:main')\n")
    os.environ["AGENT_MARSHAL_LAND_CMD"] = f"{sys.executable} {script}"
    calls = []

    class Reloaded(Exception):
        pass

    def fake_exec(exe, argv):
        calls.append(argv)
        raise Reloaded()

    real, q.os.execv = q.os.execv, fake_exec
    lock = os.open(q.common(config) / q.MARSHAL_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    import fcntl
    fcntl.flock(lock, fcntl.LOCK_EX)
    q.enqueue(wt, HASH, by="s")
    os.close(lock)
    try:
        q.marshal(config)
    except Reloaded:
        pass
    finally:
        q.os.execv = real
        os.environ.pop("AGENT_MARSHAL_LAND_CMD", None)
    check(len(calls) == 1 and calls[0][1] == str(config / "bin" / "config_land_queue.py"),
          f"reload: the marshal did not re-exec the changed script after the landing: {calls}")
    check(q.marshal_pid(config) == 0, "reload: the marshal lock was still held across the re-exec")


def test_withdrawal_removes_only_the_queued_attempt_and_preserves_work(tmp):
    config = make_repo(tmp)
    wt = draft(config, "withdrawn")
    with patch.object(q, "start_marshal", return_value=0):
        q.enqueue(wt, HASH, "s1")
    entry = q.entries(config)[0]
    q.withdraw(config, entry["branch"], "hold this repair for the combined batch")
    check(q.entries(config) == [], "withdrawn branch remained runnable in the queue")
    check(wt.exists() and git(config, "branch", "--list", entry["branch"]), "withdrawal deleted durable work")
    check(cb.load(config, entry["branch"])["status"] == "blocked", "withdrawal lost the branch owner/next action")
    check(q.history(config)[-1]["result"] == "withdrawn", "withdrawal has no outcome receipt")
    with patch.object(q, "land_cmd", side_effect=AssertionError("withdrawn snapshot started a lander")):
        q.land_one(config, entry)
    check(q.entries(config) == [], "a stale marshal snapshot recreated a withdrawn entry")
    code, message = q.wait(config, entry["branch"], timeout=0)
    check(code == 2 and "withdrawn" in message, "wait did not report the actual withdrawn attempt")


def test_withdrawal_refuses_its_own_active_attempt_even_when_attempts_is_zero(tmp):
    config = make_repo(tmp)
    wt = draft(config, "active")
    with patch.object(q, "start_marshal", return_value=0):
        q.enqueue(wt, HASH, "s1")
    entry = q.entries(config)[0]
    check(entry["attempts"] == 0, "control is not the reported attempts=0 case")
    with q.entry_lock(config, entry["branch"]):
        try:
            q.withdraw(config, entry["branch"], "hold until its attempt completes")
            check(False, "withdrawal claimed to cancel an in-flight attempt")
        except ValueError as error:
            check("active queue operation" in str(error), "active refusal hides its meaning")
    check(q.entry_path(config, entry["branch"]).is_file(), "active refusal removed the queued attempt")
    check(not q.history(config), "active refusal fabricated a withdrawal receipt")


def test_withdrawal_during_another_branchs_marshal_is_allowed(tmp):
    import fcntl
    config = make_repo(tmp)
    one, other = draft(config, "withdraw-me"), draft(config, "other")
    with patch.object(q, "start_marshal", return_value=0):
        q.enqueue(one, HASH, "s1")
        q.enqueue(other, HASH, "s2")
    branches = {e["root"]: e["branch"] for e in q.entries(config)}
    fd = os.open(q.common(config) / q.MARSHAL_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with q.entry_lock(config, branches[str(other)]):
            q.withdraw(config, branches[str(one)], "another branch may keep landing")
        check([e["branch"] for e in q.entries(config)] == [branches[str(other)]],
              "withdrawal changed the other branch or kept its own entry")
    finally:
        os.close(fd)


def test_the_marshal_outlives_an_enqueue_of_the_branch_it_picks_up(tmp):
    import threading
    config = make_repo(tmp)
    os.environ["AGENT_MARSHAL_LAND_CMD"] = fake_lander(tmp)
    with patch.object(q, "start_marshal", return_value=0):
        q.enqueue(draft(config, "busy", 5), HASH, "s1")
    held, done = threading.Event(), []
    def other():
        with q.entry_lock(config, "config-update/busy"):
            held.set()
            time.sleep(0.5)
            done.append(len(q.history(config)))
    thread = threading.Thread(target=other)
    thread.start()
    held.wait(5)
    check(q.marshal(config) == 0, "the marshal ended on a short lock of another operation")
    thread.join()
    check(done == [0] and q.history(config)[-1]["result"] == "landed", f"it did not wait its turn: {done} {q.history(config)}")


def test_a_superseded_queue_snapshot_never_starts_the_old_lander(tmp):
    config = make_repo(tmp)
    wt = draft(config, "newattempt")
    with patch.object(q, "start_marshal", return_value=0):
        q.enqueue(wt, HASH, "s1")
    entry = q.entries(config)[0]
    q.write_json(q.entry_path(config, entry["branch"]), dict(entry, enqueued_at=entry["enqueued_at"] + 1))
    with patch.object(q, "land_cmd", side_effect=AssertionError("stale attempt started the lander")):
        q.land_one(config, entry)
    check(q.entries(config)[0]["enqueued_at"] != entry["enqueued_at"], "old snapshot changed the replacement attempt")


def test_wait_reports_this_attempt_only(tmp):
    """`wait` answers for the attempt it saw queued: an older blocked row of the same branch never answers
    (the hand-written status loops of 2026-12-12 matched any row for the branch name)."""
    saved = (q.entries, q.history, q.marshal_pid)
    state = {"queued": [{"branch": "config-update/x", "enqueued_at": 200.0}],
             "history": [{"branch": "config-update/x", "result": "blocked", "enqueued_at": 100.0, "reason": "old"}],
             "marshal": 4242}
    ticks = []

    def sleep(_):  # the entry leaves the queue one interval before its history row is written
        ticks.append(1)
        if state["queued"]:
            state["queued"] = []
        elif len(ticks) == 2:
            state["history"].append({"branch": "config-update/x", "result": "landed", "enqueued_at": 200.0,
                                     "sha": "abc123def4567"})

    try:
        q.entries = lambda root: state["queued"]
        q.history = lambda root: state["history"]
        q.marshal_pid = lambda root: state["marshal"]
        code, msg = q.wait(tmp, "config-update/x", timeout=60, interval=0, sleep=sleep)
        check(code == 0 and "abc123def456" in msg and ticks == [1, 1],
              f"wait: this attempt landed (the older blocked row must not answer in between), got {code} {msg}")
        state["history"].append({"branch": "config-update/y", "result": "blocked", "enqueued_at": 5.0,
                                 "reason": "secret scan", "log": "/l"})
        code, msg = q.wait(tmp, "config-update/y", timeout=60, interval=0, sleep=sleep)
        check(code == 2 and "secret scan" in msg, f"wait: a branch already refused reports it, got {code} {msg}")
        code, _ = q.wait(tmp, "config-update/none", timeout=60, interval=0, sleep=sleep)
        check(code == 3, f"wait: a branch never queued exits 3, got {code}")
        state.update(queued=[{"branch": "config-update/z", "enqueued_at": 9.0}], marshal=0)
        code, msg = q.wait(tmp, "config-update/z", timeout=60, interval=0, sleep=sleep)
        check(code == 4 and "kick" in msg, f"wait: queued with no marshal names kick, got {code} {msg}")
        state.update(queued=[{"branch": "config-update/z", "enqueued_at": 9.0}], marshal=1)
        clock = iter([0.0, 0.0, 61.0])
        code, _ = q.wait(tmp, "config-update/z", timeout=60, interval=0, sleep=lambda _: None,
                         clock=lambda: next(clock))
        check(code == 124, f"wait: still queued past the timeout exits 124, got {code}")
    finally:
        q.entries, q.history, q.marshal_pid = saved
    check(q.main(["--root", tmp, "wait", "--branch", "config-update/none", "--timeout", "1"]) == 3,
          "wait: the CLI returns wait's exit code")


def test_documented_enqueue_places_global_root_before_command(tmp):
    import contextlib
    import io
    config=make_repo(tmp)
    with patch.object(q,'enqueue',return_value=('config-update/fixture',1,1,0)) as enqueue, \
            contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
        check(q.main(['--root',str(config),'enqueue','--reviewed',HASH])==0,'documented enqueue rejected the global root order')
        enqueue.assert_called_once()
        enqueue.reset_mock()
        try:
            q.main(['enqueue','--root',str(config),'--reviewed',HASH])
            check(False,'the old invalid enqueue syntax no longer reproduces its parser failure')
        except SystemExit as exc:
            check(exc.code==2,'old root-after-enqueue control did not fail parsing')
        enqueue.assert_not_called()
    root=HERE.parent
    text=(root/'skills/sk/skills/agent-config-sync/SKILL.md').read_text()
    check('config_land_queue.py --root' in text,'the sync skill no longer names the enqueue command')
    for path in ('skills/sk/skills/agent-config-sync/SKILL.md','hooks/config-status.sh'):  # the start note may name none at all
        check('config_land_queue.py enqueue --root' not in (root/path).read_text(),
              path+' still teaches an enqueue syntax that argparse rejects')


def test_remote_draft_adoption(tmp):
    import config_home
    config = make_repo(tmp)
    remote = Path(tmp) / "remote"
    git(tmp, "clone", "-q", str(config / ".git"), str(remote))
    git(remote, "remote", "set-url", "origin", git(config, "remote", "get-url", "origin"))
    for k, v in (("user.name", "t"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false")):
        git(remote, "config", k, v)
    wt = draft(remote, "remote-draft")
    head = git(wt, "rev-parse", "HEAD")
    git(remote, "remote", "set-url", "--push", "origin", "no_push")
    def transport(argv, **kw):
        return subprocess.run(argv[argv.index("--") + 1:], **kw)
    target = Path(tmp) / "adopted"
    with patch.object(config_home, "is_home", return_value=(False, "worker")):
        try:
            q.adopt(config, "worker", str(wt), "config-update/remote-draft", target, transport=transport)
            check(False, "non-home adoption allowed")
        except ValueError:
            pass
    with patch.object(config_home, "is_home", return_value=(True, "home")):
        result = q.adopt(config, "worker", str(wt), "config-update/remote-draft", target, transport=transport)
        check(result["head"] == head and git(target, "rev-parse", "HEAD") == head, "draft head changed")
        check(git(config, "rev-parse", "main") != head, "adoption landed unreviewed source")
        check(git(remote, "remote", "get-url", "--push", "origin") == "no_push", "remote push widened")
        try:
            q.adopt(config, "worker", str(wt), "config-update/remote-draft", target, transport=transport)
            check(False, "existing branch replaced")
        except ValueError:
            pass
    (wt / "dirty.txt").write_text("uncommitted")
    response = subprocess.run([sys.executable, "-c", q.REMOTE_DRAFT, str(wt), "config-update/remote-draft", git(config, "remote", "get-url", "origin")], capture_output=True, text=True)
    check(response.returncode != 0, "uncommitted source bundled")


def test_bad_remote_draft_is_not_adopted(tmp):
    import config_home
    import base64
    config = make_repo(tmp)
    target = Path(tmp) / "adopted"
    branch = "config-update/rejected"
    for payload in ({"origin": "https://example.invalid/other/repo", "head": "a"*40, "bundle": ""},
                    {"origin": git(config, "remote", "get-url", "origin"), "head": "a"*40, "bundle": base64.b64encode(b"invalid").decode()}):
        def transport(argv, **kw):
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")
        with patch.object(config_home, "is_home", return_value=(True, "home")):
            try:
                q.adopt(config, "worker", "/source", branch, target, transport=transport)
                check(False, "invalid source accepted")
            except ValueError:
                pass
        check(not target.exists() and not q.git(config, "show-ref", "--verify", "refs/heads/"+branch), "rejected adoption wrote a branch")


def main():
    for case in (test_remote_draft_adoption, test_bad_remote_draft_is_not_adopted,
                 test_enqueue_hands_off_and_marshal_lands_oldest_first,
                 test_moved_head_failure_and_retry_block_but_queue_continues,
                 test_branch_landed_by_another_lander_is_recorded_not_blocked, test_enqueue_refuses_bad_input,
                 test_the_hourly_check_can_ask_what_waits, test_the_nightly_check_decides_who_enters_the_queue,
                 test_a_queue_of_three_runs_one_post_merge_after_the_last,
                 test_landings_are_checked_side_by_side, test_a_landing_that_raises_fails_alone, test_a_landing_that_joined_main_and_was_put_back_lands_the_next_time, test_later_p1_lands_before_earlier_p3, test_priority_needs_current_correction_evidence, test_the_marshal_reloads_when_a_landing_changes_its_script,
                 test_detached_marshal_uses_the_canonical_node_runtime,
                 test_enqueue_takes_plain_words_and_leaves_the_checks_to_the_landing, test_a_landing_leaves_its_minutes_and_tokens, test_a_guard_that_waits_for_the_human_keeps_its_pass, test_wait_reports_this_attempt_only,
                 test_documented_enqueue_places_global_root_before_command,
                 test_a_landing_that_was_not_judged_is_judged_again, test_a_landing_does_not_wait_for_the_full_run_before_it, test_the_four_landing_numbers,
                 test_withdrawal_removes_only_the_queued_attempt_and_preserves_work,
                 test_withdrawal_refuses_its_own_active_attempt_even_when_attempts_is_zero,
                 test_withdrawal_during_another_branchs_marshal_is_allowed,
                 test_the_marshal_outlives_an_enqueue_of_the_branch_it_picks_up,
                 test_a_superseded_queue_snapshot_never_starts_the_old_lander):
        run_case(case)
    for f in FAILS:
        print("FAIL", f)
    print("ok" if not FAILS else f"{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
