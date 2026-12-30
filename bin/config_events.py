#!/usr/bin/env python3
"""The config's one event log: diagnostic events extracted once from Claude Code transcripts, kept locally.

  config_events.py update                          read only the bytes appended to each transcript since the last run
  config_events.py query [--kind K] [--since 24h] [--json]
  config_events.py stats                           events by kind and month, files tracked, last complete extract
  config_events.py freshness                       one line when the extractor stalled (dead man's switch), else nothing

WHY: until 2026-12-12 the config's telemetry was counts in a Firestore store: timestamps were session-end times (831
distinct timestamps for 86k events), a redactor damaged 22% of session ids, no row kept a reason or a pointer back to
its record, and two tools (bin/config_health.py, bin/config-metrics.py) each parsed the transcripts their own way.
The transcripts (~/.claude/projects/**/*.jsonl, about 10 GB) hold the rich records, but Claude Code deletes them after
cleanupPeriodDays (90). This file is now the source of truth: rich raw events, and every scoreboard or health finding
is derived from them (config_health.py transcript_findings, config-metrics.py collect).

EVENT (one JSON line in state/config-events/events-YYYY-MM.jsonl, month of the event's own ts; allowlisted fields only):
  id           sha1 of transcript file + record uuid (byte offset when a record has none) + kind + index: a replay
               dedupes. Never passed through a redactor.
  ts           the record's own timestamp string, unchanged (never the session end).
  kind         hook_error | hook_block | mcp_failed | tool_error | tool_denied | skill_run | reference_read |
               config_script_run
  component    a config part relative to ~/.agents (hooks/x.py, bin/y.py, references/z.md), a project part relative
               to its project (.claude/hooks/x.sh), a path under the home folder (~/...), mcp:<server>, a skill name,
               a tool name, a hook event name when a hook has no path, or `unattributed` for a deny no current hook
               wrote. is_config_component() says which are config-owned.
  outcome      error | timed_out | cancelled (hook_error); denied | blocked (hook_block); failed (mcp_failed);
               error (tool_error); user_rejected | rule_denied | classifier_denied | safety_check_denied |
               access_denied (tool_denied); called (skill_run, reference_read, config_script_run)
  error_class  exit N | timeout | tool_use_error | http | error | the MCP errorCode | the classifier's category |
               the blocked tool for a PreToolUse deny
  hook_event   the Claude Code hook event (PreToolUse, Stop, ...) for hook kinds
  reason       at most 300 characters, home folder shown as ~, credential formats and secret-named values masked
               (data_broker.REDACT plus dotfiles/secret-scan.sh's formats); a tool_denied reason is a fixed sentence
               per outcome, never the denied command.
  input_shape  the tool input's keys and value lengths only, never a value
  session_id, host, cc_version (record `version`), git_branch, cwd_project (basename only),
  source_ref   {file: transcript path under the projects root, uuid, offset}: the pointer back to the record.
Hook successes are not events: state/config-events/watermarks.json keeps per-transcript daily run counts per hook
script (hook_runs()), the one aggregate, so config-metrics still scores hook usage.

INCREMENTAL: watermarks.json keeps, per transcript, the byte offset consumed, a digest of the first and of the last
consumed 4 KB (a replaced or rewritten file replays from byte 0, deduped by id), tool calls still awaiting a result,
and the hook run counts. A run stats every transcript, opens only the ones that grew, reads only the appended bytes
up to the last complete line, appends the new events, then saves the watermarks; at the next start each log is cut
back to the size the watermarks recorded, so a crash between the two never duplicates an event. One update at a time
(flock on update.lock; a second caller skips and reads the log as it stands). Newest transcripts go first, so a
run with --budget-s covers the recent window and leaves the rest for the next run.
bin/transcript_index.py fold() is the per-session reader hooks use; it is not reused here because it writes a
sidecar into each session's folder (3,000+ folders for this all-transcripts scan), JSON-parses every line (no
pre-filter, too slow for a 10 GB first pass) and keeps state per session rather than one log.

FRESHNESS (dead man's switch on this pipeline): `freshness` prints a line when the newest transcript activity is
more than 6 h newer than the last complete extract, or an update has held its lock for more than 6 h;
bin/config_health.py reports that line as a broken part.
Environment: CONFIG_EVENTS_HOME (state dir, default ~/.agents/state/config-events), CLAUDE_PROJECTS_DIR (transcripts).
"""
# Honeycomb https://www.honeycomb.io/blog/structured-events-basis-observability) with an allowlist of fields
# (OpenTelemetry https://opentelemetry.io/docs/security/handling-sensitive-data/), stored as local JSONL with a
# Filebeat-style offset registry (https://www.elastic.co/docs/reference/beats/filebeat/how-filebeat-works). No
# OpenTelemetry Collector: it is an always-on process (rules/process.md allows no persistent process) and its file
# exporter is alpha (https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/exporter/fileexporter).
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import glob
import hashlib
import json
import os
import platform
import re
import sys
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASH_GUARDS = "hooks/bash-guards.sh"
BASH_AFTER = "hooks/bash-after.sh"
BASH_LISTS = {BASH_GUARDS: "contracts/bash_guards.json", BASH_AFTER: "contracts/bash_after.json"}  # what each one runs
BASH_RUNNER = (BASH_GUARDS, "hooks/bash-guards.py", BASH_AFTER)  # one failure of these is a broken part: all Bash guards depend on it
CODE_ROOT = HERE.parent  # the hooks whose message text attributes a deny
sys.path.insert(0, str(CODE_ROOT / "contracts"))
from skill_naming import OLD_NAMES
sys.path.insert(0, str(HERE))
from data_broker import REDACT  # noqa: E402  the one Python list of credential and secret-value patterns
import skill_event

