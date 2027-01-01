#!/usr/bin/env python3
"""Say from evidence whether each delegated Agent-tool worker of a session is running, done or stalled.

    worker_liveness.py check [--session ID] [--agent ID ...] [--quiet-min N] [--json]
    worker_liveness.py hook          (Stop hook: stdin payload with transcript_path / session_id)
    worker_liveness.py terminals [--parent T] [--json]   (Herdr workers under this terminal)

`terminals` reads each child terminal's screen beside its native status: BLOCKED (an approval prompt is
open, even when the status record says done), NO_WORK (its first turn ended with no tool call), WEDGED,
RUNNING or STALLED (idle after work). It exits 1 on BLOCKED, NO_WORK or WEDGED.

A worker's own transcript is the evidence: ~/.claude/projects/<slug>/<session>/subagents/agent-<id>.jsonl
and its .meta.json. Verdicts (references/parallelization.md § Verify a worker is alive before you call it
running):

  DONE     it called SubagentHandback: its report reached the caller.
  WAITING  its meta says finished, no hand-back, and a background job of its own is still live: name that
           job and its ETA; not STALLED, exit 0.
  RUNNING  no hand-back yet, and its last transcript entry is younger than --quiet-min (default 20).
  STALLED  its meta says finished with no hand-back and no live job of its own (at once, whatever its age), or
           no hand-back, and nothing written for --quiet-min or longer: it ended without its report
           (a turn ended on "waiting for the test run", a dead harness) or hangs. The orchestrator takes
           it over in the same turn: inspect its checkout, finish, test, commit.

Each line also carries the last entry's age and text, the checkout the worker last ran in (the entry's
cwd), that checkout's uncommitted file count and HEAD. `check` exits 0 when no worker is STALLED, 1 when
one is, 2 on a usage error or when the session has no worker transcripts.

`hook` blocks a Stop once per stall (agent id + last entry time, recorded in state/worker-liveness/), for
workers whose last entry is under STALE_HOURS old, so a long-dead worker from an earlier day never blocks.
The fix for an orchestrator that told Simon a worker was "still running" twice after its harness had died,
one with 26 uncommitted files and the last line "Waiting for the test run to finish." (2026-12-09).

Standard library only; Python 3.9+.
"""
from __future__ import annotations

import argparse
import fcntl
import functools
import datetime as dt
import json
import os
import re
import subprocess
import sys
import threading
import time
import hashlib
import shlex
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QUIET_MIN = 20.0
STALE_HOURS = 24.0
TAIL_BYTES = 256 * 1024
HANDBACK_TOOL = "SubagentHandback"


def projects_dir() -> Path:
    return Path(os.environ.get("WORKER_LIVENESS_PROJECTS") or Path.home() / ".claude" / "projects")


def state_dir() -> Path:
    return Path(os.environ.get("WORKER_LIVENESS_STATE") or ROOT / "state" / "worker-liveness")


def now_utc() -> dt.datetime:
    fixed = os.environ.get("WORKER_LIVENESS_NOW")
    return parse_ts(fixed) if fixed else dt.datetime.now(dt.timezone.utc)


