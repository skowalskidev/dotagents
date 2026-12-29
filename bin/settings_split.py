#!/usr/bin/env python3
"""Keep the live config checkout activatable: move tool-written settings out of the tracked
settings.json, then fast-forward live main and repair the host links.

Why: Claude Code wrote an `autoMode` block (naming a work org and a cloud project) into
~/.claude/settings.json, a link to the tracked ~/.agents/settings.json. It could not be committed (the
repo is public), and the dirty file stopped every fast-forward: live main sat 22 commits behind origin
for hours while each session start reported "uncommitted / not activated" (2026-12-02).

The untracked home: Claude Code reads no user-level settings.local.json; the one untracked user-level
layer is `--settings <file>` (https://code.claude.com/docs/en/settings), and `autoMode` is allowed only
in user or managed settings, so a project's .claude/settings.local.json cannot hold it. Tool-written
keys therefore move to a per-machine file outside every repo, MACHINE (default
~/.config/agents/claude-settings.local.json, mode 600), which bin/claude-launch.py passes with
--settings. This is the dotfile managers' split of shared tracked files from per-machine values
(chezmoi keeps machine data in its own untracked config; the ~/.zshrc.local / ~/.gitconfig.local
pattern).

  settings_split.py session-start [--repo R]   split, then activate; prints one line per action or
                                               blocker (hooks/config-status.sh shows them)
  settings_split.py activate [--repo R]        fast-forward live main to its upstream and run
                                               agents-link.sh repair; exit 1 with the reason if it can't
                                               (bin/config-land-check.py runs it after every landing)
  settings_split.py catch-up [--repo R]        fetch when nobody did for CATCH_UP_EVERY_S, then activate: started by an agent at
                                               work (bin/rules_reread.py catch_up), for a landing whose push missed this machine
  settings_split.py version [--repo R]         "config <sha> (N behind origin/main)" for this machine
  settings_split.py stop-cleanup MACHINE      no cleanup there any more; run it before its registry row says runs none
  settings_split.py send-settings              send the private project settings to each machine that lacks the newest
  settings_split.py remotes                    fast-forward ~/.agents on every registered remote machine
  settings_split.py sql-waits SHA [--repo R]   start the SQL files that came in since SHA (the home machine only)
                                               (bin/machine_allocator.py registry) over ssh and repair its
                                               links; one line per machine (the lander runs it)

Keeping every machine current is chezmoi's `update` model, pull and apply as one step, run often
(https://github.com/twpayne/chezmoi): here at every session start (a fetch at most once per FETCH_EVERY_S per
machine, bounded by FETCH_TIMEOUT_S) and after every landing, applied only as a fast-forward of a clean main.
Event-driven: no cron, no daemon.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402

REPO = Path(os.environ.get("AGENT_HOME", Path.home() / ".agents"))
FETCH_EVERY_S = 600
FETCH_TIMEOUT_S = 6
CATCH_UP_EVERY_S = 1800
MACHINE = Path(os.environ.get("AGENT_MACHINE_SETTINGS",
                              Path.home() / ".config/agents/claude-settings.local.json"))


def git(repo, *args, check=False):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(r.stderr.strip() or r.stdout.strip())
    return r


def split(repo=REPO, machine=MACHINE):
    """(moved keys, blocker lines). Keys the working settings.json added on top of HEAD's move to the
    machine file and the tracked file returns to HEAD. A committed key whose value changed is ambiguous
    (a real edit or a tool write): reported with the exact fix, never moved or committed."""
    path = Path(repo) / "settings.json"
    shown = git(repo, "show", "HEAD:settings.json")
    if shown.returncode or not path.exists():
        return [], []
    committed_text = shown.stdout
    if path.read_text() == committed_text:
        return [], []
    try:
        committed, live = json.loads(committed_text), json.loads(path.read_text())
    except ValueError as error:
        return [], [f"settings.json does not parse ({error}); fix: git -C {repo} diff settings.json"]
    added = {k: v for k, v in live.items() if k not in committed}
    changed = sorted(k for k in live if k in committed and live[k] != committed[k])
    removed = sorted(k for k in committed if k not in live)
    if changed or removed:
        keys = ", ".join(changed + removed)
        return [], [f"settings.json changes committed key(s) {keys}: move a machine-only value to {machine} "
                    f"and run `git -C {repo} checkout -- settings.json`, or land the edit through "
                    "/sk:agent-config-update"]
    if not added:
        return [], []
    machine = Path(machine)
    merged = json.loads(machine.read_text()) if machine.exists() else {}
    merged.update(added)
    machine.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(machine, json.dumps(merged, indent=2) + "\n", mode=0o600)
    path.write_text(committed_text)
    return sorted(added), []


def _leaves(value, path=()):
    """{key path: value} of a settings object; a list or an empty object is one value."""
    if not isinstance(value, dict) or not value:
        return {path: value}
    return {p: v for k, child in value.items() for p, v in _leaves(child, path + (k,)).items()}


def landed_edit(repo=REPO):
    """The text of an edited settings.json when a fast-forward brings every one of its edits, else None. Reads only.

    A model or effort pick writes tracked keys, so the landing that carries the pick was itself refused activation
    (2026-12-22). None when upstream lacks an edit (a removal included), when another tracked file is changed or
    anything is staged, and when main has an unpushed commit: then no fast-forward would bring the edit back."""
    path = Path(repo) / "settings.json"
    if git(repo, "status", "--porcelain", "--untracked-files=no").stdout.rstrip("\n") != " M settings.json":
        return None
    if git(repo, "rev-list", "--left-right", "--count", "HEAD...@{upstream}").stdout.split()[:1] != ["0"]:
        return None
    try:
        head, landed = (_leaves(json.loads(git(repo, "show", f"{rev}:settings.json").stdout))
                        for rev in ("HEAD", "@{upstream}"))
        text = path.read_text()
        live = _leaves(json.loads(text))
    except (OSError, ValueError):
        return None
    absent = object()
    edits = [p for p in {**head, **live} if live.get(p, absent) != head.get(p, absent)]
    if not edits or any(live.get(p, absent) != landed.get(p, absent) for p in edits):
        return None
    return text


def activate(repo=REPO, links_done=False):
    """'' when live main equals its upstream after a fast-forward and the link repair, else the blocker.
    links_done: the caller has just repaired the links, so only a fast-forward here asks for it again."""
    repo = Path(repo)
    if git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip() != "main":
        return f"{repo} is not on main; fix: git -C {repo} switch main"
    head, saved = git(repo, "rev-parse", "HEAD").stdout, landed_edit(repo)
    if saved is not None and git(repo, "checkout", "--", "settings.json").returncode:
        saved = None
    if git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        return (f"{repo} has uncommitted tracked changes; fix: settings_split.py session-start, or "
                f"git -C {repo} diff to see them")
    behind, was = git(repo, "rev-list", "--count", "HEAD..@{upstream}").stdout.strip() or "0", head.strip()
    if behind != "0":
        ff = git(repo, "merge", "--ff-only", "--quiet", "@{upstream}")
        if ff.returncode:
            if saved is not None and git(repo, "rev-parse", "HEAD").stdout == head:
                (repo / "settings.json").write_text(saved)  # nothing landed, so the live pick stays in force
            own = git(repo, "rev-list", "--count", "@{upstream}..HEAD").stdout.strip()
            if own not in ("", "0"):
                return (f"{repo} has {own} commit(s) of its own and {behind} new one(s) wait on origin; "
                        f"fix: git -C {repo} merge origin/main, then push yours")
            return f"fast-forward of {repo} failed: {ff.stderr.strip()}"
        # Every way new commits arrive passes here: a landing activates at once, so a session start after it sees nothing new.
        try:
            if waiting := database_waits(repo, was):
                print(waiting)
        except Exception as why:  # side work: the update itself is in, and the nightly job runs what was missed
            print(f"config database: the new SQL files were not started: {type(why).__name__}: {why}", file=sys.stderr)
    link = repo / "bin" / "agents-link.sh"
    if link.exists() and not (links_done and behind == "0"):
        r = subprocess.run(["bash", str(link), "repair"], capture_output=True, text=True,
                           env=dict(os.environ, AGENT_HOME=str(repo)))
        if r.returncode:
            return f"agents-link.sh repair failed: {(r.stderr or r.stdout).strip()[:200]}"
    return ""


def upstream_remote(repo=REPO):
    """["upstream"] in a fork that names the repo it came from (GitHub's own name for it), else []."""
    return ["upstream"] if "upstream" in git(repo, "remote").stdout.split() else []


def from_upstream(repo=REPO):
    """What a fork's owner has not taken yet, with the command; '' when there is nothing. A fork holds its owner's own choices and
    this repo's hooks run by themselves, so its owner merges: nothing here does."""
    new = git(repo, "rev-list", "--count", "HEAD..upstream/main").stdout.strip() if upstream_remote(repo) else ""
    return (f"{new} new change(s) in the repo this fork came from. Read: git -C {repo} log -p HEAD..upstream/main; "
            f"take: git -C {repo} merge upstream/main") if new not in ("", "0") else ""


def fetch_if_due(repo=REPO, every_s=FETCH_EVERY_S, timeout_s=FETCH_TIMEOUT_S, now=None):
    """Fetch origin at most once per every_s on this machine (a stamp in the Git dir), bounded by timeout_s, so
    many session starts do not each reach GitHub. True when a fetch ran and succeeded."""
    import time
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    if not common:
        return False
    stamp = Path(common) / ".last-config-fetch"
    now = time.time() if now is None else now
    if stamp.exists() and now - stamp.stat().st_mtime < every_s:
        return False
    stamp.touch()
    os.utime(stamp, (now, now))
    try:
        r = subprocess.run(["git", "-C", str(repo), "fetch", "--quiet", "--multiple", "--jobs=2", "origin", *upstream_remote(repo)],
                           capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return False
    return r.returncode == 0


def database_waits(repo, was, folder=None):
    """Runs the SQL files that the update since `was` brought, where this machine has a config database; what it did, else ''. Only the
    home machine runs them, once for all, in the background (references/config-database.md)."""
    folder = Path(folder or os.environ.get("CONFIG_DB_HOME") or Path.home() / ".config/agents/config-db")
    files = git(repo, "diff", "--name-only", was, "HEAD", "--", "supabase/migrations").stdout.split() if was else []
    if not files or not (folder / "pg_service.conf").exists():
        return ""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import config_db_setup
    import config_home
    said = f"config database: this update brought {len(files)} changed SQL file(s); "
    if not config_home.is_home()[0]:
        return said + "the home machine runs them"
    config_db_setup.poke(repo)
    return said + "they run now in the background, `python3 ~/.agents/bin/config_db_setup.py check` shows the result"


def role():
    """This machine's role from the machine registry (bin/machine_allocator.py this_role), or 'unregistered'."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import machine_allocator
        return machine_allocator.this_role() or "unregistered"
    except Exception:
        return "unregistered"


def version(repo=REPO):
    sha = git(repo, "rev-parse", "--short", "HEAD").stdout.strip() or "?"
    behind = git(repo, "rev-list", "--count", "HEAD..@{upstream}").stdout.strip() or "?"
    return f"config {sha} ({behind} behind origin/main) · role {role()}"


def note_behind(repo, look):
    """One row per look: how many landed changes this machine still lacks after it (`Acceptance:` of the sync net). Only the live copy counts."""
    behind = git(repo, "rev-list", "--count", "HEAD..@{upstream}").stdout.strip()
    if behind.isdigit() and Path(repo).resolve() == Path(REPO).resolve():
        import orchestrator_log
        orchestrator_log.signal("config-behind", look=look, behind=int(behind))


def remotes(run=subprocess.run):
    """Fast-forward ~/.agents on each registered remote machine and repair its links; [(name, line)]. A machine Simon
    ruled out or put to sleep is not contacted; the first landing after he allows it brings it up to date and lifts its cleanup stop."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import machine_allocator
        machines = [m for m in machine_allocator.read_registry().get("machines", []) if not m.get("local") and m.get("ssh")]
    except Exception as error:
        return [("registry", f"unreadable: {error}")]
    import connector_registry
    documents = connector_registry.export_catalogs()
    catalogs = json.dumps(documents)
    script = ("rm -f ~/.config/agents/ruled-out; cd ~/.agents && b=$(git rev-parse --short HEAD) && git pull --ff-only -q && "
              "bash bin/agents-link.sh repair >/dev/null 2>&1 && "
              "{ python3 bin/settings_split.py sql-waits \"$b\" >/dev/null 2>&1 || true; } && "  # a pull is no activation: the home machine may be this one
              "python3 bin/connector_registry.py catalog-import >/dev/null && echo \"$b -> $(git rev-parse --short HEAD)\"")
    out = []
    for m in machines:
        if why := machine_allocator.closed(m):
            out.append((m["name"], why))
            continue
        try:
            r = run(machine_allocator.ssh_argv(m, timeout=10) + [script],
                    capture_output=True, text=True, timeout=90, input=catalogs)
            line = r.stdout.strip().splitlines()[-1] if r.returncode == 0 and r.stdout.strip() else \
                f"not updated: {(r.stderr or r.stdout).strip()[:160]}"
            if documents and not line.startswith("not updated"):
                connector_registry.record_delivery(m["name"], documents)
        except Exception as error:
            line = f"not updated: {error}"
        out.append((m["name"], line))
    return out


def machines_behind_on_settings():
    """[machine] that has not confirmed the current project settings of the private registry; [] anywhere but at home."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import config_home
        import connector_registry
        import machine_allocator
        if not config_home.is_home()[0]:
            return []
        documents, seen = connector_registry.export_catalogs(), connector_registry.read_deliveries()
        now = connector_registry.settings_digest(documents)
        return [m for m in machine_allocator.read_registry().get("machines", []) if documents and not m.get("local") and m.get("ssh")
                and not machine_allocator.is_ruled_out(m) and now not in (seen.get(m["name"]), seen.get(m["ssh"]))]
    except Exception:  # a registry that cannot be read is named by its own checks
        return []


def send_settings(run=subprocess.run):
    """Send them; [(name, sent)]. Runs in the background of a home session start, so an edit needs no landing to travel."""
    behind, out = machines_behind_on_settings(), []
    if behind:
        import connector_registry
        import machine_allocator
        documents = connector_registry.export_catalogs()
    for m in behind:
        try:
            sent = run(machine_allocator.ssh_argv(m, timeout=8) + ["python3 ~/.agents/bin/connector_registry.py catalog-import"],
                       capture_output=True, text=True, timeout=30, input=json.dumps(documents)).returncode == 0
        except (OSError, ValueError, subprocess.SubprocessError):
            sent = False
        if sent:
            connector_registry.record_delivery(m["name"], documents)
        out.append((m["name"], sent))
    return out


def stop_cleanup(name, run=subprocess.run):
    """Tell a machine to do no cleanup of its own (bin/session-reaper.py ruled_out_here), before its registry row says
    `runs: ["none"]`: after that nothing connects to it, this included."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import machine_allocator
    try:
        r = run(machine_allocator.ssh_argv(name, timeout=10) +
                ["mkdir -p ~/.config/agents && touch ~/.config/agents/ruled-out && echo stopped"],
                capture_output=True, text=True, timeout=30)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"not told: {error}"
    return "its cleanup is stopped; now set its runs to none" if "stopped" in r.stdout else f"not told: {r.stderr.strip()[:160]}"


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=("session-start", "catch-up", "fetch", "activate", "version", "remotes", "send-settings", "stop-cleanup", "sql-waits"))
    ap.add_argument("machine", nargs="?", default="", help="stop-cleanup: the machine to tell; sql-waits: the commit this checkout had before")
    ap.add_argument("--repo", default=str(REPO))
    ap.add_argument("--no-fetch", action="store_true", help="session-start without the fetch (the caller runs `fetch` in the background)")
    ap.add_argument("--links-done", action="store_true", help="session-start right after agents-link.sh repair: repair again only when commits came in")
    a = ap.parse_args(argv)
    if a.action == "sql-waits":
        print(database_waits(a.repo, a.machine))
        return 0
    if a.action == "version":
        print(version(a.repo))
        return 0
    if a.action == "stop-cleanup":
        line = stop_cleanup(a.machine) if a.machine else "not told: name the machine"
        print(line)
        return int(line.startswith("not told"))
    if a.action == "remotes":
        rows = remotes()
        for name, line in rows:
            print(f"{name}: {line}")
        return 1 if any(line.startswith(("not updated", "unreadable")) for _, line in rows) else 0
    if a.action == "send-settings":
        rows = send_settings()
        for name, sent in rows:
            print(f"{name}: project settings {'sent' if sent else 'not sent, still older there'}")
        return int(not all(sent for _, sent in rows))
    if a.action == "activate":
        problem = activate(a.repo)
        if problem:
            print("config not activated: " + problem, file=sys.stderr)
            return 1
        return 0
    if a.action == "catch-up":
        if fetch_if_due(a.repo, every_s=CATCH_UP_EVERY_S, timeout_s=30) and git(a.repo, "rev-list", "--count", "HEAD..@{upstream}").stdout.strip() not in ("", "0"):
            before, problem = version(a.repo), activate(a.repo)   # what blocks it is said at the next session start, as ever
            print(problem or f"{before} -> {version(a.repo)}")
        note_behind(a.repo, "catch-up")
        return 0
    if a.action == "fetch":
        fetch_if_due(a.repo)
        return 0
    before = version(a.repo)
    if not a.no_fetch:
        fetch_if_due(a.repo)
    # split reports a changed committed key as a blocker; activate brings one that already landed.
    moved, blockers = ([], []) if landed_edit(a.repo) is not None else split(a.repo)
    if moved:
        print(f"settings: moved tool-written key(s) {', '.join(moved)} from the tracked settings.json to "
              f"{MACHINE} (untracked; claude-launch.py passes it with --settings)")
    for line in blockers:
        print("BLOCKER (fix first): " + line)
    if not blockers:
        problem = activate(a.repo, links_done=a.links_done)
        if problem:
            print("BLOCKER (fix first): " + problem)
    after = version(a.repo)
    print(before if after == before else f"{before} -> {after}")
    note_behind(a.repo, "start")
    if waiting := from_upstream(a.repo):
        print(waiting)
    behind = [m["name"] for m in machines_behind_on_settings()]
    if behind:
        print(f"project settings on {', '.join(behind)} are older than the private files here; they are being sent in the background")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
