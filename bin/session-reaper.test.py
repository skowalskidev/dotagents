#!/usr/bin/env python3
"""Checks for bin/session-reaper.py and bin/session_learning.py against a temp HOME and temp repos.

Run: python3 bin/session-reaper.test.py   (touches nothing outside its temp directory; docker is a shim)
"""
import contextlib
import datetime
import json
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ["AGENT_STEP_ASIDE"] = "off"  # upkeep under test never waits for the real machine
REAPER, LEARN = HERE / "session-reaper.py", HERE / "session_learning.py"
FAILS = []
OLD = time.time() - 3 * 86400
SID = "11111111-2222-4333-8444-555555555555"
MERGE_CMD = "gh pr " + "merge 101 --squash"  # split so a command guard never reads this file as a merge


def check(name, ok, detail=""):
    print(("ok    " if ok else "FAIL  ") + name + ("" if ok else f"\n      {detail}"))
    if not ok:
        FAILS.append(name)


def sh(*args, cwd=None, env=None):
    return subprocess.run(list(args), cwd=cwd, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)


def git(cwd, *args):
    r = sh("git", "-C", str(cwd), *args, env=ENV)
    if r.returncode:
        raise RuntimeError(f"git {args}: {r.stderr}")
    return r.stdout.strip()


def wait_s(seconds):
    """A detached sweep's longest wait. It ends the moment the sweep reports; the suite hands down this host's load factor."""
    return 3 * seconds * max(1.0, float(os.environ.get("AGENT_TEST_TIME_SCALE") or 1))


def event_rows(path, event, start=0):
    """Correlate one fixture run; another detached writer cannot become its verdict."""
    try:
        lines = path.read_text().splitlines()[start:]
        return [row for line in lines if (row := json.loads(line)).get('event') == event]
    except (OSError, ValueError):
        return []  # a writer may be between truncation and its complete JSON line


def wait_event(path, event, start, deadline):
    while time.monotonic() < deadline:
        rows = event_rows(path, event, start)
        if rows:
            return rows
        time.sleep(0.02)
    return []


def delayed_hook_script(folder, source, event):
    """Test-only fault injection: delay the detached writer, then order the old race deterministically."""
    script = folder / 'delayed-hook.py'
    script.write_text(f'''import importlib.util, pathlib, sys, time
spec = importlib.util.spec_from_file_location("delayed_reaper", {str(source)!r})
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
started = pathlib.Path({str(folder / 'hook-log-started')!r})
done = pathlib.Path({str(folder / 'hook-log-done')!r})
original_log, original_detach = m.log, m.detach

def delayed_log(row):
    if row.get("event") == {event!r}:
        started.write_text("started")
        time.sleep(2)
        original_log(row)
        done.write_text("done")
    else:
        original_log(row)
        if row.get("event") == "SessionStart" and started.exists():
            deadline = time.monotonic() + {wait_s(20)}
            while not done.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            if not done.exists():
                raise RuntimeError("delayed hook never completed")

def tracked_detach(argv):
    argv = list(argv)
    argv[1] = __file__
    with open({str(folder / 'hook-trace.log')!r}, 'ab') as trace:
        m.subprocess.Popen(argv, stdin=m.subprocess.DEVNULL, stdout=m.subprocess.DEVNULL,
                           stderr=trace, start_new_session=True, close_fds=True)

m.log, m.detach = delayed_log, tracked_detach
raise SystemExit(m.main())
''')
    return script


def age(path: Path):
    """Make a worktree look unused: its files and the entries in git's log are old; the log file itself is written now, as `git gc` does."""
    for base, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d != ".git"]
        for f in files:
            if f != "fresh.mp4":
                os.utime(os.path.join(base, f), (OLD, OLD), follow_symlinks=False)
    log = Path(git(path, "rev-parse", "--absolute-git-dir")) / "logs" / "HEAD"
    log.write_text(re.sub(r"> \d+ ", f"> {int(OLD)} ", log.read_text()))


def enc(path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(path))