def parse_ts(value: str):
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def tail_entries(path: Path) -> list:
    """The JSON entries in the transcript's last TAIL_BYTES, oldest first; a partial first line is skipped."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        raw = f.read().decode("utf-8", "replace").splitlines()
    if size > TAIL_BYTES and raw:
        raw = raw[1:]
    out = []
    for line in raw:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def content_items(entry: dict) -> list:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []


def entry_text(entry: dict) -> str:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    parts = []
    for c in content_items(entry):
        if c.get("type") == "text":
            parts.append(c.get("text") or "")
        elif c.get("type") == "tool_use":
            parts.append("[tool " + str(c.get("name") or "?") + "]")
        elif c.get("type") == "tool_result":
            parts.append("[tool result]")
    return " ".join(p for p in parts if p).replace("\n", " ").strip()


CHECKOUT_RE = re.compile(r"""(?:\bcd|\bgit\s+-C)\s+["']?(/[^\s"';&|)]+)""")


def last_checkout(entries: list, fallback: str) -> str:
    """The checkout the worker last worked in: the newest absolute `cd <dir>` or `git -C <dir>` in its Bash
    calls that is a directory now, else the entry's cwd (a worker's cd into its worktree does not move it)."""
    for e in reversed(entries):
        if e.get("type") != "assistant":
            continue
        for c in reversed(content_items(e)):
            if c.get("type") != "tool_use" or c.get("name") != "Bash":
                continue
            command = str((c.get("input") or {}).get("command") or "")
            for found in reversed(CHECKOUT_RE.findall(command)):
                if Path(found).is_dir():
                    return found
    return fallback


def checkout_state(cwd: str) -> dict:
    """Uncommitted file count and HEAD of the worker's last checkout; empty when it is not a git checkout."""
    if not cwd or not Path(cwd).is_dir():
        return {}
    try:
        status = subprocess.run(["git", "-C", cwd, "status", "--porcelain"], capture_output=True, text=True,
                                timeout=10)
        head = subprocess.run(["git", "-C", cwd, "log", "-1", "--format=%h %cr"], capture_output=True,
                              text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if status.returncode != 0:
        return {}
    return {"dirty": len([ln for ln in status.stdout.splitlines() if ln.strip()]),
            "head": head.stdout.strip()}


def own_task_live(entries: list) -> bool:
    """True when the worker started more background Bash jobs than task notifications reached it."""
    started = sum(1 for e in entries if e.get("type") == "assistant" for c in content_items(e)
                  if c.get("type") == "tool_use" and c.get("name") == "Bash"
                  and (c.get("input") or {}).get("run_in_background"))
    ended = sum(1 for e in entries if e.get("type") == "user" and "<task-notification>" in entry_text(e))
    return started > ended


@functools.lru_cache(maxsize=8)
def _returned_results(parent, signature):
    """Fold native completed Agent results once per parent transcript fingerprint; retain no report text."""
    import transcript_index
    def step(state,row,streams):
        if not isinstance(row,dict) or row.get('isSidechain'):
            return state
        if row.get('type')=='assistant':
            for block in content_items(row):
                if block.get('type')=='tool_use' and block.get('name') in ('Agent','Task') and block.get('id'):
                    state['pending'][block['id']]=True
                    inputs=block.get('input')
                    resumed=inputs.get('resume') if isinstance(inputs,dict) else None
                    if resumed:
                        state['done'].pop(resumed,None)
        elif row.get('type')=='user':
            result=row.get('toolUseResult')
            for block in content_items(row):
                if block.get('type')!='tool_result' or block.get('tool_use_id') not in state['pending']:
                    continue
                state['pending'].pop(block['tool_use_id'],None)
                if (block.get('is_error') is True or not isinstance(result,dict)
                        or result.get('status')!='completed' or not isinstance(result.get('agentId'),str)):
                    continue
                content=result.get('content')
                if isinstance(content,list) and any(isinstance(p,dict) and p.get('type')=='text'
                        and isinstance(p.get('text'),str) and p['text'].strip() for p in content):
                    state['done'][result['agentId']]=row.get('timestamp') or ''
        return state
    try:
        state,_=transcript_index.fold(parent,'worker-returned-results',2,
            lambda:dict(pending={},done={}),step,checkpoint_bytes=64*1024,budget_s=.1)
        return state['done'] if isinstance(state.get('done'),dict) else None
    except (OSError,ValueError,KeyError,TypeError,transcript_index.Deferred):
        return None


def returned_report(path,agent,last_at):
    if path.parent.name!='subagents':
        return False
    parent=path.parent.parent.with_suffix('.jsonl')
    try:
        stat=parent.stat()
    except FileNotFoundError:
        return False
    except OSError:
        return None
    results=_returned_results(str(parent),(stat.st_ino,stat.st_size,stat.st_mtime_ns))
    if results is None:
        return None
    if agent not in results:
        return False
    at=parse_ts(results[agent])
    try:
        return at>=last_at if at else None
    except TypeError:
        return None


def inspect(path: Path, quiet_min: float, now: dt.datetime, checkout: bool = True) -> dict:
    agent = path.stem[len("agent-"):] if path.stem.startswith("agent-") else path.stem
    meta = {}
    try:
        meta = json.loads(path.with_suffix(".meta.json").read_text())
    except (OSError, ValueError):
        pass
    entries = tail_entries(path)
    stamped = [e for e in entries if parse_ts(e.get("timestamp") or "")]
    last = stamped[-1] if stamped else {}
    last_at = parse_ts(last.get("timestamp") or "") if last else None
    if last_at is None:
        last_at = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc)
    handed_back = any(c.get("type") == "tool_use" and c.get("name") == HANDBACK_TOOL
                      for e in entries if e.get("type") == "assistant" for c in content_items(e))
    said = next((entry_text(e) for e in reversed(stamped) if e.get("type") == "assistant" and entry_text(e)), "")
    age_min = max(0.0, (now - last_at).total_seconds() / 60)
    returned=False if handed_back else returned_report(path,agent,last_at)
    # None: the parent transcript is not indexed yet (19 passes on a 98 MB one). The verdict stays as it was before this
    # reader existed, with a note, so a truly stalled helper is never hidden meanwhile.
    if handed_back or returned is True:
        verdict = "DONE"
    elif meta.get("finished"):
        verdict = "WAITING" if own_task_live(entries) else "STALLED"
    elif age_min >= quiet_min:
        verdict = "STALLED"
    else:
        verdict = "RUNNING"
    cwd = last_checkout(entries, str(last.get("cwd") or ""))
    return {"agent": agent, "verdict": verdict, "description": str(meta.get("description") or ""),
            "finished": bool(meta.get("finished")), "last_at": last_at.isoformat(), "age_min": round(age_min, 1),
            "last_said": (("Return receipt is not yet readable. " if returned is None else "")+said)[:160], "cwd": cwd, **checkout_state(cwd if verdict == "STALLED" and checkout else "")}


def subagent_dir(session: str = "", transcript: str = "") -> Path | None:
    if transcript:
        d = Path(transcript).with_suffix("") / "subagents"
        return d if d.is_dir() else None
    if not session:
        return None
    for d in projects_dir().glob("*/" + session + "/subagents"):
        if d.is_dir():
            return d
    return None


def matching_terminals(owner, terminals):
    """Resolve native addresses and machine-qualified names without borrowing a different host's worker."""
    o = str(owner or '').strip().lower()
    machine = ''
    if '@' in o:
        o, machine = o.rsplit('@', 1)
        import machine_allocator
        try:
            record = next((m for m in machine_allocator.read_registry().get('machines', [])
                           if machine in (m.get('name'), m.get('herdr'), m.get('ssh'))), {})
        except (OSError, ValueError):
            return None
        # Launch receipts bind allocator names to native addresses even after a Herdr machine rename.
        for path in (Path.home() / '.agents/state/worker-launches').glob('*.json'):
            try:
                receipt = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(receipt, dict):
                continue  # restart counters share this private directory
            if str(receipt.get('name') or '').lower() == o and str(receipt.get('on') or '').lower() == machine:
                matched = [t for t in terminals if t.get('address') == receipt.get('address')
                           and str(t.get('name') or '').lower() == o]
                if matched:
                    return matched
        machine = str(record.get('herdr') or machine).lower()
        if not any(str(t.get('address') or '').lower().startswith(machine + '/') for t in terminals):
            return None  # missing/stale mapping cannot prove a worker ended
    matches = []
    for terminal in terminals:
        address = str(terminal.get('address') or '').lower()
        if machine and not address.startswith(machine + '/'):
            continue
        names = (address, address.rsplit('/', 1)[-1], str(terminal.get('name') or '').lower(),
                 str(terminal.get('where') or '').lower().split(' / ')[0])
        if o and o in names:
            matches.append(terminal)
    return matches


def find_terminal(owner, terminals):
    matches = matching_terminals(owner, terminals)
    return matches[0] if matches and len(matches) == 1 else None


DURATION_STATUS = re.compile(r"^\s*(?:[•●◦]\s*)?(?:Working|Thinking|Running|Compacting)\s*"
                             r"\((?:\d+(?:ms|[hms])\s*)+\)\s*$", re.I | re.M)


def codex_duration_footer(tail: str) -> bool:
    """A renderer status directly above the live composer supersedes a cached idle state."""
    lines = [line.strip() for line in tail.splitlines() if line.strip()]
    for i in range(len(lines)-1, 0, -1):
        if lines[i].startswith("›"):
            status = lines[i-1]
            return bool(re.fullmatch(r"›(?:\s+Ask Codex[^\n]*)?", lines[i])
                        and status.startswith(("•", "●", "◦")) and DURATION_STATUS.fullmatch(status))
    return False


# A permission or approval dialog: a numbered menu whose first option is "Yes" (Claude Code and Codex both
# draw one). The agent's own status record can still say done or idle under it (2026-12-21: a remote worker
# sat on an auto-mode approval dialog while `hc ls` and the Herdr sidebar showed it done).
APPROVAL_MENU = re.compile(r"^\s*(?:[❯›>▌]\s*)?1\.\s+Yes\b", re.M)
# Evidence that the agent ran a tool: a tool-call header or the TUI's collapsed summary line.
TOOL_EVIDENCE = re.compile(
    r"^\s*(?:[●⏺•]\s*)?(?:Bash|Read|Edit|MultiEdit|Write|Update|Grep|Glob|Search|Task|Agent|WebFetch|WebSearch|"
    r"Skill|NotebookEdit|mcp__[\w-]+)\(|"
    r"\b(?:Ran|Read|Searched for|Listed|Wrote|Edited|Called|Updated)\s+\d+\s+\w+|"
    r"^\s*•\s+(?:Ran|Explored|Edited|Read|Searched|Called)\b", re.M)


def native_state(terminal: dict):
    status = terminal.get("status")
    return status.get("state") if isinstance(status, dict) else status


def prompt_is_empty(screen):
    """The screen shows an input line with nothing typed in it."""
    return bool(re.search(r"(?:^|\n)\s*[❯›>]\s*(?:Ask Codex[^\n]*)?\s*(?:\n|$)", screen or ""))


def inspect_terminal(terminal: dict, screen: str) -> dict:
    """Fresh Herdr status plus screen evidence; Codex's input stays visible while working.

    BLOCKED: an approval dialog is open (or the native status says blocked), whatever the status record says.
    NO_WORK: started, then idle at done/idle within its first turn with no tool call on screen: it ended
    without doing its brief (a brief path missing on that machine, a refusal, a question it asked itself)."""
    status = native_state(terminal)
    # Read the active status area, not a quoted old output line further up the screen.
    tail = "\n".join((screen or "").splitlines()[-10:])
    busy = bool(re.search(r"^\s*(?:[•●◦]\s*)?(?:Working|Thinking|Running|Compacting)\s*\([^\n]*interrupt",
                          tail, re.I | re.M))
    if terminal.get("agent") == "claude-code":
        busy = busy or bool(re.search(r"^\s*⏵⏵\s+[^\n]*\besc to interrupt\b", tail, re.I | re.M))
    if terminal.get("agent") == "codex":
        busy = busy or (bool(DURATION_STATUS.search(tail)) if status == "working" else codex_duration_footer(tail))
    idle = prompt_is_empty(screen)
    alive = terminal.get("state") not in ("finished", "exited", "ended", "dead") and terminal.get("agent") in ("codex", "claude-code")
    queued = bool(re.search(r"Messages to be submitted(?: after next tool call)?", tail, re.I))
    wedged = alive and queued and idle and not busy
    menu = bool(APPROVAL_MENU.search("\n".join((screen or "").splitlines()[-30:])))
    if alive and (status == "blocked" or menu and not busy):
        return {"agent": terminal.get("address", ""), "verdict": "BLOCKED",
                "reason": "approval prompt open" + (f" (status {status})" if status not in (None, "blocked") else ""),
                "next": "read the prompt (hc read); reroute the task around it or surface it to Simon; "
                        "never approve it on the worker's behalf"}
    turn = terminal.get("turn")
    if (alive and screen and not busy and not wedged and status in ("done", "idle")
            and isinstance(turn, int) and turn <= 1 and not TOOL_EVIDENCE.search(screen)):
        return {"agent": terminal.get("address", ""), "verdict": "NO_WORK",
                "reason": f"first turn ended at {status} with no tool call on screen",
                "next": "read its screen (hc read) for why it stopped; fix the cause (a brief path missing on "
                        "that machine, a question) and send the task again, or take it over"}
    verdict = "WEDGED" if wedged else ("RUNNING" if alive and screen and (busy or status == "working" and not idle) else "STALLED")
    return {"agent": terminal.get("address", ""), "verdict": verdict,
            "reason": "queued messages at idle prompt" if wedged else ("busy screen and live status" if verdict == "RUNNING" else "idle, ended or busy evidence unavailable"),
            "next": "relaunch the worker with its unfinished task; read any unrelayed report from its screen" if wedged else "inspect the worker's next action"}


def observe_terminal(terminal, screen, observations, now=None, eta_seconds=None):
    """Track turn + substantive screen changes, excluding busy timers and status animations."""
    at = time.time() if now is None else now
    address = terminal.get("address") or terminal.get("name")
    result = inspect_terminal(terminal, screen)
    # A busy timer ticking is not task progress. Never persist screen text (it can contain private output).
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", screen or "")
    text = re.sub(r"^.*(?:esc to interrupt|tokens? left|context left).*$", "", text, flags=re.M | re.I)
    text = DURATION_STATUS.sub("", text)
    fingerprint = hashlib.sha256((str(terminal.get("turn")) + text.strip()).encode()).hexdigest()
    old = observations.get(address, {})
    since = old.get("since", at) if old.get("fingerprint") == fingerprint else at
    eta = eta_seconds or old.get("eta_seconds") or QUIET_MIN * 60
    observations[address] = {"fingerprint": fingerprint, "since": since, "eta_seconds": eta}
    if screen and result["verdict"] == "RUNNING" and at - since > 2 * eta:
        result.update(verdict="WEDGED", reason="no observed progress past 2x ETA",
                      next="relaunch the worker with its unfinished task; read its screen for an unread report first")
    return result


def terminal_observation(terminal, screen, now=None, eta_seconds=None):
    """One shared observation store for the Stop gate and heartbeat, one file per terminal."""
    import atomic_file
    if not screen:
        return {"verdict": "UNKNOWN", "next": "read the worker screen; no progress evidence available"}
    address = terminal.get("address") or terminal.get("name") or "unknown"
    path = state_dir() / ("terminal-" + hashlib.sha256(address.encode()).hexdigest()[:20] + ".json")
    try:
        observations = json.loads(path.read_text())
    except (OSError, ValueError):
        observations = {}
    result = observe_terminal(terminal, screen, observations, now, eta_seconds)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps(observations))
    return result


