#!/usr/bin/env python3
"""The Orchestrator sends every walk, preview or test ask for Simon to the Reviewer and spawns no setup agent.

Simon, 2026-12-10, after "i wqant to test it quickly to verify the happy path" about an open PR made the
Orchestrator spawn its own setup agent: "Wait, so I just asked you to test something and you did not hand it
off to the reviewer? To guide me through it." Same failure as 2026-12-08. The written rule
(references/parallelization.md § Agent roles) fired only when the model remembered it, and the routes_down
phrase list missed the wording, so this hook enforces it.

WHO: a session holding the orchestrator role, as hooks/foreground-wait-guard.py marks it (its is_orchestrator
is reused, so the mark has one owner). Workers and Agent-tool subagents pass.

WHAT:
  - UserPromptSubmit: when bin/agent_roles.py route orchestrator <prompt> answers "down reviewer", adds context
    telling the turn to forward his words verbatim with agent_roles.py send reviewer and spawn nothing.
  - PreToolUse Agent|Task (the prompt) and Bash (an `hc run`, worker_launch.py or claude-launch.py brief):
    DENY a spawn whose brief sets up a walk, preview or copilot test for Simon (agent_roles.walk_setup).
    Exempt: a brief stating the Reviewer asked for it ("the Reviewer asked ...").
  - PreToolUse Bash, SendMessage and the MCP tools of a live system: DENY a message to another lead's worker, the start of
    a worker and a read of the live system, and name the lead to ask (bin/agent_door.py area_refusal). WHY: on 23 Dec 2026 the Orchestrator read
    production 171 times and wrote 1,687 messages with workers; counting it for two landings changed nothing.
    A write on the live system is refused too when the terminals cannot be read, or when the check is not through by
    LIVE_BY: the host cuts a slow hook and then lets the call go.

  - PreToolUse SendMessage of an area lead or worker to an Orchestrator: DENY a message without a report label
    (bin/quiet_reports.py; `hc send` and the report commands meet the same rule in bin/worker_liveness.py).

  - PreToolUse Bash `hc send` and SendMessage of ANY agent: DENY a message to another profile's agent unless both are
    Orchestrators, and name the Orchestrator to give it to (bin/agent_door.py across_profiles). WHY: on 26 Dec 2026 one
    profile's Orchestrator gave config work to another profile's Reviewer while that profile's Orchestrator was live.
  - PreToolUse Bash `hc send` and SendMessage of ANY agent: a message over 1,000 characters that names no file goes out with a
    note, once a day per session: point to the text instead (bin/agent_door.py by_reference). WHY: Simon, 26 Dec 2026.
  - PreToolUse Bash `hc send` and SendMessage of ANY agent: DENY a clear order that stops work, empties a machine or puts work
    first outside its sender's area, and print the command of the owner of that decision (bin/decision_owner.py). An order that places
    work or starts or ends a worker goes out, with a line for its reader. WHY: on 28 Dec 2026 one hand-written "nothing else runs" left
    two servers idle while named work waited. It runs after every other refusal and inside OWNER_BY, so it costs none of them. Not
    seen: `hc keys`, `hc run --in`, a send inside `hc exec` or ssh, and `hc` by its full path.

Fails OPEN on anything malformed: a guard that breaks the session gets switched off.
"""
import importlib.util
import json
import os
import re
import signal
import sys
import time
from pathlib import Path

STARTED = time.time()
OWNER_BY = 3.9  # s after the start: a message's hook is cut at 5 (settings.json), and its answer still has to be printed
# s after the start: a write on the live system not decided by now is refused. The host cuts this hook at 15 s for such a
# call (settings.json, contracts/bash_guards.json), and a cut hook lets the call through.
LIVE_BY = 9
ROOT = Path(__file__).resolve().parent.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


roles_mod = _load("agent_roles", ROOT / "bin" / "agent_roles.py")
typed_messages = _load("typed_messages", ROOT / "bin" / "typed_messages.py")
fwg = _load("foreground_wait_guard", ROOT / "hooks" / "foreground-wait-guard.py")
SPAWN = re.compile(r"\b(?:hc\s+run|worker_launch\.py|claude-launch\.py)\b")
SEND = "python3 ~/.agents/bin/agent_roles.py send reviewer --cwd <repo root> \"<his words verbatim>\""


def emit(event, **fields):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, **fields}}))