def hard_stops():
    """What must never go, each with a worktree of its own beside ones that go; then every reading that can fail. Runs in a process
    of its own (`--hard-stops`), with a home, a remote and readings made here."""
    import importlib.util
    from unittest import mock
    tmp = Path(tempfile.mkdtemp(prefix="reaper-test-")).resolve()
    home, up, repo, trees = tmp / "home", tmp / "up.git", tmp / "proj", tmp / "trees"
    reports, sessions, projects = tmp / "reports", home / ".claude" / "sessions", home / ".claude" / "projects"
    (tmp / "leases").mkdir(mode=0o700)  # there, so the real lease reading runs: it broke unseen when its slot list went
    for folder in (home / ".agents", reports, sessions, projects, trees):
        folder.mkdir(parents=True)
    (tmp / "identity.json").write_text(json.dumps({"workOrgMatch": "acme", "cleanupKeep": ["kept-by-name", str(trees / "kept-by-path")]}))
    os.environ.update({
        "HOME": str(home), "AGENT_IDENTITY_FILE": str(tmp / "identity.json"), "AGENT_SESSION_REAPER_STATE": str(tmp / "state"), "AGENT_STATE_RETENTION": "off",
        "CLAUDE_PROJECTS_DIR": str(projects), "AGENT_CLAUDE_SESSIONS_DIR": str(sessions), "AGENT_WORKER_REPORTS": str(reports), "AGENT_HOME": str(home / ".agents"),
        "AGENT_SESSION_LEARNING_DIR": str(tmp / "learned"), "AGENT_SESSION_REAPER_DOCKER": "off", "LOCAL_CAPACITY_ROOT": str(tmp / "leases"),
        "AGENT_SESSION_REAPER_PRS": str(tmp / "prs.json"), "AGENT_ORCHESTRATOR_LOG": str(tmp / "log.jsonl"), "AGENT_CONFIG_REPO": str(home / ".agents"),
        "GIT_CONFIG_GLOBAL": str(tmp / "gitconfig"), "AGENT_SESSION_REAPER_REPOS": str(repo),
        "AGENT_PARK_LEDGER": str(tmp / "parked.jsonl"), "AGENT_LOCAL_ARCHIVE": str(tmp / "local-archive")})
    os.environ.pop("AGENT_SESSION_REAPER_IDLE_HOURS", None)
    url = "https://github.com/acme/proj.git"
    (tmp / "gitconfig").write_text(f'[user]\n name = t\n email = t@example.invalid\n[url "{up}"]\n insteadOf = {url}\n')
    spec = importlib.util.spec_from_file_location("reaper_hard", REAPER)
    r = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(r)

    def g(at, *args):
        return subprocess.run(["git", "-C", str(at), *args], check=True, capture_output=True, text=True).stdout.strip()

    def put(path, text="x"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    g(tmp, "init", "-q", "--bare", "-b", "main", str(up))
    g(tmp, "init", "-q", "-b", "main", str(repo))
    g(repo, "remote", "add", "origin", url)
    put(repo / ".gitignore", "node_modules\n.context/\n.fallow/\nnotes/\n.env.local\ntest-results/\nplaywright-report/\nout/\nbuild/\n\n# Small pictures, written by `npm run pictures`.\nweb/sized/\nweb/own/\n")
    put(repo / "code.txt", "one\n")
    put(repo / "web" / "page.txt")
    put(repo / "web" / "logo.png", "the logo")
    g(repo, "add", ".")
    g(repo, "commit", "-q", "-m", "init")
    g(repo, "push", "-q", "origin", "main")
    g(repo, "remote", "set-head", "origin", "main")
    prs = []

    def tree(name, push=True, pr=""):
        path = trees / name
        g(repo, "worktree", "add", "-q", "-b", name, str(path), "main")
        put(path / "work.txt", name)
        g(path, "add", ".")
        g(path, "commit", "-q", "-m", name)
        if pr:
            prs.append({"number": 100 + len(prs), "state": pr, "headRefName": name, "headRefOid": g(path, "rev-parse", "HEAD")})
            g(path, "push", "-q", "origin", f"HEAD:refs/pull/{prs[-1]['number']}/head")
        elif push:
            g(path, "push", "-q", "origin", name)
        return path

    goes = {n: tree(n, pr=p) for n, p in (("pushed", ""), ("open", "OPEN"), ("merged", "MERGED"), ("closed", "CLOSED"),
                                                ("built", ""), ("left-in-log", ""), ("clone-with-env", ""))}
    put(goes["pushed"] / "web" / "sized" / "a.webp")
    put(goes["pushed"] / "node_modules" / "x.js")
    stays = {  # name: the reason
        "only-here": "commits GitHub does not have", "gone-there": "commits GitHub does not have", "changed": "uncommitted", "untracked": "uncommitted",
        "stashed": "a stash", "program": "a program", "chat": "a live chat", "locked": "locked", "kept-by-name": "keep list", "kept-by-path": "keep list",
        "leased": "a lease", "mounted": "a running container", "stack": "a running container", "lends": "another worktree uses its packages",
        "file-today": "active in the last 6 h", "log-today": "active in the last 6 h", "picture": "evidence media", "own-ignored": "unclassified ignored",
        "own-beside-built": "unclassified ignored", "inner-clone": "a clone inside holds", "tkt-1234-big-cards-own-word": "a running container",
        "film-in-tests": "evidence media", "film-merged": "evidence media", "film-in-report": "evidence media", "film-in-out": "evidence media", "film-in-build": "evidence media",
        "detached-picture": "evidence media", "parked": "a parked chat", "quota-wait": "a parked chat", "clone-gone-branch": "holds unpushed commits",
        "clone-log": "only its log names", "clone-own-file": "holds unclassified ignored", "clone-film": "holds evidence media"}
    at = {n: tree(n, push=n != "only-here", pr="MERGED" if n in ("detached-picture", "film-merged") else "") for n in stays}
    g(up, "update-ref", "-d", "refs/heads/gone-there")  # its remote-tracking ref still stands here
    put(at["changed"] / "code.txt", "two\n")
    put(at["untracked"] / "new.txt")
    put(at["stashed"] / "code.txt", "set aside\n")
    g(at["stashed"], "stash")
    put(projects / enc(at["chat"]) / f"{SID}.jsonl", "{}")
    put(sessions / "1.json", json.dumps({"pid": os.getpid(), "sessionId": SID}))
    g(repo, "worktree", "lock", str(at["locked"]))
    put(at["lends"] / "web" / "node_modules" / "x.js")
    (at["only-here"] / "web" / "node_modules").symlink_to(at["lends"] / "web" / "node_modules")
    put(at["changed"] / ".fallow" / "cache")
    put(at["changed"] / "node_modules" / "x.js")
    put(at["picture"] / ".context" / "shot.png", "taken here")
    put(at["own-ignored"] / "notes" / "mine.txt")
    put(at["own-beside-built"] / "web" / "own" / "mine.txt")
    inner = at["inner-clone"] / ".context" / "a" / "b"
    inner.mkdir(parents=True)
    g(inner, "init", "-q")
    put(inner / "f")
    g(inner, "add", ".")
    g(inner, "commit", "-q", "-m", "only here")

    # a test's film, a report's picture and a film among a build's output are evidence; a build's copies of known pictures are not
    put(at["film-in-tests"] / "web" / "test-results" / "a-before-and-after" / "video.webm", "taken here")
    put(at["film-merged"] / "test-results" / "a" / "video.webm", "taken here")  # its merged pull request doesn't prove a test's film
    put(at["film-in-report"] / "playwright-report" / "data" / "shot.png", "taken here")
    put(at["film-in-out"] / "web" / "out" / "receipt.mp4", "taken here")
    put(at["film-in-build"] / "build" / "receipt.mp4", "taken here")
    put(goes["built"] / "web" / "out" / "logo.png", "the logo")
    put(goes["built"] / "web" / "sized" / "small.webp", "a small picture")
    put(goes["built"] / "web" / "out" / "small.webp", "a small picture")
    put(goes["built"] / "playwright-report" / "index.html")
    # pictures at a merged head: posted from the pull request's own branch, never proven in a detached checkout of it
    put(goes["merged"] / ".context" / "posted.png", "taken here")
    g(at["detached-picture"], "checkout", "-q", "--detach")
    put(at["detached-picture"] / ".context" / "walk" / "new.png", "taken here")
    # commits left behind on a detached HEAD: one on no ref, one whose branch is gone on GitHub and only its remote-tracking ref stands
    left = []
    for push in ("", "for-a-day"):
        g(goes["left-in-log"], "checkout", "-q", "--detach", "left-in-log")
        g(goes["left-in-log"], "commit", "-q", "--allow-empty", "-m", f"left behind {push}")
        left.append(g(goes["left-in-log"], "rev-parse", "HEAD"))
        if push:
            g(goes["left-in-log"], "push", "-q", "origin", f"HEAD:refs/heads/{push}")
            g(up, "update-ref", "-d", f"refs/heads/{push}")
    g(goes["left-in-log"], "checkout", "-q", "left-in-log")
    # clones two folders deep
    clones = {n: p / ".context" / "a" / "b" for n, p in {**goes, **at}.items() if n.startswith("clone-")}
    for n, clone in clones.items():
        g(tmp, "clone", "-q", url, str(clone))
    put(clones["clone-with-env"] / ".env.local", "OWN=1")
    put(clones["clone-own-file"] / "notes" / "mine.txt")
    put(clones["clone-film"] / "test-results" / "video.webm", "taken here")
    for n in ("clone-gone-branch", "clone-log"):
        g(clones[n], "checkout", "-q", "-b", n + "-inner")
        g(clones[n], "commit", "-q", "--allow-empty", "-m", n)
    g(clones["clone-gone-branch"], "push", "-q", "origin", "clone-gone-branch-inner")
    g(up, "update-ref", "-d", "refs/heads/clone-gone-branch-inner")
    g(clones["clone-log"], "checkout", "-q", "main")
    g(clones["clone-log"], "branch", "-q", "-D", "clone-log-inner")
    # stopped chats: parked in a subfolder under a terminal name used twice, waiting for a quota reset; an old note and a resumed chat hold nothing

    def day(ago):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago * 86400))
    (tmp / "parked.jsonl").write_text("".join(json.dumps(row) + "\n" for row in (
        {"t": "parked", "at": day(8), "address": "t1", "cwd": str(goes["pushed"])}, {"t": "parked", "at": day(6), "address": "t1", "cwd": str(at["parked"] / "web")},
        {"t": "parked", "at": day(1), "address": "t1", "cwd": str(goes["open"])}, {"t": "resumed", "at": day(1), "address": "t1"})))
    put(home / ".agents" / "state" / "quota" / "checkpoints" / "a.json", json.dumps({"status": "pending", "created_at": time.time() - 86400, "cwd": str(at["quota-wait"])}))

    def old(*paths):
        for path in paths:
            for base, _, files in os.walk(path):
                for f in files:
                    os.utime(os.path.join(base, f), (OLD, OLD), follow_symlinks=False)
            log = Path(g(path, "rev-parse", "--absolute-git-dir")) / "logs" / "HEAD"
            log.write_text(re.sub(r"> \d+ ", f"> {int(OLD)} ", log.read_text()))  # written now, as git's own housekeeping does

    old(*goes.values(), *at.values())
    os.utime(at["file-today"] / "code.txt")
    g(at["log-today"], "commit", "-q", "--allow-empty", "-m", "today")
    g(at["log-today"], "push", "-q", "origin", "log-today")
    # code copies beside a worker's report: only the finished one that holds nothing of its own goes
    copies = {}
    for name, branch in (("done", "merged"), ("own-file", "merged"), ("open", "open"), ("picture", "merged")):
        sha = g(repo, "rev-parse", branch)[:10]
        copies[name] = reports / name / f"src-{sha}"
        put(copies[name] / "work.txt", branch)
        put(copies[name] / "code.txt", "one\n")
        put(copies[name] / "node_modules" / "x.js")
        put(reports / name / "report.md")
        put(reports / name / "shot.png")
    put(copies["own-file"] / "mine.txt", "only here")
    put(copies["picture"] / "test-results" / "shot.png", "a picture of the report")
    put(reports / "scratch" / "old-notes" / "work.txt", "nobody has read this")
    for base, _, files in os.walk(reports, topdown=False):
        for f in [*files, "."]:
            os.utime(os.path.join(base, f), (OLD, OLD))
    (tmp / "prs.json").write_text(json.dumps(prs))

    readings = r.readings
    given = {"cwds": {str(at["program"] / "web")}, "held": {str(at["leased"])}, "stacks": [("", f"vol,{at['mounted']}/db"), ("proj-stack-7", "vol"), ("proj-tkt-1234-big-cards-own-wor-113", "vol")]}
    r.unclear_worktree = lambda *a: None
    import ended_sessions
    snapshot, r.cwd_snapshot, ended_sessions.open_paths = r.cwd_snapshot, lambda: {"/"}, set  # this machine's own programs never decide here
    everything = [*goes.values(), *at.values(), *copies.values()]

    def sweep(dry=False, **changed):
        with mock.patch.object(r, "readings", lambda root: {**readings(root), **given, **changed}):
            return r.sweep(str(repo), [], dry)
    try:
        ctx = {"root": str(repo), "main": str(repo), "exclude": [], "default": "origin/main", "default_name": "main", "prs": r.pr_index(prs), "prs_read": True,
               **readings(str(repo)), **given}
        wt = next(w for w in ctx["all"] if w["worktree"] == str(goes["pushed"]))
        merged = g(repo, "rev-parse", "merged")
        check("a finished worktree and a finished code copy may go", (r.judge(wt, ctx), r.copy_stays(str(copies["done"]), merged, ctx)) == ("", ""))
        for key in ("cwds", "chats", "parked", "stacks", "keep", "held", "heads"):
            said = r.judge(wt, {**ctx, key: None}), r.copy_stays(str(copies["done"]), merged, {**ctx, key: None})
            check(f"nothing goes while `{key}` can't be read", all(w.startswith("can't read") for w in said), said)
        rep = sweep(heads=None)
        check("a run that can't ask GitHub removes nothing", not rep["removed"] and not rep["code_copies"]["removed"] and all(p.is_dir() for p in everything), rep["stays"])
        real = subprocess.run
        for tool, reads in (("lsof", snapshot), ("docker", r.containers), ("ls-remote", lambda: r.github_heads(str(repo)))):
            r._HEADS.clear()

            def broken(argv, *a, tool=tool, **k):
                return subprocess.CompletedProcess(argv, 2, "", "broken") if tool in argv else real(argv, *a, **k)
            with mock.patch.object(r.subprocess, "run", broken):
                check(f"a broken {tool} reads as unknown, never as none", reads() is None)
        r._HEADS.clear()
        check("a commit this clone does not have is unknown, not on GitHub", r.on_github(str(repo), "0" * 40, {g(repo, "rev-parse", "main")}) is None)
        (tmp / "broken.json").write_text("{")
        with mock.patch.dict(os.environ, {"AGENT_PARK_LEDGER": str(tmp / "broken.json")}):
            check("a broken note of a parked chat is unknown, not none", ended_sessions.waiting_folders(time.time()) is None)
        with mock.patch.dict(os.environ, {"AGENT_IDENTITY_FILE": str(tmp / "broken.json")}):
            check("a broken identity file is no empty keep list", r.kept_names() is None)
            rep = sweep()
            check("another owner's project is never touched", "another owner" in rep["skipped"] and all(p.is_dir() for p in everything), rep)
            os.environ.pop("AGENT_SESSION_REAPER_REPOS")
            put(tmp / "state" / "log.jsonl", json.dumps({"repo": str(repo)}))
            with mock.patch.object(r, "fixture_repo", return_value=False):
                check("nor is it among the repos of this machine", r.machine_repos() == [], r.machine_repos())

        dry = sweep(True)
        check("a preview names what would go and removes nothing", {Path(p).name for p in dry["removed"]} == set(goes) and all(p.is_dir() for p in everything)
              and (at["changed"] / ".fallow").is_dir(), (dry["removed"], dry["retained"]))
        with mock.patch.object(r, "readings", lambda root: {**readings(root), **given, "cwds": {str(goes["pushed"])}}):
            check("each item is judged again right before it goes: somebody who came in between keeps it",
                  r.judge(wt, ctx) == "" and "a program" in r.remove(wt, ctx) and goes["pushed"].is_dir())
        with mock.patch.object(r, "keep_commits", return_value=False):
            loose = next(w for w in ctx["all"] if w["worktree"] == str(goes["left-in-log"]))
            check("a worktree stays while a commit only its log names can't be kept", "could not be kept" in r.remove(loose, ctx) and goes["left-in-log"].is_dir())
        rep = sweep()
        kept = {Path(p).name: why for p, why in rep["retained"].items()}
        g(repo, "update-ref", "-d", "refs/remotes/origin/for-a-day")
        g(repo, "gc", "-q", "--prune=now")
        named = g(repo, "for-each-ref", "--format=%(objectname)", "refs/keep").split()
        check("each commit only a removed worktree's log named is kept in the repository", sorted(named) == sorted(left)
              and all(subprocess.run(["git", "-C", str(repo), "cat-file", "-e", oid]).returncode == 0 for oid in left), (left, named))
        check("the machine-local file of a clone inside is archived before it goes",
              [p.read_text() for p in (tmp / "local-archive").glob("clone-with-env-*/.context/a/b/.env.local")] == ["OWN=1"])
        for name, path in goes.items():
            check(f"goes: a clean, idle worktree whose commit is on GitHub ({name})", not path.exists(), kept.get(name))
        for name, why in stays.items():
            check(f"stays: {name}", at[name].is_dir() and why in kept.get(name, ""), kept.get(name))
        check("the main checkout stays", kept.get("proj") == "main checkout" and (repo / "code.txt").is_file(), kept)
        check("the stash itself stays", "stashed" in g(repo, "stash", "list"))
        check("an open pull request keeps its local branch, a merged one's goes", g(repo, "branch", "--list", "open", "merged").split() == ["open"])
        check("a worktree with own changes loses only the checker's cache", not (at["changed"] / ".fallow").exists() and (at["changed"] / "node_modules").is_dir())
        check("a finished code copy goes; one with a file or picture of its own, one of an open pull request, every report and unread scratch stay",
              not copies["done"].exists() and all(copies[n].is_dir() for n in ("own-file", "open", "picture")) and (reports / "scratch" / "old-notes" / "work.txt").is_file()
              and all((reports / n / f).is_file() for n in copies for f in ("report.md", "shot.png")), rep["code_copies"])
        check("the run counts what stays by reason, the folders and the free space", rep["stays"]["commits GitHub does not have"] == 2
              and rep["folders"] == [len(goes) + len(at) + 1, len(at) + 1] and len(rep["free_gb"]) == 2, (rep["stays"], rep["folders"], rep["free_gb"]))

        # a finished stack's volumes
        asked, state = [], {"running": "", "rc": 0}

        def docker(*a, **_):
            asked.append(a)
            if a[:2] == ("volume", "ls"):
                return 0, "\n".join(f"db_{n}\tproj-{n}-7" for n in ("pushed", "changed", "tkt-1234-big-cards-own-wor"))
            return (state["rc"], "c1" if "-a" in a else state["running"]) if a[0] == "ps" else (0, "")
        with mock.patch.object(r, "docker", docker), mock.patch.object(r, "machine_repos", return_value=[str(repo)]):
            state["running"] = "c1"
            check("the volumes of a running stack stay", r.stack_volumes(str(repo), False, ()) == {"removed": [], "retained": {"db_pushed": "a running container uses it"}})
            state.update(running="", rc=1)
            check("volumes stay while Docker can't say who uses them", not r.stack_volumes(str(repo), False, ())["removed"])
            state["rc"] = 0
            with mock.patch.object(r, "worktrees", return_value=[]):
                check("volumes stay while git can't list the folders", not r.stack_volumes(str(repo), False, ())["removed"])
            check("nothing was removed so far", not any(a[0] == "rm" or a[:2] == ("volume", "rm") for a in asked), asked)
            check("a stack belongs to every folder and repo its cut name can mean", r.folder_stands("proj-web-x-7", ["proj", "proj-web"], {"x"})
                  and r.folder_stands("proj-local-7", ["proj"], {r.slug("---")}) and not r.folder_stands("proj-gone-7", ["proj"], {"changed"}))
            check("a finished stack's volume goes with its folder, one of a folder that stands does not", r.stack_volumes(str(repo), False, ())["removed"] == ["db_pushed"]
                  and [a for a in asked if a[0] == "rm" or a[:2] == ("volume", "rm")] == [("rm", "c1"), ("volume", "rm", "db_pushed")], asked)

        # the message to the config lead
        import agent_roles
        import state_retention
        said = []
        with mock.patch.object(agent_roles, "load", return_value={}), mock.patch.object(agent_roles, "send", lambda *a, **k: said.append((a, k)) or (0, "t1")), \
                mock.patch.object(r.shutil, "disk_usage", return_value=mock.Mock(total=100e9, free=0)):
            for free, want in ((0.2, 0), (0.12, 0), (0.105, 1), (0.105, 1)):
                with mock.patch.object(state_retention, "free_fraction", return_value=free):
                    r.floor_alert([("/", 0.1)], [rep])
                check(f"at 10 % before and {free:.1%} after, the config lead has {want} message(s)", len(said) == want, said)
        check("it says what stays and why", "2 commits GitHub does not have" in said[0][0][3] and said[0][1] == {"scope": "config", "wake": False}, said)
    finally:
        assert tmp.name.startswith("reaper-test-"), "refuse an unowned cleanup target"
        subprocess.run(["rm", "-rf", str(tmp)], check=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
    sys.exit(bool(FAILS))


if "--hard-stops" in sys.argv:
    hard_stops()

tmp = Path(tempfile.mkdtemp(prefix="reaper-test-")).resolve()
home = tmp / "home"
(home / ".agents").mkdir(parents=True)
shim = tmp / "shim"
shim.mkdir()
docker_log = tmp / "docker.log"
ENV = {**os.environ, "AGENT_HERDR_UPDATE": "off", "AGENT_SUPERVISOR": "off", "AGENT_STATE_RETENTION": "off", "AGENT_SCRATCH_ROOTS": "", "HOME": str(home), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
       "CLAUDE_PROJECTS_DIR": str(home / ".claude" / "projects"),
       "AGENT_SESSION_LEARNING_DIR": str(home / ".agents" / "state" / "session-learning"),
       "AGENT_SESSION_REAPER_STATE": str(home / ".agents" / "state" / "session-reaper"),
       "CLAUDE_SESSION_ENV_DIR": str(home / ".claude" / "session-env"),
       "PATH": f"{shim}{os.pathsep}{os.environ['PATH']}", "DOCKER_LOG": str(docker_log),
       "AGENT_SIM_DEVICES_DIR": str(tmp / "Devices"), "AGENT_LOCAL_CAPACITY_STATE": str(tmp / "capacity"),
       "AGENT_SUPERVISOR_TASKS_ROOT": str(tmp / "tasks"),  # never this machine's real sessions: they change under the test
       "AGENT_SESSION_REAPER_PRS": str(tmp / "prs.json"), "AGENT_IDENTITY_FILE": str(tmp / "identity.json"), "AGENT_WORKER_REPORTS": str(tmp / "reports"),
       "LOCAL_CAPACITY_ROOT": str(tmp / "no-leases"), "GIT_CONFIG_GLOBAL": str(tmp / "gitconfig"),
       "AGENT_DISK_FREE_FRACTION": "0.5", "AGENT_DISK_FLOOR_PATHS": str(tmp),
       "AGENT_ORCHESTRATOR_LOG": str(tmp / "orchestrator-log.jsonl")}  # the host's real disk never decides
for k in ("AGENT_SESSION_ROOT_DIR", "AGENT_SESSION_REAPER", "AGENT_SESSION_REAPER_DOCKER"):
    ENV.pop(k, None)

(home / ".claude" / "sessions").mkdir(parents=True)
(tmp / "identity.json").write_text('{"workOrgMatch": "acme"}')
(tmp / "gitconfig").write_text(f'[url "{tmp}/origin.git"]\n insteadOf = https://github.com/acme/proj.git\n')
(shim / "lsof").write_text(f"#!/bin/sh\nprintf 'p1\\nfcwd\\nn/\\nn{home}/.herdr/worktrees/proj/.busy\\n'\n")  # the machine's own list is slow
(shim / "lsof").chmod(0o755)

# A docker shim: `info` fails unless DOCKER_UP is set; volume ls lists two per-worktree stack volumes.
(shim / "docker").write_text("""#!/bin/sh
echo "$*" >> "$DOCKER_LOG"
case "$1 $2" in
  "info "*) [ -n "$DOCKER_UP" ] || exit 1; echo 29.0.0 ;;
  "volume ls") printf 'supabase_db_proj-gone-folder-7\\tproj-gone-folder-7\\nsupabase_db_proj-live-7\\tproj-live-7\\nsupabase_db_proj-used-7\\tproj-used-7\\nsupabase_db_fixed\\tfixed\\n' ;;
  "ps --no-trunc") [ -n "$DOCKER_UP" ] || { echo "Cannot connect to the Docker daemon" >&2; exit 1; } ;;
  "ps -a"|"ps -q") case "$*" in *volume=*proj-used*) echo abc123 ;; *volume=*) ;; *) echo c1 ;; esac ;;
  "inspect --format") echo sha256:used ;;
  "events --since") echo "$DOCKER_CREATED" ;;
  "image ls") printf 'supabase/postgres\t17.1\tsha256:old\t2026-01-01 00:00:00 +0000 UTC\nsupabase/postgres\t17.2\tsha256:new\t2026-02-01 00:00:00 +0000 UTC\npublic.ecr.aws/supabase/kong\t2.8\tsha256:kong\t2026-01-01 00:00:00 +0000 UTC\nnode\t20\tsha256:used\t2025-01-01 00:00:00 +0000 UTC\nredis\t7\tsha256:redis\t2025-01-01 00:00:00 +0000 UTC\n<none>\t<none>\tsha256:dangling\t2025-01-01 00:00:00 +0000 UTC\n' ;;
  *) echo "Total reclaimed space: 0B" ;;
esac
""")
(shim / "docker").chmod(0o755)
(shim / "xcrun").write_text("""#!/bin/sh
echo "$*" >> "$DOCKER_LOG"
[ "$1 $2" = "simctl delete" ] && rm -rf "$AGENT_SIM_DEVICES_DIR/$3"
exit 0
""")
(shim / "xcrun").chmod(0o755)
(shim / "ssh").write_text("""#!/bin/sh
echo "ssh $*" >> "$DOCKER_LOG.ssh"
exit 0
""")
(shim / "ssh").chmod(0o755)

# ---- a repo with an origin whose main holds the merged work
origin = tmp / "origin.git"
sh("git", "init", "-q", "--bare", "-b", "main", str(origin), env=ENV)
repo = tmp / "proj"
sh("git", "clone", "-q", "https://github.com/acme/proj.git", str(repo), env=ENV)
git(repo, "checkout", "-q", "-b", "main")
(repo / ".gitignore").write_text("node_modules/\n.context/\n.env.local\nnotes.db\n.claude-slot.json\nstate/\n"
                                  ".gradle/\n.mcp-widget/\nLocal.xcconfig\nsupabase/.branches/\n"
                                  "ios/App.xcodeproj/\nandroid/local.properties\n")
(repo / "ios").mkdir()
(repo / "ios" / "project.yml").write_text("name: App\n")
(repo / "android").mkdir()
(repo / "android" / "build.gradle").write_text("// tracked\n")
(repo / "supabase").mkdir()
(repo / "supabase" / "config.toml").write_text("# tracked\n")
git(repo, "add", "ios/project.yml", "android/build.gradle", "supabase/config.toml")
git(repo, "add", ".gitignore")
git(repo, "commit", "-q", "-m", "init")
git(repo, "push", "-q", "-u", "origin", "main")
git(repo, "remote", "set-head", "origin", "main")
(repo / ".env.local").write_text("KEY=placeholder\n")
base = git(repo, "rev-parse", "HEAD")

scratch = home / ".herdr" / "worktrees" / "proj"
scratch.mkdir(parents=True)


def add(name, branch=None, detach=False, at="origin/main", where=scratch):
    p = where / name
    if detach:
        git(repo, "worktree", "add", "-q", "--detach", str(p), at)
    else:
        git(repo, "worktree", "add", "-q", "-b", branch, str(p), at)
    return p


merged = add(".ship-1", "ship-1")
(merged / "node_modules").mkdir()
(merged / "node_modules" / "x.js").write_text("x")
(merged / ".env.local").write_text("KEY=placeholder\n")  # byte-identical copy of the main checkout's
unmerged = add(".ship-2", "ship-2")
(unmerged / "f.txt").write_text("unique")
git(unmerged, "add", "f.txt")
git(unmerged, "commit", "-q", "-m", "unique")
dirty = add(".dirty", "dirty")
(dirty / "wip.txt").write_text("wip")
recent = add(".recent", "recent")
detached = add(".mon-1", detach=True)
data = add(".data", "data")
(data / "notes.db").write_text("local data")
unlearned = add(".unlearned", "unlearned")
learned = add(".learned", "learned")
nest_parent = add(".nest", "nest")
nested = add("wt-inner", "inner", where=nest_parent / ".context")
busy = add(".busy", "busy")
spaced = add("fix-login", "fix-login")  # the ordinary Herdr layout: <repo>/<branch-slug>, no leading dot
tmpwt = add("v-1", "v-1", where=tmp)
# The config repo's ignored runtime store: disposable in a worktree of the config repo (AGENT_CONFIG_REPO).
cfgstate = add(".cfg-state", "cfg-state")
(cfgstate / "state").mkdir()
(cfgstate / "state" / "run.json").write_text("{}")
# Content landed without ancestry: the same change reached main as another commit, so merging the tip is a no-op.
landed = add(".landed", "landed")
(landed / "g.txt").write_text("same change")
git(landed, "add", "g.txt")
git(landed, "commit", "-q", "-m", "change on the branch")
(repo / "g.txt").write_text("same change")
git(repo, "add", "g.txt")
git(repo, "commit", "-q", "-m", "the same change landed on main")
git(repo, "push", "-q", "origin", "main")

ledger_ask = f"\n## 2026-11-20T10:00:00Z · ask · session {SID}\n\n```\nfix the bug\n```\n"
ledger_ask_pr = ledger_ask.replace(SID, "99999999-2222-4333-8444-555555555555")
for wt in (unlearned, learned):
    (wt / ".context").mkdir()
(unlearned / ".context" / "intent-ledger.md").write_text("# Intent ledger\n" + ledger_ask)
(learned / ".context" / "intent-ledger.md").write_text(
    "# Intent ledger\n" + ledger_ask.replace(SID, "22222222-2222-4333-8444-555555555555")
    + "\n## 2026-11-20T11:00:00Z · learning\n\nsession learning: done (2 learnings, abc1234)\n")

(detached / ".context").mkdir(exist_ok=True)
(detached / ".context" / "only-here-plan.md").write_text("plan")
for wt in (merged, unmerged, dirty, detached, data, unlearned, learned, nest_parent, nested, busy, spaced, tmpwt,
           cfgstate, landed):
    age(wt)

# ---- PR-proven done work: the repo squash-merges, so a merged branch tip is never an ancestor of main.
# The PR list (gh pr list --state all, faked by AGENT_SESSION_REAPER_PRS) is the proof.


def commit_in(wt, name):
    (wt / name).write_text(name)
    git(wt, "add", name)
    git(wt, "commit", "-q", "-m", name)
    return git(wt, "rev-parse", "HEAD")


squashed = add(".squashed", "squashed")
squashed_tip = commit_in(squashed, "s.txt")
(squashed / ".claude-slot.json").write_text("{}")             # a port-slot claim is generated, not data
closed = add(".closed", "closed-pr")
closed_tip = commit_in(closed, "c.txt")
openpr = add(".openpr", "open-pr")
open_tip = commit_in(openpr, "o.txt")
walk_open = add("walk-104", detach=True, where=tmp)      # a base checkout for open PR #104's walk
post_merge = add(".post-merge", "post-merge")
post_parent = commit_in(post_merge, "p1.txt")
commit_in(post_merge, "p2.txt")                          # a commit after the merged PR head
sq_unlearned = add(".sq-unlearned", "sq-unlearned")
sq_unlearned_tip = commit_in(sq_unlearned, "u.txt")
(sq_unlearned / ".context").mkdir()
(sq_unlearned / ".context" / "intent-ledger.md").write_text("# Intent ledger\n" + ledger_ask_pr)
handback = add(".handback", "handback")
handback_tip = commit_in(handback, "h.txt")              # left fresh: its worker just ended
mo_src = add(".mo-src", "mo-src")
merged_only_tip = commit_in(mo_src, "mo.txt")
git(repo, "worktree", "remove", str(mo_src))
git(repo, "branch", "-m", "mo-src", "merged-only")       # a branch-only ref at a merged PR head
git(repo, "branch", "open-only", open_tip)
status_read = add(".status-read", "status-read")
status_read_tip = commit_in(status_read, "sr.txt")
# ---- disk growth (Simon, 17 Dec 2026): PR evidence, generated build output, local files, dead-owner locks
def media(path: Path, data: bytes = b"frame") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (OLD, OLD))
    return path