HOME = str(Path.home())
STATE = Path(os.environ.get("CONFIG_EVENTS_HOME") or os.path.join(HOME, ".agents", "state", "config-events"))
PROJECTS = os.environ.get("CLAUDE_PROJECTS_DIR") or os.path.join(HOME, ".claude", "projects")
REPO = os.path.join(HOME, ".agents")
KINDS = ("hook_error", "hook_block", "mcp_failed", "tool_error", "tool_denied", "skill_run", "reference_read",
         "config_script_run")
STALE_S = 6 * 3600
HEAD = 4096
CHUNK = 8 << 20
SAVE_EVERY_S = 20.0
REASON_MAX = 300
PENDING_MAX = 200
UNATTRIBUTED = "unattributed"

# dotfiles/secret-scan.sh credential formats data_broker.REDACT does not already cover; the phone mask is skipped
# (it would eat dates and durations in an error line, which are not secrets).
SCRUB = [(p, m) for p, m in REDACT if m != "[phone]"] + [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[secret]"),
    (re.compile(r"AIza[0-9A-Za-z_-]{35}"), "[secret]"),
    (re.compile(r"sk-ant-[A-Za-z0-9-]{20,}"), "[secret]"),
]
PART_RE = re.compile(r"((?:\$\{?HOME\}?/|\$\{?CLAUDE_PROJECT_DIR\}?/|~/|/)[^\s'\"]*?(?:hooks|bin)/[\w.@-]+"
                     r"|\.claude/hooks/[\w.@-]+)")
PART_IN_CMD = re.compile(r"(?<![\w.-])((?:bin|hooks|\.githooks)/[\w.-]+\.(?:py|sh))\b")
_LITERAL = re.compile(r'"((?:[^"\\\n]|\\.){18,})"|\'((?:[^\'\\\n]|\\.){18,})\'')
_PLACEHOLDER = re.compile(r"\{[^}]*\}|%[-0-9.]*[sdrf]|\$\{[^}]*\}|\$\(\S*|\$\w+|\\[nt\"'\\]")
_DENY_HEAD = re.compile(r"^(PreToolUse):?(\S*) hook (?:blocking )?error:\s*")
_SPAWN = re.compile(r"posix_spawn '([^']+)'")
DENIALS = [  # (prefix, outcome, fixed reason): a denial's own text can quote the command, so it is never stored
    ("Permission for this action was denied by the Claude Code auto mode classifier", "classifier_denied",
     "denied by the auto mode classifier"),
    ("Permission for this command was denied by a built-in Claude Code safety check", "safety_check_denied",
     "denied by a built-in safety check"),
    ("Permission to use ", "rule_denied", "denied by a permission rule"),
    ("The user doesn't want to", "user_rejected", "rejected by the user"),
    ("The user has not granted Claude access", "access_denied", "app access not granted"),
]


def denial_of(text: str):
    """The DENIALS row of a refused call's answer, else None."""
    return next((d for d in DENIALS if text.startswith(d[0])), None)


def paused(text: str) -> bool:
    """A call the auto mode classifier holds for a lookup says of itself that it is no denial, though it opens like one."""
    return text.startswith(DENIALS[0][0]) and "This is not a denial" in text[:800]


# ---------------------------------------------------------------------------- shared helpers
def scrub(text: str, home: str = HOME, limit: int = REASON_MAX) -> str:
    """Mask credential formats and secret-named values, show the home folder as ~, cap at `limit`. The scrub runs on
    a longer window (4,000 characters, or past the limit) BEFORE the cut, so a secret is never split and missed."""
    s = (text or "")[:max(4000, limit + 1000)]
    for h in {home, os.path.realpath(home)}:
        if h and h != "/":
            s = s.replace(h, "~")
    for pattern, mask in SCRUB:
        s = pattern.sub(mask, s)
    return s.strip()[:limit]


def is_config_component(component: str) -> bool:
    """True for a config part relative to ~/.agents (hooks/x.py, .githooks/pre-commit, references/z.md)."""
    c = component or ""
    return "/" in c and not c.startswith(("~", "/", ".claude/", "mcp:"))