def report_refusal(payload):
    """The label rule of bin/quiet_reports.py for a lead's SendMessage that names its Orchestrator's terminal."""
    me = os.environ.get("HC_TERMINAL_ID")
    if not me or roles_mod.role_of(me) != roles_mod.SUB:  # one read for every chat; only a lead pays for what follows
        return ""
    sys.path.insert(0, str(ROOT / "bin"))
    import agent_door
    import quiet_reports
    tool_input = payload.get("tool_input") or {}
    named = re.sub(r"\s*\[[^\]]*\]$", "", str(tool_input.get("to") or ""))
    live = roles_mod.seats() if named else None
    to = next((a for a in sorted((live or {}).get("tops") or ()) if named in (a, live["terms"][a].get("name"))), "")
    text = str(tool_input.get("message") or "")
    why = to and quiet_reports.refusal(to, text)
    if to and not why:  # no hook runs after this tool, so it counts as sent here
        agent_door.check(to, text)
        # It has not been sent yet, so a kept text stays kept.
        waiting = quiet_reports.settle(to, text, proved=False, transcript=str(payload.get("transcript_path") or ""))
        if waiting:
            emit("PreToolUse", additionalContext=waiting)
    return why


KNOWN = {}


def terminal(address):
    """One read of a terminal for all checks of this call, so the last one does not ask again for what the first one read."""
    import agent_door
    if not KNOWN.get(address):
        KNOWN[address] = agent_door._get(address)
    return KNOWN[address]


def across_refusal(payload):
    """Any agent's message to an agent of another profile that is not between the two Orchestrators (bin/agent_door.py)."""
    tool, given = payload.get("tool_name"), payload.get("tool_input") or {}
    command = str(given.get("command") or "")
    if not os.environ.get("HC_TERMINAL_ID") or not (tool == "SendMessage" or tool == "Bash" and "hc send" in command):
        return ""
    sys.path.insert(0, str(ROOT / "bin"))
    import agent_door
    if tool == "Bash":
        import agent_sends
        targets = [to for to, _ in agent_sends.sends_in(command, str(payload.get("cwd") or ""))[0]]
    else:
        named = re.sub(r"\s*\[[^\]]*\]$", "", str(given.get("to") or ""))
        # One read of the list, not the seats of every role: this runs for each message of each agent.
        try:
            targets = [t["address"] for t in roles_mod._terminals() if named and named in (t["address"], t.get("name"))]
        except (SystemExit, OSError, ValueError, KeyError):  # the list cannot be read: refuse nothing
            return ""
    for to in dict.fromkeys(targets):
        why = agent_door.across_profiles(to, get=terminal)
        if why:
            import orchestrator_log
            orchestrator_log.signal("profile-refusal", way="Send it to" in why)
            return why
    return ""


def owner_refusal(payload):
    """A clear order that goes around the agent or tool that owns the decision (bin/decision_owner.py). One time budget for all targets."""
    tool, given = payload.get("tool_name"), payload.get("tool_input") or {}
    command = str(given.get("command") or "")
    if not os.environ.get("HC_TERMINAL_ID") or not (tool == "SendMessage" or tool == "Bash" and re.search(r"\bhc\s+send\b", command)):
        return ""
    sys.path.insert(0, str(ROOT / "bin"))
    import decision_owner

    def left():
        return max(.05, min(decision_owner.READ_S, STARTED + OWNER_BY - time.time()))
    if tool == "Bash":
        import agent_sends
        sent = agent_sends.sends_in(command, str(payload.get("cwd") or ""))[0]
    else:
        text = str(given.get("message") or "")
        names = decision_owner.machines()
        if not decision_owner.judge(text, names) and not decision_owner.his_quotes(text, names):  # nothing to ask the terminals for
            return ""
        named = re.sub(r"\s*\[[^\]]*\]$", "", str(given.get("to") or ""))
        try:
            live = decision_owner.within(left(), roles_mod._terminals)
            sent = [(t["address"], text) for t in live if named and named in (t["address"], t.get("name"))]
        except (SystemExit, OSError, ValueError, KeyError):  # the list cannot be read: refuse nothing
            decision_owner.row("unread", "terminals")
            return ""
    for to, text in sent:
        why = decision_owner.refusal(to, text, transcript=str(payload.get("transcript_path") or ""), seconds=left(), get=terminal)
        if why:
            return why
    return ""


def long_message(payload):
    """The note for a long message between agents that points to nothing (bin/agent_door.py by_reference)."""
    tool, given = payload.get("tool_name"), payload.get("tool_input") or {}
    command = str(given.get("command") or "")
    if not os.environ.get("HC_TERMINAL_ID") or not (tool == "SendMessage" or tool == "Bash" and "hc send" in command):
        return ""
    sys.path.insert(0, str(ROOT / "bin"))
    import agent_door
    if tool == "Bash":
        import agent_sends
        texts = [text for _, text in agent_sends.sends_in(command, str(payload.get("cwd") or ""))[0]]
    else:
        texts = [str(given.get("message") or "")]
    return agent_door.by_reference(texts, str(payload.get("session_id") or ""))


