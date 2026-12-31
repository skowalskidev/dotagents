#!/usr/bin/env python3
"""Find config parts that are broken right now, before anyone has to notice.

  config_health.py scan [--hours 24] [--json] [--quick]
                                                full check; writes state/config-health.json and state/config-health.md
  config_health.py session-line                 one SessionStart block when a part is broken, else nothing
  config_health.py own <part> --owner <session or worker> --next "<repair, or the blocker>"
                                                take a repair item; it stays open until its check passes
  config_health.py open                         the repair items; exits 1 while one has no owner

WHY: a Homebrew Python upgrade on 2026-11-21 broke two virtualenvs. A metrics hook stopped writing for 21
days and an MCP server (`pal`) failed to start in every session for 19 days (2,021 failure records) until a
session happened to rebuild it. Nothing reported either, because a hook that exits non-zero (not 2) is a
non-blocking error: the action goes ahead and nothing is stored or alerted (code.claude.com/docs/en/hooks).

Second gap, 2026-12-22: a part can exit 0 and still not do its job. A Stop hook hit its 10 s limit 1,627 times in a
week, the queue's PR read failed 6,932 times and `kpi.py units` crashed for days, all on record and none reported.
So the checks below test the outcome a part must keep producing, not only its exit code.

WHAT IT CHECKS (stdlib only, read-only apart from the event log, about 1 s; `deep` checks only in `scan`):
  static     every hook command in settings.json (+ settings.local.json) and every stdio MCP server command in
             ~/.claude.json resolves to an existing executable (symlinks followed, so a venv whose interpreter
             vanished fails), each script's shebang interpreter exists, and each Python hook compiles.
  events     the hook_error (outcome error: a hook that crashed) and mcp_failed (a server that did not start)
             events in the last --hours of the event log bin/config_events.py extracts from the transcripts, brought
             up to date first (at most SESSION_BUDGET_S at session start). A hook failing in 2+ sessions or 3+
             times is broken; an MCP server only in 2+ sessions (a long session repeats its one start failure in
             every record), and never when the command its ENOENT names exists now (that session started before
             the repair). A hook that ran clean on every event it crashed on, after its newest crash, is
             repaired and drops out. The extractor failing or stalling (config_events.py freshness) is a broken
             part too.
  timeouts   a hook the host killed at its limit TIMEOUTS_PER_DAY times in the window, in 2+ sessions.
  outcomes   LOG_OUTCOMES: a part whose own log records more failures in 24 h than its outcome allows; and the
             work queue holding more than STALE_ROWS_MAX rows marked running for over a day.
  checks     the check on Simon's open asks with no good run in CHECK_SILENT_S while work went on, and the plan check
             with only failed looks in a day.
  main       a criterion that is red on main with no landing undone for it, until the next full run passes: nobody else has it then.
  behaviour  a config landing whose changed clauses, or the two working ones picked with it, no reader marked within 24 h,
             or a "not seen yet" whose date passed; session-line also tells the config lead each such result once
             (references/contracts-and-outcomes.md § Works in real use).
  deep       COMMANDS: a status command that no longer exits 0; an observation part that returned no pass or fail
             reading in 24 h; and `claude mcp get` on each server the event log names, because a server that failed
             some session starts but connects now is not broken (below MCP_FLAKY_SESSIONS a day).
  effort     every current model in Claude Code's catalog has a modelSettings effort entry in the tracked
             settings.json (agent_setup.effort_gaps): user settings ignore the global effortLevel on newer models,
             so a release with no entry silently runs at the vendor default (2026-12-22: Opus 5.6 at medium).
  jobs       every launchd job named com.agents.* whose last exit was non-zero. The nightly run's own dead man's
             switch (no success in STALE_DAYS) stays with bin/nightly_learning.py session-line, its one owner;
             each session start runs both, and every nightly run starts with this scan, so each watches the other.

OUTPUT: state/config-health.json keeps each broken part's streak (first seen, last seen, count); a part that
passes drops out and is listed under `closed`; one that returns within REOPEN_DAYS is marked recurred. Each part is a
repair item: `own` names who repairs it and the next step, a claim lapses after CLAIM_HOURS, and `open` exits 1
while one has no owner. state/config-health.md lists the open parts in the config-lessons shape that
bin/nightly_learning.py reads, so the nightly run repairs them unattended; session-line prints them for the
running session. A part under ~/.agents is `config` (repair under rules/self-healing-config.md); anything
else is `outside` (a tool's own install, a project hook) and gets its fix named for Simon.
Never prints a command's arguments or environment: only a part's name and the path that failed.
"""
# (https://prometheus.io/docs/prometheus/latest/querying/functions/) are the standard dead man's switch; both need
# an external account or an always-on server, which this single-user config avoids (rules/process.md: no
# persistent process). `claude mcp list` (Claude Code's own health check) spawns every server, ~60 s, too slow for
# session start. This reads the failure records Claude Code already writes and applies the same absence rule.
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_setup  # noqa: E402  the model catalog and effort policy
import config_events  # noqa: E402  the event log every transcript finding is derived from