def parse_ts(ts: str) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_since(text: str | None) -> float | None:
    """Epoch seconds for '24h', '7d', '30m', '90s' or an ISO date/time; None for no bound."""
    if not text:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd])", text.strip())
    if m:
        return time.time() - float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    t = parse_ts(text if "T" in text or len(text) > 10 else text + "T00:00:00+00:00")
    if t is None:
        raise ValueError(f"--since takes 24h, 7d, 30m or an ISO date, got {text!r}")
    return t


def fingerprints(root: Path = CODE_ROOT) -> list:
    """(chunk, hook path) pairs, longest first: static runs of 18+ characters from each hook's string literals that
    appear in exactly ONE hook, so a match names the guard that wrote a deny."""
    owners: dict = {}
    for d in ("hooks", ".githooks"):
        base = root / d
        if not base.is_dir():
            continue
        for f in sorted(os.listdir(base)):
            if ".test." in f or f.startswith("."):
                continue
            try:
                text = (base / f).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for m in _LITERAL.finditer(text):
                for chunk in _PLACEHOLDER.split(m.group(1) or m.group(2) or ""):
                    chunk = chunk.strip()
                    if len(chunk) >= 18 and len(re.findall(r"[A-Za-z]{3,}", chunk)) >= 3:
                        owners.setdefault(chunk, set()).add(f"{d}/{f}")
    return sorted(((c, next(iter(o))) for c, o in owners.items() if len(o) == 1), key=lambda x: -len(x[0]))


def deny_reason(text: str) -> str | None:
    """The reason text when a tool_result is a hook or git-hook denial, else None."""
    if _DENY_HEAD.match(text):
        return _DENY_HEAD.sub("", text, count=1)
    if text.startswith(("Blocked:", "Blocked by ", "Blocked `")):
        return text
    return None


class Attributor:
    def __init__(self, root: Path = CODE_ROOT):
        self.root, self.pairs, self.cache = root, None, {}

    def __call__(self, reason: str) -> str:
        key = reason[:400]
        if key not in self.cache:
            if self.pairs is None:
                self.pairs = fingerprints(self.root)
            self.cache[key] = next((h for c, h in self.pairs if c in key), UNATTRIBUTED)
        return self.cache[key]


# ---------------------------------------------------------------------------- extraction
class Ctx:
    def __init__(self, projects=None, state=None, repo=None, home=None):
        self.home = str(home or HOME)
        self.projects = os.path.realpath(str(projects or PROJECTS))
        self.state = Path(state or STATE)
        self.repo_real = os.path.realpath(str(repo or os.path.join(self.home, ".agents")))
        self.home_real = os.path.realpath(self.home)
        self.host = platform.node().split(".")[0]
        self.attribute = Attributor()

    def component_path(self, raw: str, cwd: str) -> str:
        cwd = cwd or ""
        s = raw.replace("${CLAUDE_PROJECT_DIR}", cwd).replace("$CLAUDE_PROJECT_DIR", cwd)
        s = s.replace("${HOME}", self.home).replace("$HOME", self.home)
        if s.startswith("~/"):
            s = self.home + s[1:]
        if not os.path.isabs(s):
            return s
        real = os.path.realpath(s)
        if real.startswith(self.repo_real + os.sep):
            return real[len(self.repo_real) + 1:]
        cwd_real = os.path.realpath(cwd) if cwd else ""
        if cwd_real and real.startswith(cwd_real + os.sep) and real[len(cwd_real) + 1:].startswith(".claude/"):
            return real[len(cwd_real) + 1:]
        for h in (self.home_real, self.home):
            if real.startswith(h + os.sep):
                return "~/" + real[len(h) + 1:]
        return real


def _shape(inp) -> dict:
    if not isinstance(inp, dict):
        return {}
    return {str(k): len(v) if isinstance(v, str) else len(json.dumps(v, default=str)) for k, v in sorted(inp.items())}


def _text(block: dict) -> str:
    t = block.get("content")
    if isinstance(t, list):
        return " ".join(x.get("text", "") for x in t if isinstance(x, dict) and isinstance(x.get("text"), str))
    return t if isinstance(t, str) else ""


def _error_class(text: str) -> str:
    m = re.match(r"Exit code (\d+)", text)
    if m:
        return f"exit {m.group(1)}"
    if text.startswith("<tool_use_error>"):
        return "tool_use_error"
    if text.lstrip().startswith('{"error"'):
        return "http"
    return "error"


def _tool_component(tool: str) -> str:
    if tool.startswith("mcp__"):
        return "mcp:" + tool[5:].rsplit("__", 1)[0]
    return tool