def hc_json(command, run=subprocess.run, timeout=1):
    try:
        import machine_allocator
        p = machine_allocator.run_hc(["hc", *command, "--json"], run, capture_output=True, text=True, timeout=timeout)
        value = json.loads(p.stdout or '{}') if p.returncode == 0 else {}
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return {}


def confirm_send(address, text, run=subprocess.run, sleep=time.sleep, polls=2, before=None, already_sent=False,
                 send_options=(), budget_seconds=6, observe_only=False, receipt=None):
    """Native turns advance when work ends. Busy/queued delivery stays pending, never retried."""
    deadline = time.monotonic() + budget_seconds
    def query(command, limit=1):
        left = deadline - time.monotonic()
        return hc_json(command, run, min(limit, left)) if left > 0 else {}
    baseline = before if before is not None else query(["get", address]).get("turn")
    for attempt in range(1 if observe_only else 2):
        if not (already_sent and attempt == 0):
            receipt = query(["send", *send_options, address, text], 3)
        receipt = send_receipt(receipt)
        if receipt and receipt.get('started') is True and receipt.get('status') == 'done':
            return {"delivered": True, "address": address, "turn": receipt.get('turn', baseline),
                    "receipt": receipt, "completed": True}
        accepted = isinstance(receipt, dict) and isinstance(receipt.get('turn'), int) and not receipt.get('error')
        send_turn = receipt['turn'] if accepted else None
        for _ in range(polls):
            current = query(["get", address])
            screen = query(["read", address]).get("text", "")
            status = current.get('status') or {}
            terminal = dict(current, agent=status.get('app') if isinstance(status, dict) else current.get('agent'))
            verdict = inspect_terminal(terminal, screen)
            turn = current.get("turn")
            queued = 'Messages to be submitted' in '\n'.join(screen.splitlines()[-10:])
            if accepted and screen and isinstance(turn, int) and turn > send_turn and not queued:
                return {"delivered": True, "address": address, "turn": turn}
            if verdict["verdict"] in ("WEDGED", "BLOCKED"):
                return {"delivered": False, "address": address, "verdict": verdict["verdict"], "next": verdict["next"]}
            busy = status.get('state') if isinstance(status, dict) else status
            if queued or verdict['verdict'] == 'RUNNING' or busy == 'working':
                return {"delivered": False, "pending": True, "address": address, "before": baseline,
                        "created_ms": current.get('created_ms'), "receipt": receipt if accepted else None,
                        "next": "observe the pending worker turn; do not resend or relaunch healthy busy work"}
            sleep(0.1)
    return {"delivered": False, "address": address, "before": baseline,
            "next": "relaunch the worker with the same unfinished task; no turn advance was observed"}