HOME = Path(os.environ.get("CONFIG_HEALTH_HOME", str(Path.home())))
REPO = HOME / ".agents"
STATE_JSON = REPO / "state" / "config-health.json"
LESSONS = REPO / "state" / "config-health.md"
PROJECTS = HOME / ".claude" / "projects"
EVENTS = REPO / "state" / "config-events"
SESSION_BUDGET_S = 1.0  # session-start scans extract at most this long; the rest waits for the next run
CLAUDE_JSON = HOME / ".claude.json"
HOURS = 24
MIN_SESSIONS, MIN_COUNT = 2, 3
# Thresholds replayed on the 11-22 Dec 2026 record (config_health.test.py replay): each real failure is named on the
# day it started, and a day whose only signal is a load peak stays silent.
TIMEOUTS_PER_DAY = 25  # over one an hour; machine-load peaks stayed at 21 or fewer per hook
STALE_ROWS_MAX, STALE_ROW_S = 10, 24 * 3600
MCP_FLAKY_SESSIONS = 10
MIN_SAMPLES = 24
CHECK_SILENT_S = 12 * 3600  # a failed run is tried again after 2 hours while somebody works (ask_audit.RETRY_H)
OBSERVER_SILENT_S = 900  # it ticks every 5 minutes; no gap over 6 minutes in 17-22 Dec 2026 before it stopped
DEEP_KEEP_S = 36 * 3600  # a deep finding or probe holds until the next nightly run had its chance
CLAIM_HOURS, REOPEN_DAYS = 48, 14
QUEUE = Path(os.environ.get("CONFIG_HEALTH_QUEUE", str(HOME / ".config" / "agents")))
LOG_OUTCOMES = [  # part, log, failure text, failures allowed in 24 h or `hours`, the outcome it must keep producing
    {"part": "bin/work_queue.py PR read", "log": QUEUE / "work-queue-hook.log", "max": 200,  # about one read in seven
     "fail": re.compile(r"open_prs .*(?:timed out|holding cached|last good list)"),
     "outcome": "the queue reads the open PRs, so a finished row can leave it"},
    {"part": "bin/session-reaper.py relay-lost", "log": REPO / "state/session-reaper/relay-lost.log", "max": 0, "fail": re.compile(r"Error: "),
     "outcome": "a message between agents that waits is handed over"},
    {"part": "bin/ask_audit.py pass", "log": REPO / "state" / "fleet-pass.log", "max": 20, "hours": 2,  # 12 passes an hour, and up to 25 more with events
     "fail": re.compile(r"priorities: |typed watch: |Error\b"), "outcome": "what he types stands on the list within a minute"},
]
COMMANDS = [("bin/kpi.py", ["units", "--days", "1"]), ("bin/outcome_verification.py", ["status"]),
            ("bin/config_land_queue.py", ["status"])]
COMMAND_LIMIT_S = 100
SCAN_STALE_S = 6 * 3600  # session-line refreshes a scan older than this
INTERPRETERS = {"bash", "sh", "zsh", "python", "python3", "node", "uv", "uvx", "deno", "bun", "npx"}
PART_RE = re.compile(r"((?:\$HOME/|~/|/)[^\s'\"]*?(?:hooks|bin)/[\w.@-]+|\.claude/hooks/[\w.@-]+)")


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _expand(s: str) -> str:
    return os.path.expanduser(s.replace("${HOME}", str(HOME)).replace("$HOME", str(HOME)))


def _owner(path: str) -> str:
    return "config" if _expand(path).startswith(str(REPO) + os.sep) else "outside"


def _short(path: str) -> str:
    p = _expand(path)
    return p[len(str(REPO)) + 1:] if p.startswith(str(REPO) + os.sep) else p.replace(str(HOME), "~")


def _resolve(word: str) -> str | None:
    """Absolute path of a command word, following PATH; None when it does not exist."""
    word = _expand(word)
    if os.sep in word:
        return word if os.path.exists(word) else None
    return shutil.which(word)


def _compiled(path: str) -> None:
    """Raises SyntaxError when PATH does not compile. Python keeps the result per file version (its own .pyc rule), under this
    repo's state/ and never beside the file: compiling 62 unchanged files was 1.4 s of every session start (2026-12-26)."""
    import importlib.machinery
    before, sys.pycache_prefix = sys.pycache_prefix, str(REPO / "state" / "pycache")
    try:
        importlib.machinery.SourceFileLoader("checked", path).get_code("checked")
    finally:
        sys.pycache_prefix = before


def check_command(cmd: str) -> tuple[str, str] | None:
    """(path, why) when a command cannot run, else None. Checks the script a command names, not its flags."""
    try:
        words = shlex.split(_expand(cmd))
    except ValueError:
        return None
    words = [w for w in words if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w)]
    if not words:
        return None
    exe = words[0]
    base = os.path.basename(exe)
    if base in INTERPRETERS or re.match(r"python3(\.\d+)?$", base):
        if _resolve(exe) is None:
            return (exe, f"interpreter `{exe}` not found")
        script = next((w for w in words[1:] if not w.startswith("-")), None)
        if not script or os.sep not in script:
            return None  # a module or inline code: nothing to check
    else:
        script = exe
    path = _expand(script)
    if not os.path.isabs(path):
        return None  # relative to a project directory: the transcript scan covers it
    if not os.path.exists(path):
        return (path, "file missing" if not os.path.lexists(path) else "broken symlink (its target is gone)")
    if script == exe and not os.access(path, os.X_OK):
        return (path, "not executable")
    try:
        with open(path, "rb") as fh:
            head = fh.read(200).split(b"\n", 1)[0].decode("utf-8", "replace")
    except OSError as exc:
        return (path, f"unreadable: {exc.strerror}")
    if script == exe and head.startswith("#!"):
        sb = head[2:].split()
        interp = sb[1] if sb and os.path.basename(sb[0]) == "env" and len(sb) > 1 else (sb[0] if sb else "")
        if interp and _resolve(interp) is None:
            return (path, f"shebang interpreter `{interp}` not found")
    if path.endswith(".py"):
        try:
            _compiled(path)
        except SyntaxError as exc:
            return (path, f"does not compile (line {exc.lineno})")
    return None