class FileReader:
    """Turns one transcript's records into events, carrying tool calls awaiting results across runs."""

    def __init__(self, ctx: Ctx, rel: str, entry: dict):
        self.ctx, self.rel, self.entry = ctx, rel, entry
        self.pending = entry.setdefault("p", {})
        self.runs = entry.setdefault("r", {})
        self.ok = entry.setdefault("k", {})  # part_key + NUL + hook event -> newest clean run's timestamp
        self.stem = Path(rel).stem
        self.events: list = []

    def _emit(self, rec, offset, index, kind, component, outcome, error_class=None, hook_event=None, reason=None,
              input_shape=None):
        uuid = rec.get("uuid")
        anchor = uuid if uuid else f"@{offset}"
        eid = hashlib.sha1(f"{self.rel}\0{anchor}\0{kind}\0{index}".encode()).hexdigest()
        cwd = rec.get("cwd") or ""
        self.events.append({
            "id": eid, "ts": rec.get("timestamp"), "kind": kind, "component": component, "outcome": outcome,
            "error_class": error_class, "hook_event": hook_event, "reason": reason, "input_shape": input_shape,
            "session_id": rec.get("sessionId") or self.stem, "host": self.ctx.host, "cc_version": rec.get("version"),
            "git_branch": rec.get("gitBranch"), "cwd_project": os.path.basename(cwd.rstrip("/")) or None,
            "source_ref": {"file": self.rel, "uuid": uuid, "offset": offset},
        })

    def record(self, rec: dict, offset: int) -> None:
        idx = 0
        att = rec.get("attachment")
        if isinstance(att, dict):
            self._attachment(rec, att, offset)
            return
        if rec.get("type") not in ("user", "assistant"):
            return  # e.g. an api-request-blob record repeats a message already counted
        msg = rec.get("message")
        blocks = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(blocks, list):
            return
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                idx = self._tool_use(rec, b, offset, idx)
            elif b.get("type") == "tool_result":
                idx = self._tool_result(rec, b, offset, idx)

    def _attachment(self, rec, att, offset):
        t = str(att.get("type") or "")
        cwd = rec.get("cwd") or ""
        if t.startswith("hook_"):
            cmd = str(att.get("command") or "")
            day = str(rec.get("timestamp") or "")[:10]
            for part in sorted({m.group(1) for m in PART_IN_CMD.finditer(cmd)}):
                bucket = self.runs.setdefault(day, {})
                bucket[part] = bucket.get(part, 0) + 1
            event = att.get("hookEvent") or att.get("hookName")
            if t in ("hook_non_blocking_error", "hook_cancelled"):
                stderr = str(att.get("stderr") or "")
                m = PART_RE.search(cmd) or PART_RE.search(stderr)
                comp = self.ctx.component_path(m.group(1), cwd) if m else (att.get("hookName") or "unknown hook")
                if t == "hook_cancelled":
                    timed = bool(att.get("timedOut"))
                    self._emit(rec, offset, 0, "hook_error", comp, "timed_out" if timed else "cancelled",
                               "timeout" if timed else "cancelled", event,
                               f"ran {att.get('durationMs')} ms, timeout {att.get('timeoutMs')} ms" if timed else None)
                else:
                    last = [ln for ln in stderr.strip().splitlines() if ln.strip()][-1:] or ["non-zero exit"]
                    code = att.get("exitCode")
                    self._emit(rec, offset, 0, "hook_error", comp, "error",
                               f"exit {code}" if code is not None else "error", event, scrub(last[0], self.ctx.home))
            if t in ("hook_success", "hook_blocking_error"):  # the script ran and answered: a clean run
                m = PART_RE.search(cmd)
                ts = str(rec.get("timestamp") or "")
                if m and ts:
                    key = part_key(self.ctx.component_path(m.group(1), cwd), os.path.basename(cwd.rstrip("/")))
                    slot = f"{key}\0{event}"
                    if ts > self.ok.get(slot, ""):
                        self.ok[slot] = ts
            if t == "hook_additional_context" and event == "Stop":  # a held turn without the error label
                text = "\n".join(str(c) for c in att.get("content") or [])
                self._emit(rec, offset, 0, "hook_block", self.ctx.attribute(text), "blocked", None, event,
                           scrub(text, self.ctx.home))
            if t == "hook_blocking_error":
                be = att.get("blockingError")
                text = str(be.get("blockingError") if isinstance(be, dict) else be or "")
                self._emit(rec, offset, 0, "hook_block", self.ctx.attribute(text), "blocked", None, event,
                           scrub(text, self.ctx.home))
        elif t == "deferred_tools_delta":
            for i, s in enumerate(att.get("failedMcpServers") or []):
                if not isinstance(s, dict):
                    continue
                err = str(s.get("error") or s.get("errorCode") or "failed to start")
                self._emit(rec, offset, i, "mcp_failed", f"mcp:{s.get('name') or '?'}", "failed",
                           s.get("errorCode") or err.split(":")[0][:40], None, scrub(err, self.ctx.home))

    def _tool_use(self, rec, b, offset, idx):
        name, inp = str(b.get("name") or ""), b.get("input")
        if not isinstance(inp, dict):
            inp = {}
        parts, kind = [], None
        if name == "Skill":
            arg = str(inp.get("skill") or inp.get("command") or "")
            full = arg.strip().lstrip('/')
            full = full if ':' in full else 'sk:'+full
            skill = full.split(':',1)[1]
            parts, kind = ([skill] if skill else []), "skill_run"
            if full in OLD_NAMES:
                kind = None  # keep failure attribution, but a forwarder is no skill-run proof
        elif name == "Read":
            fp = str(inp.get("file_path") or "")
            ran = skill_event.invoked(name, inp)
            if ran:
                parts, kind = [s.split(":", 1)[1] for s in ran], "skill_run"
            elif "/references/" in fp and fp.endswith(".md"):
                parts, kind = ["references/" + os.path.basename(fp)], "reference_read"
        elif name == "Bash":
            parts = sorted({m.group(1) for m in PART_IN_CMD.finditer(str(inp.get("command") or ""))})
            kind = "config_script_run"
        if kind and parts:
            shape = _shape(inp)
            for p in parts:
                self._emit(rec, offset, idx, kind, p, "called", input_shape=shape)
                idx += 1
        if b.get("id"):
            self.pending[str(b["id"])] = [name, parts]
        return idx

    def _tool_result(self, rec, b, offset, idx):
        tool, parts = self.pending.pop(str(b.get("tool_use_id") or ""), ["", []])
        if not b.get("is_error"):
            return idx
        text = _text(b)
        if paused(text or ""):
            return idx
        reason = deny_reason(text) if text else None
        if reason is not None:
            m = _DENY_HEAD.match(text)
            event = m.group(1) if m else None
            blocked = _tool_component(m.group(2)) if m and m.group(2) else None
            self._emit(rec, offset, idx, "hook_block", self.ctx.attribute(reason), "denied", blocked, event,
                       scrub(reason, self.ctx.home))
            return idx + 1
        targets = parts or ([_tool_component(tool)] if tool else ["unknown tool"])
        denial = denial_of(text)
        if denial:
            cat = re.search(r"Reason: \[([^\]]{1,60})\]", text) if denial[1] == "classifier_denied" else None
            for comp in targets:
                self._emit(rec, offset, idx, "tool_denied", comp, denial[1], cat.group(1) if cat else None,
                           reason=denial[2])
                idx += 1
            return idx
        if parts or tool.startswith("mcp__"):  # tool errors on config parts and MCP servers, not every failed command
            for comp in targets:
                self._emit(rec, offset, idx, "tool_error", comp, "error", _error_class(text),
                           reason=scrub(text, self.ctx.home))
                idx += 1
        return idx