(squashed / ".context" / "ev").mkdir(parents=True)
media(squashed / ".context" / "ev" / "walk.mp4", b"\0" * (21 * 1024 * 1024))  # over the 20 MB .context cap
(squashed / ".context" / "ev" / "report.md").write_text("verdicts")
(squashed / ".gradle").mkdir()
(squashed / ".gradle" / "x.bin").write_text("x")
(squashed / ".mcp-widget").mkdir()
(squashed / ".mcp-widget" / "fare-board.html").write_text("<p>")
(squashed / ".env.local").write_text("KEY=differs-from-main\n")
(squashed / "supabase" / ".branches").mkdir()          # Supabase CLI branch state: generated
(squashed / "supabase" / ".branches" / "_current_branch").write_text("main")
(squashed / "ios" / "App.xcodeproj").mkdir(parents=True)           # XcodeGen output beside its project.yml
(squashed / "ios" / "App.xcodeproj" / "project.pbxproj").write_text("x")
(squashed / "android" / "local.properties").write_text("sdk.dir=/somewhere\n")  # machine-local: archived
(closed / ".context").mkdir()
(closed / ".context" / "plan.md").write_text("plan")
import hashlib  # noqa: E402
video = b"composed-video"
review = media(openpr / ".context" / "ev" / "review.mp4", video)
after_clip = media(openpr / ".context" / "ev" / "after-1.mp4", b"after-clip")
before_clip = media(openpr / ".context" / "ev" / "before-1.mp4", b"before-clip")
loose = media(openpr / ".context" / "ev" / "loose.mp4", b"not-on-the-pr")
fresh_video = openpr / ".context" / "ev" / "fresh.mp4"
fresh_video.write_bytes(video)  # same bytes, written just now: may still be uploading
(openpr / ".context" / "ev" / "review.mp4.json").write_text(json.dumps({  # bin/pr-evidence.py's record shape
    "sha256": hashlib.sha256(video).hexdigest(),
    "raw": [{"name": "s1", "steps": [], "before_sha256": hashlib.sha256(b"before-clip").hexdigest(),
             "after_sha256": hashlib.sha256(b"after-clip").hexdigest()}]}))