def pending_path(address, text):
    return state_dir() / ('pending-' + hashlib.sha256((address + '\0' + text).encode()).hexdigest() + '.json')


TAKEN_BYTES = 32 * 1024 * 1024


def messages_in(words):
    """The whole messages one line of a chat holds: the line itself, without the frame a chat puts around a long paste, and what each
    hc tag frames. A text inside a longer one is a quote, not a delivery."""
    words = re.sub(r'^<pasted_content id="[^"]*">\n?(.*?)\n?</pasted_content(?: id="[^"]*")?>$', r'\1', words.strip(), flags=re.S)
    return {w.strip() for w in (words, *re.findall(r'<hc from=[^>]*>(.*?)</hc>', words, re.S))}


def login_folders():
    """Every profile's own Claude login folder on this machine: a chat on one keeps its records there, not in ~/.claude."""
    try:
        import boundaries
        return [Path(home).expanduser() for home in boundaries.claude_homes()]
    except (Exception, SystemExit):  # an identity that cannot be read leaves the default folder
        return []


def chat_file(session):
    """The transcript of this Claude session on any login, or None; WORKER_LIVENESS_PROJECTS names the only folder."""
    folders = [projects_dir()]
    if not os.environ.get("WORKER_LIVENESS_PROJECTS"):
        folders += [home / "projects" for home in login_folders()]
    return next((path for folder in folders for path in folder.glob("*/" + session + ".jsonl")), None) if session else None


def taken(address, text, since, session=None):
    """Does the receiver's own transcript show that it took this text at or after `since`? Its turn number moves only when it comes to rest,
    and one background job keeps it from that: summaries it had read within two minutes counted as lost for nine hours (29 Dec 2026).
    A text that still waits in its queue has no such line. Another machine's or another program's chat gives no answer: False."""
    if '/' in address or not text.strip():
        return False
    if session is None:
        import merge_record
        session = merge_record.terminal_session(address, [home / "sessions" for home in login_folders()])
    path = chat_file(session)
    try:
        with open(path, 'rb') if path else open(os.devnull, 'rb') as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - TAKEN_BYTES))
            for raw in f:
                if b'queued_command' not in raw and b'"type":"user"' not in raw:
                    continue
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                note = row.get('attachment') or {}
                if row.get('type') == 'user' and not row.get('toolUseResult'):
                    words = (row.get('message') or {}).get('content')
                elif row.get('type') == 'attachment' and note.get('type') == 'queued_command':
                    words = note.get('prompt')
                else:
                    continue
                if isinstance(words, list):
                    words = '\n'.join(str(p.get('text') or '') for p in words if isinstance(p, dict) and p.get('type') == 'text')
                at = parse_ts(row.get('timestamp') or '')
                if at and at.timestamp() >= since - 5 and text.strip() in messages_in(str(words or '')):
                    return True
    except OSError:
        pass
    return False


def dispatch(address, text, typed=False, **kwargs):
    """Pending receipts deduplicate retries. Recovery stays a normal native-reviewed command. `typed`: an agent wrote this text
    into a command, so it is read for an order past its owner (bin/decision_owner.py)."""
    import atomic_file
    import ship_evidence
    problem = ship_evidence.claim_problem(os.getcwd(), text)
    if problem:
        return {'delivered': False, 'refused': True, 'address': address, 'next': problem}
    path = pending_path(address, text)
    try:
        pending = json.loads(path.read_text())
    except (OSError, ValueError):
        pending = {}
    label = pending.get('label') or ''  # a retry looks for the words as they went out
    text = label + text
    if pending:
        kwargs.update(before=pending.get('before'), already_sent=True, observe_only=True, receipt=pending.get('receipt'))
    if not (pending or kwargs.get('already_sent')) and untagged_sender(text, to=address):
        if text.lstrip().startswith('/'):  # a label would turn the command into plain text
            return {'delivered': False, 'address': address, 'next': untagged_sender(text, to=address)[0]}
        label = sender_label()
        text = label + text
    beside = ''
    if typed and not pending:
        import decision_owner
        beside = decision_owner.remark(address, text, seconds=decision_owner.SEARCH_S)  # a command may wait for the search of his words; a hook may not
    import machine_allocator as alloc
    held = '' if pending or kwargs.get('already_sent') else alloc.restart_holds([address])
    if held:
        return {'delivered': False, 'refused': True, 'held': True, 'address': address, 'next': held}
    machine = alloc.machine_alias(alloc.read_registry(), address.rpartition('/')[0] or 'here')
    from contextlib import nullcontext
    guard = nullcontext(True) if pending else alloc.start_order_guard(
        machine['name'] if machine else None, native_address=address)
    with guard as allowed:
        if not allowed:
            return {'delivered':False,'address':address,'next':'source quiet; route the task through fleet placement'}
        result = confirm_send(address, text, **kwargs)
    if beside:
        result['remark'] = beside
    if pending and result.get('pending') and taken(address, text, pending.get('at', time.time())):
        result = {'delivered': True, 'address': address, 'receipt': pending.get('receipt'), 'taken': True}
    if not pending and not kwargs.get('already_sent'):
        try:
            import agent_door
            native = {}
            def metadata(target):
                if target not in native:native[target]=hc_json(['get',target],run=kwargs.get('run',subprocess.run))
                return native[target]
            agent_door.check(address,text,get=metadata)
        except Exception:
            pass  # Counter failure cannot lose a send or its pending receipt.
    if result.get('pending'):
        at = pending.get('at', time.time())
        # Send age says nothing about progress. The shared observer owns WEDGED deadlines.
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_file.write_text(path, json.dumps(dict(at=at, before=result.get('before'),
                                                   created_ms=result.get('created_ms'), receipt=result.get('receipt'), label=label)), mode=0o600)
        return result
    path.unlink(missing_ok=True)
    if not result['delivered']:
        result['next'] = ('python3 ~/.agents/bin/worker_launch.py relaunch ' + shlex.quote(address)
                          + ' --message ' + shlex.quote(text))
    return result