_WANT = (b'"hook_', b'"tool_use"', b'"is_error":true', b'"is_error": true', b'"failedMcpServers":[{',
         b'"failedMcpServers": [{')


_RESULT_ID = re.compile(rb'"tool_use_id":\s*"([^"]+)"')


def _wanted(line: bytes) -> bool:
    """Byte pre-filter before json.loads: most transcript bytes are tool output no event comes from."""
    return any(w in line for w in _WANT)


def _digest(f, start: int, end: int) -> str:
    f.seek(start)
    return hashlib.sha1(f.read(max(0, end - start))).hexdigest()


def _transcripts(root: str) -> list:
    return (glob.glob(os.path.join(root, "*", "*.jsonl"))
            + glob.glob(os.path.join(root, "*", "*", "subagents", "**", "*.jsonl"), recursive=True))


def _month_log(state: Path, ts) -> str:
    t = parse_ts(ts) if ts else None
    month = time.strftime("%Y-%m", time.gmtime(t)) if t is not None else "undated"
    return f"events-{month}.jsonl"


def _load_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _save_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _logs(state: Path) -> list:
    return sorted(state.glob("events-*.jsonl"))


def _ids(state: Path, rel: str | None = None) -> set:
    """Ids already in the log (for one transcript when rel is given): the dedupe set for a replay."""
    needle = (f'"file":{json.dumps(rel)}').encode() if rel else None
    out = set()
    for p in _logs(state):
        with open(p, "rb") as fh:
            for line in fh:
                if needle is None or needle in line:
                    m = re.search(rb'"id":"([0-9a-f]{40})"', line)
                    if m:
                        out.add(m.group(1).decode())
    return out


def update(projects=None, state=None, repo=None, home=None, budget_s: float | None = None) -> dict:
    """Extract events from every transcript's appended bytes. Returns a summary dict; {'skipped': 'locked'} when
    another update holds the lock. Raises ValueError when the state dir belongs to another projects root."""
    ctx = Ctx(projects, state, repo, home)
    ctx.state.mkdir(parents=True, exist_ok=True)
    started = time.time()
    lock = open(ctx.state / "update.lock", "a+")
    os.chmod(ctx.state / "update.lock", 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"skipped": "locked"}
        lock.seek(0)
        lock.truncate()
        lock.write(f"{os.getpid()} {started}\n")
        lock.flush()
        return _update_locked(ctx, started, budget_s)
    finally:
        lock.close()