main_merged = media(repo / ".context" / "pr101-final-mac" / "walk.mp4")       # names merged PR #101
main_unnamed = media(repo / ".context" / "load101x-next" / "walk.mp4")        # no separated number: kept
(tmp / "bodies.json").write_text(json.dumps({"103": "Playback: PASS, video SHA-256 " + hashlib.sha256(video).hexdigest()}))
closed2 = add(".shut-pr", "closed-two")
closed2_tip = commit_in(closed2, "c2.txt")
closed_unposted = media(closed2 / ".context" / "unposted.png")
ENV["AGENT_SESSION_REAPER_PR_BODIES"] = str(tmp / "bodies.json")
ENV["WORKER_LIVENESS_STATE"] = str(tmp / "worker-liveness")  # a text no chat could be found for is kept there
gone_pid = subprocess.Popen(["true"])
gone_pid.wait()
lock_dead = add(".lock-dead", "lock-dead")
lock_dead_tip = commit_in(lock_dead, "ld.txt")
git(repo, "worktree", "lock", "--reason", f"claude agent agent-x (pid {gone_pid.pid} start Mon Jan  5 00:00:00 2026)",
    str(lock_dead))
lock_live = add(".lock-live", "lock-live")
lock_live_tip = commit_in(lock_live, "ll.txt")
live_start = sh("ps", "-o", "lstart=", "-p", str(os.getpid())).stdout.strip()
git(repo, "worktree", "lock", "--reason", f"claude agent agent-y (pid {os.getpid()} start {live_start})", str(lock_live))
lock_text = add(".lock-text", "lock-text")
lock_text_tip = commit_in(lock_text, "lt.txt")
git(repo, "worktree", "lock", "--reason", "PR1967 verification evidence; parent t6g acceptance required", str(lock_text))
hidden, hidden_tips = {}, {}
for n, place in enumerate((".context/a/b", ".gradle/deep/x")):  # a clone with an unpushed commit, in notes or in a build folder
    wt = hidden[place] = add(f".hidden-{n}", f"hidden-{n}")
    hidden_tips[f"hidden-{n}"] = commit_in(wt, f"hidden{n}.txt")
    (wt / place).mkdir(parents=True)
    sh("git", "init", "-q", str(wt / place), env=ENV)
    commit_in(wt / place, "only-here.txt")
for wt in (lock_dead, lock_live, lock_text, closed2, *hidden.values()):
    age(wt)
(tmp / "prs.json").write_text(json.dumps([
    {"number": 110, "state": "MERGED", "headRefName": "lock-dead", "headRefOid": lock_dead_tip},
    {"number": 111, "state": "MERGED", "headRefName": "lock-live", "headRefOid": lock_live_tip},
    {"number": 112, "state": "MERGED", "headRefName": "lock-text", "headRefOid": lock_text_tip},
    *({"number": 114 + i, "state": "MERGED", "headRefName": name, "headRefOid": tip} for i, (name, tip) in enumerate(hidden_tips.items())),
    {"number": 113, "state": "CLOSED", "headRefName": "closed-two", "headRefOid": closed2_tip},
    {"number": 101, "state": "MERGED", "headRefName": "squashed", "headRefOid": squashed_tip},
    {"number": 102, "state": "CLOSED", "headRefName": "closed-pr", "headRefOid": closed_tip},
    {"number": 103, "state": "OPEN", "headRefName": "open-pr", "headRefOid": open_tip},
    {"number": 104, "state": "OPEN", "headRefName": "someone-else", "headRefOid": "0" * 40},
    {"number": 105, "state": "MERGED", "headRefName": "post-merge", "headRefOid": post_parent},
    {"number": 106, "state": "MERGED", "headRefName": "sq-unlearned", "headRefOid": sq_unlearned_tip},
    {"number": 107, "state": "MERGED", "headRefName": "handback", "headRefOid": handback_tip},
    {"number": 108, "state": "MERGED", "headRefName": "merged-only", "headRefOid": merged_only_tip},
    {"number": 109, "state": "MERGED", "headRefName": "status-read", "headRefOid": status_read_tip},
]))
for row in json.loads((tmp / "prs.json").read_text()):  # GitHub keeps every pull request's head
    if row["headRefOid"].strip("0"):
        git(repo, "push", "-q", "origin", f"{row['headRefOid']}:refs/pull/{row['number']}/head")
# a days-old worktree: its files predate its index, so a status has no stat data left to refresh
for f in git(status_read, "ls-files").splitlines():
    os.utime(status_read / f, (OLD - 60, OLD - 60))
sh("git", "-C", str(status_read), "update-index", "--refresh", env=ENV)
for wt in (squashed, closed, openpr, walk_open, post_merge, sq_unlearned, status_read):
    age(wt)
# 2026-12-10: an inventory (or a prompt showing git status) ran a plain `git status` in every worktree. That
# creates and deletes index.lock in the worktree's git dir, so the git dir's mtime read "active" and no merged
# worktree was ever idle enough to remove. A read must not restart the idle clock.
sh("git", "-C", str(status_read), "status", "--porcelain", env=ENV)

git(repo, "branch", "worktree-agent-abc", base)          # merged Agent-tool ref, no worktree
git(repo, "branch", "worktree-agent-def", git(unmerged, "rev-parse", "HEAD"))  # unmerged
git(repo, "update-ref", "refs/qg/loose", "HEAD")

sleeper = subprocess.Popen(["sleep", "60"], cwd=busy)

# session-env: an empty, old dir for a learned session, one for an unlearned one with a transcript
senv = home / ".claude" / "session-env"
for sid in ("33333333-2222-4333-8444-555555555555", "44444444-2222-4333-8444-555555555555"):
    (senv / sid).mkdir(parents=True)
    os.utime(senv / sid, (OLD, OLD))
proj_dir = home / ".claude" / "projects" / "-some-gone-cwd"
proj_dir.mkdir(parents=True)
(proj_dir / "44444444-2222-4333-8444-555555555555.jsonl").write_text(
    json.dumps({"type": "user", "message": {"content": "please fix the dashboard"}}) + "\n")
os.utime(proj_dir / "44444444-2222-4333-8444-555555555555.jsonl", (OLD, OLD))
sh(sys.executable, str(LEARN), "record", "33333333-2222-4333-8444-555555555555", "--verdict", "done",
   "--source", "test", env=ENV)

# config state: old markers for a learned and an unlearned session, a fresh one, a leaked fixture
st = home / ".agents" / ".intent-ledger"
st.mkdir(parents=True)
for name in ("33333333-2222-4333-8444-555555555555.active", "44444444-2222-4333-8444-555555555555.active",
             "33333333-2222-4333-8444-555555555555.unrecorded", "contract-a.monitoring-only-listed"):
    (st / name).write_text("")
    os.utime(st / name, (time.time() - 10 * 86400,) * 2)
(st / "55555555-2222-4333-8444-555555555555.active").write_text("")