def send_receipt(value):
    """Accept native completion or a turn receipt; started:true alone is never completion."""
    if isinstance(value, dict):
        if value.get('error') or value.get('is_error') or value.get('exit_code', value.get('exitCode', 0)):
            return None
        if (isinstance(value.get('turn'), int) or
                value.get('started') is True and value.get('status') == 'done'):
            return value
        for key in ('stdout', 'output', 'text'):
            if key in value:
                return send_receipt(value[key])
    if isinstance(value, str):
        try:
            return send_receipt(json.JSONDecoder().raw_decode(value.lstrip())[0])
        except ValueError:
            return None
    return None


CLOCK = re.compile(r"(?<![\d/:+-])(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?![\d:])")
ZONE = re.compile(r"\s*(Z\b|UTC\b|GMT\b|[+-]\d{2}(?::?\d{2})?\b|[A-Za-z_]+/[A-Za-z_/]+)")
WAIT_CLAIM = re.compile(r"\b(waiting|pending|not ready|rebuilding|due|ETA)\b", re.I)


UNTAGGED = 'UNTAGGED_SENDER'


# A named sender, or a bare built-in command such as /compact. A skill call (/sk:...) can order a merge, so it needs a name.
NAMED = re.compile(r'\s*(?:\[from [\w.:/ -]+\]|/[a-z-]+(?:\s*$|\s+(?!.*(?:#\d|/pull/))))', re.S)


def untagged_sender(text, get=None, to=''):
    """hc tags a send with its sender only when the sending program has reported itself to hc. Without that, the
    receiver reads the message as typed by Simon (22 Dec 2026: a worker's "#2706 accepted ..." became his merge order;
    it had a terminal id, but hc showed `reported: false` for it). The same holds for the receiver `to`: 25 Dec 2026 one
    restarted chat never reported itself, and 14 of 16 messages of known agents arrived there without a tag."""
    if NAMED.match(text):
        return []
    terminal = os.environ.get('HC_TERMINAL_ID')
    why = 'this session has no Herdr terminal id' if not terminal else \
        'hc does not recognise this session' if (get or hc_json)(['get', terminal]).get('reported') is False else \
        f'hc does not recognise the session in {to}' if to and (get or hc_json)(['get', to]).get('reported') is False else ''
    return why and [UNTAGGED + ': ' + why + ', so the receiver would read this as typed by Simon. Start the text '
                    'with "[from <your session name>] " and send it again.'] or []


def sender_label(session='', get=None):
    """'[from <name>] ' of this session: its terminal's name, else its address, else its session."""
    terminal = os.environ.get('HC_TERMINAL_ID') or ''
    name = (get or hc_json)(['get', terminal]).get('name') if terminal else ''
    name = re.sub(r'[^\w.:/ -]+', ' ', str(name or terminal or 'session ' + (session[:8] or 'unknown'))).strip()
    return f'[from {name or "session"}] '


SEND_TEXT = re.compile(r'''\bhc\s+send\s+(?:--(?:if|timeout)\s+\S+\s+|--?[\w-]+(?:=\S+)?\s+)*(?:"[^"\s]+"|'[^'\s]+'|[^\s"'-]\S*)\s+(?:--(?:if|timeout)\s+\S+\s+|--?[\w-]+(?:=\S+)?\s+)*["'](?!\s*(?:\[from |/))''')


def with_label(command, sent, label, cwd=''):
    """The command with the label at the head of each `hc send` text that has none, or '' when it can't be proven that exactly those
    texts changed and nothing else."""
    import agent_sends
    new, count = SEND_TEXT.subn(lambda m: m.group() + label, command)
    wanted = [(to, text if NAMED.match(text) else label + text) for to, text in sent]
    changed = sum(not NAMED.match(text) for _, text in sent)
    return new if count == changed and agent_sends.sends_in(new, cwd)[0] == wanted else ''


def report_flags(text, timezone=None):
    """Audit each clock independently; another timestamp's zone cannot qualify a bare clock."""
    from zoneinfo import ZoneInfo  # here, as this file is loaded twice for each Bash call
    flags = []
    for clock in CLOCK.finditer(text):
        suffix = ZONE.match(text, clock.end())
        if not suffix:
            flags.append('BARE_HOST_TIME: use a relative duration or the orchestrator timezone with its zone')
            continue
        zone = suffix.group(1)
        if timezone:
            expected = now_utc().astimezone(ZoneInfo(timezone)).utcoffset()
            if zone in ('Z', 'UTC', 'GMT'):
                offset = dt.timedelta()
            elif zone.startswith(('+', '-')):
                digits = zone[1:].replace(':', '')
                offset = dt.timedelta(hours=int(digits[:2]), minutes=int(digits[2:] or '0'))
                offset *= -1 if zone[0] == '-' else 1
            else:
                try:
                    offset = now_utc().astimezone(ZoneInfo(zone)).utcoffset()
                except (ValueError, KeyError):
                    offset = None
            if offset != expected:
                flags.append('WRONG_REPORT_ZONE: convert host time to ' + timezone + ' or use a duration')
    return list(dict.fromkeys(flags))


def probe_artifact(asset=None, url=None, expected=()):
    """Explicit operator-selected target only; never follow URLs or commands found in a report."""
    if not (asset or url) or not expected or any(not part for part in expected):
        return None
    from http.client import HTTPException  # here, as this file is loaded twice for each Bash call
    try:
        if asset:
            with open(asset, 'rb') as stream:
                body = stream.read(1024 * 1024)
        else:
            from urllib.request import Request, urlopen
            from urllib.parse import urlsplit
            parsed = urlsplit(url)
            if parsed.scheme not in ('http', 'https') or parsed.username or parsed.password:
                return None
            req = Request(url, headers={'Cache-Control': 'no-cache'})
            with urlopen(req, timeout=5) as response:
                if response.status != 200:
                    return None
                body = response.read(1024 * 1024)
        return all(part.encode() in body for part in expected)
    except (OSError, ValueError, HTTPException):
        return None  # A failed probe is unknown, never proof that the deliverable is pending.