def late(*_):
    emit("PreToolUse", permissionDecision="deny", permissionDecisionReason=(
        "The check of this write on the live system was not through in time, so it is refused. Try again."))
    sys.stdout.flush()
    os._exit(0)


def orchestrator_rules(payload, event):
    """What holds for the Orchestrator alone. True when it printed an answer: a refusal, or the note on a prompt."""
    if event == "UserPromptSubmit":
        # Only words Simon typed: a worker's report, a job notice, a wake, a skill's text or a paste asks for no walk
        # (2026-12-22: most of the notes in one Orchestrator session answered such messages).
        prompt = typed_messages.own_text(str(payload.get("prompt") or ""))
        if prompt.startswith(("SESSION WAKE [", "Base directory for this skill:")):
            return False
        if roles_mod.route(roles_mod.load(), "orchestrator", prompt) == "down reviewer":
            emit(event, additionalContext=(
                "Orchestrator routing (contracts/agent_roles.json): this message is a test, walk, preview or review "
                f"ask, so it belongs to the Reviewer. Forward his words verbatim with `{SEND}`, reply one line "
                "(\"Over to the Reviewer: <item>\"), and spawn no setup agent or worker for the walk."))
            return True
        return False
    if event != "PreToolUse":
        return False
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input") or {}
    if tool in ("Bash", "SendMessage") or str(tool).startswith("mcp__"):
        sys.path.insert(0, str(ROOT / "bin"))
        import agent_door
        timed = agent_door.live_write(tool, tool_input)
        if timed:
            signal.signal(signal.SIGALRM, late)
            signal.setitimer(signal.ITIMER_REAL, max(.1, STARTED + LIVE_BY - time.time()))
        why = agent_door.area_refusal(tool, tool_input, str(payload.get("cwd") or ""))
        if timed:
            signal.setitimer(signal.ITIMER_REAL, 0)
        if why:
            agent_door.refused("session-message" if tool == "SendMessage"   # no send of `hc`, so the day's count of those keeps it out
                               else "worker-start" if agent_door.starts_worker(tool_input.get("command"))
                               else "unread-write" if why == agent_door.UNREAD
                               else "production-read" if agent_door.reads_production(tool, tool_input) else "worker-message")
            emit("PreToolUse", permissionDecision="deny", permissionDecisionReason=(
                f"{agent_door.HANDED_ON} {why} Nothing was sent, started or read. (references/parallelization.md § Agent roles)"))
            return True
    if tool in ("Agent", "Task"):
        brief = " ".join(str(tool_input.get(k) or "") for k in ("description", "prompt"))
    elif tool == "Bash" and SPAWN.search(str(tool_input.get("command") or "")):
        brief = str(tool_input.get("command") or "")
    else:
        return False
    hit = roles_mod.walk_setup(brief)
    if hit:
        emit("PreToolUse", permissionDecision="deny", permissionDecisionReason=(
            f"Orchestrator session: this spawn sets up a walk for Simon (\"{hit}\"). send it to the Reviewer: "
            f"agent_roles.py send reviewer (`{SEND}`); it owns setup, the window, pacing and teardown "
            "(references/parallelization.md § Agent roles). Spawn it only when the Reviewer asked for it, "
            "and say so in the brief (\"the Reviewer asked ...\")."))
    return bool(hit)


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    event = payload.get("hook_event_name")
    if event == "PreToolUse" and payload.get("tool_name") == "SendMessage":
        why = report_refusal(payload)
        if why:
            emit("PreToolUse", permissionDecision="deny", permissionDecisionReason=why)
            return 0
    if event == "PreToolUse":
        why = across_refusal(payload)
        if why:
            emit("PreToolUse", permissionDecision="deny", permissionDecisionReason=(
                f"{why} Nothing was sent. (references/parallelization.md § Agent roles)"))
            return 0
    if fwg.is_orchestrator(payload) and orchestrator_rules(payload, event):
        return 0
    if event == "PreToolUse":  # after every refusal above: this one asks terminals and his chats, which can be slow
        why = owner_refusal(payload)
        if why:
            emit("PreToolUse", permissionDecision="deny", permissionDecisionReason=(
                f"{why} Nothing was sent. (references/parallelization.md § Every decision has one owner)"))
            return 0
        note = long_message(payload)
        if note:
            emit("PreToolUse", additionalContext=note)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001  fail open
        sys.exit(0)
