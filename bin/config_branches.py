#!/usr/bin/env python3
"""Ownership records for config-update/* branches, so a drafted change cannot be lost.

A drafting session owns its branch until it lands. This module keeps one JSON record per branch in
<git-common-dir>/agent-config-branches/ (shared by every worktree) and answers these questions:
  landable    which unlanded branches are finished (last commit over LAND_AFTER_MIN old, clean worktree) and
              have no live owner (no lander or process working in the worktree; for another session's
              branch, no heartbeat in that window either): SessionStart names them so each
              lands at the next turn boundary, one at a time, instead of waiting for the session's end;
  adoptable   which unlanded branches have no live owner (idle longer than ADOPT_AFTER_HOURS), for the
              SessionStart note and the next config-touching session to adopt;
  records     claim, block (a blocker AND its next action), supersede (evidence) and adopt.

A branch counts as landed when origin/main contains it. Activity is the newer of the last commit and the
owner's last recorded activity.
"""
import argparse
import functools
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402

# 4 h: past the longest leased suite run plus its queue (65 min) with margin, and the cadence of the
# config repo's own fetch stamp and recorded activity, so only a
# session idle for the whole window loses the claim, and adopting is a merge plus a validated landing.
ADOPT_AFTER_HOURS = 4
# A branch whose last commit is this old, in a clean worktree, is finished: land it at the next turn boundary
# (Simon, 2026-12-10: finished repairs waited hours for the session's end instead of landing one by one).
LAND_AFTER_MIN = 10
PREFIX = "config-update/"
BY_HAND = PREFIX + "by-hand-"  # a branch that loosens a guard: agents build and test it, the human queues it
RECORDS = "agent-config-branches"


def git(root, *args):
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


@functools.lru_cache(maxsize=None)
def records_dir(root):
    """Git is asked once in each program: with 68 branches one pass after a prompt asked it 136 times (31 Dec 2026)."""
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        raise OSError(f"git names no folder for {root}")  # so no answer is kept, and the next question asks again
    return Path(common) / RECORDS


def record_path(root, branch):
    return records_dir(root) / (branch.replace("/", "__") + ".json")


def load(root, branch):
    try:
        return json.loads(record_path(root, branch).read_text())
    except (OSError, ValueError):
        return {}


def save(root, branch, data):
    path = record_path(root, branch)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps(dict(data, branch=branch), indent=1))


def unlanded(root):
    """config-update/* branches origin/main does not contain."""
    out = git(root, "for-each-ref", "--no-merged", "origin/main", "--format=%(refname:short)",
              f"refs/heads/{PREFIX}")
    return [b for b in out.splitlines() if b]


def for_agents(root):
    """The unlanded branches that an agent may land. One that loosens a guard waits for the human: dotfiles/set-up-once.py asks."""
    return [b for b in unlanded(root) if not b.startswith(BY_HAND)]


def last_activity(root, branch, now=None):
    committed = git(root, "log", "-1", "--format=%ct", branch)
    beat = load(root, branch).get("heartbeat", 0)
    return max(float(committed or 0), float(beat or 0))


def claim(root, branch, session, now=None, how="claimed"):
    now = now or time.time()
    data = load(root, branch)
    save(root, branch, {"session": session, "claimed_at": data.get("claimed_at", now), "heartbeat": now,
                        "status": "owned", "note": how})





def heartbeat(root, session, now=None):
    now = now or time.time()
    for branch in unlanded(root):
        data = load(root, branch)
        if data.get("session") == session:
            save(root, branch, dict(data, heartbeat=now))

def block(root, branch, session, reason, now=None, by=""):
    """Record a blocker. `by="marshal"` marks a failed landing, which the owner's next turn must fix
    in its branch status; an owner's own blocker carries no `by`."""
    data = load(root, branch)
    save(root, branch, dict(data, session=data.get("session") or session, heartbeat=now or time.time(),
                            status="blocked", note=reason, blocked_by=by))





def failed_lands(root, session):
    """(branch, note) for unlanded branches this session owns whose landing the marshal refused: the land
    check failed, so the branch waits on its owner, who hears it at the next turn boundary, not the next
    session start (2026-12-12: a refused branch sat 95 min while its owner waited on the queue)."""
    rows = []
    for branch in unlanded(root):
        data = load(root, branch)
        if data.get("session") == session and data.get("status") == "blocked" and data.get("blocked_by") == "marshal":
            rows.append((branch, data.get("note", "")))
    return rows

def supersede(root, branch, evidence, now=None):
    save(root, branch, dict(load(root, branch), heartbeat=now or time.time(), status="superseded",
                            note=evidence))




def adoptable(root, hours=ADOPT_AFTER_HOURS, now=None, exclude_session=""):
    now = now or time.time()
    rows = []
    for branch in for_agents(root):
        data = load(root, branch)
        if data.get("status") == "superseded":
            continue
        if exclude_session and data.get("session") == exclude_session:
            continue
        idle = now - last_activity(root, branch)
        if idle > hours * 3600:
            rows.append((branch, idle / 3600.0, data.get("session", "none"), data.get("note", "")))
    return rows