def _settings_files() -> list[Path]:
    return [p for p in (REPO / "settings.json", REPO / "settings.local.json",
                        HOME / ".claude" / "settings.local.json") if p.is_file()]


def _fix_hint(cmd: str) -> str:
    if re.search(r"/\.?[\w-]*venv[\w-]*/bin/python", cmd):
        return "recreate that virtualenv against the current python3, then reinstall its requirements"
    return "reinstall the tool or remove its entry"


def static_findings() -> list[dict]:
    out, seen = [], set()
    for f in _settings_files():
        try:
            hooks = json.loads(f.read_text()).get("hooks") or {}
        except (OSError, ValueError):
            out.append({"part": _short(str(f)), "kind": "settings", "why": "not valid JSON", "owner": _owner(str(f))})
            continue
        wired = [entry for entry in config_events.BASH_LISTS if entry in json.dumps(hooks)]
        for part in [*wired, "hooks/bash-guards.py"] if wired else []:  # expand() shows the guards in their place
            hit = check_command(str(f.parent / part))
            if hit:
                event = "PostToolUse" if part == config_events.BASH_AFTER else "PreToolUse"
                out.append({"part": part, "kind": f"hook ({event})", "why": hit[1], "owner": "config"})
        try:
            hooks = config_events.expand(hooks, f.parent)
        except (OSError, ValueError, KeyError):
            for entry in wired:
                try:
                    config_events.guard_handlers(f.parent, entry)
                except (OSError, ValueError, KeyError):
                    after = entry == config_events.BASH_AFTER
                    out.append({"part": config_events.BASH_LISTS[entry], "kind": f"hook ({'PostToolUse' if after else 'PreToolUse'})",
                                "why": "missing or not valid JSON, so no " + ("check runs after a Bash call" if after else "Bash guard runs"),
                                "owner": "config"})
        for event, groups in hooks.items():
            for g in groups or []:
                for h in g.get("hooks") or []:
                    hit = check_command(h.get("command") or "")
                    if hit and hit[0] not in seen:
                        seen.add(hit[0])
                        out.append({"part": _short(hit[0]), "kind": f"hook ({event})", "why": hit[1],
                                    "owner": _owner(hit[0])})
    try:
        cj = json.loads(CLAUDE_JSON.read_text())
    except (OSError, ValueError):
        cj = {}
    servers = dict(cj.get("mcpServers") or {})
    for proj in (cj.get("projects") or {}).values():
        servers.update({k: v for k, v in ((proj or {}).get("mcpServers") or {}).items() if k not in servers})
    for name, spec in servers.items():
        cmd = (spec or {}).get("command")
        if not cmd or spec.get("type") not in (None, "stdio"):
            continue
        if _resolve(cmd) is None:
            broken_link = os.path.lexists(_expand(cmd))
            out.append({"part": f"mcp:{name}", "kind": "mcp server",
                        "why": f"command {'is a broken symlink' if broken_link else 'missing'}: {_short(cmd)}",
                        "owner": _owner(cmd), "fix": _fix_hint(cmd)})
    return out


def _add(parts, key, kind, why, owner, ts, session, fix=None):
    p = parts.setdefault(key, {"part": key, "kind": kind, "why": why, "owner": owner, "count": 0,
                               "sessions": set(), "first": ts, "last": ts})
    p["count"] += 1
    p["sessions"].add(session)
    if ts >= p["last"]:
        p["why"], p["last"] = why, ts
    p["first"] = min(p["first"], ts)
    if fix:
        p["fix"] = fix


