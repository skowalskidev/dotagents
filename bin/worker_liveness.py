#!/usr/bin/env python3
"""Say from evidence whether each delegated Agent-tool worker of a session is running, done or stalled.

    worker_liveness.py check [--session ID] [--agent ID ...] [--quiet-min N] [--json]
    worker_liveness.py hook          (Stop hook: stdin payload with transcript_path / session_id)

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
import datetime as dt
import json
import os
import re
import subprocess
import sys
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
    if handed_back:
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
            "last_said": said[:160], "cwd": cwd, **checkout_state(cwd if verdict == "STALLED" and checkout else "")}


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


def inspect_terminal(terminal: dict, screen: str) -> dict:
    """Fresh Herdr status plus screen evidence; Codex's input stays visible while working."""
    status = terminal.get("status")
    status = status.get("state") if isinstance(status, dict) else status
    # Read the active status area, not a quoted old output line further up the screen.
    tail = "\n".join((screen or "").splitlines()[-10:])
    busy = bool(re.search(r"^\s*(?:[•●◦]\s*)?(?:Working|Thinking|Running|Compacting)\s*\([^\n]*interrupt",
                          tail, re.I | re.M))
    idle = bool(re.search(r"(?:^|\n)\s*[❯›>]\s*(?:Ask Codex[^\n]*)?\s*(?:\n|$)", screen or ""))
    alive = terminal.get("state") not in ("finished", "exited", "ended", "dead") and terminal.get("agent") in ("codex", "claude-code")
    queued = bool(re.search(r"Messages to be submitted(?: after next tool call)?", tail, re.I))
    wedged = alive and queued and idle and not busy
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
    fingerprint = hashlib.sha256((str(terminal.get("turn")) + text.strip()).encode()).hexdigest()
    old = observations.get(address, {})
    since = old.get("since", at) if old.get("fingerprint") == fingerprint else at
    eta = eta_seconds or old.get("eta_seconds") or QUIET_MIN * 60
    observations[address] = {"fingerprint": fingerprint, "since": since, "eta_seconds": eta}
    if screen and result["verdict"] != "WEDGED" and at - since > 2 * eta:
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
        p = run(["hc", *command, "--json"], capture_output=True, text=True, timeout=timeout)
        value = json.loads(p.stdout or '{}') if p.returncode == 0 else {}
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return {}


def confirm_send(address, text, run=subprocess.run, sleep=time.sleep, polls=2, before=None, already_sent=False,
                 send_options=(), budget_seconds=6):
    """A send is delivered only after its worker's turn advances. Retry once, never duplicate a queued send."""
    deadline = time.monotonic() + budget_seconds
    def query(command):
        left = deadline - time.monotonic()
        return hc_json(command, run, min(1, left)) if left > 0 else {}
    baseline = before if before is not None else query(["get", address]).get("turn")
    for attempt in range(2):
        if not (already_sent and attempt == 0):
            query(["send", *send_options, address, text])
        for _ in range(polls):
            current = query(["get", address])
            screen = query(["read", address]).get("text", "")
            verdict = inspect_terminal(dict(current, agent=(current.get("status") or {}).get("app") if isinstance(current.get("status"), dict) else current.get("agent")), screen)
            turn = current.get("turn")
            queued = 'Messages to be submitted' in screen
            if baseline is not None and isinstance(turn, int) and turn > baseline and not queued:
                return {"delivered": True, "address": address, "turn": turn}
            if verdict["verdict"] == "WEDGED":
                return {"delivered": False, "address": address, "verdict": "WEDGED", "next": verdict["next"]}
            if queued:
                return {"delivered": False, "address": address, "next": "observe the queued message until the worker's turn advances; relaunch if it wedges"}
            sleep(0.1)
    return {"delivered": False, "address": address, "next": "relaunch the worker with the same unfinished task; delivery was not confirmed"}


def dispatch(address, text, **kwargs):
    """Expose recovery as a normal visible command, subject to native permission review."""
    result = confirm_send(address, text, **kwargs)
    if not result['delivered']:
        result['next'] = ('python3 ~/.agents/bin/worker_launch.py relaunch ' + shlex.quote(address)
                          + ' --message ' + shlex.quote(text))
    return result


