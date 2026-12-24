#!/usr/bin/env python3
"""
Guard TWO wrong-checkout edits. ASK before an Edit/Write from inside a git WORKTREE that targets a
file in the MAIN checkout (or a DIFFERENT worktree) of the same repo. DENY an Edit/Write into a
tracked file of the live ~/.agents config checkout, from any session (second check, below). DENY the start of a helper
that edits a worktree it would not stand in (third check, below).

WHY THIS EXISTS

rules/process.md § "Git worktree discipline" says: when operating in a worktree, use the
WORKTREE path prefix for every file op — exploration agents and tool results often report the
MAIN repo's absolute paths, and using those silently edits the wrong checkout. That is a written
rule with nothing mechanical behind it, and it bit a real session: fixes were written to the main
checkout by its absolute path, passed a build+test run in the worktree (which never saw them), and
had to be moved back. This hook is the backstop — it catches the wrong-checkout edit at the moment
it happens, before the edit lands, so the agent re-issues it against the worktree path.

WHAT IS FLAGGED, AND WHAT IS DELIBERATELY NOT

Flagged (permissionDecision "ask", NOT a hard deny — occasionally a main-checkout edit from a
worktree IS intentional): the session cwd is under `<main>/.claude/worktrees/<name>/`, and the
target resolves under the MAIN checkout root but OUTSIDE this worktree — i.e. into the main
checkout's own tree, or into a sibling worktree.

NOT flagged, on purpose:
  - not in a worktree at all (cwd has no `/.claude/worktrees/<name>`): the main checkout IS the
    workspace, so every edit is correct;
  - a target under THIS worktree (the correct case);
  - a target outside the repo entirely — ~/.agents config (the second check below covers it), /tmp
    scratch, anything else;
  - reads, and any non-edit tool.

SECOND CHECK: THE LIVE CONFIG CHECKOUT (deny, from any session)

Several sessions repair ~/.agents at once. An Edit/Write straight into the live checkout's tracked
files puts their changes in one shared working tree, where they clash and one session's commit
sweeps up another's WIP. Every tracked config change goes through its own `config-update/<slug>`
worktree (skills/sk/skills/agent-config-update Step 5). So a target under the live checkout
(realpath of ~/.agents, or $AGENT_LIVE_HOME for tests) that is NOT under its
`.claude/worktrees/` and NOT git-ignored there is denied, with the worktree command to run instead.
A deny, not an ask: the redirect is always available, so the agent re-routes with no prompt to Simon.
Ignored paths stay open (auto-memory under projects/, the untracked work/ and sk-work skills,
.context, plans, settings.local.json), and so does every worktree of the repo.

A HELPER OR WORKER IS TOLD, SIMON IS NOT ASKED

The first check denies instead of asking when a helper (`agent_id` in the payload) or a delegated worker makes the edit: a
question there stops the work and lands on Simon, who cannot know which folder was meant. On 24 Dec 2026 seventeen edits
of two helpers asked him; the longest waited 57 minutes. The edit is refused either way; only a chat he types in still asks.

THIRD CHECK: A HELPER IS STARTED IN THE WORKTREE IT EDITS (deny, tool Agent)

A helper keeps the folder its lead stands in at the start. That one had been started while the lead stood in a sibling worktree.
So a start whose prompt, or a brief file it names, points at a worktree the lead does not stand in is denied with the folder to
stand in. bin/worker_launch.py asks the same question for a worker's --cwd. Read-only helper kinds and `isolation: worktree` pass.

SEATBELT, NOT A WALL

"ask" surfaces the wrong-checkout edit to you; you allow the rare intentional one and redirect the
accidental one. It fails OPEN on any malformed input or when git/paths can't be resolved: a guard
that breaks the session gets switched off, and a guard that is off protects nothing.
"""

import json
import os
import re
import subprocess
import sys

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
START_TOOLS = {"Agent", "Task"}
READS_ONLY = {"Explore", "Plan", "claude-code-guide", "web-fetch", "statusline-setup"}
NAMED_WORKTREE = re.compile(r"(?P<main>~?(?:/[\w.@+-]+)*)/\.claude/worktrees/(?P<name>[\w.@+-]*)(?P<open>[<$*{]?)")
BRIEF_FILE = re.compile(r"(?<![\w/~.-])~?(?:/[\w.@+-]+)+\.md\b")

# `<main>/.claude/worktrees/<name>` — capture the main checkout root and this worktree's root.
WORKTREE_RE = re.compile(r"^(?P<main>.*?)/\.claude/worktrees/(?P<name>[^/]+)")


def target_path(payload: dict):
    ti = payload.get("tool_input", {})
    if not isinstance(ti, dict):
        return None
    p = ti.get("file_path") or ti.get("notebook_path")
    if not isinstance(p, str) or not p:
        return None
    return p


def _under(path: str, root: str) -> bool:
    """True when `path` is `root` or sits beneath it (prefix match on a path boundary)."""
    if path == root:
        return True
    return path.startswith(root.rstrip("/") + "/")


def live_config_denial(fp: str):
    """The deny reason when `fp` is a tracked file in the live config checkout; None otherwise."""
    live = os.path.realpath(os.environ.get("AGENT_LIVE_HOME") or os.path.expanduser("~/.agents"))
    real = os.path.realpath(fp)
    if not _under(real, live) or _under(real, os.path.join(live, ".claude", "worktrees")):
        return None
    rel = os.path.relpath(real, live)
    try:
        ignored = subprocess.run(["git", "-C", live, "check-ignore", "-q", "--", rel],
                                 capture_output=True, timeout=5)
    except Exception:
        return None  # Fail open when git can't answer.
    if ignored.returncode != 1:
        return None  # 0 = ignored (personal/untracked area), 128 = not a git repo or git error.
    return (
        f"This edit targets a tracked file in the LIVE config checkout:\n  {real}\n\n"
        "Parallel sessions share that working tree, so direct edits there clash. Make the change "
        "in this task's own config worktree instead (agent-config-update Step 5):\n"
        "  git -C ~/.agents fetch origin\n"
        "  git -C ~/.agents worktree add ~/.agents/.claude/worktrees/config-update-<slug> "
        "-b config-update/<slug> origin/main\n"
        f"then edit  ~/.agents/.claude/worktrees/config-update-<slug>/{rel}  and land it with "
        "/sk:agent-config-sync."
    )