def transcript_findings(hours: float = HOURS, budget_s: float | None = None) -> list[dict]:
    """Failures derived from the event log (bin/config_events.py), brought up to date first; the extractor's own
    failure or stall is a finding too, so this check cannot go quiet by losing its input."""
    now = _now()
    since = now - hours * 3600
    parts: dict[str, dict] = {}
    slow: dict[str, dict] = {}
    extractor = None
    try:
        config_events.update(projects=PROJECTS, state=EVENTS, home=HOME, budget_s=budget_s)
    except Exception as exc:  # noqa: BLE001 - a broken extractor is a broken part, never a silent gap
        extractor = f"update failed ({type(exc).__name__}: {str(exc)[:120]})"
    extractor = extractor or config_events.freshness(PROJECTS, EVENTS) or None
    last_error: dict = {}  # (part, hook event) -> newest crash
    logged = config_events.query(("hook_error", "mcp_failed"), since, EVENTS)
    for e in logged + config_events.guard_events("hook_error", since, EVENTS):
        ts = config_events.parse_ts(e.get("ts") or "")
        if ts is None or ts > now:
            continue
        comp, session = e.get("component") or "unknown hook", e.get("session_id") or (e.get("source_ref") or {}).get("file")
        if e["kind"] == "hook_error":
            if e.get("outcome") == "timed_out":
                config = "/" not in comp or config_events.is_config_component(comp)  # a bare event name is ours too
                _add(slow, f"{comp} timeout", f"hook timeout ({e.get('hook_event')})",
                     f"killed at its time limit, so its work never finished ({(e.get('reason') or '')[:60]})",
                     "config" if config else "outside", ts, session)
                continue
            if e.get("outcome") != "error":
                continue  # a cancel is the user's or the host's own stop
            key = config_events.part_key(comp, e.get("cwd_project"))
            slot = (key, e.get("hook_event"))
            last_error[slot] = max(last_error.get(slot, 0), ts)
            owner = "config" if config_events.is_config_component(comp) else "outside"
            _add(parts, key, f"hook ({e.get('hook_event')})", (e.get("reason") or "non-zero exit")[:140], owner, ts,
                 session)
        else:
            err = e.get("reason") or ""
            path = config_events._SPAWN.search(err)
            spawn = os.path.join(str(HOME), path.group(1)[2:]) if path and path.group(1).startswith("~/") else (
                path.group(1) if path else None)
            if spawn and os.path.exists(spawn):
                continue  # the missing command exists now: a session older than the repair
            _add(parts, comp, "mcp server", (e.get("error_class") or err)[:140],
                 _owner(spawn) if spawn else "outside", ts, session,
                 _fix_hint(spawn) if spawn else "check the server's own install or remove its entry")
    # Auto-resolve, as an alert resolves once its condition clears: a hook whose every crashing event has run
    # clean since its newest crash is repaired, not broken for the rest of the window.
    ok = config_events.hook_ok(EVENTS)
    for key in {k for k, _ in last_error}:
        if all(ok.get(f"{k}\0{ev}", 0) > t for (k, ev), t in last_error.items() if k == key):
            parts.pop(key, None)
    out = [{k: v for k, v in p.items() if k != "sessions"} | {"sessions": len(p["sessions"])}
           for p in parts.values()
           if len(p["sessions"]) >= MIN_SESSIONS or p["part"] in config_events.BASH_RUNNER or (p["count"] >= MIN_COUNT and not p["part"].startswith("mcp:"))]
    out += [{k: v for k, v in p.items() if k != "sessions"} | {"sessions": len(p["sessions"])}
            for p in slow.values() if p["count"] >= TIMEOUTS_PER_DAY and len(p["sessions"]) >= MIN_SESSIONS]
    if extractor:
        out.append({"part": "bin/config_events.py", "kind": "event extractor", "why": extractor, "owner": "config"})
    return out


def _tail(path: Path, limit: int):
    """The complete lines in the last `limit` bytes of a log."""
    with open(path, "rb") as fh:
        size = fh.seek(0, 2)
        fh.seek(max(0, size - limit))
        lines = fh.read().split(b"\n")
    return [x.decode("utf-8", "replace") for x in (lines[1:] if size > limit else lines) if x]


def _epoch(value) -> float | None:
    """Epoch seconds from a number, an ISO-Z string or a log's `2026-12-22T17:15:28+0700`."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", str(value or "").replace("Z", "+00:00"))
    try:
        return dt.datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def outcome_findings(now: float | None = None) -> list[dict]:
    """Parts that run and still miss the outcome they exist for, read from their own log or state."""
    now, out = now or _now(), []
    for spec in LOG_OUTCOMES:
        try:
            lines = _tail(spec["log"], 256 << 10)
        except OSError:
            continue  # never ran on this machine
        hours = spec.get("hours", 24)
        hits = [ts for ts in (_epoch(x.split(" ", 1)[0]) for x in lines if spec["fail"].search(x))
                if ts and now - hours * 3600 <= ts <= now]
        if len(hits) > spec["max"]:
            out.append({"part": spec["part"], "kind": "missed outcome", "owner": "config", "first": min(hits),
                        "last": max(hits), "why": f"{len(hits)} failures in {hours} h (at most {spec['max']}); "
                                                  f"outcome: {spec['outcome']}"})
    try:
        rows = json.loads((QUEUE / "parked.json").read_text())
    except (OSError, ValueError):
        rows = []
    try:
        texts = [json.loads(x) for x in _tail(REPO / "state" / "agent-text.jsonl", 256 << 10)]
        week = [r for r in texts if now - 7 * 86400 <= r["at"] <= now]
    except (OSError, ValueError, KeyError, TypeError):
        week = []
    his = [r["at"] for r in week if r.get("kind") == "his"]
    if his:
        out.append({"part": "bin/agent_sends.py", "kind": "missed outcome", "owner": "config", "first": min(his),
                    "last": max(his), "why": f"{len(his)} of {sum(r.get('kind') == 'unproven' for r in week)} texts refused in 7 days "
                                             "were Simon's own; outcome: his own order is never held up"})
    log = REPO / "state" / "orchestrator-log.jsonl"
    try:
        lines, whole = _tail(log, 4 << 20), log.stat().st_size <= 4 << 20
    except OSError:
        lines, whole = [], True
    stamp = re.compile(r'"at": ?"([^"]+)"')
    stamps = [_epoch(m[1]) for m in (stamp.search(x) for x in lines if '"observation-sample"' in x) if m]
    if not stamps and not whole:  # the last reading is older than everything in the tail
        stamps = [_epoch(m[1]) for m in (stamp.search(x) for x in lines[:5]) if m]
    last = max((t for t in stamps if t), default=None)
    # Silence matters only while work goes on: a closed laptop or a finished day logs nothing else either.
    work = max((t for t in (_epoch(m[1]) for m in (stamp.search(x) for x in lines[-200:] if '"observation-' not in x) if m)
                if t and t <= now), default=0)
    if last and work - last > OBSERVER_SILENT_S:
        out.append({"part": "bin/scheduled_tasks.py observer", "kind": "missed outcome", "owner": "config", "first": last,
                    "last": now, "why": f"no reading for {(now - last) / 60:.0f} minutes while work went on; outcome: queue, workers, hooks and "
                                        "deploys are read every five minutes; restart it from the orchestrator session: "
                                        "scheduled_tasks.py fleet-notify"})
    old = [ts for ts in (_epoch(r.get("started_at") or r.get("at")) for r in rows
                         if isinstance(r, dict) and r.get("state") == "running") if ts and now - ts > STALE_ROW_S]
    if len(old) > STALE_ROWS_MAX and queue_is_here():
        out.append({"part": "bin/work_queue.py rows", "kind": "missed outcome", "owner": "config",
                    "why": f"{len(old)} rows marked running for over a day (at most {STALE_ROWS_MAX}); "
                           "outcome: a row whose work ended leaves the queue"})
    return out


def queue_is_here() -> bool:
    """The home machine works the queue. A server keeps the copy of its last day as a lead, which nobody empties."""
    import config_home  # noqa: PLC0415
    return config_home.is_home()[0]


def check_findings(now: float | None = None) -> list[dict]:
    """The checks on Simon's asks and on plans run in the background, so one that stopped must say so itself."""
    now, out, state = now or _now(), [], REPO / "state"
    def rows(path):
        try:
            return [json.loads(x) for x in _tail(path, 1 << 20) if x.strip().startswith("{") and x.strip().endswith("}")]
        except (OSError, ValueError):
            return []
    try:
        offered = max(json.loads((state / "supervisor" / "asks-pass.json").read_text()).values())
    except (OSError, ValueError, TypeError, AttributeError):
        return out  # not the home machine, or never started
    if now - offered > CHECK_SILENT_S:
        return out  # nobody worked, so nothing was offered
    import ask_audit
    runs = rows(state / "auditor" / "ask-runs.jsonl")
    good = max((r["at"] for r in runs if r.get("ok")), default=0)
    bad = [r for r in runs if r["at"] > good]
    why = ""
    if bad and offered - bad[0]["at"] >= CHECK_SILENT_S:
        why = f"no good run in {(offered - bad[0]['at']) / 3600:.0f} h: {str(bad[-1].get('error') or 'model calls failed')[:120]}"
    elif not bad and offered - good > (ask_audit.EVERY_H + 1) * 3600 and now - offered > 1800:  # due, offered, and every run writes a row
        why = "it was started and left no record"
    if why:
        out.append({"part": "bin/ask_audit.py", "kind": "missed outcome", "owner": "config", "first": bad[0]["at"] if bad else offered, "last": now,
                    "why": why + "; outcome: what Simon asked and nobody did is found the same day"})
    looks = [r for r in rows(state / "auditor" / "log.jsonl") if r.get("by") == "itself" and now - (_epoch(r.get("at")) or 0) <= 86400]
    if len(looks) >= 3 and all(r.get("failed") or r.get("skipped") for r in looks):
        out.append({"part": "bin/auditor.py", "kind": "missed outcome", "owner": "config", "first": _epoch(looks[0]["at"]), "last": now,
                    "why": f"{len(looks)} looks in 24 h and none got an answer; outcome: a plan's wrong order is found before the work starts"})
    return out