def _update_locked(ctx: Ctx, started: float, budget_s) -> dict:
    wm_path, status_path = ctx.state / "watermarks.json", ctx.state / "status.json"
    wm = _load_json(wm_path)
    lost = wm is None and bool(_logs(ctx.state))  # watermarks gone while events exist: dedupe every replay
    wm = wm or {"v": 1, "root": ctx.projects, "logs": {}, "files": {}}
    if wm.get("root") != ctx.projects:
        raise ValueError(f"{ctx.state} holds events from {wm.get('root')}, not {ctx.projects}; "
                         "set CONFIG_EVENTS_HOME to a separate state dir")
    if not lost:  # cut each log back to what the watermarks recorded: bytes after that are an unsaved run's
        for p in _logs(ctx.state):
            keep = int(wm["logs"].get(p.name, 0))
            if p.stat().st_size > keep:
                with open(p, "r+b") as fh:
                    fh.truncate(keep)
    all_ids = _ids(ctx.state) if lost else None
    files = wm["files"]
    listing = []
    for path in _transcripts(ctx.projects):
        try:
            st = os.stat(path)
        except OSError:
            continue
        listing.append((st.st_mtime, st.st_size, path))
    cut = len(ctx.projects) + 1
    present = {p[cut:] for _, _, p in listing}
    changed = False
    for rel in list(files):
        if rel not in present and not files[rel].get("gone"):
            files[rel] = {"gone": True, **{k: files[rel][k] for k in ("r", "k") if files[rel].get(k)}}
            changed = True
    newest = max((m for m, _, _ in listing), default=0.0)
    listing.sort(reverse=True)
    added, read_bytes, touched, complete, last_save = Counter(), 0, 0, True, time.time()
    log_handles: dict = {}
    try:  # watermarks are saved only after whole files: an exception leaves unsaved log bytes for the next cut
        for mtime, size, path in listing:
            rel = path[cut:]
            entry = files.get(rel)
            if entry and not entry.get("gone") and entry.get("o") == size:
                continue
            if budget_s is not None and time.time() - started > budget_s:
                complete = False
                break
            n, nbytes = _read_file(ctx, rel, path, files, all_ids, log_handles, wm)
            added.update(n)
            read_bytes += nbytes
            touched += 1
            if time.time() - last_save > SAVE_EVERY_S:
                _flush_logs(log_handles, wm)
                _save_json(wm_path, wm)
                last_save = time.time()
        _flush_logs(log_handles, wm)
        if touched or changed:
            _save_json(wm_path, wm)
    finally:
        for fh in log_handles.values():
            fh.close()
    status = _load_json(status_path) or {}
    now = time.time()
    status.update({"lastRun": now, "lastRunSeconds": round(now - started, 3), "lastRunComplete": complete,
                   "newestActivity": newest, "lastRunEvents": sum(added.values())})
    if complete:
        status["extractedAt"] = now
    _save_json(status_path, status)
    return {"complete": complete, "files_read": touched, "bytes_read": read_bytes, "added": dict(added),
            "seconds": round(now - started, 3)}


def _flush_logs(handles: dict, wm: dict) -> None:
    for name, fh in handles.items():
        fh.flush()
        os.fsync(fh.fileno())
        wm["logs"][name] = fh.tell()


def _read_file(ctx, rel, path, files, all_ids, handles, wm) -> tuple:
    entry = files.get(rel) or {}
    added = Counter()
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        o = entry.get("o") if not entry.get("gone") else None
        fresh = not entry  # a transcript never seen: nothing of it can be in the log yet
        replay = False
        if isinstance(o, int) and o <= size:
            hl = min(HEAD, o)
            if _digest(f, 0, hl) != entry.get("h") or _digest(f, max(0, o - HEAD), o) != entry.get("t"):
                replay = True
        elif entry:
            replay = True  # shorter than consumed, or it reappeared after it was gone: replay and dedupe
        if replay or fresh:
            entry = {"r": {}} if replay else {}
            o = 0
        seen = all_ids if all_ids is not None else (_ids(ctx.state, rel) if replay else None)
        reader = FileReader(ctx, rel, entry)
        pos = o
        f.seek(o)
        carry = b""
        while True:
            chunk = f.read(CHUNK)
            if not chunk:
                break
            data = carry + chunk
            end = data.rfind(b"\n")
            if end < 0:
                carry = data
                continue
            base = pos
            for line in data[:end].split(b"\n"):
                line_off = base
                base += len(line) + 1
                if not _wanted(line):
                    head = line[:2000]  # a successful tool_result closes its call (data-flow records also name ids)
                    if reader.pending and b'"tool_result"' in head and b'"tool_use_id"' in head:
                        for m in _RESULT_ID.finditer(head):
                            reader.pending.pop(m.group(1).decode(), None)
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    reader.record(rec, line_off)
            pos += end + 1
            carry = data[end + 1:]
            _write(reader, seen, handles, ctx, added)
        _write(reader, seen, handles, ctx, added)
        if len(reader.pending) > PENDING_MAX:
            reader.pending = dict(list(reader.pending.items())[-PENDING_MAX:])
        entry["p"] = reader.pending
        for k in ("r", "k"):
            if not entry.get(k):
                entry.pop(k, None)
        if not entry["p"]:
            entry.pop("p")
        entry.update({"o": pos, "h": _digest(f, 0, min(HEAD, pos)), "t": _digest(f, max(0, pos - HEAD), pos)})
        files[rel] = entry
        return added, pos - o