def assess_report(text, timezone, observed=None, eta_minutes=None):
    flags = report_flags(text, timezone)
    if eta_minutes is None and WAIT_CLAIM.search(text):
        durations = re.findall(r'\b(\d+(?:\.\d+)?)\s*(minutes?|mins?|hours?|hrs?)\b', text, re.I)
        eta_minutes = max((float(n) * (60 if unit.lower().startswith('h') else 1)
                           for n, unit in durations), default=None)
    if observed is True:
        verdict = 'READY'
        action = 'serve the verified deliverable now; send READY immediately, separate from merge readiness'
        if WAIT_CLAIM.search(text):
            flags.append('STALE_WAIT: the requested artifact already serves despite the waiting claim')
    elif observed is False:
        verdict, action = 'WAITING', 'name exactly what remains against the observed target'
    else:
        verdict, action = 'UNVERIFIED', 'probe the exact preview asset, PR head or CI run before relaying an ETA'
        flags.append('UNVERIFIED_WAIT: worker status alone is not readiness evidence')
    if eta_minutes is not None and eta_minutes > 10 and observed is not True:
        flags.append('CHALLENGE_ETA: what is left, exactly, and can it be served now in draft?')
    return dict(verdict=verdict, flags=flags, action=action)


LOST, LOST_FILE, LOST_AT = 'report.lost', 'report.file', 'report.at'  # a worker's own labels, read by bin/session-reaper.py relay_lost
IN_DATABASE = 'report.stored'  # `1`: a message of this terminal stands in the shared database
NOT_DELIVERED = re.compile(r'\{\s*"error"\s*:\s*\{.{0,400}?"(?:kind|message)"', re.S)


def is_lost_file(path):
    """A label is any program's to write, so the home machine reads a report only from the folder lost_report keeps them in."""
    parts = Path(path).parts
    return path.startswith('/') and '..' not in parts and parts[-4:-1] == ('state', 'worker-liveness', 'lost-reports') and path.endswith('.json')


LOST_KEEP_S = 30 * 86400  # as long as bin/state_retention.py keeps a file here


def lost_dir():
    return state_dir() / 'lost-reports'


def lost_rows(data):
    """The kept texts of one file. A worker's machine that is behind still writes a single one."""
    return data if isinstance(data, list) else [data] if isinstance(data, dict) else []