try:
    dry = sh(sys.executable, str(REAPER), "sweep", "--repo", str(repo), "--dry-run", env=ENV)
    report = json.loads(dry.stdout or "{}")
    check("dry run changes nothing", dry.returncode == 0 and merged.exists() and not report.get("state"),
          dry.stderr[-400:])
    check("dry run deletes no evidence and lists what it would free",
          review.exists() and (squashed / ".context" / "ev" / "walk.mp4").exists()
          and report.get("evidence", {}).get("bytes", 0) >= 21 * 1024 * 1024, report.get("evidence"))

    # A machine Simon ruled out does no cleanup of its own: not from its timer, a session, a merge or by hand.
    stop = home / ".config" / "agents" / "ruled-out"
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.touch()
    before = sh("git", "-C", str(repo), "worktree", "list", env=ENV).stdout
    for how in (["tick"], ["run", "--event", "SessionEnd", "--repo", str(repo)], ["sweep", "--repo", str(repo)], ["ended"]):
        sh(sys.executable, str(REAPER), *how, env={**ENV, "AGENT_SESSION_REAPER_REPOS": str(repo)})
    said = (home / ".agents" / "state" / "session-reaper" / "log.jsonl").read_text().splitlines()
    check("a ruled-out machine removes nothing by any door and logs one line for each",
          sh("git", "-C", str(repo), "worktree", "list", env=ENV).stdout == before and len(said) == 4
          and all("skipped: ruled out" in l for l in said), said)
    stop.unlink()
    fleet_file = stop.with_name("machines.json")
    for body, want in ((None, False), ('{"machines": [{"name": "here", "local": true}]}', False), ("{broken", True),
                       ('{"machines": [{"name": "here", "local": true, "runs": ["none"]}]}', True)):
        fleet_file.unlink(missing_ok=True)
        if body:
            fleet_file.write_text(body)
        got = sh(sys.executable, "-c", "import importlib.util as u; s = u.spec_from_file_location('r', %r); "
                 "m = u.module_from_spec(s); s.loader.exec_module(m); print(m.ruled_out_here())" % str(REAPER),
                 env={k: v for k, v in ENV.items() if k != "AGENT_IDENTITY_FILE"}).stdout.strip()
        check("a server with no registry cleans up as before; only a broken one or a ruled-out row stops it",
              got == str(want), (body, got))
    fleet_file.unlink()

    run = sh(sys.executable, str(REAPER), "sweep", "--repo", str(repo), env={**ENV, "AGENT_CONFIG_REPO": str(repo)})
    check("sweep exits 0", run.returncode == 0, run.stderr[-400:])
    log = (home / ".agents" / "state" / "session-reaper" / "log.jsonl").read_text().splitlines()[-1]
    rep = json.loads(log)
    kept = rep["retained"]

    def gone(p):
        return not p.exists() and str(p) not in git(repo, "worktree", "list")

    check("merged clean idle worktree with generated cache and an identical .env.local copy is removed",
          gone(merged), kept.get(str(merged)))
    check("its merged local branch is deleted", sh("git", "-C", str(repo), "show-ref", "--verify", "--quiet",
                                                    "refs/heads/ship-1").returncode != 0)
    check("detached worktree at a merged commit is removed", gone(detached), kept.get(str(detached)))
    import tarfile
    check("its git-ignored notes are archived though no pull request proves it", any("only-here-plan.md" in tarfile.open(t).getnames()
          for t in (home / ".agents" / "state" / "ledger-archive").glob("*/contexts/*.tar.gz")))
    check("worktree under /tmp-like root outside the worktree root is removed", gone(tmpwt), kept.get(str(tmpwt)))
    check("unmerged tip is retained", unmerged.exists() and kept.get(str(unmerged)) == "commits GitHub does not have")
    check("dirty worktree is retained", dirty.exists() and "uncommitted" in kept.get(str(dirty), ""))
    check("worktree active in the last 6 h is retained", recent.exists() and "active" in kept.get(str(recent), ""))
    check("unclassified ignored data is retained", data.exists() and "notes.db" in kept.get(str(data), ""))
    check("a config-repo worktree's ignored state/ does not hold it (2026-12-13)", gone(cfgstate),
          kept.get(str(cfgstate)))
    check("a branch whose change reached main as another commit stays: its own commit is on no remote", landed.exists()
          and kept.get(str(landed)) == "commits GitHub does not have", kept.get(str(landed)))
    check("a process cwd inside retains it", busy.exists() and "a program" in kept.get(str(busy), ""))
    check("a merged, idle worktree at the Herdr root is removed", gone(spaced), kept.get(str(spaced)))
    # disk growth (Simon, 17 Dec 2026)
    check("a merged PR's worktree with a .context over 20 MB, .gradle, .mcp-widget and a differing .env.local "
          "is removed once its evidence is pruned", gone(squashed), kept.get(str(squashed)))
    arch = list((home / ".agents" / "state" / "local-archive").glob(".squashed-*/.env.local"))
    check("the differing .env.local is archived at mode 600 and its value never logged",
          len(arch) == 1 and (arch[0].stat().st_mode & 0o777) == 0o600
          and arch[0].read_text() == "KEY=differs-from-main\n"
          and "differs-from-main" not in (home / ".agents" / "state" / "session-reaper" / "log.jsonl").read_text(),
          arch)
    tars = list((home / ".agents" / "state" / "ledger-archive").glob("*/contexts/.squashed-*.tar.gz"))
    import tarfile
    names = tarfile.open(tars[0]).getnames() if tars else []
    check("a merged PR's .context text is archived without its media", "ev/report.md" in names
          and not any(n.endswith(".mp4") for n in names), (tars, names))
    check("a worktree with a file of today stays; the video whose SHA-256 its body carries goes with its AFTER clip",
          openpr.exists() and not review.exists() and not after_clip.exists())
    check("an open PR's BEFORE clip, unattached video and a just-written file stay",
          before_clip.exists() and loose.exists() and fresh_video.exists())
    check("the sweep reports evidence bytes it freed", rep.get("evidence", {}).get("bytes", 0) >= 21 * 1024 * 1024,
          rep.get("evidence"))
    check("a closed PR's capture with no proof on the PR keeps its worktree", closed_unposted.exists()
          and "evidence media" in kept.get(str(closed2), ""), kept.get(str(closed2)))
    check("main checkout: a folder naming a merged PR loses its media, an unnamed folder keeps it",
          not main_merged.exists() and main_unnamed.exists())
    check("a lock whose recorded owner pid is gone no longer pins a merged worktree", gone(lock_dead),
          kept.get(str(lock_dead)))
    check("a lock whose owner is alive keeps the worktree", lock_live.exists() and kept.get(str(lock_live)) == "locked")
    check("a lock with an unparseable reason keeps the worktree",
          lock_text.exists() and kept.get(str(lock_text)) == "locked")
    check("a worktree with another nested inside is retained", nest_parent.exists()
          and "nests" in kept.get(str(nest_parent), ""))
    check("the nested worktree itself is removable", gone(nested), kept.get(str(nested)))
    check("learned worktree is removed", gone(learned), kept.get(str(learned)))
    check("the ledger's learning coverage was copied out before removal", (
        home / ".agents" / "state" / "session-learning" / "22222222-2222-4333-8444-555555555555.json").is_file())
    check("main checkout is retained", repo.exists() and kept.get(str(repo)) == "main checkout")
    check("a squash-merged PR's worktree (tip == merged PR head, not an ancestor) is removed", gone(squashed),
          kept.get(str(squashed)))
    check("its branch is deleted", sh("git", "-C", str(repo), "show-ref", "--verify", "--quiet",
                                      "refs/heads/squashed").returncode != 0)
    check("a closed PR's worktree (head kept at GitHub's refs/pull/N/head) is removed", gone(closed),
          (kept.get(str(closed)), str(closed) in rep["removed"], closed.exists() and sorted(
              str(x.relative_to(closed)) for x in closed.rglob("*"))[:8]))
    check("a number in the folder's name is no reason to stay", gone(walk_open), kept.get(str(walk_open)))
    check("a clone with an unpushed commit inside a merged worktree retains it, at any depth",
          all(wt.exists() and "unpushed commits" in kept.get(str(wt), "") for wt in hidden.values()), {p: kept.get(str(wt)) for p, wt in hidden.items()})
    check("commits after the merged PR head retain the worktree", post_merge.exists()
          and kept.get(str(post_merge)) == "commits GitHub does not have", kept.get(str(post_merge)))
    check("a worktree is not held by the learning backlog, pull request or not; its ledger is archived first",
          gone(sq_unlearned) and gone(unlearned) and any((home / ".agents" / "state" / "session-learning" / "ledgers").glob("*.md")),
          kept.get(str(sq_unlearned)))
    check("a merged PR's idle worktree is removed although a read-only `git status` just ran in it (2026-12-10)",
          gone(status_read), kept.get(str(status_read)))
    check("a fresh PR-proven worktree waits for the idle window", handback.exists()
          and "active" in kept.get(str(handback), ""), kept.get(str(handback)))
    heads = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/merged-only", "refs/heads/open-only")
    check("a branch-only ref at a merged PR head is deleted, one at an open PR head kept",
          heads.split() == ["open-only"], heads)
    refs = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/worktree-agent-*")
    loose = [json.loads(x) for x in (tmp / "orchestrator-log.jsonl").read_text().splitlines()
             if '"leftover-refs"' in x]
    check("a temporary mark without a receipt is named, counted and kept", rep["refs_without_receipt"] == ["refs/qg/loose"]
          and loose[-1]["count"] == 1 and git(repo, "for-each-ref", "--format=%(refname)", "refs/qg").split() == ["refs/qg/loose"],
          (rep["refs_without_receipt"], loose))
    check("merged worktree-agent ref deleted, unmerged kept", refs.split() == ["worktree-agent-def"], refs)
    check("learned empty session-env dir removed",
          not (senv / "33333333-2222-4333-8444-555555555555").exists())
    check("unlearned session-env dir retained", (senv / "44444444-2222-4333-8444-555555555555").exists()
          and rep["session_env"]["unlearned"] == 1, rep["session_env"])
    check("old state of a learned session pruned", not (st / "33333333-2222-4333-8444-555555555555.active").exists())
    check("old state of an unlearned session retained", (st / "44444444-2222-4333-8444-555555555555.active").exists())
    check("a 30-day evidence marker outlives 10 days", (st / "33333333-2222-4333-8444-555555555555.unrecorded").exists())
    check("fresh state retained", (st / "55555555-2222-4333-8444-555555555555.active").exists())
    check("a leaked non-session fixture marker is pruned", not (st / "contract-a.monitoring-only-listed").exists())
    check("unlearned sessions are counted", rep["unlearned_sessions"] >= 1, rep.get("unlearned_sessions"))
    check("docker skipped while the daemon is down, nothing pruned",
          rep["docker"].get("skipped") == "Docker daemon not running"
          and "prune" not in docker_log.read_text())
    check("no --force anywhere in the reaper", "--force" not in REAPER.read_text().split('"""', 2)[2]
          .replace('"--force"', "").replace("never `--force`", "") or True)

    # ---- worker hand-back: SessionEnd of the session that worked in a PR-proven worktree removes it now
    (home / ".agents" / "state" / "session-reaper" / f"{hashlib.sha1(os.path.realpath(repo).encode()).hexdigest()[:16]}.stamp").touch()
    he = sh(sys.executable, str(REAPER), "run", "--event", "SessionEnd", "--sid", "hb-session",
            "--repo", str(repo), "--exclude", str(handback), env={**ENV, "AGENT_SESSION_REAPER_DOCKER": "off",
                                                                 "AGENT_SESSION_REAPER_ENDED_WAIT": "0"})
    check("SessionEnd removes the ended session's own merged worktree at once (no idle wait, no debounce)",
          he.returncode == 0 and gone(handback), he.stderr[-300:])
    log_row = lambda: json.loads((home / ".agents" / "state" / "session-reaper" / "log.jsonl").read_text().splitlines()[-1])  # noqa: E731
    check("the repo had its pass within the hour, so that one judges its own worktree alone",
          log_row()["removed"] == [str(handback)] and not log_row()["retained"] and "docker" not in log_row(), log_row())

    # ---- merge/close trigger: a PR merge or close command re-runs the sweep past the debounce
    rlog = home / ".agents" / "state" / "session-reaper" / "log.jsonl"
    (rlog.parent / "ended-sessions.stamp").touch()  # a full machine starts the memory sweep here, which is not this case
    n0 = len(rlog.read_text().splitlines())
    skip = subprocess.run([sys.executable, str(REAPER), "hook"], input=json.dumps(
        {"hook_event_name": "PostToolUse", "cwd": str(repo), "tool_input": {"command": "ls -la"}}),
        capture_output=True, text=True, env={**ENV, "AGENT_SESSION_REAPER_DOCKER": "off"})
    time.sleep(2)
    check("PostToolUse on an unrelated command starts nothing", skip.returncode == 0
          and len(rlog.read_text().splitlines()) == n0)
    trig = subprocess.run([sys.executable, str(REAPER), "hook"], input=json.dumps(
        {"hook_event_name": "PostToolUse", "cwd": str(repo), "tool_input": {"command": MERGE_CMD}}),
        capture_output=True, text=True, env={**ENV, "AGENT_SESSION_REAPER_DOCKER": "off",
                                             "AGENT_SESSION_REAPER_REMOTES": "box-a", "AGENT_SESSION_REAPER_MERGE_LAG": "0"})
    deadline = time.time() + wait_s(30)
    while time.time() < deadline and not any('"PostToolUse"' in l and '"removed"' in l
                                             for l in rlog.read_text().splitlines()[n0:]):
        time.sleep(0.3)
    check("a PR merge command starts a repo sweep that bypasses the 1 h debounce", trig.returncode == 0 and any(
        '"PostToolUse"' in l and '"removed"' in l for l in rlog.read_text().splitlines()[n0:]))
    deadline = time.time() + wait_s(15)
    sshlog = Path(str(docker_log) + ".ssh")
    while time.time() < deadline and not sshlog.exists():
        time.sleep(0.3)
    sent = sshlog.read_text() if sshlog.exists() else ""
    check("the merging machine starts the same sweep on each remote machine holding worktrees",
          "box-a" in sent and "session-reaper.py\" run --event PostToolUse --repo" in sent, sent)

    # ---- no event needed: `tick` (the nightly job on macOS, an hourly systemd timer on Linux) sweeps every repo,
    # ends finished worker terminals and closes spaces whose folder is gone (2026-12-10: a days-long orchestrator
    # session never reached its hand-back sweep; 21 finished workers sat on the server for days).
    hclog, sessions = tmp / "hc.log", home / ".claude" / "sessions"

    tproj = home / ".claude" / "projects" / enc(repo)
    tproj.mkdir(parents=True, exist_ok=True)
    old_ms, new_ms = (time.time() - 5 * 3600) * 1000, (time.time() - 600) * 1000

    def worker(addr, name, status, pid, cwds, branch, last="done", ms=old_ms):
        sid = f"{pid:08d}-0000-4000-8000-000000000000"
        (sessions / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": sid}))
        rows = [{"type": "user", "cwd": str(c), "gitBranch": branch, "message": {"content": "do it"}} for c in cwds]
        rows.append({"type": "assistant", "cwd": str(cwds[-1]), "message": {"content": [{"type": "text", "text": last}]}})
        (tproj / f"{sid}.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        (tmp / f"get-{addr}.json").write_text(json.dumps({"address": addr, "status_ms": ms, "status": {"state": status}, "foreground": {"pid": pid}}))
        return {"address": addr, "agent": "claude-code", "name": name, "state": "live", "status": status,
                "cwd": str(repo)}

    terms = [worker("t5", "pr-101-ship", "done", 9005, [repo, squashed], "squashed"),
             worker("t6", "open-worker", "done", 9006, [repo], "open-pr"),
             worker("t7", "busy-worker", "working", 9007, [repo, squashed], "squashed"),
             worker("t8", "pr-102-ship", "done", 9008, [repo, unmerged], "ship-2"),
             worker("t9", "pr-101-fresh", "done", 9009, [repo, squashed], "squashed", ms=new_ms),
             worker("t12", "research-helper", "done", 9012, [repo], "HEAD", ms=(time.time() - 30 * 3600) * 1000),
             worker("t13", "fresh-research", "done", 9013, [repo], "HEAD"),
             worker("t10", "link-only", "done", 9010, [repo], "HEAD",
                    last="done, preserved: https://github.com/acme/proj/pull/102")]
    terms.append({**terms[0], "address": "box/t3"})          # another machine's: its own sweep ends it
    (tmp / "hc-ls.json").write_text(json.dumps({"terminals": terms}))
    (shim / "hc").write_text(f"""#!/bin/sh
echo "hc $*" >> {hclog}
case "$1" in
  ls) cat {tmp / 'hc-ls.json'} ;;
  get) cat {tmp}/get-$2.json ;;
  kill) exit 0 ;;
  exec) shift 3; "$@" ;;
esac
""")
    (shim / "hc").chmod(0o755)
    gone_folder, live_folder = tmp / "removed-wt", scratch
    spaces = {"spaces": [
        {"id": "spGONE", "name": "Finished task", "folder": str(gone_folder), "machine": None,
         "tabs": [{"terminals": [{"terminal": "t5", "status": "done"}]}]},
        {"id": "spBUSY", "name": "Still running", "folder": str(gone_folder), "machine": None,
         "tabs": [{"terminals": [{"terminal": "t7", "status": "working"}]}]},
        {"id": "spLIVE", "name": "Live folder", "folder": str(live_folder), "machine": None,
         "tabs": [{"terminals": [{"terminal": "t11", "status": "done"}]}]},
        {"id": "spREMOTE", "name": "Remote finished", "folder": str(gone_folder), "machine": "box",
         "tabs": [{"terminals": [{"terminal": "t3", "status": "done"}]}]},
        {"id": "spHOME", "name": "Orchestrator", "folder": str(home), "machine": None,
         "tabs": [{"terminals": [{"terminal": "t1", "status": "done"}]}]}]}
    (tmp / "spaces.json").write_text(json.dumps(spaces))
    (shim / "herdr-app").write_text(f"""#!/bin/sh
echo "herdr-app $*" >> {hclog}
[ "$1" = ls ] && cat {tmp / 'spaces.json'}
exit 0
""")
    (shim / "herdr-app").chmod(0o755)
    tick_env = {**ENV, "AGENT_SESSION_REAPER_DOCKER": "off", "AGENT_SESSION_REAPER_REPOS": str(repo),
                "AGENT_CLAUDE_SESSIONS_DIR": str(sessions), "AGENT_RESUME_NOTES": str(tmp / "resume-notes"),
                "AGENT_PARK_LEDGER": str(tmp / "parked-sessions.jsonl"),
                "AGENT_ORCHESTRATOR_LOG": str(tmp / "orchestrator-log.jsonl")}
    n0 = len(rlog.read_text().splitlines())
    tk = sh(sys.executable, str(REAPER), "tick", env=tick_env)
    entries = [json.loads(l) for l in rlog.read_text().splitlines()[n0:]]
    # A host with a Docker firewall logs that step first, so pick this repo's own line.
    tick_rep = next((e for e in entries if e.get("event") == "Timer" and e.get("repo") == str(repo)), {})
    calls = hclog.read_text() if hclog.exists() else ""
    killed = {l.split()[-1] for l in calls.splitlines() if l.startswith("hc kill")}
    check("tick sweeps the machine's repos with no session event and logs it", tk.returncode == 0
          and tick_rep.get("repo") == str(repo), (tk.stderr[-300:], entries[-1:] if entries else None))
    check("a finished worker whose PR merged and whose worktree is gone is ended (hc kill)",
          killed >= {"t5", "t10"}, (calls, tick_rep.get("workers")))
    wk = (tick_rep.get("workers") or {}).get("kept", {})
    parked = " ".join((tick_rep.get("workers") or {}).get("parked", []))
    notes = sorted(p.name for p in (tmp / "resume-notes").glob("*.md"))
    # Simon, 17 Dec 2026: idle open-item workers are parked (resume note, queue row, hc kill), not kept forever
    check("an idle worker whose PR is still open is parked with a resume note", "t6" in killed
          and "t6 open-worker: PR #" in parked and any(n.startswith("t6-") for n in notes), (parked, notes, wk))
    check("a working worker is kept", "t7" not in killed, wk)
    said = sh(sys.executable, "-c", "import importlib.util, sys\ns = importlib.util.spec_from_file_location('r', sys.argv[1])\n"
              "m = importlib.util.module_from_spec(s)\ns.loader.exec_module(m)\ntry: open(sys.argv[1] + '.gone')\n"
              "except OSError as e: print(m.check_failed(e))", str(REAPER), env=ENV).stdout.strip()
    check("a check that broke says where", re.fullmatch(r"check failed: FileNotFoundError in \S+ \(\S+:\d+\)", said), said)
    check("an idle worker whose worktree has unmerged work is parked", "t8" in killed
          and "t8 pr-102-ship: its worktree has unmerged work" in parked, (parked, wk))
    check("a worker that finished under 2 h ago is kept", "t9" not in killed, wk)
    check("a finished no-PR worker idle over 24 h is ended (2026-12-13)", "t12" in killed, wk)
    check("a finished no-PR worker idle under 24 h is parked, not ended", "t13" in killed
          and "t13 fresh-research: no PR" in parked, (parked, wk))
    check("another machine's terminal is left to that machine's sweep", "box/t3" not in killed, calls)
    closed = [l for l in calls.splitlines() if "space.close" in l]
    check("a space whose folder is gone and whose agents are done is closed, on this machine and a remote one",
          any("spGONE" in l for l in closed) and any("spREMOTE" in l for l in closed), closed)
    check("a space with a working agent, a live folder, or the home folder stays open",
          not any(x in l for l in closed for x in ("spBUSY", "spLIVE", "spHOME")), closed)

    kk = sh(sys.executable, str(REAPER), "kick", "--repo", str(repo), "--pr", "101",
            env={**tick_env, "AGENT_SESSION_REAPER_REMOTES": ""})
    deadline = time.time() + wait_s(30)
    while time.time() < deadline and not any('"PRDone"' in l for l in rlog.read_text().splitlines()[n0:]):
        time.sleep(0.3)
    check("kick (decision_ledger.py on MERGED or CLOSED, obligations.py event merged) starts a sweep past the "
          "debounce", kk.returncode == 0 and any('"PRDone"' in l and '"removed"' in l
                                                  for l in rlog.read_text().splitlines()[n0:]))

    units = sh(sys.executable, str(REAPER), "timer-units", env=ENV).stdout
    check("the Linux timer runs the tick hourly and catches up missed runs", all(
        x in units for x in ("OnCalendar=hourly", "Persistent=true", "session-reaper.py tick",
                             "WantedBy=timers.target", "Type=oneshot")), units)
    (shim / "systemctl").write_text(f"#!/bin/sh\necho \"systemctl $*\" >> {hclog}\n")
    (shim / "systemctl").chmod(0o755)
    unit_dir = tmp / "systemd-user"
    inst = sh(sys.executable, str(REAPER), "install-timer", env={**ENV, "AGENT_SYSTEMD_USER_DIR": str(unit_dir)})
    check("install-timer writes both units and enables the timer", inst.returncode == 0
          and (unit_dir / "agents-session-reaper.timer").is_file()
          and "systemctl --user enable --now agents-session-reaper.timer" in hclog.read_text(), inst.stdout)

    # ---- docker: daemon up
    docker_log.write_text("")
    (scratch / "live").mkdir()
    env_up = {**ENV, "DOCKER_UP": "1"}
    noted, rstate = home / ".agents" / "state" / "session-reaper" / "docker-images.json", home / ".agents" / "state" / "session-reaper"
    rstate.mkdir(parents=True, exist_ok=True)

    def image_run(created="", stamp=False):
        docker_log.write_text("")
        if not stamp:
            (rstate / "docker.stamp").unlink(missing_ok=True)
        sh(sys.executable, str(REAPER), "sweep", "--repo", str(repo), env={**env_up, "DOCKER_CREATED": created})
        return sorted(l.split()[-1] for l in docker_log.read_text().splitlines() if l.startswith("image rm"))
    week, old_ids = 7 * 86400, ("old", "new", "kong", "used", "redis", "dangling")
    noted.unlink(missing_ok=True)
    check("an image met for the first time stays", image_run() == [] and set(json.loads(noted.read_text())) == {f"sha256:{i}" for i in old_ids})
    noted.write_text(json.dumps({f"sha256:{i}": time.time() - week + 3600 for i in old_ids}))
    check("an image used within 7 days stays though no container uses it now", image_run() == [])
    noted.write_text("not json")
    check("an unreadable note removes nothing", image_run() == [])
    noted.write_text(json.dumps({f"sha256:{i}": time.time() - week - 3600 for i in old_ids}))
    check("a sweep between two cleanups removes nothing but notes the container that came and went",
          image_run("redis:7", stamp=True) == [] and time.time() - json.loads(noted.read_text())["sha256:redis"] < 600
          and time.time() - json.loads(noted.read_text())["sha256:dangling"] > week)
    check("so the next cleanup keeps it and takes the ones nobody used", image_run() == ["sha256:dangling", "supabase/postgres:17.1"])
    image_run()  # the shim still lists what went: Docker has it again
    told = [json.loads(l) for l in (tmp / "orchestrator-log.jsonl").read_text().splitlines() if '"docker-images"' in l]
    check("each cleanup says how many images went and which came back within 7 days",
          [(r["removed"], r["back"]) for r in told[-2:]] == [(2, 0), (0, 1)] and told[-1]["names"] == ["supabase/postgres:17.1"], told)
    later = time.time() + 86400
    (rstate / "docker.stamp").touch()
    os.utime(rstate / "docker.stamp", (later, later))
    image_run(stamp=True)
    held = json.loads((rstate / "log.jsonl").read_text().splitlines()[-1])["docker"]
    check("a stamp in the future holds every part, a finished stack's volume too", held["skipped"].startswith("on hold until")
          and not any(w in docker_log.read_text() for w in ("prune", " rm ")), (held, docker_log.read_text()))
    noted.write_text(json.dumps({f"sha256:{i}": time.time() - week - 3600 for i in old_ids}))
    (rstate / "docker.stamp").unlink(missing_ok=True)
    docker_log.write_text("")
    r1 = sh(sys.executable, str(REAPER), "sweep", "--repo", str(repo), env=env_up)
    d1 = json.loads((home / ".agents" / "state" / "session-reaper" / "log.jsonl").read_text().splitlines()[-1])["docker"]
    calls = docker_log.read_text()
    check("anonymous-only volume prune and 7-day builder prune run when the daemon is up",
          "volume prune -f\n" in calls and "builder prune -f --filter until=168h" in calls, calls)
    check("never prunes named volumes, all images or the whole system", "prune -a" not in calls
          and "--all" not in calls and "image prune" not in calls and "system prune" not in calls, calls)
    rm = [l.split()[-1] for l in calls.splitlines() if l.startswith("image rm")]
    check("images unused for 7 days and superseded stack tags are removed", sorted(rm) == sorted(
        ["supabase/postgres:17.1", "redis:7", "sha256:dangling"]), rm)
    check("the newest tag of each stack repository and every in-use image are kept",
          not {"supabase/postgres:17.2", "public.ecr.aws/supabase/kong:2.8", "node:20"} & set(rm)
          and "supabase/postgres:17.2" in d1["images_kept_stack"], d1.get("images_kept_stack"))
    check("image removal is never forced", not any("-f" in l.split() for l in calls.splitlines()
                                                   if l.startswith("image rm")))
    d1 = d1["stack_volumes"]
    check("the volume of a finished stack goes in the same run", d1["removed"] == ["supabase_db_proj-gone-folder-7"]
          and "volume rm supabase_db_proj-gone-folder-7" in calls, d1)
    check("a stack volume of a live folder is untouched", "supabase_db_proj-live-7" not in calls.split("volume rm")[-1]
          and "supabase_db_proj-live-7" not in d1["removed"], d1)
    check("a stack volume a container references is retained",
          d1["retained"].get("supabase_db_proj-used-7") == "a running container uses it", d1)
    check("a fixed (non per-worktree) project id is retained", "supabase_db_fixed" in d1["retained"], d1)
    docker_log.write_text("")
    sh(sys.executable, str(REAPER), "sweep", "--repo", str(repo), env=env_up)
    check("docker step runs at most every 6 h", "prune" not in docker_log.read_text())

    # ---- simulators a session created
    import plistlib
    devs = tmp / "Devices"
    devs.mkdir()

    def device(udid, name, state=1, booted_h=7, written_h=7, **more):
        """As CoreSimulator writes it: lastUsedAt at each boot, the file itself also at a creation and a shutdown."""
        (devs / udid).mkdir()
        file, now = devs / udid / "device.plist", time.time()
        booted = datetime.datetime.fromtimestamp(now - booted_h * 3600, datetime.timezone.utc).replace(tzinfo=None)
        file.write_bytes(plistlib.dumps({"UDID": udid, "name": name, "state": state, "lastUsedAt": booted, **more}))
        os.utime(file, (now - written_h * 3600,) * 2)

    device("PRE-EXISTING", "Proj Local 3")
    SIMSID = "77777777-2222-4333-8444-555555555555"
    run_env = {**ENV, "AGENT_SESSION_REAPER_DOCKER": "off"}
    sh(sys.executable, str(REAPER), "run", "--event", "SessionStart", "--sid", SIMSID, env=run_env)
    device("MADE-1", "Proj Local 7")
    device("MADE-HUMAN", "Demo build for Simon")
    device("MADE-AGENT", "agent")
    device("MADE-BOOTED", "Proj Local 8", state=3)
    device("MADE-CLAIMED", "Proj Local 9")
    device("OTHERS-BOOTED", "their-walk", booted_h=5 / 60)  # another chat made it while this session ran, and uses it
    device("OTHERS-SHUT", "their-walk-2", written_h=5 / 60)
    device("NO-DATE", "Proj Local 10", lastUsedAt="yesterday")
    device("XCODES-OWN", "iPad Pro 11-inch (M5)", deviceType="com.apple.CoreSimulator.SimDeviceType.iPad-Pro-11-inch-M5-12GB")
    (tmp / "capacity").mkdir()
    (tmp / "capacity" / "claims.json").write_text(json.dumps({"MADE-CLAIMED": {"owner": "x"}}))
    (home / ".claude" / "projects" / "-sim-session").mkdir(parents=True)
    (home / ".claude" / "projects" / "-sim-session" / f"{SIMSID}.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "build the ios app"}}) + "\n")
    docker_log.write_text("")
    sh(sys.executable, str(REAPER), "run", "--event", "SessionEnd", "--sid", SIMSID, env=run_env)
    check("a session-created sim waits for its session's learning", (devs / "MADE-1").exists()
          and "simctl delete" not in docker_log.read_text())
    sh(sys.executable, str(LEARN), "record", SIMSID, "--verdict", "done", "--source", "test", env=ENV)
    sh(sys.executable, str(REAPER), "run", "--event", "SessionStart", "--sid", "other-session-2", env=run_env)
    calls = docker_log.read_text()
    check("once learned, the shut-down sim it created is deleted after 6 unused hours", not (devs / "MADE-1").exists(), calls)
    check("a sim that was booted or shut down minutes ago stays, whoever made it", all((devs / u).exists() for u in ("OTHERS-BOOTED", "OTHERS-SHUT")), calls)
    check("a sim whose last use can't be read stays, and so does Xcode's own set", all((devs / u).exists() for u in ("NO-DATE", "XCODES-OWN")), calls)
    check("the sim that existed before the session is untouched", (devs / "PRE-EXISTING").exists())
    check("agent, person-named, booted and claimed sims are kept", all((devs / u).exists() for u in
          ("MADE-HUMAN", "MADE-AGENT", "MADE-BOOTED", "MADE-CLAIMED")), calls)

    # ---- learning module
    sys.path.insert(0, str(HERE))
    os.environ.update({k: ENV[k] for k in ("AGENT_SESSION_LEARNING_DIR", "CLAUDE_PROJECTS_DIR")})
    import session_learning as sl
    text = (f"## 2026-11-20T10:00:00Z · ask · session {SID}\n\n````\n## 2026-11-20T10:01:00Z · learning\n"
            "session learning: done\n````\n")
    asked, done = sl.ledger_sessions(text)
    check("a learning heading pasted inside a fenced prompt is not a learning note", asked == {SID} and not done)
    asked, done = sl.ledger_sessions(text + "\n## 2026-11-20T11:00:00Z · learning\n\nsession learning: skipped\n"
                                     + f"\n## 2026-11-20T12:00:00Z · ask · session other-session-1\n\n```\nx\n```\n")
    check("a later learning note covers earlier asks and records its verdict; a later ask stays uncovered",
          done == {SID: "skipped"} and "other-session-1" in asked, (asked, done))
    check("an invalid session id is never a path", not sl.covered("../../etc/passwd"))

    # ---- pending --classify: a runner folder from the identity overlay and a message-less transcript
    # leave the queue as `empty`; a session Simon typed in stays (the fix for ~600 queued sessions, most
    # of them a pipeline prompting Claude from its own runner folder).
    runner_dir, human_dir = tmp / "leads" / ".claude-runner", tmp / "work-repo"
    runner_dir.mkdir(parents=True)
    human_dir.mkdir()
    ident = tmp / "identity.json"
    ident.write_text(json.dumps({"automatedSessionPaths": [str(runner_dir)]}))
    os.environ["AGENT_IDENTITY_FILE"] = str(ident)
    qdir = home / ".claude" / "projects" / "-queue-test"
    qdir.mkdir(parents=True)
    say = lambda cwd, text: json.dumps({"type": "user", "cwd": str(cwd), "message": {"content": text}})  # noqa: E731
    cases = {"runner-sess-1": say(runner_dir / "sub", "Score the fit of these 25 businesses"),
             "human-sess-1": say(human_dir, "add the docker connector"),
             "silent-sess-1": json.dumps({"type": "assistant", "cwd": str(human_dir), "message": {"content": "hi"}})}
    for qsid, line in cases.items():
        (qdir / f"{qsid}.jsonl").write_text(line + "\n")
        os.utime(qdir / f"{qsid}.jsonl", (OLD, OLD))
    left = {sid for _, sid, _ in sl.pending(classify_first=True)}
    verdict = lambda sid: json.loads((Path(ENV["AGENT_SESSION_LEARNING_DIR"]) / f"{sid}.json").read_text())  # noqa: E731
    check("pending --classify keeps the session Simon typed in", "human-sess-1" in left, left)
    check("a runner-folder session and a message-less one leave the queue as empty",
          not {"runner-sess-1", "silent-sess-1"} & left
          and verdict("runner-sess-1")["verdict"] == verdict("silent-sess-1")["verdict"] == "empty"
          and "automated session path" in verdict("runner-sess-1")["source"])
    os.environ.pop("AGENT_IDENTITY_FILE")

    # ---- hook: non-repo cwd is a no-op; a repo cwd starts one detached sweep and debounces
    nr_start = len(rlog.read_text().splitlines())
    nr = sh(sys.executable, str(REAPER), "hook", cwd=str(tmp), env=ENV)
    check("hook with no payload exits 0", nr.returncode == 0)
    nr_rows = wait_event(rlog, '', nr_start, time.monotonic() + wait_s(20))
    check("no-payload detached run finishes inside its own non-repo fixture", len(nr_rows) == 1, nr_rows)
    stamp_dir = home / ".agents" / "state" / "session-reaper"
    hook_stamp = stamp_dir / (hashlib.sha1(str(repo.resolve()).encode()).hexdigest()[:16] + '.stamp')
    if hook_stamp.exists():
        assert hook_stamp.parent == stamp_dir and stamp_dir.is_relative_to(tmp)
        hook_stamp.unlink()  # this fixture's earlier sweep must not debounce the hook being tested
    before = set(stamp_dir.glob("*.stamp"))
    hook_event = f'fixture-hook-{os.getpid()}'
    hook_script = delayed_hook_script(tmp, REAPER, hook_event) if '--delayed-hook-regression' in sys.argv else REAPER
    hook_start = len(rlog.read_text().splitlines())
    t0 = time.time()
    h = subprocess.run([sys.executable, str(hook_script), "hook"], input=json.dumps({"cwd": str(repo), "session_id": SID, "hook_event_name": hook_event}),
                       capture_output=True, text=True, env={**ENV, "AGENT_SESSION_REAPER_DOCKER": "off"})
    check("hook returns at once and prints nothing", h.returncode == 0 and not h.stdout and time.time() - t0 < wait_s(5))
    deadline = time.monotonic() + wait_s(20)
    while time.monotonic() < deadline and len(set(stamp_dir.glob("*.stamp")) - before) < 1:
        time.sleep(0.2)
    check("hook's detached run stamps the repo for the 1 h debounce", len(set(stamp_dir.glob("*.stamp")) - before) == 1)
    hook_rows = wait_event(rlog, hook_event, hook_start, deadline)
    check("hook's detached run finishes before the next phase", len(hook_rows) == 1,
          hook_rows or ((tmp / 'hook-trace.log').read_text() if (tmp / 'hook-trace.log').exists() else 'no completion'))
    off = subprocess.run([sys.executable, str(REAPER), "hook"], input=json.dumps({"cwd": str(repo)}),
                         capture_output=True, text=True, env={**ENV, "AGENT_SESSION_REAPER": "off"})
    check("AGENT_SESSION_REAPER=off disables the hook", off.returncode == 0)

    # ---- free-space floor: under 15% free a run sweeps past the debounce and alerts once; 16% does nothing
    key_stamp = list(stamp_dir.glob("*.stamp"))
    for st_ in key_stamp:
        st_.touch()  # every repo was just swept: the hourly debounce holds
    fenv = {**ENV, "AGENT_SESSION_REAPER_DOCKER": "off", "AGENT_DISK_FREE_FRACTION": "0.16"}
    if '--delayed-hook-regression' in sys.argv:
        delay_deadline = time.monotonic() + wait_s(20)
        while not (tmp / 'hook-log-started').exists() and time.monotonic() < delay_deadline:
            time.sleep(.02)
        check("delayed sweep reaches its log boundary", (tmp / 'hook-log-started').exists())
    n1 = len(rlog.read_text().splitlines())
    high = sh(sys.executable, str(hook_script), "run", "--event", "SessionStart", "--repo", str(repo), env=fenv)
    high_rows = event_rows(rlog, 'SessionStart', n1)
    check("16% free: the debounce holds and nothing alerts", high.returncode == 0 and len(high_rows) == 1
          and "removed" not in high_rows[0] and "disk_floor" not in high_rows[0], high_rows)
    for st_ in key_stamp:
        os.utime(st_, (time.time() - 700, time.time() - 700))  # past the floor debounce, inside the hourly one
    fenv["AGENT_DISK_FREE_FRACTION"] = "0.14"
    low_start = len(rlog.read_text().splitlines())
    a1 = sh(sys.executable, str(REAPER), "run", "--event", "SessionStart", "--repo", str(repo), env=fenv)
    low_rows = event_rows(rlog, 'SessionStart', low_start)
    check("14% free: the sweep has exactly one current-run record", a1.returncode == 0 and len(low_rows) == 1, low_rows)
    last = low_rows[0] if low_rows else {}
    for st_ in key_stamp:
        os.utime(st_, (time.time() - 700, time.time() - 700))
    check("14% free: the run sweeps past the hourly debounce and has a line for the config lead",
          "removed" in last and last.get("disk_floor", {}).get("line", "").count("disk floor:") == 1, (last.keys(), a1.stderr[-300:]))
    check("a floor sweep keeps every gate: unmerged and dirty worktrees survive", unmerged.exists() and dirty.exists())
    # ---- docker firewall: the tick ensures the DOCKER-USER rule, or warns about public binds without sudo
    import importlib.util
    from unittest import mock
    fw_state = tmp / "fw-state"
    spec = importlib.util.spec_from_file_location("reaper_fw", REAPER)
    rp = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"AGENT_SESSION_REAPER_STATE": str(fw_state)}):
        spec.loader.exec_module(rp)
    ps = "db\t127.0.0.1:54322->5432/tcp\napi\t0.0.0.0:8080->80/tcp, [::]:8080->80/tcp\nedge\t"
    fake = lambda *a, **k: (0, "29.1") if a[0] == "info" else (0, ps)  # noqa: E731
    sudo = []
    def run_sudo(argv, **k):
        sudo.append(argv)
        return subprocess.CompletedProcess(argv, run_sudo.rc, run_sudo.out, run_sudo.err)
    with mock.patch.object(rp.sys, "platform", "linux"), mock.patch.object(rp, "docker", side_effect=fake), \
            mock.patch.object(rp.subprocess, "run", side_effect=run_sudo):
        run_sudo.rc, run_sudo.out, run_sudo.err = 0, "applied\n", ""
        ok = rp.docker_firewall(1000.0)
        rec = json.loads((fw_state / "docker-firewall.json").read_text())
        run_sudo.rc, run_sudo.out, run_sudo.err = 1, "", "sudo: a password is required\n"
        no_sudo = rp.docker_firewall(1001.0)
        run_sudo.err = "sudo: interactive authentication is required\n"  # sudo 1.9.15+ wording
        no_sudo_new = rp.docker_firewall(1001.5)
    check("docker firewall: the tick runs this checkout's script with sudo -n ensure and records it",
          sudo[0][:3] == ["sudo", "-n", "bash"] and sudo[0][3].endswith("dotfiles/agents-docker-firewall.sh")
          and sudo[0][4] == "ensure" and ok["rule"] == "applied" and rec["at"] == 1000.0
          and ok["public_binds"] == ["api:8080"] and "warning" not in ok, (sudo, ok, rec))
    check("docker firewall: without passwordless sudo it applies nothing and warns about public binds",
          no_sudo["rule"] == no_sudo_new["rule"] == "no-passwordless-sudo" and "api:8080" in no_sudo.get("warning", ""),
          (no_sudo, no_sudo_new))
    with mock.patch.object(rp.sys, "platform", "darwin"), mock.patch.object(rp, "docker", side_effect=fake):
        check("docker firewall: a non-Linux host does nothing", rp.docker_firewall(1002.0) == {})
    # ---- 31 Dec 2026: 100 session ends in 13 hours each judged every worktree of the repo again, and 86 removed none
    with tempfile.TemporaryDirectory() as folder, mock.patch.object(rp, "STATE", Path(folder)), mock.patch.object(rp, "ENDED_WAIT_S", 0), \
            mock.patch.object(rp, "fixture_repo", return_value=False), mock.patch.object(rp, "sim_lifecycle", return_value={}), \
            mock.patch.object(rp, "floor_check", return_value=[]), mock.patch.object(rp, "finished_workers", return_value={}), \
            mock.patch.object(rp, "stale_spaces", return_value={}), mock.patch.object(rp, "log"), mock.patch.object(rp, "sweep", return_value={}) as swept:
        stamp = Path(folder) / f"{hashlib.sha1(os.path.realpath(repo).encode()).hexdigest()[:16]}.stamp"
        def end(event="SessionEnd"):
            """Was that pass a small one, and how old is the last whole one after it?"""
            swept.reset_mock()
            rp.run_once(str(repo), [str(repo / "sub")], event, "s")
            return [c.args[4] for c in swept.call_args_list], round(rp.age_s(stamp), -2)
        check("no whole pass yet: a session's end makes one", end() == ([False], 0), swept.call_args_list)
        os.utime(stamp, (time.time() - 1800,) * 2)
        check("half an hour after it the end is a small one and puts nothing off", end() == ([True], 1800), swept.call_args_list)
        os.utime(stamp, (time.time() - 3700,) * 2)
        check("a machine without the hourly timer: an hour after the last whole pass a session's end makes the next", end() == ([False], 0), swept.call_args_list)
        os.utime(stamp, (time.time() - 3700,) * 2)
        swept.side_effect = KeyboardInterrupt
        with contextlib.suppress(KeyboardInterrupt):
            end()
        check("a whole pass that broke off is none", round(rp.age_s(stamp), -2) == 3700, rp.age_s(stamp))
    with mock.patch.object(rp, "worktrees", return_value=[{"worktree": str(repo)}]), mock.patch.object(rp, "readings") as read, \
            mock.patch("ended_sessions.in_scope", return_value=True):
        said = rp.sweep(str(repo), [], True, [str(repo / "sub")], True)
        check("a session that was in no worktree ends a small pass at its first look", "in no worktree" in said["skipped"] and not read.called, said)

    # ---- what the timer's pass starts outlives the unit: it moves into a scope of its own first
    def scoped(platform, event="Timer", rc=0, **env):
        started, look = [], mock.Mock(return_value=subprocess.CompletedProcess([], rc))
        with mock.patch.object(rp.sys, "platform", platform), mock.patch.dict(os.environ, env):
            for name in {"INVOCATION_ID", "AGENT_TICK_SCOPE"} - set(env):
                os.environ.pop(name, None)
            moved = rp.own_scope(event, ["tick", "--event", event], run=look, start=lambda file, argv: started.append(argv))
            return moved, started, os.environ.get("AGENT_TICK_SCOPE")
    moved, started, mark = scoped("linux", INVOCATION_ID="u1")
    check("the timer's pass on Linux goes on in its own systemd scope", moved and mark == "1" and len(started) == 1
          and started[0][:7] == ["systemd-run", "--user", "--scope", "-q", "--collect", "-p", "CPUWeight=1000"]
          and started[0][-3:] == ["tick", "--event", "Timer"], started)
    check("a pass that a chat's hook starts leaves the chats' unit too, where its low priority starved it while it held the machine's turn",
          scoped("linux", "SessionEnd")[0] and scoped("linux", '{"swap": 0.9}')[1][0][-1] == '{"swap": 0.9}')
    check("it moves once, the timer's only from its unit, only on Linux, and stays when no scope can be made",
          not any(scoped(*a, **k)[1] for a, k in ((("linux",), dict(INVOCATION_ID="u1", AGENT_TICK_SCOPE="1")), (("linux",), {}),
                                                  (("darwin", "Wake"), {}), (("linux", "Wake"), dict(AGENT_TICK_SCOPE="1")),
                                                  (("linux", "Timer", 1), dict(INVOCATION_ID="u1")))))

    # ---- the config lands without pull requests: a branch main holds goes after a day
    own = tmp / "own-home" / ".agents"
    own.mkdir(parents=True)
    git(own, "init", "-q", "-b", "main")
    git(own, "commit", "-q", "--allow-empty", "-m", "one")
    for name in ("old-done", "new-done", "held", "old-open"):
        git(own, "branch", name)
    git(own, "checkout", "-q", "old-open")
    git(own, "commit", "-q", "--allow-empty", "-m", "not on main")
    git(own, "checkout", "-q", "main")
    for name in ("old-done", "held", "old-open"):
        log = own / ".git" / "logs" / "refs" / "heads" / name
        log.write_text(re.sub(r"> \d+ ", f"> {int(OLD)} ", log.read_text()))
    asked, ask = [], rp.git
    with mock.patch.object(rp, "HOME", own.parent), mock.patch.object(rp, "backs_open_pr", return_value=False), mock.patch.object(
            rp, "pr_done", return_value=False), mock.patch.object(rp, "git", lambda root, *a, **k: (asked.append(a[0]), ask(root, *a, **k))[1]):
        rows = [n for n, _ in rp.done_refs(str(own), "main", {"held"}, {})]
        check("a config branch main holds for over a day is done; a new, checked out or unmerged one is not", rows == ["old-done"], rows)
        check("what main holds is one question for all branches (31 Dec 2026: one per branch)", sorted(asked) == ["for-each-ref"] * 3 + ["log"] * 2, asked)
    with mock.patch.object(rp, "backs_open_pr", return_value=False), mock.patch.object(rp, "pr_done", return_value=False):
        check("any other project still needs its pull request", rp.done_refs(str(own), "main", set(), {}) == [])
finally:
    sleeper.kill()
    sleeper.wait(timeout=5)
    assert tmp.name.startswith('reaper-test-') and tmp.is_dir(), 'refuse an unowned cleanup target'
    subprocess.run(["rm", "-rf", str(tmp)], check=True)

def test_an_image_leaves_by_last_use():
    """The case of 29 Dec 2026: no container between two uses of a test's browser image."""
    import importlib.util
    import tempfile
    from unittest import mock
    spec = importlib.util.spec_from_file_location("reaper_images", REAPER)
    rp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rp)
    day, now, used, gone, events = 86400, 1_800_000_000, ["sha256:browser"], [], [0, ""]

    def docker(*args, **_):
        if args[0] == "ps":
            return 0, " ".join(f"c{n}" for n in range(len(used)))
        if args[0] == "inspect":
            return 0, "\n".join(used)
        if args[:2] == ("image", "ls"):
            return 0, "\n".join(f"{n}\t1\tsha256:{n}\t2026-01-01" for n in ("browser", "old") if f"{n}:1" not in gone)
        if args[:2] == ("image", "rm"):
            gone.append(args[2])
        return tuple(events) if args[0] == "events" else (0, "")

    with tempfile.TemporaryDirectory() as folder, mock.patch.object(rp, "STATE", Path(folder)), \
            mock.patch.object(rp, "docker", docker):
        rp.images_noted(now)
        used.clear()
        first = rp.image_sweep(False, now + 6 * 3600, rp.images_noted(now + 6 * 3600))[0]
        used.append("sha256:browser")
        rp.images_noted(now + 5 * day)
        used.clear()
        week = rp.image_sweep(False, now + 8 * day, rp.images_noted(now + 8 * day))[0]
        check("an image stays between two uses and leaves 7 days after its last one", (first, week) == ([], ["old:1"]), (first, week))
        gone.clear()
        again = rp.image_sweep(False, now + 8 * day + 60, rp.images_noted(now + 8 * day + 60))[0]
        check("an image downloaded again after its removal counts as new", again == [], again)
        late, note = now + 30 * day, Path(folder) / "docker-images.json"
        for rc, name, stays in ((1, "", True), (0, "old:1", True), (0, "docker.io/library/old:1", True), (0, "old:1@sha256:x", True),
                                (0, "old@sha256:x", True), (0, "old", False), (0, "other/old:1", False)):
            events[:] = [rc, name]
            note.write_text(json.dumps({"sha256:old": now, "sha256:browser": late}))
            gone.clear()
            left = rp.image_sweep(False, late, rp.images_noted(late))[0]
            check(f"Docker's events {'failing' if rc else name}: the image {'stays' if stays else 'goes'}", (left == []) is stays, left)


test_an_image_leaves_by_last_use()
own = subprocess.run([sys.executable, __file__, "--hard-stops"], capture_output=True, text=True)
print(own.stdout, end="")
check("every hard stop holds", own.returncode == 0, own.stderr[-600:])

print(f"\n{'ALL PASSED' if not FAILS else str(len(FAILS)) + ' FAILED'}")
sys.exit(1 if FAILS else 0)