def worktrees(root):
    """{branch: worktree path} for every checked-out config-update/* branch."""
    out, path, rows = git(root, "worktree", "list", "--porcelain"), "", {}
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line.startswith("branch refs/heads/" + PREFIX):
            rows[line[len("branch refs/heads/"):]] = path
    return rows


def live_owner(path):
    """True while a lander runs for the worktree or a process works inside it (pids only, never arguments)."""
    if not path:
        return False
    if subprocess.run(["pgrep", "-f", "config-land-check.py.*" + re.escape(path)], capture_output=True).returncode == 0:
        return True
    r = subprocess.run(["lsof", "-a", "-d", "cwd", "-F", "n"], capture_output=True, text=True)
    return any(ln[1:] == path or ln[1:].startswith(path + "/") for ln in r.stdout.splitlines() if ln.startswith("n"))


def landable(root, session="", minutes=LAND_AFTER_MIN, now=None, live=live_owner):
    """Finished branches with no live owner, oldest first: (branch, worktree, idle minutes, owner)."""
    now = now or time.time()
    paths, rows = worktrees(root), []
    for branch in for_agents(root):
        data = load(root, branch)
        if data.get("status") in ("blocked", "superseded", "queued"):
            continue  # queued: bin/config_land_queue.py's marshal owns the landing
        owner = data.get("session", "")
        if session and owner and owner != session and now - float(data.get("heartbeat") or 0) < minutes * 60:
            continue  # another session's turn touched it recently: it is still that owner's to land
        idle = now - float(git(root, "log", "-1", "--format=%ct", branch) or now)
        path = paths.get(branch, "")
        if idle < minutes * 60 or (path and git(path, "status", "--porcelain", "--untracked-files=no")):
            continue
        if live(path):
            continue
        rows.append((branch, path, idle / 60.0, owner or "none"))
    return sorted(rows, key=lambda r: -r[2])


def session_from_env():
    return re.sub(r"[^A-Za-z0-9._-]", "", os.environ.get("CLAUDE_CODE_SESSION_ID", ""))



WORKTREE_ADD = re.compile(r"git\b[^\n;&|]*\bworktree\s+add\b[^\n;&|]*?\s-b\s+(config-update/[A-Za-z0-9._-]+)")


def hook(payload):
    """Record a created branch's owner after the command, without advice or refusal."""
    if payload.get('hook_event_name') != 'PostToolUse':
        return
    session=re.sub(r'[^A-Za-z0-9._-]','',str(payload.get('session_id') or ''))
    found=WORKTREE_ADD.search(str((payload.get('tool_input') or {}).get('command') or ''))
    if session and found:
        claim(os.environ.get('AGENT_HOME',str(Path.home()/'.agents')),found.group(1),session)

def main(argv=None):
    if (sys.argv[1:] if argv is None else argv) == ['hook']:
        try:
            payload=json.load(sys.stdin)
            if isinstance(payload,dict):
                hook(payload)
        except Exception as error:
            try:
                from config_events import record_hook_error
                record_hook_error('bin/config_branches.py',error)
            except Exception:
                pass
        return 0
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=str(Path.home() / ".agents"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("claim", "adopt"):
        p = sub.add_parser(name)
        p.add_argument("branch")
        p.add_argument("--session", default="")
    for name in ("block", "supersede"):
        p = sub.add_parser(name)
        p.add_argument("branch")
        p.add_argument("text")
        p.add_argument("--session", default="")
    p = sub.add_parser("landable")
    p.add_argument("--minutes", type=float, default=LAND_AFTER_MIN)
    p.add_argument("--session", default="")
    p = sub.add_parser("adoptable")
    p.add_argument("--hours", type=float, default=ADOPT_AFTER_HOURS)
    p.add_argument("--session", default="")
    sub.add_parser("status")
    a = ap.parse_args(argv)
    session = getattr(a, "session", "") or session_from_env() or "unknown"
    root = a.root
    try:
        if a.cmd in ("claim", "adopt"):
            claim(root, a.branch, session, how="adopted" if a.cmd == "adopt" else "claimed")
        elif a.cmd == "block":
            block(root, a.branch, session, a.text)
        elif a.cmd == "supersede":
            supersede(root, a.branch, a.text)
        elif a.cmd == "landable":
            for branch, path, idle, owner in landable(root, a.session, a.minutes):
                print(f"{branch}\tidle {idle:.0f} min\towner {owner}\t{path}")
        elif a.cmd == "adoptable":
            for branch, idle, owner, note in adoptable(root, a.hours, exclude_session=a.session):
                print(f"{branch}\tidle {idle:.0f} h\towner {owner}\t{note}")
        else:
            for branch in unlanded(root):
                d = load(root, branch)
                print(f"{branch}\t{d.get('status', 'unclaimed')}\towner {d.get('session', 'none')}\t{d.get('note', '')}")
    except ValueError as error:
        print(f"config_branches: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