def _write(reader: FileReader, seen, handles, ctx, added) -> None:
    for e in reader.events:
        if seen is not None:
            if e["id"] in seen:
                continue
            seen.add(e["id"])
        name = _month_log(ctx.state, e["ts"])
        fh = handles.get(name)
        if fh is None:
            fh = handles[name] = open(ctx.state / name, "ab")
            os.chmod(ctx.state / name, 0o600)
        fh.write(json.dumps(e, separators=(",", ":")).encode() + b"\n")
        added[e["kind"]] += 1
    reader.events = []


# ---------------------------------------------------------------------------- reading the log
def query(kinds=None, since: float | None = None, state=None) -> list:
    """Events of the given kinds (None = all) whose own ts is at or after `since` (epoch), oldest log first."""
    state = Path(state or STATE)
    kinds = (kinds,) if isinstance(kinds, str) else kinds
    needles = [f'"kind":"{k}"'.encode() for k in kinds] if kinds else None
    first = time.strftime("%Y-%m", time.gmtime(since)) if since else None
    out = []
    for p in _logs(state):
        month = p.name[len("events-"):-len(".jsonl")]
        if first and month != "undated" and month < first:
            continue
        with open(p, "rb") as fh:
            for line in fh:
                if needles and not any(n in line for n in needles):
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if since is not None:
                    t = parse_ts(e.get("ts") or "")
                    if t is None or t < since:
                        continue
                out.append(e)
    return out


def expand(hooks: dict, tree: Path) -> dict:
    """The hooks of a settings.json with the one Bash hook before (hooks/bash-guards.sh) and after (hooks/bash-after.sh) a
    command replaced by the guards it runs, so a reader of the wiring sees every guard under its own command line."""
    out = {}
    for event, groups in hooks.items():
        out[event] = []
        for group in groups or []:
            found = []
            for handler in group.get("hooks") or []:
                entry = str(handler.get("command") or "").split(" ")[0].removeprefix("$HOME/.agents/")
                if entry in BASH_LISTS:
                    found += guard_handlers(tree, entry)
                else:
                    found.append(handler)
            out[event].append({**group, "hooks": found})
    return out


def guard_handlers(tree: Path, entry: str = BASH_GUARDS) -> list:
    return json.loads((Path(tree) / BASH_LISTS[entry]).read_text())["handlers"]


def guard_events(kind: str, since: float, state=None) -> list:
    """The rows hooks/bash-guards.py wrote itself: a guard that failed inside it (hook_error), and its first clean run
    after that (hook_ok). The host sees one program there, so its transcript cannot name the guard."""
    rows = []
    for name in ("bash-guards.old.jsonl", "bash-guards.jsonl"):
        try:
            lines = (Path(state or STATE) / name).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("kind") == kind and (parse_ts(row.get("ts") or "") or 0) >= since:
                rows.append(row)
    return rows


def part_key(comp: str, cwd_project: str | None) -> str:
    """The one name a hook part is judged by: a project's own .claude hook is per project."""
    return f"{cwd_project or '?'}/{comp}" if comp.startswith(".claude/") else comp


def hook_ok(state=None) -> dict:
    """{part_key + NUL + hook event: epoch of its newest clean run} across every transcript ever read."""
    wm = _load_json(Path(state or STATE) / "watermarks.json") or {}
    out: dict = {}
    for entry in (wm.get("files") or {}).values():
        for slot, ts in (entry.get("k") or {}).items():
            t = parse_ts(ts)
            if t is not None and t > out.get(slot, 0):
                out[slot] = t
    for row in guard_events("hook_ok", 0, state):
        slot = f"{row['component']}\0{row['hook_event']}"
        out[slot] = max(out.get(slot, 0), parse_ts(row["ts"]))
    return out