def main_findings() -> list[dict]:
    """A red full run whose fault no undo took back: red before its landings, or the undo conflicted. Only the log said so (31 Dec 2026)."""
    red = {}
    try:
        rows = [json.loads(x) for x in _tail(REPO / ".git" / "agent-config-postmerge.jsonl", 256 << 10) if x.strip()]
    except (OSError, ValueError):
        return []  # nothing lands from this machine
    for row in rows:
        result, failing = row.get("result"), row.get("failing") or []
        if result == "pass":
            red = {}
        elif result == "red-before" or result == "fail" and not row.get("revert"):
            red = {**dict.fromkeys(failing, _epoch(row.get("at"))), **red}
        elif result in ("fail", "repaired"):
            red = {cid: at for cid, at in red.items() if cid not in failing}
    if not red:
        return []
    return [{"part": "main:suite", "kind": "red on main", "owner": "config", "first": min((t for t in red.values() if t), default=None),
             "why": f"{', '.join(sorted(red)[:6])}{f' and {len(red) - 6} more' if len(red) > 6 else ''} fails on main and no landing was undone "
                    "for it; repair it as its own landing: the next full run that passes closes this"}]


def observation_findings(now: float | None = None) -> list[dict]:
    """Observation parts sampled all day that never returned a pass or fail: nobody is watching them."""
    now, seen = now or _now(), {}
    try:
        lines = _tail(REPO / "state" / "orchestrator-log.jsonl", 48 << 20)
    except OSError:
        return []
    for line in lines:
        if '"observation-sample"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        ts = _epoch(row.get("at"))
        if ts and now - 86400 <= ts <= now:
            seen.setdefault(str(row.get("part")), []).append(row.get("result"))
    return [{"part": f"observation:{part}", "kind": "no reading", "owner": "config",
             "why": f"{len(results)} samples in 24 h and none returned pass or fail; repair its reader"}
            for part, results in sorted(seen.items())
            if len(results) >= MIN_SAMPLES and not {"pass", "fail"} & set(results)]