def keep_texts(sender, texts, drop=()):
    """Keep messages that did not get through, [{to, text, at}], whole, in the sender's own file. bin/session-reaper.py relay_lost hands
    each one over once. `drop` takes those of the same send out again. Returns the file."""
    import atomic_file
    path = lost_dir() / (re.sub(r'[^\w-]', '_', sender) + '.json')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(path.parent / '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            rows = lost_rows(json.loads(path.read_text(encoding='utf-8')))
        except (OSError, ValueError):
            rows = []
        rows = [r for r in rows if time.time() - r.get('at', 0) < LOST_KEEP_S]
        rows += [r for r in (dict(t, **{'from': sender}) for t in texts) if r not in rows]
        rows = [r for r in rows if r not in [dict(t, **{'from': sender}) for t in drop]]
        atomic_file.write_text(path, json.dumps(rows, ensure_ascii=False), mode=0o600, encoding='utf-8')
    return path


NOBODY = 'lost-nobody.json'  # the kept texts whose two ends hc does not know: shown in the daily list, sent to nobody
PROGRAM = 'program'  # the sender of a text that no terminal sent


def note_nobody(texts):
    import atomic_file
    path = state_dir() / NOBODY
    if texts or path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_file.write_text(path, json.dumps(sorted(' '.join(t.split())[:80] for t in texts), ensure_ascii=False), mode=0o600, encoding='utf-8')


def nobody_kept():
    """The first words of each such text."""
    try:
        return [str(t) for t in json.loads((state_dir() / NOBODY).read_text(encoding='utf-8'))]
    except (OSError, ValueError, TypeError):
        return []


def take_over_kept():
    """The texts the summary windows still held when they ended (30 Dec 2026) go the way of every undelivered message. Each file
    ends once its texts stand there. Returns a line for each file that could not be read; that one stays."""
    import agent_door
    unread = []
    for path in sorted((agent_door.state_dir() / 'kept').glob('*.json')):
        with open(path.with_suffix('.lock'), 'a') as lock:  # an older program may still be sending from it
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                box = json.loads(path.read_text(encoding='utf-8'))
                texts = [dict(to=k['to'], text=k['text'], at=k['at'], profile=box.get('profile') or '') for k in box['kept']]
                if texts:
                    keep_texts(box['sender'], texts)
                path.unlink()
            except (OSError, ValueError, KeyError, TypeError) as error:
                unread.append(f'the kept reports in {path} cannot be read ({type(error).__name__}); they stay there')
    return unread


def hand_over_now(start=subprocess.Popen):
    """One hand-over in the background; the home machine's watch does the same as soon as it sees the mark."""
    try:
        start([sys.executable, str(Path(__file__).with_name('session-reaper.py')), 'relay-lost'], start_new_session=True,
              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def ring(me, *labels, run=subprocess.run):
    """Mark a sender's terminal; the home machine sees each new mark of every machine at once (bin/scheduled_tasks.py relay_on_mark)."""
    try:
        import machine_allocator
        return bool(me) and machine_allocator.run_hc(['hc', 'label', me, LOST + '=1', *labels, LOST_AT + '=%.3f' % time.time()], run, capture_output=True,
                                                     text=True, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def keep_marked(me, texts, run=subprocess.run, start=subprocess.Popen, or_none=False):
    """Keep the texts, mark their sender's terminal for the home machine and start a hand-over. False without the mark: then only this
    machine's own look finds them, and a server has none. With `or_none` they are taken out again then, and nothing is started."""
    marked = ring(me, LOST_FILE + '=' + str(keep_texts(me or PROGRAM, texts)), run=run)
    if or_none and not marked:
        keep_texts(me or PROGRAM, (), drop=texts)
        return False
    hand_over_now(start)
    return marked


def keep_and_hand_over(me, texts, run=subprocess.run, start=subprocess.Popen):
    """keep_marked, and what the sender is told."""
    marked = keep_marked(me, texts, run, start)
    return ("It is saved and goes out by itself: to that terminal once it takes input, else to whoever leads now. Don't send it again."
            if marked else 'It is saved, but its terminal could not be marked for the home machine.')


def keep_sent(sent):
    """Texts a restart held back go out by themselves once their terminal is back; nobody has to send them again."""
    now = time.time()
    return keep_and_hand_over(os.environ.get('HC_TERMINAL_ID'), [dict(to=to, text=text, at=now + n / 1000) for n, (to, text) in enumerate(sent)])


def lost_report(payload, run=subprocess.run, get=None, start=subprocess.Popen):
    """Every message of a command that hc refused is kept, marked on its sender's terminal and handed over at once: to the same terminal
    when it takes input again, else to whoever leads now. WHY (22 Dec 2026): a worker on another machine finished a pull request, hc
    there would not send to the Orchestrator's new address, and nobody knew until its terminal had ended. Which of two sends failed is
    unknown, so both are kept; the hand-over skips one that arrived. A leader's word to its own worker is no report."""
    me, error = os.environ.get('HC_TERMINAL_ID'), str(payload.get('error') or payload.get('tool_response') or '')
    if not me or not NOT_DELIVERED.search(error):
        return ''
    import agent_sends
    get = get or (lambda address: hc_json(['get', address], timeout=3))
    sent, _ = agent_sends.sends_in((payload.get('tool_input') or {}).get('command', ''), payload.get('cwd') or '')
    lost = [(to, text) for to, text in sent if text.strip() and get(to).get('parent') != me]
    if not lost:
        return ''
    now = time.time()
    kept = keep_and_hand_over(me, [dict(to=to, text=text, at=now + n / 1000) for n, (to, text) in enumerate(lost)], run, start)
    return 'REPORT NOT DELIVERED to %s. %s Also write the whole report as your final message.' % (
        ', '.join(dict.fromkeys(to for to, _ in lost)), kept)


def count_sends(sent, budget_s=2):
    """The message counter, for at most budget_s in all: it asks Herdr about each end and may be slow or broken."""
    def count():
        try:
            import agent_door
            for to, text in sent:
                agent_door.check(to, text)
        except (Exception, SystemExit):
            pass  # a send that goes uncounted costs nothing else
    worker = threading.Thread(target=count, daemon=True)
    worker.start()
    worker.join(budget_s)



def native_message_result(payload):
    """The count after SendMessage; no label rule, length rule, note or refusal."""
    if payload.get('hook_event_name')!='PostToolUse' or payload.get('is_error'):
        return
    try:
        import agent_roles
        import agent_door
        me=os.environ.get('HC_TERMINAL_ID')
        if not me or agent_roles.role_of(me)!=agent_roles.SUB:
            return
        given=payload.get('tool_input') or {}
        named=re.sub(r'\s*\[[^\]]*\]$','',str(given.get('to') or given.get('recipient') or ''))
        live=agent_roles.seats() if named else None
        to=next((a for a in sorted((live or {}).get('tops') or ()) if named in (a,live['terms'][a].get('name'))),'')
        text=str(given.get('message') or given.get('content') or '')
        if not to or not text:
            return
        agent_door.check(to,text)
    except Exception as error:
        from config_events import record_hook_error
        record_hook_error('bin/worker_liveness.py',error)

def send_hook(payload):
    """Observe a standalone native send. Hooks never type, retry or stop a terminal."""
    if payload.get('tool_name')=='SendMessage':
        native_message_result(payload)
        return '' 
    command = (payload.get('tool_input') or {}).get('command', '')
    if payload.get('hook_event_name') == 'PostToolUseFailure':
        return lost_report(payload) if 'hc send' in command else ''
    if payload.get('hook_event_name') == 'PreToolUse' and 'hc send' in command:
        import agent_sends
        sent, others = agent_sends.sends_in(command, payload.get('cwd') or '')
        import ship_evidence
        problem = next((p for _, text in sent if (p := ship_evidence.claim_problem(payload.get('cwd') or '.', text))), '')
        if problem:
            return problem
        unnamed = next((flag for to, text in sent for flag in untagged_sender(text, to=to)), '')
        if unnamed:
            # Codex runs the command as it was typed: its adapter (bin/agent_runtime.py) passes no rewrite on.
            new = '' if os.environ.get('AGENT_HOOK_HOST') == 'codex' else \
                with_label(command, sent, sender_label(str(payload.get('session_id') or '')), payload.get('cwd') or '')
            if not new:
                return unnamed
            agent_sends.note(sent)  # should another hook's rewrite win, the bare text is still known as an agent's
            payload['relabelled'] = command = new
            sent, others = agent_sends.sends_in(command, payload.get('cwd') or '')
        import machine_allocator
        held = next((why for to, _ in sent for why in [machine_allocator.restart_holds([to])] if why), '')
        if held:
            return held + ' Nothing of this command ran. ' + keep_sent(sent)
        agent_sends.note(sent + [('', text) for text in others])  # first: it tells an agent's text from Simon's words
        count_sends(sent)
    return observed(payload, command)


def observed(payload, command):
    """What is known about the delivery of a standalone `hc send`."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return ''
    # Shell snippets, short circuits, quoted documentation and heredocs cannot prove a send ran.
    # The explicit send CLI owns retries; the hook is deliberately observation-only.
    if len(tokens) < 4 or Path(tokens[0]).name != 'hc' or tokens[1] != 'send':
        return ''
    args, options, positional = tokens[2:], [], []
    while args:
        arg = args.pop(0)
        if arg in ('&&', '||', ';', '|'):
            break
        if arg == '--if' and args:
            options += [arg, args.pop(0)]
        elif arg.startswith('--if='):
            options.append(arg)
        elif arg == '--timeout' and args:
            args.pop(0)
        elif not arg.startswith('--'):
            positional.append(arg)
    if len(positional) < 2:
        return ''
    address, text = positional[:2]
    sid = str(payload.get('session_id') or '')
    path = state_dir() / ('dispatch-' + hashlib.sha256((sid + command).encode()).hexdigest() + '.json')
    if payload.get('hook_event_name') == 'PreToolUse':
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'before': hc_json(['get', address]).get('turn')}))
        return ''
    try:
        before = json.loads(path.read_text()).get('before')
        path.unlink()
    except (OSError, ValueError):
        return 'Dispatch unconfirmed: no pre-send snapshot; inspect the worker before claiming delivery.'
    receipt = send_receipt(payload.get('tool_response'))
    if not receipt:
        return f'UNCONFIRMED DISPATCH {address}: no accepted native send receipt; inspect the result before retrying'
    result = dispatch(address, text, before=before, already_sent=True, observe_only=True, send_options=options, receipt=receipt)
    if result['delivered']:
        return f"CONFIRMED DISPATCH {address}: " + ('its chat took this text' if result.get('taken') else f"observed completed turn {result.get('turn')}")
    if result.get('pending'):
        return f"PENDING DISPATCH {address}: {result['next']}; delivery is not yet confirmed"
    return f"UNCONFIRMED DISPATCH {address}: run {result['next']}; started:true is not progress"


def line(r: dict) -> str:
    out = (f"{r['verdict']} agent-{r['agent']}"
           + (f" \"{r['description']}\"" if r["description"] else "")
           + f": last entry {r['age_min']:g} min ago")
    if r["last_said"]:
        out += f", last said \"{r['last_said'][:100]}\""
    if r["verdict"] == "STALLED" and r["cwd"]:
        out += f"; checkout {r['cwd']}"
        if "dirty" in r:
            out += f", {r['dirty']} uncommitted, head {r.get('head') or '?'}"
    return out


TAKEOVER = "check before you call it running (references/parallelization.md § Verify a worker is alive before you call it running)."


def cmd_check(args) -> int:
    session = args.session or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    d = subagent_dir(session, args.transcript or "")
    if d is None:
        print(f"worker_liveness: no subagent transcripts for session {session or '(none given)'}", file=sys.stderr)
        return 2
    paths = sorted(d.glob("agent-*.jsonl"), key=lambda p: p.stat().st_mtime)
    if args.agent:
        wanted = {a.removeprefix("agent-") for a in args.agent}
        paths = [p for p in paths if p.stem.removeprefix("agent-") in wanted]
    if not paths:
        print("worker_liveness: no matching worker transcript", file=sys.stderr)
        return 2
    now = now_utc()
    rows = [inspect(p, args.quiet_min, now) for p in paths]
    if args.json:
        print(json.dumps(rows, indent=1))
    else:
        for r in rows:
            print(line(r))
        if any(r["verdict"] == "STALLED" for r in rows):
            print('Silent: ' + TAKEOVER)
    return 1 if any(r["verdict"] == "STALLED" for r in rows) else 0


ALERT_VERDICTS = ("BLOCKED", "NO_WORK", "WEDGED")


def child_terminals(terms: list, me: str) -> list:
    """Agent terminals whose parent chain reaches `me`, local and remote alike."""
    kids, frontier = [], {me}
    while frontier:
        nxt = [t for t in terms if t.get("parent") in frontier and t not in kids]
        kids += nxt
        frontier = {t.get("address") for t in nxt}
    return [t for t in kids if t.get("agent") in ("claude-code", "codex")]


def cmd_terminals(args, run=subprocess.run) -> int:
    """The orchestrator's per-turn check of its Herdr workers: exit 1 on BLOCKED, NO_WORK or WEDGED."""
    me = args.parent or os.environ.get("HC_TERMINAL_ID", "")
    if not me:
        print("worker_liveness: give --parent or run inside a Herdr terminal", file=sys.stderr)
        return 2
    terms = hc_json(["ls"], run, timeout=10).get("terminals") or []
    rows = []
    for t in child_terminals(terms, me):
        screen = hc_json(["read", t["address"]], run, timeout=5).get("text", "")
        r = terminal_observation(t, screen)
        rows.append(dict(r, address=t["address"], name=t.get("name") or "", status=native_state(t)))
    if args.json:
        print(json.dumps(rows, indent=1))
    else:
        for r in rows:
            print(f"{r['verdict']} {r['address']} ({r['name'] or '?'}, native {r['status']}): "
                  f"{r.get('reason', '')}" + (f"; next: {r['next']}" if r['verdict'] in ALERT_VERDICTS else ""))
    return 1 if any(r["verdict"] in ALERT_VERDICTS for r in rows) else 0


def cmd_hook() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    if payload.get("hook_event_name") not in ("UserPromptSubmit", "SessionStart"):
        return 0
    session = str(payload.get("session_id") or "")
    d = subagent_dir(session, str(payload.get("transcript_path") or ""))
    if d is None:
        return 0
    now = now_utc()
    horizon = now.timestamp() - STALE_HOURS * 3600
    recent = [p for p in d.glob("agent-*.jsonl") if p.stat().st_mtime >= horizon]
    stalled = [r for r in (inspect(p, QUIET_MIN, now) for p in recent) if r["verdict"] == "STALLED"]
    import obligations
    findings = [(r["agent"], f"agent-{r['agent']} silent since {r['last_at'][:16]}Z, no hand-back, checkout {r['cwd'] or 'unknown'}: " + TAKEOVER)
                for r in stalled]
    text = obligations.quiet_context(obligations._root(payload.get("cwd")), session, "worker-liveness", findings)
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": payload["hook_event_name"], "additionalContext": text}}))
    return 0


def main(argv: list) -> int:
    if argv[:1] == ["delivery-hook"]:
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            out = send_hook(payload)
            new = payload.get('relabelled')
            if new and not out.startswith('NOT SENT: '):
                # No permissionDecision: the normal permission flow still decides the rewritten call.
                out = '\n'.join(filter(None, ['Your name was put in front of the message, because the receiver could not see who sends it. '
                                                  'If auto mode denies the call for that change, send it again with the name in front: ' + new[:2000], out]))
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': out,
                                                         'updatedInput': {**payload['tool_input'], 'command': new}}}))
            elif out and payload.get('hook_event_name') in ('PreToolUse', 'PostToolUse', 'PostToolUseFailure'):
                body = {'additionalContext': out}
                if out.startswith((UNTAGGED, 'NOT SENT: ')):
                    body = {'permissionDecision': 'deny', 'permissionDecisionReason': out}
                print(json.dumps({'hookSpecificOutput': {'hookEventName': payload['hook_event_name'], **body}}))
            elif out:
                print(out)
        except (ValueError, OSError):
            pass
        return 0
    if argv[:1] == ["send"] and len(argv) == 3:
        result = dispatch(argv[1], argv[2], typed=True)
        if result.get('held'):
            result['next'] += ' ' + keep_sent([(argv[1], argv[2])])
        print(json.dumps(result))
        return 0 if result["delivered"] else 1
    ap = argparse.ArgumentParser(prog="worker_liveness.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="print each worker's verdict; exit 1 when one is STALLED")
    c.add_argument("--session", help="session id (default: $CLAUDE_CODE_SESSION_ID)")
    c.add_argument("--transcript", help="the session's own transcript path, instead of --session")
    c.add_argument("--agent", action="append", default=[], help="an agent id to check (repeatable); default all")
    c.add_argument("--quiet-min", type=float, default=QUIET_MIN,
                   help=f"minutes with no transcript entry before a worker with no hand-back is STALLED "
                        f"(default {QUIET_MIN:g})")
    c.add_argument("--json", action="store_true")
    tc = sub.add_parser("terminals", help="verdict per Herdr worker under this terminal; exit 1 on BLOCKED/NO_WORK/WEDGED")
    tc.add_argument("--parent", help="the orchestrator terminal (default: $HC_TERMINAL_ID)")
    tc.add_argument("--json", action="store_true")
    r = sub.add_parser('report', help='verify a Simon-blocking report before relaying it; no target means UNVERIFIED')
    r.add_argument('--text', required=True)
    r.add_argument('--timezone', required=True, help='orchestrator IANA timezone, never inferred from the worker host')
    target = r.add_mutually_exclusive_group()
    target.add_argument('--asset', help='operator-selected local artifact')
    target.add_argument('--url', help='operator-selected resolved preview route; no credentials are loaded')
    r.add_argument('--expect', action='append', default=[], help='required build/head/content marker; repeat for all markers')
    r.add_argument('--eta-minutes', type=float)
    sub.add_parser("hook", help="Stop hook: block once per newly stalled worker of this session")
    args = ap.parse_args(argv)
    if args.cmd == 'report':
        from zoneinfo import ZoneInfo
        try:
            ZoneInfo(args.timezone)
        except (ValueError, KeyError):
            ap.error('unknown orchestrator timezone')
        result = assess_report(args.text, args.timezone,
                               probe_artifact(args.asset, args.url, args.expect), args.eta_minutes)
        print(json.dumps(result))
        return 1 if result['flags'] else 0
    if args.cmd == "terminals":
        return cmd_terminals(args)
    return cmd_hook() if args.cmd == "hook" else cmd_check(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