def send_hook(payload):
    """Pre records the turn; Post confirms raw hc sends too, so started:true cannot claim progress."""
    command = (payload.get("tool_input") or {}).get("command", "")
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|()')
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return ""
    sends = []
    for i in range(len(tokens) - 3):
        if Path(tokens[i]).name != 'hc' or tokens[i + 1] != 'send':
            continue
        if i and tokens[i - 1] not in ('&&', '||', ';', '|'):
            continue  # documentation, echo arguments and nested source strings are not dispatches
        args = tokens[i + 2:]
        options = []
        while args and args[0].startswith('--'):
            option = args.pop(0)
            if option == '--if' and args:
                options += [option, args.pop(0)]
            elif option.startswith('--if='):
                options.append(option)
            elif option == '--timeout' and args:
                args.pop(0)
        if len(args) >= 2:
            sends.append((args[0], args[1], options))
    if not sends:
        return ""
    sid = str(payload.get("session_id") or "")
    path = state_dir() / ("dispatch-" + hashlib.sha256((sid + command).encode()).hexdigest() + ".json")
    if payload.get("hook_event_name") == "PreToolUse":
        rows = []
        for address, text, options in sends:
            rows.append({"address": address, "before": hc_json(["get", address]).get("turn"), "options": options})
        if rows:
            # Store only the baseline; message text remains in the tool input, not the runtime state.
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(rows))
        return ""
    try:
        baselines = json.loads(path.read_text())
        path.unlink()
    except (OSError, ValueError):
        return "Dispatch unconfirmed: no pre-send turn snapshot; inspect the worker before claiming delivery."
    findings = []
    for row in baselines:
        text = next(text for address, text, _ in sends if address == row['address'])
        result = dispatch(row["address"], text, before=row["before"], already_sent=True, send_options=row.get('options', ()))
        if not result["delivered"]:
            findings.append(f"UNCONFIRMED DISPATCH {row['address']}: run {result['next']}; started:true is not progress")
        else:
            findings.append(f"CONFIRMED DISPATCH {row['address']}: observed turn {result['turn']}")
    return "\n".join(findings)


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


TAKEOVER = ("Take each STALLED worker over in this turn: read its checkout (git status, git diff, its last "
            "command), finish the work, run its checks, commit; or, when a background job of its own is still "
            "running, name that job and its ETA. Never report a STALLED worker as running "
            "(references/parallelization.md § Verify a worker is alive before you call it running).")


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
            print(TAKEOVER)
    return 1 if any(r["verdict"] == "STALLED" for r in rows) else 0


def cmd_hook() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    session = str(payload.get("session_id") or "")
    d = subagent_dir(session, str(payload.get("transcript_path") or ""))
    if d is None:
        return 0
    now = now_utc()
    horizon = now.timestamp() - STALE_HOURS * 3600
    recent = [p for p in d.glob("agent-*.jsonl") if p.stat().st_mtime >= horizon]
    stalled = [r for r in (inspect(p, QUIET_MIN, now) for p in recent) if r["verdict"] == "STALLED"]
    if not stalled:
        return 0
    store = state_dir() / f"{session or d.parent.name}.json"
    try:
        seen = json.loads(store.read_text())
    except (OSError, ValueError):
        seen = {}
    fresh = [r for r in stalled if seen.get(r["agent"]) != r["last_at"]]
    if not fresh:
        return 0
    for r in fresh:
        seen[r["agent"]] = r["last_at"]
    try:
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps(seen))
    except OSError:
        return 0  # no record means it could block forever; skip rather than loop
    print(json.dumps({"decision": "block", "reason":
                      "A delegated worker stopped without handing back: " + " | ".join(line(r) for r in fresh)
                      + ". " + TAKEOVER}))
    return 0


def main(argv: list) -> int:
    if argv[:1] == ["delivery-hook"]:
        try:
            print(send_hook(json.loads(sys.stdin.read() or "{}")))
        except (ValueError, OSError):
            pass
        return 0
    if argv[:1] == ["send"] and len(argv) == 3:
        result = dispatch(argv[1], argv[2])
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
    sub.add_parser("hook", help="Stop hook: block once per newly stalled worker of this session")
    args = ap.parse_args(argv)
    return cmd_hook() if args.cmd == "hook" else cmd_check(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