def command_findings() -> list[dict]:
    """Status commands other parts and people rely on, run for real: one that crashes reports nothing itself."""
    runs = []
    for part, args in COMMANDS:
        if (REPO / part).is_file():
            runs.append((part, args, subprocess.Popen(
                [sys.executable, str(REPO / part), *args], cwd=str(REPO), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace")))
    out, stop = [], time.monotonic() + COMMAND_LIMIT_S
    for part, args, proc in runs:
        try:
            err = proc.communicate(timeout=max(1.0, stop - time.monotonic()))[1]
            why = "" if proc.returncode == 0 else f"exit {proc.returncode}: " + (err.strip().splitlines() or ["no error text"])[-1]
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            why = f"still running after {COMMAND_LIMIT_S} s"
        if why:
            out.append({"part": f"{part} {args[0]}", "kind": "status command", "owner": "config",
                        "why": config_events.scrub(why)[:140]})
    return out


def probe_mcp(name: str) -> bool | None:
    """True when Claude Code's own check connects to the server now, False when it does not, None when unknown."""
    claude = os.environ.get("CONFIG_HEALTH_CLAUDE") or shutil.which("claude") or str(HOME / ".local/bin/claude")
    try:
        text = subprocess.run([claude, "mcp", "get", name], capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL, cwd=str(HOME)).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    status = re.search(r"Status:\s*(.+)", text)
    return None if not status else bool(re.search(r"\bConnected\b", status[1]))
def effort_findings() -> list[dict]:
    """A current model with no saved effort level: its sessions run at the vendor default, with no error."""
    try:
        settings = json.loads((REPO / "settings.json").read_text())
        gaps = agent_setup.effort_gaps(settings)
    except (OSError, ValueError, AttributeError, TypeError):
        return []  # an unparsable settings.json is already a static finding
    level = agent_setup.effort_policy(settings)
    return [{"part": f"effort:{name}", "kind": "model effort", "owner": "config",
             "why": f"no modelSettings entry, so it runs at the vendor default instead of {level}; "
                    "land `agent_setup.py effort --settings <worktree>/settings.json --apply`"} for name in gaps]


def stop_block_findings() -> list[dict]:
    """A Stop check that holds good replies and whose repair nobody queued (bin/stop_blocks.py queues it itself)."""
    try:
        import stop_blocks
        late = stop_blocks.check(dry=True, state=EVENTS, projects=PROJECTS)
    except Exception as exc:  # noqa: BLE001 - a broken scorer is a finding, never a silent gap
        return [{"part": "bin/stop_blocks.py", "kind": "stop checks", "why": f"{type(exc).__name__}: {str(exc)[:120]}", "owner": "config"}]
    return [{"part": f"Stop check {rule}", "kind": "false stop", "why": f"held {len(bad)} replies for nothing in 24 h",
             "owner": "config", "count": len(bad), "fix": "python3 ~/.agents/bin/stop_blocks.py check (home machine)"}
            for rule, bad in late.items()]


def job_findings() -> list[dict]:
    out = []
    fake = os.environ.get("CONFIG_HEALTH_LAUNCHCTL")  # tests: a file holding `launchctl list` output
    try:
        listing = (Path(fake).read_text() if fake else
                   subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=5).stdout)
    except (OSError, subprocess.SubprocessError):
        listing = ""
    for line in listing.splitlines():
        cols = line.split("\t")
        if len(cols) == 3 and cols[2].startswith("com.agents.") and cols[1] not in ("0", "-"):
            out.append({"part": f"launchd:{cols[2]}", "kind": "scheduled job",
                        "why": f"last exit status {cols[1]}", "owner": "config"})
    return out


def adherence_findings(now: float | None = None) -> list[dict]:
    """KPIS.md 10: a number of the Orchestrator's day missed two days running with no landed repair is one item."""
    try:
        import kpi
        rows = kpi.day_rows(REPO / "state" / "kpi-history.jsonl")
        missed = kpi.missed_twice(rows, lambda since: kpi.repaired_since(since, REPO), now)
    except Exception as exc:  # noqa: BLE001 - an unreadable record is itself the finding
        return [{"part": "kpi:adherence", "kind": "KPI target", "why": f"the ten numbers cannot be read: {type(exc).__name__}", "owner": "config"}]
    if not missed:
        return []
    return [{"part": "kpi:adherence", "kind": "KPI target", "owner": "config",
             "why": "KPI " + ", ".join(f"{k} {kpi.TEN[k - 1]}" for k in missed) + " missed two days running, no landed repair"}]


def outcomes_path() -> Path:
    return Path(os.environ.get("AGENT_OUTCOME_STATE") or REPO / "state" / "outcomes.json")


def behaviour_gaps(now: float | None = None) -> list[dict]:
    """The overdue behaviour checks of the config landings, from this config's own two stores."""
    import outcome_verification
    outcomes = outcomes_path()
    rows = Path(os.environ.get("AGENT_AUDITOR_STATE") or REPO / "state" / "auditor") / "clauses.json"
    try:
        records = json.loads(outcomes.read_text(encoding="utf-8"))
        rows = json.loads(rows.read_text(encoding="utf-8")) if rows.exists() else {}
    except (OSError, ValueError):
        return []
    return [g for g in outcome_verification.behaviour_gaps(records, rows, now or _now()) if g["overdue"]]


def behaviour_findings(now: float | None = None) -> list[dict]:
    """KPIS.md 4: what a landing changed and nobody read in real use, one line for all of them."""
    gaps = behaviour_gaps(now)
    if not gaps:
        return []
    shas = list(dict.fromkeys(g["sha"][:8] for g in gaps))
    named = list(dict.fromkeys(f"{g['id']} {g['why']}".strip() for g in gaps))
    return [{"part": "kpi:real-use-after-landing", "kind": "unread landing", "owner": "config",
             "why": f"{len(shas)} landing(s) unread, oldest {shas[0]}: {', '.join(named[:6])}"
                    + (f" and {len(named) - 6} more" if len(named) > 6 else "")
                    + "; a reader who did not build them marks each (ask_audit.py works due)"}]


def tell_unread(send=None, now: float | None = None) -> int:
    """Tell the config lead each overdue result once. Claimed on the landing's row first, so two session starts do not both
    send; given back when nobody was there. Returns how many were told."""
    import outcome_verification
    gaps = [g for g in behaviour_gaps(now) if g["key"] not in g["told"]]
    if not gaps or outcome_verification.state_path() != outcomes_path():
        return 0  # a throwaway config reads its own store and never writes the machine's

    def keep(add: bool) -> bool:
        with outcome_verification.transaction(skip_busy=True) as data:
            if data is None:
                return False
            for g in gaps:
                check = data.get(g["record"], {}).get("real_use")
                if check is None:
                    return False
                check["told"] = [k for k in check.get("told", []) if k != g["key"]] + ([g["key"]] if add else [])
        return True
    if not keep(True):
        return 0
    lines = "\n".join(f"- {g['sha'][:8]}: {g['id']} {g['why']}" + (f"; shows when: {g['event']}" if g["event"] else "")
                      for g in gaps[:12])
    message = ("[from config health] A config landing changed behaviour and nobody read it in real use (KPIS.md 4). Give "
               "each to a reader who did not build it; it records `python3 ~/.agents/bin/ask_audit.py works mark <id> "
               "pass|fail|unseen --by <its session> --evidence <place>` with --at <when> or, unseen, --until <date>.\n" + lines
               + ("\nAll of them: ask_audit.py works due" if len(gaps) > 12 else ""))
    try:
        if send is None:
            import ask_audit

            def send(text):
                return ask_audit.role_send(ask_audit.CONFIG, "config", text, wake=False)
        reached = send(message)
    except (Exception, SystemExit):  # noqa: BLE001 - the health line stands; the next scan tries again
        reached = False
    if not reached:
        keep(False)
        return 0
    return len(gaps)


def scan(hours: float = HOURS, budget_s: float | None = None, deep: bool = False) -> dict:
    """Every check; `deep` adds the ones that start a process (seconds, so never at session start). The checks run
    unlocked; the result is merged under the lock, so a claim made or an item found meanwhile is kept."""
    now = _now()
    found = {f["part"]: f for f in _quick_findings() + transcript_findings(hours, budget_s)}
    probed = {}
    if deep:
        for f in observation_findings() + command_findings() + stop_block_findings():
            found[f["part"]] = f
        for key, f in found.items():
            if key.startswith("mcp:") and f.get("count"):
                ok = probe_mcp(key[4:])
                probed[key] = None if ok is None else {"at": _now(), "ok": ok}
    with _locked():
        state = _merge(_load(), found, probed, now, hours, deep)
        _save(state)
        return state


def _quick_findings() -> list[dict]:
    """The checks that read only files and one job list: cheap and definitive, so fresh at every session start."""
    return [{**f, "quick": True} for f in static_findings() + effort_findings() + outcome_findings() + check_findings() + main_findings()
            + job_findings() + adherence_findings() + behaviour_findings()]


@contextlib.contextmanager
def _locked():
    STATE_JSON.parent.mkdir(parents=True, exist_ok=True)
    with open(STATE_JSON.with_suffix(".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _load() -> dict:
    try:
        return json.loads(STATE_JSON.read_text())
    except (OSError, ValueError):
        return {}


def _merge(prev: dict, found: dict, probed: dict, now: float, hours: float, deep: bool) -> dict:
    was = prev.get("parts") or {}
    probes = {k: v for k, v in {**(prev.get("probes") or {}), **probed}.items() if v and now - v.get("at", 0) < DEEP_KEEP_S}
    for key, old in was.items():
        kept = not deep and old.get("kind") in ("no reading", "status command") and now - old.get("lastSeen", 0) < DEEP_KEEP_S
        if kept or old.get("savedAt", 0) > now:  # a deep check's item, or one another scan saved after this one began
            found.setdefault(key, {**old, "last": old["lastSeen"]})
    for key, probe in probes.items():
        f = found.get(key)
        if not f or not probe["ok"] or not f.get("count") or "savedAt" in f:  # savedAt: carried over, judged before
            continue
        if f.get("last", now) > probe["at"]:
            f["why"] = f"failed again after it connected at {_iso(probe['at'])[11:16]} UTC: {f['why']}"[:140]
        elif f["sessions"] < MCP_FLAKY_SESSIONS:
            del found[key]  # it connects: a few failed session starts are not a broken server
        else:
            f["why"] = f"connects when probed, yet failed at the start of {f['sessions']} sessions: {f['why']}"[:140]
    closed = {k: v for k, v in (prev.get("closed") or {}).items() if now - v.get("closedAt", 0) < REOPEN_DAYS * 86400}
    parts, saved = {}, _now()
    for key, f in found.items():
        old = was.get(key) or {}
        first = min(x for x in (old.get("firstSeen"), f.get("first"), now) if x)
        parts[key] = {**{k: v for k, v in f.items() if k not in ("first", "last")},
                      "firstSeen": first, "lastSeen": f.get("last", now), "savedAt": saved}
        for k in ("claimedBy", "claimedAt", "next", "recurred"):
            if k in old:
                parts[key][k] = old[k]
        if key in closed:
            parts[key]["recurred"] = closed.pop(key).get("recurred", 0) + 1
    for key in set(was) - set(parts):
        closed[key] = {"closedAt": now, "firstSeen": was[key].get("firstSeen"), "recurred": was[key].get("recurred", 0)}
    return {"scannedAt": now, "hours": hours, "parts": parts, "closed": closed, "probes": probes,
            "resolvedThisScan": sorted(set(was) - set(parts))}


def _save(state: dict) -> None:
    STATE_JSON.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_JSON.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.replace(tmp, STATE_JSON)
    _write_lessons(state["parts"])


def owned(p: dict) -> bool:
    """A repair item someone took within CLAIM_HOURS. A lapsed claim counts as none, so a dead worker's item returns."""
    return bool(p.get("claimedBy")) and _now() - (p.get("claimedAt") or 0) < CLAIM_HOURS * 3600


def unowned(state: dict) -> list[str]:
    return sorted(k for k, p in (state.get("parts") or {}).items() if not owned(p))


def own(part: str, owner: str, step: str) -> str:
    """Take one open item. Only its check passing closes it, never this record."""
    if not owner.strip() or not step.strip():
        raise SystemExit("config_health: --owner and --next must both say something")
    with _locked():
        state = _load()
        parts = state.get("parts") or {}
        if part not in parts:
            raise SystemExit(f"config_health: no open item `{part}`; open: {', '.join(sorted(parts)) or 'none'}")
        parts[part].update(claimedBy=owner.strip()[:80], claimedAt=_now(), next=config_events.scrub(step)[:160])
        _save(state)
    return f"{part}: owned by {owner} until its check passes"


def _line(p: dict) -> str:
    extra = f", {p['count']} failures in {p['sessions']} sessions" if p.get("count") else ""
    fix = f"; fix: {p['fix']}" if p.get("fix") and p["owner"] == "outside" else ""
    back = f", back {p['recurred']}x" if p.get("recurred") else ""
    who = f"; owned by {p['claimedBy']}, next: {p.get('next')}" if owned(p) else "; NO OWNER"
    return f"{p['part']} [{p['kind']}, {p['owner']}]: {p['why']} (since {_iso(p['firstSeen'])[:10]}{extra}{back}){fix}{who}"


def _write_lessons(parts: dict) -> None:
    body = "".join(f"- open · config health · {_line(p)}. Mechanism: a part that fails without blocking is "
                   "silent; repair the owning source and confirm `config_health.py scan` no longer lists it.\n"
                   for p in sorted(parts.values(), key=lambda x: x["part"]))
    text = ("# Config health findings (bin/config_health.py; regenerated each scan)\n\n" + body) if body else ""
    old = LESSONS.read_text() if LESSONS.exists() else ""
    if text == old:
        return  # unchanged content keeps its mtime, so the nightly run does not re-learn it
    if text:
        LESSONS.write_text(text)
    elif LESSONS.exists():
        LESSONS.unlink()


def session_line() -> str:
    state = _load()
    if _now() - (state.get("scannedAt") or 0) > SCAN_STALE_S:
        state = scan(budget_s=SESSION_BUDGET_S)
    else:  # the last scan's log and deep findings stand; the quick checks are read again, so a repair closes its item
        now, quick = _now(), _quick_findings()
        with _locked():
            state = _load()
            found = {k: {**p, "last": p["lastSeen"]} for k, p in (state.get("parts") or {}).items() if not p.get("quick")}
            found.update({f["part"]: f for f in quick})
            state = {**_merge(state, found, {}, now, state.get("hours", HOURS), False), "scannedAt": state["scannedAt"]}
            _save(state)
    parts = sorted((state.get("parts") or {}).values(), key=lambda p: (p["owner"] != "config", p["part"]))
    if not parts:
        return ""
    lines = "\n".join(f"- {_line(p)}" for p in parts)
    return (f"CONFIG BROKEN ({len(parts)} part{'s' if len(parts) != 1 else ''}; bin/config_health.py, KPIS.md: "
            f"config parts broken past 24 h = 0):\n{lines}\n"
            "Repair each `config` part with NO OWNER under rules/self-healing-config.md (at session end, or now when it "
            "blocks this task), taking it first with `config_health.py own`; the nightly run also repairs them. Give Simon one line per `outside` part with its fix.")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--hours", type=float, default=HOURS)
    s.add_argument("--json", action="store_true")
    s.add_argument("--quick", action="store_true", help="skip the checks that start a process")
    sub.add_parser("session-line")
    o = sub.add_parser("own")
    o.add_argument("part")
    o.add_argument("--owner", required=True)
    o.add_argument("--next", required=True, dest="step")
    sub.add_parser("open").add_argument("--json", action="store_true", help="the last scan as it was written")
    a = ap.parse_args(argv)
    if a.cmd == "own":
        print(own(a.part, a.owner, a.step))
        return 0
    if a.cmd == "open":
        try:
            state = json.loads(STATE_JSON.read_text())
        except (OSError, ValueError):
            print("no scan yet: run config_health.py scan")
            return 1
        if a.json:
            print(json.dumps(state))
            return 0
        print("\n".join(f"- {_line(p)}" for p in state["parts"].values()) or "no open repair items")
        return 1 if unowned(state) else 0
    if a.cmd == "scan":
        state = scan(a.hours, deep=not a.quick)
        if a.json:
            print(json.dumps(state, indent=1, sort_keys=True))
        else:
            parts = list(state["parts"].values())
            print(f"config health: {len(parts)} broken" + "".join(f"\n- {_line(p)}" for p in parts))
            for r in state["resolvedThisScan"]:
                print(f"resolved: {r}")
        return 1 if state["parts"] else 0
    try:
        out = session_line()
    except Exception as exc:  # noqa: BLE001 - a broken checker must say so, never stay silent
        out = f"CONFIG BROKEN: bin/config_health.py itself failed ({type(exc).__name__}: {exc})"
    if out:
        print(out, flush=True)
    with contextlib.suppress(Exception):
        tell_unread()
    return 0


if __name__ == "__main__":
    sys.exit(main())