def hook_runs(since: float | None = None, state=None) -> dict:
    """{hook script part: [runs, last day]} from the per-transcript daily counts, days on or after `since`."""
    wm = _load_json(Path(state or STATE) / "watermarks.json") or {}
    first = time.strftime("%Y-%m-%d", time.gmtime(since)) if since else ""
    out: dict = {}
    for entry in (wm.get("files") or {}).values():
        for day, parts in (entry.get("r") or {}).items():
            if day < first:
                continue
            for part, n in parts.items():
                row = out.setdefault(part, [0, ""])
                row[0] += n
                row[1] = max(row[1], day)
    for entry in [e for e in BASH_LISTS if e in out]:  # each of its runs is a run of every guard
        n, day = out[entry]
        for part in {m.group(1) for h in guard_handlers(CODE_ROOT, entry) for m in PART_IN_CMD.finditer(h["command"])}:
            row = out.setdefault(part, [0, ""])
            row[0] += n
            row[1] = max(row[1], day)
    return out


def freshness(projects=None, state=None) -> str:
    """One line when the extractor stalled, else ''."""
    state = Path(state or STATE)
    root = str(projects or PROJECTS)
    lock_path = state / "update.lock"
    if lock_path.exists():
        with open(lock_path, "a+") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lk, fcntl.LOCK_UN)
            except OSError:
                lk.seek(0)
                try:
                    since = float((lk.read().split() or ["0", "0"])[1])
                except (IndexError, ValueError):
                    since = 0.0
                held = time.time() - since
                if held > STALE_S:
                    return (f"EVENT LOG STALLED: an update has held {lock_path} for {held / 3600:.1f} h; "
                            "stop that process, then run config_events.py update")
                return ""  # an update is running now
    newest = 0.0
    for p in _transcripts(root):
        try:
            newest = max(newest, os.stat(p).st_mtime)
        except OSError:
            pass
    if not newest:
        return ""
    done = (_load_json(state / "status.json") or {}).get("extractedAt")
    if not done:
        return f"EVENT LOG STALE: no complete extract yet in {state}; run /usr/bin/python3 ~/.agents/bin/config_events.py update"
    lag = newest - float(done)
    if lag > STALE_S:
        when = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(float(done)))
        return (f"EVENT LOG STALE: newest transcript activity is {lag / 3600:.1f} h newer than the last complete "
                f"extract ({when}); run /usr/bin/python3 ~/.agents/bin/config_events.py update")
    return ""


def stats(state=None) -> dict:
    state = Path(state or STATE)
    by_kind, by_month, total = Counter(), Counter(), 0
    for p in _logs(state):
        month = p.name[len("events-"):-len(".jsonl")]
        with open(p, "rb") as fh:
            for line in fh:
                m = re.search(rb'"kind":"(\w+)"', line)
                if m:
                    by_kind[m.group(1).decode()] += 1
                    by_month[month] += 1
                    total += 1
    wm = _load_json(state / "watermarks.json") or {}
    st = _load_json(state / "status.json") or {}
    files = wm.get("files") or {}
    return {"events": total, "by_kind": dict(by_kind.most_common()), "by_month": dict(sorted(by_month.items())),
            "files_tracked": sum(1 for e in files.values() if not e.get("gone")),
            "files_gone": sum(1 for e in files.values() if e.get("gone")),
            "log_bytes": sum(p.stat().st_size for p in _logs(state)),
            "extracted_at": st.get("extractedAt"), "last_run": st.get("lastRun"),
            "last_run_seconds": st.get("lastRunSeconds"), "last_run_complete": st.get("lastRunComplete")}



def record_hook_error(component, error):
    """Append a class-only producer failure; a failed log never holds a tool call."""
    try:
        stamp=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
        row=dict(ts=stamp,kind='hook_error',component=component,outcome='error',reason=type(error).__name__)
        STATE.mkdir(parents=True,exist_ok=True)
        path=STATE / _month_log(STATE,stamp)
        with open(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600),'a') as file:
            file.write(json.dumps(row,separators=(',',':'))+'\n')
    except Exception:
        pass

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    u = sub.add_parser("update")
    u.add_argument("--budget-s", type=float, default=None)
    q = sub.add_parser("query")
    q.add_argument("--kind", action="append", choices=KINDS)
    q.add_argument("--since", default=None)
    q.add_argument("--json", action="store_true")
    sub.add_parser("stats")
    sub.add_parser("freshness")
    a = ap.parse_args(argv)
    if a.cmd == "update":
        print(json.dumps(update(budget_s=a.budget_s), sort_keys=True))
        return 0
    if a.cmd == "query":
        try:
            since = parse_since(a.since)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        rows = query(a.kind, since)
        if a.json:
            print(json.dumps(rows, indent=1))
        else:
            for e in rows:
                print(f"{e['ts']} {e['kind']:<17} {e['component']} {e['outcome']}"
                      + (f" [{e['error_class']}]" if e.get("error_class") else "")
                      + (f": {e['reason'].splitlines()[0][:120]}" if e.get("reason") else ""))
        return 0
    if a.cmd == "stats":
        print(json.dumps(stats(), indent=1))
        return 0
    line = freshness()
    if line:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