def folder(path) -> str:
    return os.path.realpath(os.path.expanduser(str(path)))


def start_problem(text: str, cwd: str, chosen: bool = False) -> str:
    """Why an agent with this prompt must not start in cwd, or ''. The prompt's brief files count as its text. `chosen`: the
    starter named the folder itself (a worker's --cwd), so another worktree named beside it is only reading matter."""
    for name in dict.fromkeys(BRIEF_FILE.findall(text)[:6]):
        try:
            with open(os.path.expanduser(name), encoding="utf-8", errors="replace") as fh:
                text += "\n" + fh.read(200_000)
        except OSError:
            continue
    stands, here = folder(cwd), WORKTREE_RE.match(folder(cwd))
    named, unmade = [], False
    for m in NAMED_WORKTREE.finditer(text):
        name = m["name"].rstrip(".")  # the full stop of a sentence
        path = folder(m["main"] + "/.claude/worktrees/" + name)
        if name and not m["open"] and os.path.isdir(path):
            named.append(path)
        else:
            unmade = True  # one it is to create, or a placeholder in shared rules
    named = list(dict.fromkeys(named))
    if here:
        if chosen or folder(here.group(0)) in named or not (named or unmade):
            return ""
        right = named[0] if len(named) == 1 else here.group("main")
    else:
        says_here = re.search(re.escape(stands) + r"(?![\w/.-])", os.path.expanduser(text).replace("~", os.path.expanduser("~")))
        if len(named) != 1 or says_here:
            return ""
        right = named[0]
    return (f"This agent would start in\n  {stands}\nbut its task names another folder. It keeps the folder it starts in, and "
            f"each edit outside a worktree it stands in is refused. Start it in\n  {right}\n")


def start_denial(payload: dict) -> str:
    ti = payload.get("tool_input")
    if not isinstance(ti, dict) or ti.get("isolation") or ti.get("subagent_type") in READS_ONLY | {"fork"}:
        return ""
    cwd = payload.get("cwd") or os.getcwd()
    why = start_problem(str(ti.get("prompt") or ""), cwd)
    return why and (why + "Run `cd` to it as a Bash call of its own, start the helper, then `cd` back before your next edit. Does it "
                    f"work here after all, or only read there: name {folder(cwd)} in its prompt as the folder it works in.")


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0  # Never break the session on a malformed payload.

    if payload.get("tool_name") in START_TOOLS:
        reason = start_denial(payload)
        if reason:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                     "permissionDecisionReason": reason}}))
        return 0
    if payload.get("tool_name") not in EDIT_TOOLS:
        return 0

    cwd = payload.get("cwd") or os.getcwd()
    raw = target_path(payload)
    if raw:
        fp0 = os.path.normpath(raw if os.path.isabs(raw) else os.path.join(cwd, raw))
        reason = live_config_denial(fp0)
        if reason:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                     "permissionDecision": "deny",
                                                     "permissionDecisionReason": reason}}))
            return 0
    m = WORKTREE_RE.match(cwd)
    if not m:
        return 0  # Not operating inside a worktree — every checkout edit is the right one.
    worktree_root = m.group(0)          # <main>/.claude/worktrees/<name>
    main_root = m.group("main")         # the main checkout root

    raw = target_path(payload)
    if not raw:
        return 0
    # Resolve relative targets against the session cwd (those already point INTO the worktree, the
    # correct case). abspath, not realpath: don't chase a worktree's symlinked node_modules etc.
    fp = raw if os.path.isabs(raw) else os.path.join(cwd, raw)
    fp = os.path.normpath(fp)

    if _under(fp, worktree_root):
        return 0  # Correct: editing this worktree.
    if not _under(fp, main_root):
        return 0  # Outside the repo (~/.agents, /tmp, …) — not this guard's business.

    # Under the main root but not this worktree → the wrong checkout (main tree or a sibling worktree).
    if payload.get("agent_id") or os.environ.get("AGENT_DELEGATED_WORKER") == "1":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"You stand in the worktree\n  {worktree_root}\nand this edit is for a file outside it:\n  {fp}\n\n"
                f"Meant for your worktree: edit {worktree_root}/<same relative path>. Meant for the other folder: make no edit "
                "there, by no other tool either. A helper hands back which folder it needs, so that its lead starts one there; a "
                "worker first runs `cd` to that folder as a Bash call of its own when the work there is its task.")}}))
        return 0
    print(
        json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "ask",
                "permissionDecisionReason": (
                    f"This session runs inside the worktree:\n  {worktree_root}\n"
                    f"but this edit targets a file OUTSIDE it, in the main checkout (or a sibling "
                    f"worktree):\n  {fp}\n\n"
                    "That is the wrong-checkout trap (rules/process.md § Git worktree discipline): "
                    "tool results report the MAIN repo's absolute paths, so an edit meant for the "
                    "worktree silently lands in the main checkout and the worktree's build/tests "
                    "never see it. Re-issue the edit against the worktree path:\n"
                    f"  {worktree_root}/<same relative path>\n\n"
                    "Allow only if you truly mean to edit that other checkout."
                ),
            }
        })
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
