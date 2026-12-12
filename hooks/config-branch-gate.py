#!/usr/bin/env python3
"""Stop and PostToolUse hook: the drafting session owns landing its config-update/* branch.

PostToolUse (Bash): a `git worktree add ... -b config-update/<slug>` claims the branch for this session.
Stop, every turn: a branch this session owns that is FINISHED (last commit over LAND_AFTER_MIN old, clean
worktree, no lander running) blocks the turn's end until it lands, so each repair lands as soon as it is
verified, one at a time, not at the session's end (Simon, 2026-12-10: "still waterfall not agile").
Stop, every turn: a branch the land queue refused (cb.failed_lands) blocks once per refusal with the fix steps.
Stop at the session's end (its last message gives the archive line): any unlanded owned branch with no
recorded blocker blocks the end, the leftover pass. The block is naming the exact commands that end it (land with bin/config-land-check.py, or record a blocker
with its next action, or a supersede with evidence). Loop safety: at most MAX_BLOCKS blocks per set of
owned branches, then it lets the turn end. Delegated workers return results and are never blocked.
"""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import config_branches as cb  # noqa: E402

MAX_BLOCKS = 3
ARCHIVE_LINE = "You can archive this session"
WORKTREE_ADD = re.compile(r"git\b[^\n;&|]*\bworktree\s+add\b[^\n;&|]*?\s-b\s+(config-update/[A-Za-z0-9._-]+)")


def state_file(session):
    root = Path(os.environ.get("AGENT_CONFIG_STATE", str(Path.home() / ".agents" / "state"))) / "config-branch-gate"
    root.mkdir(parents=True, exist_ok=True)
    return root / re.sub(r"[^A-Za-z0-9._-]", "", session)


def bounded(session, key):
    """True while this set of branches has been blocked fewer than MAX_BLOCKS times."""
    marker = state_file(session)
    count = 0
    if marker.exists():
        old_key, _, old_count = marker.read_text().partition("\t")
        count = int(old_count or 0) if old_key == key else 0
    if count >= MAX_BLOCKS:
        return False
    marker.write_text(f"{key}\t{count + 1}")
    return True


def refused(root, session):
    """Block the turn once per refusal when the marshal refused a branch this session owns."""
    rows = cb.failed_lands(root, session)
    if not rows or not bounded(session, "refused:" + "|".join(f"{b}:{n[:80]}" for b, n in rows)):
        return False
    lines = "\n".join(f"  {b}: {n[:400]}" for b, n in rows)
    reason = ("The land queue refused config-update branches this session owns; each waits on you, not on the "
              "queue:\n" + lines + "\nFix each in its worktree (read the log the note names), commit, run "
              "`config-land-check.py --root <worktree> --diff`, then `config_land_queue.py enqueue --root <worktree> "
              "--reviewed <sha256>`. If you cannot fix it, record the blocker and its next action with "
              "`config_branches.py block <branch> \"<blocker; next action>\"`.")
    print(json.dumps({"decision": "block", "reason": reason}))
    return True


def land_now(root, session):
    if refused(root, session):
        return 0
    ready = [r for r in cb.landable(root, session) if cb.load(root, r[0]).get("session") == session]
    if not ready or not bounded(session, "land:" + ",".join(r[0] for r in ready)):
        return 0
    first = ready[0]
    rows = "\n".join(f"  {b} (idle {idle:.0f} min) at {path}" for b, path, idle, _ in ready)
    reason = (
        "Finished config-update branches this session owns are not on origin/main and no lander is running for "
        "them; land each now, oldest first, one at a time (a verified repair lands when it is done, not at the "
        "session's end):\n" + rows + "\nNext: `/usr/bin/python3 ~/.agents/bin/config-land-check.py --root "
        + first[1] + " --diff`, read it, then `python3 ~/.agents/bin/config_land_queue.py enqueue --root " + first[1]
        + " --reviewed <sha256>` (the one marshal lands it; you hand off). If it cannot land, record "
        "why: `python3 ~/.agents/bin/config_branches.py block <branch> \"<blocker; next action>\"`."
    )
    print(json.dumps({"decision": "block", "reason": reason}))
    return 0


def main():
    payload = json.loads(sys.stdin.read() or "{}")
    session = re.sub(r"[^A-Za-z0-9._-]", "", str(payload.get("session_id", ""))) or "unknown"
    root = os.environ.get("AGENT_HOME", str(Path.home() / ".agents"))
    if payload.get("hook_event_name") == "PostToolUse" or payload.get("tool_name"):
        found = WORKTREE_ADD.search(str((payload.get("tool_input") or {}).get("command", "")))
        if found and session != "unknown":
            cb.claim(root, found.group(1), session)
        return 0
    if os.environ.get("AGENT_DELEGATED_WORKER") == "1" or session == "unknown":
        return 0
    cb.heartbeat(root, session)
    if ARCHIVE_LINE not in str(payload.get("last_assistant_message") or ""):
        return land_now(root, session)  # a task turn: only finished branches with no lander running
    owned = cb.stop_gate(root, session)
    marker = state_file(session)
    if not owned:
        marker.unlink(missing_ok=True)
        return 0
    key = ",".join(sorted(owned))
    count = 0
    if marker.exists():
        old_key, _, old_count = marker.read_text().partition("\t")
        count = int(old_count or 0) if old_key == key else 0
    if count >= MAX_BLOCKS:
        return 0
    marker.write_text(f"{key}\t{count + 1}")
    names = "\n".join(f"  {b}" for b in owned)
    reason = (
        "This session drafted config-update branches that are not on origin/main, and a drafted rule that "
        "never lands never takes effect:\n" + names + "\nLand each now, before the archive line: "
        "then `python3 ~/.agents/bin/config-land-check.py --root <worktree> --diff`, read it, and "
        "`python3 ~/.agents/bin/config_land_queue.py enqueue --root <worktree> --reviewed <sha256>`. "
        "If something outside your control blocks it, record the blocker and its next action:\n"
        "  python3 ~/.agents/bin/config_branches.py block <branch> \"<blocker; next action>\"\n"
        "or, when a landed change replaces it:\n"
        "  python3 ~/.agents/bin/config_branches.py supersede <branch> \"<evidence: landed sha or PR>\"\n"
        "Another session adopts an unlanded branch after " + str(cb.ADOPT_AFTER_HOURS) + " h idle."
    )
    print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
