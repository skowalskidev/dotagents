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
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(os.environ.get("AGENT_HOME", Path.home() / ".agents"))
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
    tmp = machine.with_name(machine.name + ".tmp")
    tmp.write_text(json.dumps(merged, indent=2) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(machine)
    path.write_text(committed_text)
    return sorted(added), []


def activate(repo=REPO):
    """'' when live main equals its upstream after a fast-forward and the link repair, else the blocker."""
    repo = Path(repo)
    if git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip() != "main":
        return f"{repo} is not on main; fix: git -C {repo} switch main"
    if git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        return (f"{repo} has uncommitted tracked changes; fix: settings_split.py session-start, or "
                f"git -C {repo} diff to see them")
    behind = git(repo, "rev-list", "--count", "HEAD..@{upstream}").stdout.strip() or "0"
    if behind != "0":
        ff = git(repo, "merge", "--ff-only", "--quiet", "@{upstream}")
        if ff.returncode:
            return f"fast-forward of {repo} failed: {ff.stderr.strip()}"
    link = repo / "bin" / "agents-link.sh"
    if link.exists():
        r = subprocess.run(["bash", str(link), "repair"], capture_output=True, text=True,
                           env=dict(os.environ, AGENT_HOME=str(repo)))
        if r.returncode:
            return f"agents-link.sh repair failed: {(r.stderr or r.stdout).strip()[:200]}"
    return ""


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=("session-start", "activate"))
    ap.add_argument("--repo", default=str(REPO))
    a = ap.parse_args(argv)
    if a.action == "activate":
        problem = activate(a.repo)
        if problem:
            print("config not activated: " + problem, file=sys.stderr)
            return 1
        return 0
    moved, blockers = split(a.repo)
    if moved:
        print(f"settings: moved tool-written key(s) {', '.join(moved)} from the tracked settings.json to "
              f"{MACHINE} (untracked; claude-launch.py passes it with --settings)")
    for line in blockers:
        print("BLOCKER (fix first): " + line)
    if not blockers:
        problem = activate(a.repo)
        if problem:
            print("BLOCKER (fix first): " + problem)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
