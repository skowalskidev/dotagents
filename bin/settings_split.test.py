#!/usr/bin/env python3
"""bin/settings_split.py: a tool-written autoMode block in the tracked settings.json moves to the untracked
machine file, the tracked file returns to HEAD and live main ends 0 behind origin; a changed committed key is
reported, never moved."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("ss", HERE / "settings_split.py")
ss = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ss)
fails = []


def check(ok, msg):
    if not ok:
        fails.append(msg)


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)


with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    origin, live, other = d / "origin.git", d / "live", d / "other"
    sh(d, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    sh(d, "git", "clone", "-q", str(origin), str(live))
    for repo in (live,):
        sh(repo, "git", "config", "user.email", "t@example.invalid"); sh(repo, "git", "config", "user.name", "t")
    (live / "settings.json").write_text(json.dumps({"hooks": {}, "model": "x"}, indent=2) + "\n")
    sh(live, "git", "add", "-A"); sh(live, "git", "commit", "-qm", "seed"); sh(live, "git", "push", "-q", "origin", "HEAD:main")
    sh(live, "git", "branch", "-q", "--set-upstream-to=origin/main")
    sh(d, "git", "clone", "-q", str(origin), str(other))
    sh(other, "git", "config", "user.email", "t@example.invalid"); sh(other, "git", "config", "user.name", "t")
    (other / "notes.md").write_text("new\n"); sh(other, "git", "add", "-A"); sh(other, "git", "commit", "-qm", "ahead")
    sh(other, "git", "push", "-q", "origin", "HEAD:main")
    sh(live, "git", "fetch", "-q")
    data = json.loads((live / "settings.json").read_text())
    data["autoMode"] = {"environment": "fixture-org", "soft_deny": ["fixture"]}
    (live / "settings.json").write_text(json.dumps(data, indent=2) + "\n")
    machine = d / "cfg" / "claude-settings.local.json"
    moved, blockers = ss.split(live, machine)
    check(moved == ["autoMode"] and not blockers, f"split: moved={moved} blockers={blockers}")
    check(json.loads(machine.read_text()).get("autoMode", {}).get("environment") == "fixture-org", "machine file lacks autoMode")
    check(oct(machine.stat().st_mode & 0o777) == "0o600", f"machine file mode {oct(machine.stat().st_mode & 0o777)}")
    check("autoMode" not in (live / "settings.json").read_text(), "tracked settings.json still holds autoMode")
    problem = ss.activate(live)
    behind = subprocess.run(["git", "rev-list", "--count", "HEAD..@{upstream}"], cwd=live, capture_output=True, text=True).stdout.strip()
    check(problem == "" and behind == "0", f"activate: problem={problem!r} behind={behind}")
    # The session start repairs the links itself; the activation after it does so again only when commits came in (26 Dec 2026).
    (live / "bin").mkdir()
    (live / "bin/agents-link.sh").write_text('echo x >> "$AGENT_HOME/../repairs"\n')
    repairs = lambda: len((d / "repairs").read_text().split()) if (d / "repairs").exists() else 0  # noqa: E731
    check(ss.activate(live, links_done=True) == "" and repairs() == 0, "links repaired twice in one session start")
    check(ss.activate(live) == "" and repairs() == 1, "an activation by itself must repair the links")
    (other / "notes.md").write_text("newer\n"); sh(other, "git", "commit", "-qam", "more"); sh(other, "git", "push", "-q", "origin", "HEAD:main")
    sh(live, "git", "fetch", "-q")
    check(ss.activate(live, links_done=True) == "" and repairs() == 2, "commits that came in must be followed by a link repair")
    data = json.loads((live / "settings.json").read_text()); data["model"] = "changed"
    (live / "settings.json").write_text(json.dumps(data, indent=2) + "\n")
    moved, blockers = ss.split(live, machine)
    check(moved == [] and blockers and "model" in blockers[0] and "/sk:agent-config-update" in blockers[0],
          f"a changed committed key: moved={moved} blockers={blockers}")
    check(ss.activate(live).startswith(f"{live} has uncommitted"), "activate ran over a dirty tracked file")

def test_landed_pick_does_not_block_activation():
    """A tool-written pick that upstream already holds gives way to the landed file; any other edit is kept."""
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        origin, live, other = d / "origin.git", d / "live", d / "other"
        sh(d, "git", "init", "-q", "--bare", "-b", "main", str(origin))
        sh(d, "git", "clone", "-q", str(origin), str(live))
        write = lambda repo, value: (repo / "settings.json").write_text(json.dumps(value, indent=2) + "\n")  # noqa: E731
        read = lambda: json.loads((live / "settings.json").read_text())  # noqa: E731
        base = {"hooks": {}, "model": "old"}
        write(live, base)
        name = ("git", "-c", "user.email=t@example.invalid", "-c", "user.name=t")
        sh(live, "git", "add", "-A"); sh(live, *name, "commit", "-qm", "seed"); sh(live, "git", "push", "-q", "origin", "HEAD:main")
        sh(live, "git", "branch", "-q", "--set-upstream-to=origin/main")
        sh(d, "git", "clone", "-q", str(origin), str(other))
        landed = {"hooks": {}, "model": "new", "modelSettings": {"a": {"effortLevel": "high"}, "b": {"effortLevel": "high"}}}
        write(other, landed)
        sh(other, *name, "commit", "-qam", "land the pick"); sh(other, "git", "push", "-q", "origin", "HEAD:main")
        sh(live, "git", "fetch", "-q")
        for why, edit in (("a value upstream lacks", {**base, "model": "third"}),
                          ("a removal upstream lacks", {"model": "new"})):
            write(live, edit)
            check(ss.activate(live) != "" and read() == edit, f"activation dropped {why}")
        pick = {**base, "model": "new", "modelSettings": {"a": {"effortLevel": "high"}}}
        write(live, pick)
        # The pick stays live while activation cannot finish: another dirty file, a refused fast-forward, a local commit.
        note = live / "note.txt"
        note.write_text("a\n"); sh(live, "git", "add", "note.txt")
        check(ss.activate(live) != "" and read() == pick, "a second changed file cost the live pick")
        sh(live, "git", "rm", "-qf", "note.txt")
        real_git = ss.git
        ss.git = lambda repo, *a: subprocess.CompletedProcess(a, 1, "", "refused") if a[0] == "merge" else real_git(repo, *a)
        problem = ss.activate(live)
        ss.git = real_git
        check("refused" in problem and read() == pick, f"a refused fast-forward cost the live pick: {problem!r}")
        ahead = d / "ahead"
        sh(d, "git", "clone", "-q", str(origin), str(ahead))
        write(ahead, {**landed, "model": "unpushed"})
        sh(ahead, *name, "commit", "-qam", "unpushed")
        write(ahead, landed)
        check(ss.activate(ahead) != "" and json.loads((ahead / "settings.json").read_text()) == landed,
              "an unpushed commit cost the live pick")
        problem = ss.activate(live)
        check(problem == "" and read() == landed, f"a pick that already landed still blocks activation: {problem!r}")


test_landed_pick_does_not_block_activation()


def test_new_sql_files_run_by_themselves_only_where_there_is_a_database():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        repo, connection = d / "repo", d / "config-db"
        name = ("git", "-c", "user.email=t@example.invalid", "-c", "user.name=t")
        sh(d, "git", "init", "-q", "-b", "main", str(repo)); (repo / "supabase/migrations").mkdir(parents=True); connection.mkdir()
        shas = []
        for file in ("a.txt", "b.txt", "supabase/migrations/0009_new.sql"):
            (repo / file).write_text("x\n"); sh(repo, "git", "add", file); sh(repo, *name, "commit", "-qm", file)
            shas.append(ss.git(repo, "rev-parse", "HEAD").stdout.strip())
        check(ss.database_waits(repo, shas[0], connection) == "", "a machine without a database hears nothing")
        (connection / "pg_service.conf").write_text("")
        import config_db_setup, config_home
        poked = []
        with mock.patch.object(config_db_setup, "poke", lambda root: poked.append(1)), mock.patch.object(config_home, "is_home", lambda: (False, "a test")):
            check("the home machine runs them" in ss.database_waits(repo, shas[0], connection) and not poked, "a server leaves them to the home machine")
        with mock.patch.object(config_db_setup, "poke", lambda root: poked.append(1)), mock.patch.object(config_home, "is_home", lambda: (True, "a test")):
            check("1 changed SQL file(s); they run now" in ss.database_waits(repo, shas[0], connection), "new SQL files run by themselves")
            check(ss.database_waits(repo, shas[2], connection) == "" and poked == [1], "nothing new, nothing run")


def test_a_landing_that_brings_an_sql_file_starts_it():
    """29 Dec 2026: a landing activates at once, so no session start after it saw the new file and nothing ran it."""
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        origin, live, other, connection = d / "origin.git", d / "live", d / "other", d / "config-db"
        name = ("git", "-c", "user.email=t@example.invalid", "-c", "user.name=t")
        connection.mkdir(); (connection / "pg_service.conf").write_text("")
        sh(d, "git", "init", "-q", "--bare", "-b", "main", str(origin))
        sh(d, "git", "clone", "-q", str(origin), str(other))
        (other / "a.txt").write_text("x\n"); sh(other, "git", "add", "-A"); sh(other, *name, "commit", "-qm", "seed"); sh(other, "git", "push", "-q", "origin", "HEAD:main")
        sh(d, "git", "clone", "-q", str(origin), str(live))
        (other / "supabase/migrations").mkdir(parents=True); (other / "supabase/migrations/0009_new.sql").write_text("x\n")
        sh(other, "git", "add", "-A"); sh(other, *name, "commit", "-qm", "sql"); sh(other, "git", "push", "-q", "origin", "HEAD:main")
        sh(live, "git", "fetch", "-q")
        import config_db_setup, config_home
        poked = []
        with mock.patch.dict(os.environ, {"CONFIG_DB_HOME": str(connection)}), mock.patch.object(config_db_setup, "poke", lambda root: poked.append(Path(root))), \
                mock.patch.object(config_home, "is_home", lambda: (True, "a test")):
            check(ss.activate(live) == "" and poked == [live], f"the activation of a landing runs its SQL files: {poked}")
            check(ss.activate(live) == "" and len(poked) == 1, "an activation with nothing new runs nothing")


test_a_landing_that_brings_an_sql_file_starts_it()

test_new_sql_files_run_by_themselves_only_where_there_is_a_database()


def test_every_kind_of_copy_learns_of_an_update():
    """A clone takes it by itself, a fork is told and keeps its own changes, a clone with own commits gets the command."""
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        name = ("git", "-c", "user.email=t@example.invalid", "-c", "user.name=t")
        source, fork, work = d / "source.git", d / "fork.git", d / "work"

        def change(repo, file):
            (repo / file).write_text("x\n"); sh(repo, "git", "add", file); sh(repo, *name, "commit", "-qm", file)

        def start(repo):
            done = subprocess.run([sys.executable, str(HERE / "settings_split.py"), "session-start", "--repo", str(repo)], capture_output=True,
                                  text=True, env={**os.environ, "HOME": str(d), "AGENT_MACHINE_SETTINGS": str(d / "machine.json")})
            check(done.returncode == 0, f"session-start: {done.stderr[-300:]}")
            return done.stdout
        sh(d, "git", "init", "-q", "--bare", "-b", "main", str(source)); sh(d, "git", "clone", "-q", str(source), str(work))
        (work / "settings.json").write_text("{}\n"); sh(work, "git", "add", "settings.json"); change(work, "one"); sh(work, "git", "push", "-q", "origin", "HEAD:main")
        sh(d, "git", "clone", "-q", "--bare", str(source), str(fork))
        for repo, home in (("clone", source), ("own", source), ("forked", fork), ("no-upstream", fork)):
            sh(d, "git", "clone", "-q", str(home), str(d / repo))
        sh(d / "forked", "git", "remote", "add", "upstream", str(source))
        change(d / "own", "mine"); change(d / "forked", "mine"); sh(d / "forked", *name, "push", "-q", "origin", "HEAD:main")
        change(work, "two"); sh(work, "git", "push", "-q", "origin", "HEAD:main")
        out = start(d / "clone")
        check((d / "clone/two").exists() and "0 behind" in out and "BLOCKER" not in out, f"a clone updates by itself: {out}")
        missed = d / "missed"   # this copy was away when the landing was pushed
        sh(d, "git", "clone", "-q", str(source), str(missed)); sh(missed, "git", "reset", "-q", "--hard", "HEAD~1")
        look = lambda: subprocess.run([sys.executable, str(HERE / "settings_split.py"), "catch-up", "--repo", str(missed)], capture_output=True, text=True,  # noqa: E731
                                      env={**os.environ, "HOME": str(d)}).stdout
        (missed / ".git/.last-config-fetch").touch()
        look()
        check(not (missed / "two").exists(), "a copy that looked just now does not look again")
        os.utime(missed / ".git/.last-config-fetch", (1, 1))
        said = look()
        check((missed / "two").exists() and "->" in said, f"catch-up brings a missed landing: {said}")
        out = start(d / "own")
        check("BLOCKER" in out and "1 commit(s) of its own" in out and "merge origin/main" in out and (d / "own/mine").exists(), f"own commits: {out}")
        out = start(d / "forked")
        check("1 new change(s) in the repo this fork came from" in out and "merge upstream/main" in out and "BLOCKER" not in out, f"a fork is told: {out}")
        check(not (d / "forked/two").exists(), "nothing merges into a fork by itself")
        sh(d / "forked", *name, "merge", "-q", "--no-edit", "upstream/main")
        check((d / "forked/two").exists() and (d / "forked/mine").exists() and ss.from_upstream(d / "forked") == "", "the printed command takes it and keeps the owner's change")
        check("this fork" not in start(d / "no-upstream"), "without an upstream remote nothing is said")


def test_a_look_leaves_how_far_the_live_copy_is_behind():
    with tempfile.TemporaryDirectory() as d:
        d, log = Path(d), Path(d) / "log.jsonl"
        sh(d, "git", "init", "-q", "--bare", "-b", "main", str(d / "origin")); sh(d, "git", "clone", "-q", str(d / "origin"), str(d / "live"))
        name = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        for n in "ab":
            sh(d / "live", "git", *name, "commit", "-q", "--allow-empty", "-m", n)
        sh(d / "live", "git", "push", "-q", "-u", "origin", "HEAD:main"); sh(d / "live", "git", "reset", "-q", "--hard", "HEAD~1")
        with mock.patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(log)):
            ss.note_behind(d / "live", "start")
            check(not log.exists(), "a copy that is not this machine's live one leaves no row")
            with mock.patch.object(ss, "REPO", d / "live"):
                ss.note_behind(d / "live", "catch-up")
        row = json.loads(log.read_text())
        check((row["t"], row["look"], row["behind"]) == ("config-behind", "catch-up", 1), f"the row says how far behind: {row}")


test_every_kind_of_copy_learns_of_an_update()
test_a_look_leaves_how_far_the_live_copy_is_behind()

# The fetch runs at most once per FETCH_EVERY_S per machine; the version line names sha and lag;
# remotes fast-forwards each registered remote over ssh and reports one that failed.
with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    origin, live = d / "origin.git", d / "live"
    sh(d, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    sh(d, "git", "clone", "-q", str(origin), str(live))
    sh(live, "git", "config", "user.email", "t@example.invalid"); sh(live, "git", "config", "user.name", "t")
    (live / "a").write_text("a\n"); sh(live, "git", "add", "-A"); sh(live, "git", "commit", "-qm", "a")
    sh(live, "git", "push", "-q", "origin", "HEAD:main"); sh(live, "git", "branch", "-q", "--set-upstream-to=origin/main")
    check(ss.fetch_if_due(live, every_s=600, now=1000.0) is True, "the first fetch did not run")
    check(ss.fetch_if_due(live, every_s=600, now=1300.0) is False, "a second fetch inside 10 minutes ran")
    check(ss.fetch_if_due(live, every_s=600, now=1700.0) is True, "a fetch after 10 minutes did not run")
    check("(0 behind origin/main) · role " in ss.version(live), f"version line {ss.version(live)!r}")

calls = []
def fake_run(argv, **kw):
    calls.append(argv)
    class R: pass
    r = R(); r.returncode = 0 if argv[-2] == "box" else 255
    r.stdout = "abc1234 -> def5678\n" if r.returncode == 0 else ""; r.stderr = "" if r.returncode == 0 else "unreachable"
    return r
import machine_allocator as ma
real = ma.read_registry
ma.read_registry = lambda: {"machines": [{"name": "mac", "local": True}, {"name": "box", "ssh": "box"},
                                         {"name": "gone", "ssh": "gone"}]}
try:
    from unittest.mock import patch
    import connector_registry
    with patch.object(connector_registry, 'export_catalogs', return_value=[]):
        rows = dict(ss.remotes(run=fake_run))
finally:
    ma.read_registry = real
check(rows.get("box") == "abc1234 -> def5678" and rows.get("gone", "").startswith("not updated")
      and "mac" not in rows and all("--ff-only" in c[-1] for c in calls), f"remotes {rows} {calls}")

# A landing never contacts a machine Simon ruled out, and the first one after he allows it catches it up by itself.
def landing(runs):
    calls = []
    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "abc1234 -> def5678\nstopped\n" if "touch" in argv[-1] else "abc1234 -> def5678\n", "")
    ma.read_registry = lambda: {"machines": [{"name": "out", "ssh": "out", "runs": runs}, {"name": "box", "ssh": "box"}]}
    try:
        with patch.object(connector_registry, 'export_catalogs', return_value=[]):
            return dict(ss.remotes(run=run)), list(calls), ss.stop_cleanup("out", run=run)
    finally:
        ma.read_registry = real
rows, sent, stop = landing(["none"])
check(rows == {"out": "skipped: ruled out", "box": "abc1234 -> def5678"} and [c[-2] for c in sent] == ["box"], f"ruled out: {rows} {sent}")
check(stop == "not told: skipped: ruled out", f"a ruled-out machine was contacted to tell it so: {stop}")
rows, sent, stop = landing(None)
check(rows["out"] == "abc1234 -> def5678" and "rm -f ~/.config/agents/ruled-out" in sent[0][-1] and stop.startswith("its cleanup is stopped"),
      f"allowed again: {rows} {stop}")

# Remote activation carries only a generated work metadata projection on stdin.
from unittest.mock import patch
import connector_registry
import machine_allocator
calls = []
def catalog_run(cmd, **kw):
    calls.append((cmd, kw))
    return subprocess.CompletedProcess(cmd, 0, 'old -> new\n', '')
with patch.object(machine_allocator, 'read_registry', return_value={'machines': [{'name': 'box', 'ssh': 'box'}]}), \
     patch.object(connector_registry, 'record_delivery'), \
     patch.object(connector_registry, 'export_catalogs', return_value=[{'boundary': 'work'}]):
    rows = ss.remotes(run=catalog_run)
    assert rows == [('box', 'old -> new')], rows
    assert json.loads(calls[0][1]['input']) == [{'boundary': 'work'}]
    assert 'catalog-import' in calls[0][0][-1]

# A machine that has not confirmed the current project settings is named at a home session start and gets them.
from types import SimpleNamespace
import config_home
docs = [{'boundary': 'work', 'projects': {'shop': {'match': ['x/shop'], 'ignoreProjectInstructions': True}}}]
fleet = {'machines': [{'name': 'mac', 'local': True}, {'name': 'box', 'ssh': 'box-ssh'}, {'name': 'far', 'ssh': 'far'}]}
sent = []
def settings_run(cmd, **kw):
    sent.append((cmd, kw.get('input')))
    return SimpleNamespace(returncode=int('far' in cmd[0]), stdout='', stderr='')
with tempfile.TemporaryDirectory() as tmp, \
     patch.object(connector_registry, 'delivery_path', return_value=Path(tmp) / 'delivered.json'), \
     patch.object(connector_registry, 'export_catalogs', side_effect=lambda: json.loads(json.dumps(docs))), \
     patch.object(machine_allocator, 'read_registry', return_value=fleet), \
     patch.object(machine_allocator, 'is_ruled_out', return_value=False), \
     patch.object(machine_allocator, 'ssh_argv', side_effect=lambda m, timeout=0: [m['ssh']]), \
     patch.object(config_home, 'is_home', return_value=(True, '')) as home:
    behind = lambda: [m['name'] for m in ss.machines_behind_on_settings()]
    check(behind() == ['box', 'far'], f'both lack the settings: {behind()}')
    check(ss.send_settings(run=settings_run) == [('box', True), ('far', False)], 'a machine that failed is reported')
    check(json.loads(sent[0][1]) == docs and behind() == ['far'], f'the one that failed stays behind: {behind()}')
    docs[0]['projects']['shop']['ignoreProjectInstructions'] = False
    check(behind() == ['box', 'far'], 'a changed setting makes every machine behind again')
    connector_registry.record_delivery('box-ssh', docs)   # a worker start delivers by the ssh name
    check(behind() == ['far'], 'a worker start counts as a delivery')
    docs[0].setdefault('routes', {})['shop/new-route'] = {'provider': 'shop', 'route': 'new-route'}
    check(behind() == ['box', 'far'], 'a new route alone makes every machine behind')
    connector_registry.record_delivery('box-ssh', docs)
    home.return_value = (False, '')
    check(behind() == [] and ss.send_settings(run=settings_run) == [], 'only the home machine sends')
print('settings_split catalog sync: PASS')

for f in fails:
    print("FAIL", f)
print("settings_split: " + ("PASS" if not fails else "FAIL (%d)" % len(fails)))
sys.exit(1 if fails else 0)
