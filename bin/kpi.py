#!/usr/bin/env python3
"""kpi.py: the KPIS.md metrics, computed from Claude Code session transcripts.

Load-independent counts decide; wall minutes are reported beside them, never alone (KPIS.md).
A request is one message Simon typed himself: agents' and relayed messages are not his, a message a resumed chat
repeats counts once, and it belongs to the day he typed it, however old the session is. It runs until his next one.
Automated pipeline sessions are excluded; subagent transcripts are not read, so delegated work shows as agents, not turns. What counts as typed is owned by
bin/typed_messages.py typed_messages (bin/session_learning.py reuses the same reader).

Commands:
  kpi.py session <sid | transcript path> [--record]   one session's metrics (JSON); --record appends
                                                      them to state/kpi-history.jsonl
  kpi.py trend [--days N]                             the requests of the last N days against the N before (default
                                                      14); each transcript is read again only once it has grown
  kpi.py reuse [--days N] [--record]                  Reuse-table coverage of your standard/deep PRs and
                                                      custom-over-upstream findings per PR (gh; default 7)
  kpi.py reuse-finding --pr URL --component C --upstream U --source URL   record one review finding
  kpi.py orchestrator-day [--day YYYY-MM-DD] [--record | --transcript PATH]   the Orchestrator's four counts for a day
                                                      (yesterday; nightly_learning.py records them; `units` shows them)
  kpi.py day [--date D] [--record] [--orchestrator SID]   ten numbers per long chat for one day, yesterday by
                                                      default (references/session-performance.md § Adherence to the ten)
  kpi.py day line                                     the recorded line and `works in real use`; reads no chat

No command text, prompt text or tool input is ever printed or stored: only counts and categories.
"""
import argparse
import gzip
import hashlib
import importlib.util
import json
import math
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_door  # noqa: E402

HOME = Path(os.path.expanduser("~"))
CONFIG = Path(os.environ.get("AGENT_HOME") or HOME / ".agents")
CODE = Path(__file__).resolve().parents[1]
PROJECTS = Path(os.environ.get("CLAUDE_PROJECTS_DIR") or HOME / ".claude" / "projects")  # Claude Code's, not the config's
CACHE = Path(os.environ.get("AGENT_KPI_CACHE") or CONFIG / "state" / "kpi-sessions")
HISTORY = Path(os.environ.get("AGENT_KPI_HISTORY") or CONFIG / "state" / "kpi-history.jsonl")
# Transcripts are streamed line by line, so size costs time, not memory: a 171 MB orchestrator transcript
# parses in about 2 s. The old 64 MB cap (whole-file read_text) left out every multi-day orchestrator, the
# sessions with the most typed asks (11 of the 14-day window on 2026-12-10, a 648-message orchestrator among them).
READERS_AT_ONCE, OWN_PROCESS, AGAIN = 4, 4 * 1024 * 1024, 5
MAX_TRANSCRIPT = 4 * 1024 * 1024 * 1024
DAY = 86400

# A check: a test, type or lint run whose rerun on unchanged inputs only repeats its answer.
CHECK = re.compile(r"\.test\.(py|ts|js|sh)\b|\bvitest\b|deno (task )?test|\bplaywright\b|\bpytest\b|\bjest\b"
                   r"|(npm|pnpm|yarn|bun) (run )?test\b|xcodebuild\b[^|;&]*\btest|test-without-building"
                   r"|swift test|go test|cargo test|\btsc\b|typecheck|deno (check|lint)|\beslint\b")
TASK_OUTPUT = re.compile(r"/tasks/[A-Za-z0-9_-]+\.output")
WAIT_LOOP = re.compile(r"\b(until|while)\b|\bsleep\b")
# A check whose result depends on state outside the repo (a browser, a simulator, a seeded stack): never cached.
STATEFUL = re.compile(r"\bplaywright\b|xcodebuild|test-without-building|\bcypress\b|\bdetox\b|\be2e\b")
# A segment that only reads or names a file runs no check, even when a test file is in it.
READERS = {"cat", "grep", "rg", "sed", "head", "tail", "less", "wc", "echo", "printf", "ls", "git", "find",
           "awk", "jq", "diff", "stat", "file", "open", "code", "vim", "nano"}
# A Bash command that changes inputs the way an Edit does.
MUTATES = re.compile(r"\bsed\b[^|;&]*\s-i\b|\bgit (merge|pull|checkout|switch|rebase|reset|stash|apply|cherry-pick|restore)\b"
                     r"|--write\b|--fix\b|\b(black|gofmt|swiftformat)\b|ruff format|dart format|(npm|pnpm|yarn|bun) (install|add|i)\b"
                     r"|\bpatch\b|\bmv\b|\bcp\b|\brm\b|>\s*[^&\s]"
                     r"|\.write_text\(|\.write\(|open\([^)]*['\"][wa]")
SEGMENT = re.compile(r"&&|\|\||;|\n")
ENV_PREFIX = re.compile(r"^(\s*[A-Za-z_][A-Za-z0-9_]*=\S*(\s+|$))*")
# A command substitution runs its own command: `n=$(grep x a.test.py)` is a grep, not a check. `$((` is
# arithmetic and stays in its segment.
SUBSTITUTION = re.compile(r"\$\((?!\()|`")
# Quoted text is an argument, never the program: `gate "vitest passed"` runs no test.
QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")


def check_segments(cmd):
    """The segments of a shell command that run a check (not read or name one), with the cd in effect.
    The one parser of the counts below."""
    out, cwd = [], ""
    for raw in SEGMENT.split(SUBSTITUTION.sub("\n", executed(cmd))):
        seg = ENV_PREFIX.sub("", raw.strip().rstrip(")").strip())
        words = seg.split()
        if not words:
            continue
        if words[0] == "cd" and len(words) > 1:
            cwd = words[1]
            continue
        if words[0] in READERS or " ".join(words[:2]) == "hc file" or not CHECK.search(QUOTED.sub("", seg.split("|")[0])):
            continue
        out.append((cwd, re.sub(r"\s+", " ", seg.split("|")[0].strip())))
    return out


# A status read a waiter repeats: a PR, a run, a worker's screen, the fleet, a remote ref.
STATUS_READ = re.compile(r"\bgh (pr|run) (view|checks|list|status)\b|\bgh api\b|\bhc (read|ls)\b|\bherdr-app ls\b"
                         r"|\bgit (fetch|ls-remote)\b|config_land_queue\.py (--root \S+ )?status\b")
SLEEP_LOOP = re.compile(r"\b(until|while|for)\b[\s\S]*\bsleep\b")


# A heredoc: the line that opens it (up to the end of that line), its delimiter, and its body up to the
# line holding only the delimiter.
HEREDOC = re.compile(r"(?P<head>[^\n]*<<-?\s*(?P<q>['\"]?)(?P<tag>\w+)(?P=q)[^\n]*\n)(?P<body>[\s\S]*?)^\s*(?P=tag)\s*$",
                     re.M)
SHELL_READER = re.compile(r"(?:^|[;&|(]\s*|\s)(?:ba|z|da|k)?sh\b(?!\s+-c)[^<]*<<")


def shell_code(cmd):
    """The command with each heredoc body dropped unless a shell runs it: a body a program reads (python -,
    cat > file) is data, so a loop written in it is no loop the shell runs."""
    return HEREDOC.sub(lambda m: m.group(0) if SHELL_READER.search(m.group("head")) else m.group("head"), cmd)


# What takes a heredoc as plain text or as a program of its own language, never as shell lines.
TEXT_TAKER = re.compile(r"(?:\S*/)?(?:cat|tee|python3?(?:\.\d+)?|node)")
RUNS_TEXT = re.compile(r"\|\s*(?:\S*/)?(?:(?:ba|z|da|k)?sh|xargs|parallel|ssh)\b|\beval\b")
LOOKS_AT = READERS - {"git", "find", "awk", "open", "code", "vim", "nano"}


def executed(cmd):
    """The command without the heredoc bodies that are proven text: a note, a brief, a script only written.

    Stricter than shell_code: a body stays when anything may run it. That is another reader (a shell, ssh, hc exec),
    an unquoted body with a substitution in it, a pipe after it, or a written file that the rest of the command names
    in anything but a plain read."""
    def drop(m):
        head, body = m.group("head"), m.group("body")
        before, after = head.split("<<", 1)
        words = re.split(r"[;&|({\n]", before)[-1].split()
        while words and re.match(r"\w+=", words[0]):
            words.pop(0)
        if not words or not TEXT_TAKER.fullmatch(words[0]) or "|" in after or not m.group("q") and re.search(r"\$\(|`", body):
            return m.group(0)
        rest = cmd[:m.start()] + "\n" + cmd[m.end():]
        for target in re.findall(r">>?\s*([^\s;&|<>]+)", head) + (words[1:] if words[0].endswith("tee") else []):
            name = target.strip("\"'").rsplit("/", 1)[-1]
            for part in re.split(r"[;&|\n]+", rest) if name else []:
                if name in part and (part.split() or [""])[0] not in LOOKS_AT:
                    return m.group(0)
        return m.group(0) if RUNS_TEXT.search(rest) else head
    return HEREDOC.sub(drop, cmd)


def is_poll(cmd):
    """A wait done by re-reading: a loop on a background task's output file, or a sleep loop around a status
    read. The event-driven waits replace it: the harness notification, `hc wait --children any|all`,
    `hc wait <t>`, `pr-ci-wait.py --any run:<id>` or `--pr <n>`, `gh pr merge --auto`. Judged on
    shell_code, so a heredoc a program reads as data never counts."""
    cmd = shell_code(cmd)
    return bool((TASK_OUTPUT.search(cmd) and WAIT_LOOP.search(cmd))
                or (STATUS_READ.search(cmd) and SLEEP_LOOP.search(cmd)))
STOP_BLOCK = re.compile(r"Stop hook (feedback|blocking error)")
# A reply that corrects delivered work: the rework signal of DORA's change-fail and rework rates.
# A reply saying an ask was missed or has to be repeated: the ask-coverage SLI (KPIS.md).
REASK = re.compile(r"still (missing|not there|hasn'?t)|you (missed|forgot|skipped)|i (already |did )?asked|as i (said|asked)"
                   r"|(i )?already (told|said|asked)|i told you|like i (said|told)|what i (just )?told you|did you ignore"
                   r"|didn'?t (do|add|include|implement)|in case you missed|not done yet|where is the", re.I)
CORRECTION = re.compile(r"^\s*(no\b|nope\b|wrong\b|that'?s (not|wrong)|you (didn'?t|did not|forgot|missed)"
                        r"|still (not|broken|doesn'?t|wrong)|why (did|didn'?t|is it|isn'?t)|fix (that|it|this)\b"
                        r"|it'?s (still|not) |doesn'?t work|not what i)", re.I)
# Answer accuracy (KPIS.md Quality): an answer corrected after delivery, by Simon's challenge or the agent's own
# correction, and a step asked of Simon later found unnecessary (references/research.md § Verify before answering).
CHALLENGE = re.compile(r"wrong answer|that('?s| was| is) (wrong|incorrect|not true)|useless steps?|don'?t even need"
                       r"|double[ -]?check|corroborate|are you sure|is that (true|right|correct)|verify (that|this|it)\b", re.I)
SELF_CORRECTION = re.compile(r"^\W*correction:|\bI should have (checked|verified|read)|\bmy (earlier|first|last) "
                             r"(answer|reply|message) was wrong|\b(the|its|that) premise was wrong", re.I | re.M)
UNNEEDED_STEP = re.compile(r"\b(?:may|might)? ?(?:not|don'?t) (?:even )?need to (?:sign|log|open|check|reconnect)"
                           r"|\bno (?:sign-in|login|log-in) (?:is )?needed|\btaken the .{0,40}\bstep off your list", re.I)
EDITS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


_MODULES = {}


def _module(name):
    """One of this config's own parts, loaded once per run."""
    if name not in _MODULES:
        spec = importlib.util.spec_from_file_location("_kpi_" + name, CODE / "bin" / (name + ".py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _MODULES[name] = mod
    return _MODULES[name]


def _typed_reader():
    return _module("typed_messages").own_text


def _parse_ts(value):
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _text(content):
    """bin/transcript_index.py content_text, the one owner of typed-text extraction."""
    return _module("transcript_index").content_text(content)


def _is_typed(entry, own_text):
    if entry.get("type") == "attachment":  # a message queued mid-turn (bin/typed_messages.py typed_messages)
        att = entry.get("attachment") or {}
        origin = att.get("origin") if isinstance(att.get("origin"), dict) else {}
        if (att.get("type") == "queued_command" and not att.get("isMeta") and att.get("commandMode") != "task-notification"
                and origin.get("kind") not in ("task-notification", "peer")):
            return own_text(_text(att.get("prompt") or ""))  # a block list when the message holds an image
        return ""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain") or entry.get("isCompactSummary") or (
            entry.get("origin") and (entry.get("origin") or {}).get("kind") != "human"):
        return ""
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
        return ""
    return own_text(_text(content))


def _sent_by_agent(text, stamp):
    """A message that lost its sender label but stands in the record of what agents sent (bin/agent_sends.py)."""
    try:
        return _module("agent_sends").noted(text, stamp)
    except Exception:  # no record on this machine: the label rules above stand alone
        return False


def session_metrics(path, own_text=None, start=0):
    """Per-request counts for one transcript, from the request at byte `start` on; None when it is unreadable or too large."""
    path = Path(path)
    try:
        if path.stat().st_size > MAX_TRANSCRIPT:
            return None
        lines = open(path, "rb")
        lines.seek(start)
    except OSError:
        return None
    own_text, upto = own_text or _typed_reader(), start
    requests, cur, began, marked = [], None, None, False
    last_run, last_edit, step, seen_ids = {}, 0, 0, set()
    for line in lines:
        at, upto = upto, upto + len(line)
        try:
            e = json.loads(line)
        except ValueError:
            continue
        stamp = _parse_ts(e.get("timestamp", "")) if e.get("timestamp") else None
        before, began = began, began or stamp
        marked = marked or began is None and _module("typed_messages").from_another_chat(line)
        typed = _is_typed(e, own_text)
        if typed and _sent_by_agent(typed, stamp):
            continue
        if typed:
            later = bool(requests or start)
            cur = {"at": at, "brief": not later and _module("typed_messages").launched_opener(e, typed, before, marked), "key": hashlib.sha256(typed.encode()).hexdigest()[:16], "start": stamp, "end": stamp, "turns": set(), "tools": 0, "repeats": 0, "stops": 0,
                   "polls": 0, "agents": 0, "edits": 0, "tokensOut": 0,
                   "correction": bool(later and CORRECTION.search(typed)), "reask": bool(later and REASK.search(typed)),
                   "answerCorrected": bool(later and CHALLENGE.search(typed)), "stepUnneeded": False}
            requests.append(cur)
            continue
        if cur is None:
            continue
        if stamp:
            cur["end"] = stamp
        message = e.get("message") or {}
        if e.get("type") == "assistant":
            mid = message.get("id")
            if mid:
                cur["turns"].add(mid)
                if mid not in seen_ids:
                    seen_ids.add(mid)
                    cur["tokensOut"] += int((message.get("usage") or {}).get("output_tokens") or 0)
            for item in message.get("content") or []:
                if isinstance(item, dict) and item.get("type") == "text":
                    said = item.get("text") or ""
                    cur["answerCorrected"] = cur["answerCorrected"] or bool(SELF_CORRECTION.search(said))
                    cur["stepUnneeded"] = cur["stepUnneeded"] or bool(UNNEEDED_STEP.search(said))
                if not isinstance(item, dict) or item.get("type") != "tool_use":
                    continue
                step += 1
                cur["tools"] += 1
                name, tin = item.get("name", ""), item.get("input") or {}
                if name in EDITS:
                    cur["edits"] += 1
                    last_edit = step
                elif name in ("Agent", "Task"):
                    cur["agents"] += 1
                elif name == "Bash":
                    cmd = str(tin.get("command", ""))
                    if is_poll(cmd):
                        cur["polls"] += 1
                    for key in check_segments(cmd):
                        cur["checks"] = cur.get("checks", 0) + 1
                        if STATEFUL.search(key[1]):
                            continue
                        if key in last_run and last_run[key] > last_edit:
                            cur["repeats"] += 1
                        last_run[key] = step
                    if MUTATES.search(cmd):
                        last_edit = step
        elif (e.get("attachment") or {}).get("type") == "hook_additional_context":
            cur["stops"] += e["attachment"].get("hookEvent") == "Stop"  # a held turn without the error label
        elif STOP_BLOCK.search(_text(message.get("content")) or str(e.get("content", ""))):
            cur["stops"] += 1
    lines.close()
    out = []
    for r in requests:
        out.append({"at": r["at"], "brief": r["brief"], "t": r["start"], "key": r["key"], "turns": len(r["turns"]), "tools": r["tools"], "repeats": r["repeats"], "stops": r["stops"],
                    "polls": r["polls"], "checks": r.get("checks", 0), "agents": r["agents"], "edits": r["edits"], "correction": r["correction"],
                    "reask": r["reask"], "answerCorrected": r["answerCorrected"], "stepUnneeded": r["stepUnneeded"],
                    "tokensOut": r["tokensOut"],
                    "wallMin": round(((r["end"] or 0) - (r["start"] or 0)) / 60, 2) if r["start"] else None})
    return out


# KPIS.md SLOs, the SLI <= target form (Google SRE book). Keys are summarize() paths.
SLOS = {
    "coverage.reAskRate": 0.02,
    "coverage.skillRoutingMissRate": 0.05,
    "quality.reworkRate": 0.05,
    "quality.correctedAnswerRate": 0.02,
    "quality.unneededHumanSteps": 0,
    "speed.turnsMedian": 5,
    "speed.turnsP90": 30,
    "speed.stopBlocksPerRequest": 0.3,
    "speed.polls": 0,
    "speed.repeatedChecks": 0,
    "speed.subagentsPerSmallRequest": 0.1,
}


# ---- Adherence (KPIS.md 10): one line of ten numbers per long chat per day --------------------------------------
# The record of one chat at a session's end had one caller, a written step, and a days-long chat has no end: the last
# one was written on 22 Dec 2026. So the nightly run records every long chat's day itself.
TEN = ("coverage", "quality", "speed", "observation", "giants", "accuracy", "business", "words", "language", "together", "lean")
# number -> (the worst value that meets it, True when higher is better, shown as a share)
DAY_TARGETS = {1: (2, False, True), 2: (5, False, True), 3: (5, False, False), 4: (100, True, True), 5: (100, True, True),
               6: (100, True, True), 7: (100, True, True), 8: (0, False, False), 9: (0, False, False), 10: (100, True, True), 11: (1, False, True)}
LONG_REPLIES, FRESH_ROW_S = 10, 48 * 3600
RECORDED_BY_H = 9  # from this hour a day with no record is shown as unread, so a night that did not run is seen
PROD_READ = re.compile(
    r"(?:^|[;&|(\n])\s*(?:\S*/)?(?:gcloud\s+logging\s+read\b|gcloud\s+[\w-]+(?:\s+[\w-]+)?\s+(?:list|describe)\b|bq\s+query\b|psql\s|"
    r"stripe\s+[\w_]+\s+(?:list|retrieve)\b|firebase\s+\S+:(?:get|list|log)\b|aws\s+[\w-]+\s+(?:describe|list|get)-|vercel\s+logs\b)"
    r"|connector_registry\.py\s+run\b")
KPI_LINE_NAMES = {"observation": "observ(?:ation|ability)", "giants": "(?:giants|reuse)", "words": "words",
                  "together": "(?:together|all together)", "lean": "(?:lean|no waste)"}
LEAN_SINCE = "2026-12-28"  # the first whole day with KPI 11: lines and days before it name and hold ten


def kpi_names_missing(line, names=None):
    """The KPIs a `KPI:` line does not name with its effect (+, - or =). All are judged together (KPIS.md 10)."""
    return [name for name in names or TEN
            if not re.search(r"(?<![\w-])%s\s*(?:[+=]|-(?!\w)|−)" % KPI_LINE_NAMES.get(name, name), line, re.I)]


def day_start(date):
    return time.mktime(time.strptime(date, "%Y-%m-%d"))


def offset_at(path, stamp):
    """The byte where the lines of `stamp` and later begin, found by halving: a long chat is never read from the start."""
    low, high = 0, Path(path).stat().st_size
    with open(path, "rb") as f:
        while high - low > 256 * 1024:
            mid = (low + high) // 2
            f.seek(mid)
            f.readline()
            at = None
            for _ in range(200):
                line = f.readline()
                if not line:
                    break
                found = re.search(rb'"timestamp"\s*:\s*"([^"]+)"', line)
                at = _parse_ts(found[1].decode()) if found else None
                if at:
                    break
            if at and at < stamp:
                low = mid
            else:
                high = mid
        f.seek(max(0, low - 1))
        if low:
            f.readline()
        return f.tell()


def _bare_references(chat, since):
    """(text, time) -> the items of a reply that had no link on his screen: bare as saved and not completed while shown."""
    noticed = _module("noticed")
    refs, shown = noticed.guard().bare_references, noticed.shown_links(since - noticed.SHOWN_S)
    return lambda text, at: noticed.still_bare(refs(text), chat, at, shown)


def chat_day(path, start, end):
    """One chat's counts for one day, from that day's first byte: requests, his messages, replies to him, tool calls."""
    import reply_shape
    path = Path(path)
    offset, own_text, bare = offset_at(path, start), _typed_reader(), _bare_references(path.stem, start)
    requests = [r for r in session_metrics(path, own_text, offset) or []
                if r["t"] and start <= r["t"] < end and not r["brief"]]
    said, woke = [], []
    out = {"replies": 0, "bareReplies": 0, "ownCorrections": 0, "prodReads": 0, "longReplies": None, "answers": None}
    with open(path, "rb") as f:
        f.seek(offset)
        for raw in f:
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            at = _parse_ts(e.get("timestamp", "")) if e.get("timestamp") else None
            if at is None or at < start or e.get("isSidechain"):
                continue
            if at >= end:
                break
            typed = _is_typed(e, own_text)
            if typed and not _sent_by_agent(typed, at):
                said.append({"t": at, "sid": path.stem, "text": typed})
            if e.get("type") != "assistant":
                got = reply_shape._woke(e)
                if got:
                    woke.append(got)
                continue
            message = e.get("message") or {}
            content = message.get("content") if isinstance(message.get("content"), list) else []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "tool_use" and item.get("name") == "Bash":
                    out["prodReads"] += bool(PROD_READ.search(shell_code(str((item.get("input") or {}).get("command", "")))))
            text = _text(message.get("content")).strip()
            out["ownCorrections"] += bool(text and SELF_CORRECTION.search(text))
            if text and message.get("stop_reason") == "end_turn":
                out["replies"] += 1
                if "his" in woke:
                    out["bareReplies"] += bool(bare(text, at))
                woke = []
    closings = getattr(reply_shape, "closings", None)
    if closings:  # reply_shape.py owns the count of words (`reply_shape.py kinds`)
        with open(path, "rb") as f:
            f.seek(offset)
            found = [(kind, words) for iso, kind, words in closings(line.decode("utf-8", "replace") for line in f)
                     if start <= (_parse_ts(iso) or 0) < end]
        out["answers"] = sum(kind == "answer" for kind, _ in found)
        out["longReplies"] = sum(kind == "answer" and words > reply_shape.BODY_WORDS for kind, words in found)
    return {"requests": requests, "said": said, **out}


def _reading(number, value=None, unread="", none=""):
    """One of the ten: a value against its target, `none` (nothing to judge) or `unread` with why. Unread is a miss."""
    worst, higher, share = DAY_TARGETS[number]
    if unread:
        return {"value": None, "unread": unread, "miss": True}
    if value is None:
        return {"value": None, "none": none, "miss": False}
    return {"value": value, "miss": value < worst if higher else value > worst}


def due_checks(records, start, end):
    """(row, deadline, whether real use was read by then) for each outcome row whose first deadline fell on that day. Only what
    outcome_verification.is_reading names counts; a check put off counted as read until 25 Dec 2026."""
    from outcome_verification import is_reading
    for row in records.values():
        deadline = row.get("first_due_at") or row.get("due_at") if isinstance(row, dict) else None
        if not deadline or not start <= float(deadline) < end or row.get("staged"):
            continue
        entries = [*(row.get("history") or []), *(h for c in row.get("criteria") or [] for h in c.get("checks") or [])]
        times = [h.get("checked_at") or h.get("at") for h in entries if is_reading(h)]
        yield row, deadline, row.get("state") != "unnamed" and any(t and float(t) <= float(deadline) for t in times)


def checks_read(records, start, end):
    """(read by their deadline, due) over the outcome rows whose first deadline fell on that day."""
    got = [read for _, _, read in due_checks(records, start, end)]
    return sum(got), len(got)


def checks_judged(records, start, end):
    """How many of that day's checks nobody read in time and somebody closed by judgement, at any time."""
    from outcome_verification import JUDGED
    return sum(not read and any(h.get("result") in JUDGED for h in row.get("history") or []) for row, _, read in due_checks(records, start, end))


def landed_lines(root, history, start, end):
    """The KPI lines of the commits the config landings of that time brought, in one git read; None when unreadable."""
    rows = sorted(history, key=lambda r: r["landed_at"])
    inside = [i for i, r in enumerate(rows) if start <= r["landed_at"] < end]
    if not inside:
        return []
    first, last = inside[0], inside[-1]
    span = f"{rows[first - 1]['sha'] if first else rows[first]['sha'] + '~1'}..{rows[last]['sha']}"
    got = subprocess.run(["git", "-C", str(root), "log", "--no-merges", "--format=%B", span],
                         capture_output=True, text=True, timeout=30)
    return None if got.returncode else [x.strip() for x in got.stdout.splitlines() if x.strip().startswith("KPI:")]


def shared_readings(start, end, root=CONFIG, state=None):
    """The numbers no single chat holds: checks, reuse, business picks and the landings of the day."""
    import ask_audit
    state = Path(state or root / "state")
    out = {}
    try:
        records = json.loads((state / "outcomes.json").read_text())
        read, due = checks_read(records, start, end)
        out[4] = _reading(4, round(100 * read / due) if due else None, none="no check was due")
        judged = checks_judged(records, start, end)
        if judged:
            out[4]["judged"] = judged
    except (OSError, ValueError) as e:
        out[4] = _reading(4, unread=f"outcome store: {type(e).__name__}")

    def newest(path, keep):
        rows = [r for r in _jsonl(path) if keep(r) and r.get("at")
                and -FRESH_ROW_S < end - (_parse_ts(r["at"]) or 0) < FRESH_ROW_S]
        return max(rows, key=lambda r: _parse_ts(r["at"]), default=None)

    log = Path(os.environ.get("AGENT_ORCHESTRATOR_LOG") or state / "orchestrator-log.jsonl")
    got = newest(log, lambda r: r.get("t") == "reuse-kpi")
    out[5] = _reading(5, unread="no reuse-kpi row in 2 days") if not got else _reading(
        5, round(100 * (got["prs"] - got["gap"]) / got["prs"]) if got["prs"] else None, none="no PR to judge")
    try:  # a point counts once somebody who didn't build it saw it work; one nobody marked is no match (ask_audit.mark refuses the builder)
        got = ask_audit.score_now(end)
        out[6] = _reading(6, round(100 * got["works"] / got["total"]) if got["total"] else None, unread="" if got["total"] else "no point is on record")
    except (OSError, ValueError, KeyError) as e:
        out[6] = _reading(6, unread=f"marks of the points: {type(e).__name__}")
    verdicts = Path(os.environ.get("AGENT_VERDICT_STATE") or state / "verdicts.jsonl")
    got = newest(verdicts, lambda r: r.get("kind") == "replies")
    out[7] = _reading(7, unread="no `kpi_verdict.py replies` row in 2 days") if not got else _reading(
        7, round(100 * got["shown"] / got["decisions"]) if got["decisions"] else None, none="no business pick")
    history = ask_audit.land_history(root)
    if not history:
        out[8], out[10] = _reading(8, unread="no land history here"), _reading(10, unread="no land history here")
    else:
        landed = sum(start <= r["landed_at"] < end for r in history)
        out[8] = _reading(8, 0 if landed else None, none="nothing landed")  # the land check refuses any other
        lines = landed_lines(root, history, start, end)
        if lines is None:
            out[10] = _reading(10, unread="a landed commit cannot be read in this checkout")
        else:
            out[10] = _reading(10, round(100 * sum(not kpi_names_missing(x, TEN if time.strftime("%Y-%m-%d", time.localtime(start)) >= LEAN_SINCE else TEN[:10]) for x in lines) / len(lines)) if lines else None,
                               none="nothing landed")
    try:
        import config_text
        twice = config_text.RULE_LISTS["two-owners"][1]
        out[9] = _reading(9, sum(map(twice, config_text.read_rule_map(root)[2])))
    except (OSError, ValueError, KeyError, SystemExit) as e:
        out[9] = _reading(9, unread=f"rule map: {type(e).__name__}")
    return out


def chat_readings(got, shared):
    requests = got["requests"]
    n = len(requests)
    share = lambda key: round(100 * sum(r[key] for r in requests) / n) if n else None  # noqa: E731
    turns = statistics.median(r["turns"] for r in requests) if n else None
    # KPI 11: tool calls that could only repeat an answer: the same check on unchanged files, or asking a running job again.
    calls = sum(r["tools"] for r in requests)
    lost = round(100 * sum(r["repeats"] + r["polls"] for r in requests) / calls, 1) if calls else None
    ten = {1: _reading(1, share("reask"), none="no message of his"), 2: _reading(2, share("correction"), none="no message of his"),
           3: _reading(3, turns, none="no message of his"),
           11: _reading(11, lost, none="no tool call"), **shared}
    return {str(k): ten[k] for k in range(1, len(TEN) + 1)}


def long_chats(start, known):
    """Chats that could have been long that day: written since it began, and no worker's or program's."""
    briefed = _briefed()
    for path in PROJECTS.glob("*/*.jsonl"):
        if path.stat().st_mtime < start:
            continue
        if path.stem not in known and (path.stem in briefed or delegated(path.stem) or automated(path)):
            continue
        yield path


def direct_sends(start, end):
    """Messages the Orchestrator sent a worker itself (bin/agent_door.py counts each send). Unread, never 0, when the
    counter did not run yet as that day began. A try the walk guard refused reached nobody, so it does not count."""
    rows = agent_door.rows(36500)
    if not rows or min(r.get("at", 0) for r in rows) > start:
        return "unread: the send counter did not cover that day"
    tried = sum(start <= r.get("at", 0) < end and r.get("sender") == "orchestrator" and r.get("recipient") == "worker" for r in rows)
    olog = _orchestrator_log()
    refused = sum(r.get("kind") == "worker-message" and r["at"] < olog._iso_at(end)
                  for r in olog._rows(str(olog.log_path()), olog._iso_at(start), kinds=("area-refusal",)))
    return max(0, tried - refused)


def orchestrator_chats():
    """The chats that held the Orchestrator's role, as the day's first prompt wrote them down."""
    try:
        return json.loads((CONFIG / "state" / "kpi-orchestrator.json").read_text())
    except (OSError, ValueError):
        return []


def day(date=None, record=False, orchestrator=(), now=None, root=CONFIG):
    """The rows of one day, the Orchestrator first; --record writes them into kpi-history.jsonl and marks each ask he
    typed again in the clause rows."""
    import ask_audit
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    cpu = time.process_time()
    date = date or time.strftime("%Y-%m-%d", time.localtime((now or time.time()) - DAY))
    start = day_start(date)
    end = day_start(time.strftime("%Y-%m-%d", time.localtime(start + DAY * 3 / 2)))
    known = list(orchestrator) or orchestrator_chats()
    shared = shared_readings(start, end, root)
    rows, said = [], []
    for path in long_chats(start, known):
        try:
            got = chat_day(path, start, end)
        except OSError:
            continue
        said += got["said"]
        lead = path.stem in known
        if got["replies"] < LONG_REPLIES and not (lead and got["replies"]):
            continue
        sends = direct_sends(start, end) if lead else None
        stops = sum(r["stops"] for r in got["requests"])
        rows.append({"t": "day-kpi", "day": date, "chat": path.stem, "orchestrator": lead,
                     "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now or time.time())),
                     "requests": len(got["requests"]), "ten": chat_readings(got, shared),
                     "beside": {"replies": got["replies"], "answers": got["answers"], "longReplies": got["longReplies"],
                                "bareReplies": got["bareReplies"], "ownCorrections": got["ownCorrections"],
                                "stopHolds": stops, "checksPer100Calls": round(100 * sum(r["checks"] for r in got["requests"]) / max(1, sum(r["tools"] for r in got["requests"]))),
                                "prodReads": got["prodReads"],
                                "directWorkerSends": sends if lead else "counted for the Orchestrator only",
                                "landed": None}})
    rows.sort(key=lambda r: (not r["orchestrator"], -r["requests"], -r["beside"]["replies"]))
    for row in rows:
        row["slo"] = {f"kpi{k}.{TEN[int(k) - 1]}": {"value": v["value"], "target": DAY_TARGETS[int(k)][0], "met": False}
                      for k, v in row["ten"].items() if v["miss"]}
    history = ask_audit.land_history(root)
    landings = sum(start <= r["landed_at"] < end for r in history) if history else "unread"
    for row in rows:
        row["beside"]["landed"] = landings
    result = {"day": date, "rows": rows}
    if record:
        ask_audit.repeats(said)
        HISTORY.parent.mkdir(parents=True, exist_ok=True)
        ids = {r["chat"] for r in rows}
        others = [r for r in _jsonl(HISTORY) if not (r.get("t") == "day-kpi" and r.get("day") == date and r.get("chat") in ids)]
        part = HISTORY.with_suffix(f".{os.getpid()}")  # the Orchestrator's row last: the newest row is what a reader takes
        part.write_text("".join(json.dumps(r) + "\n" for r in [*others, *reversed(rows)]), encoding="utf-8")
        part.replace(HISTORY)
        log_day(date, rows, now)
    result["cpuSeconds"] = round(time.process_time() - cpu, 1)
    return result


def log_day(date, rows, now=None):
    """Counts only, so the two numbers are seen in use (orchestrator-log.jsonl, t=day-kpi-run). A failed write never
    stops the run."""
    try:
        import ask_audit
        import orchestrator_log
        got = ask_audit.score_now(now)
        orchestrator_log._append([{"t": "day-kpi-run", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now or time.time())),
                                   "day": date, "chats": len(rows), "works": got["works"], "total": got["total"],
                                   "unread": sum(1 for x in (rows[0]["ten"] if rows else {}).values() if x.get("unread"))}],
                                 orchestrator_log.log_path())
    except Exception:  # noqa: BLE001
        pass


def day_rows(history=None):
    return [r for r in _jsonl(history or HISTORY) if r.get("t") == "day-kpi"]


def lead_row(rows, date, chat=""):
    """That day's Orchestrator row: this chat's, else a marked one; never another chat's in its place."""
    found = [r for r in rows if r["day"] == date]
    return next((r for r in found if r["chat"] == chat), None) or next((r for r in found if r["orchestrator"]), None)


def ten_text(row):
    def one(number, v):
        if v.get("unread"):
            return f"{number} unread"
        if v.get("value") is None:
            return f"{number} none"
        shown = f"{v['value']:g}{'%' if DAY_TARGETS[number][2] else ''}"
        return f"{number} {shown}{'!' if v['miss'] else ''}" + (f" (+{v['judged']} judged)" if v.get("judged") else "")
    return ", ".join(one(int(k), v) for k, v in sorted(row["ten"].items(), key=lambda kv: int(kv[0])))


def day_line(chat="", now=None):
    """`KPIs yesterday: ...; works in real use: X of Y`, from what is recorded. No chat is read."""
    import ask_audit
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    date = time.strftime("%Y-%m-%d", time.localtime((now or time.time()) - DAY))
    row = lead_row(day_rows(), date, chat)
    ten = ten_text(row) if row else "unread (no record of that day)"
    try:
        works = ask_audit.works_line(ask_audit.score_now(now))
    except (OSError, ValueError, KeyError) as e:
        works = f"works in real use: unread ({type(e).__name__})"
    return f"KPIs yesterday: {ten}{worse_line(row)}; {works}; {first_item_line(now)}; {task_line(now)}."


def worse_line(row):
    """`, worse than last week: 2 (1.67)`, the mean of the 7 days before: only numbers past their target, never one with no day to compare."""
    try:
        import config_feed
        got = config_feed.week([r for r in day_rows() if r["day"] <= row["day"]]) if row else {}
    except Exception as e:  # noqa: BLE001 - one unreadable log never hides the other numbers
        return f", against the week before: unread ({type(e).__name__})"
    fell = [f"{n} ({mean:.3g})" for n, (_, mean, _, worse) in got.items() if worse]
    return ", worse than last week: " + ", ".join(fell) if fell else ""


def first_item_line(now=None):
    """KPIS.md 3 and 7: how long the first item waited for a machine, the top three's share of machine time, and promises past
    twice their measured sum, over the last day. What no machine reported is called unread."""
    import finish_time
    import noticed
    now = now or time.time()
    try:
        last = {r["machine"]: r["first"] for r in noticed.machine_reads(1, now) if r.get("first")}
        waited, top, every = (sum(v[i] for v in last.values()) for i in range(3))
        said = f"first item waited {round(waited / 60)} min, top 3 used {round(100 * top / every)}% of machine time" if every else "first item: no step seen"
    except Exception as e:  # noqa: BLE001 - one unreadable log never hides the other numbers
        said = f"first item: unread ({type(e).__name__})"
    try:
        kept = [r["kept_here"] for r in {r["machine"]: r for r in noticed.machine_reads(1, now) if r.get("kept_here")}.values()]
        here, long = (sum(v[i] for v in kept) for i in range(2))
        said += "".join(f", {n} {words}" for n, words in ((here, "test runs kept off GitHub"), (long, "steps over an hour")) if n)
    except Exception:  # noqa: BLE001 - the part above already says what is unread
        pass
    far, promises = finish_time.far_promises(now - DAY, now)
    return said + (f", {far} of {promises} promised times over twice the sum" if promises else "")


def task_line(now=None):
    """The totals of the last day from work_queue.py `starts --tasks`. What cannot be read is called unread, what no log holds is left out."""
    try:
        import work_queue
        got = work_queue.task_report(ts=now or time.time())
        t = work_queue.task_totals(got)
    except Exception as e:  # noqa: BLE001 - one unreadable log never hides the other numbers
        return f"tasks: unread ({type(e).__name__})"
    said = "tasks: unread" if "unread" in got else f"{t['starts']} starts, {t['false_starts']} false, {t['stopped']} stopped, {t['rework']} redone"
    said += f", {t['over_min']} min over" if t["over_min"] is not None else ""
    return said + (f", {t['slow_replies']} of {t['messages']} messages over 30 min without a logged step" if t["messages"] else "")


def _leads(payload):
    """hooks/foreground-wait-guard.py owns who holds the Orchestrator's role."""
    spec = importlib.util.spec_from_file_location("_foreground_guard", CODE / "hooks/foreground-wait-guard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.is_orchestrator(payload)


def note_orchestrator(sid):
    path = CONFIG / "state" / "kpi-orchestrator.json"
    kept = [x for x in orchestrator_chats() if x != sid] + [sid]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(kept[-5:]))


def first_prompt_line(payload, now=None, leads=_leads):
    """The line for the first prompt he types in the Orchestrator's chat on a day; else ''. A worker gets nothing."""
    now = now or time.time()
    stamp, today = CONFIG / "state" / "kpi-day-shown", time.strftime("%Y-%m-%d", time.localtime(now))
    if stamp.exists() and stamp.read_text().strip() == today or os.environ.get("AGENT_DELEGATED_WORKER") == "1":
        return ""
    sid = str(payload.get("session_id") or "")
    if not sid or not _typed_reader()(str(payload.get("prompt") or "")) or not leads(payload):
        return ""
    note_orchestrator(sid)
    date = time.strftime("%Y-%m-%d", time.localtime(now - DAY))
    if not lead_row(day_rows(), date, sid) and time.localtime(now).tm_hour < RECORDED_BY_H:
        return ""  # the night's run has not written yesterday yet; a later prompt shows it
    line = day_line(sid, now)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(today)
    return "Give Simon this line in this reply, on its own line and unchanged: " + line


def missed_twice(rows, repaired, now=None):
    """The numbers the Orchestrator's row missed on both of the last two days it has, one day apart, with no repair
    landed since the first. `repaired(since)` gives the names a landed KPI line marks `+`."""
    now = now or time.time()
    lead = {r["day"]: r for r in rows if r.get("orchestrator")}
    days = sorted(lead)[-2:]
    if len(days) < 2 or day_start(days[1]) - day_start(days[0]) > DAY * 3 / 2 or now - day_start(days[1]) > 3 * DAY:
        return []
    missed = [k for k in range(1, len(TEN) + 1) if all(lead[d]["ten"].get(str(k), {}).get("miss") for d in days)]
    if not missed:
        return []
    fixed = repaired(day_start(days[0]))
    return [k for k in missed if TEN[k - 1] not in fixed]


def repaired_since(since, root=CONFIG):
    """The KPI names a config landing marked `+` since `since`."""
    import ask_audit
    names = set()
    for line in landed_lines(root, ask_audit.land_history(root), since, time.time() + 1) or []:
        names |= {n for n in TEN if re.search(r"(?<![\w-])%s\s*\+" % KPI_LINE_NAMES.get(n, n), line, re.I)}
    return names


def _orchestrator_log():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import orchestrator_log
    return orchestrator_log


def session_load_balancing(path, state=None, now=None):
    """This session's load-balancing misses (KPIS.md § Units, Load balancing): orchestrator-log rows from the
    transcript's first timestamp to now, through orchestrator_log.lb_metrics, the one owner of the SLIs and SLOs."""
    olog = _orchestrator_log()
    log = Path(state / "orchestrator-log.jsonl") if state else Path(olog.log_path())
    start = first_stamp(path)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    since = time.strftime(fmt, time.gmtime(start)) if start else ""
    until = time.strftime(fmt, time.gmtime(now or time.time()))
    return olog.lb_metrics(olog._rows(str(log), since, kinds=("cap", "live")), since, until)


# The Orchestrator's day (KPIS.md § Units): it talks to Simon, the Sub-orchestrators and the Reviewer, nobody else.
DAY_SEND = re.compile(r"\bhc\s+(?:send|read|kill)\s+((?:[\w.-]+/)?t\d[a-z0-9]*)(?![\w-])")
DAY_START = re.compile(r"worker_launch\.py\s+--|\bhc\s+run\s")
DAY_FROM = re.compile(r'<hc\s+from="([^"]+)"[^>]*>([\s\S]*?)</hc>')
DAY_ROW = re.compile(r"^\[([\w-]+)\] (.*)\|([^|]*)\| *(overdue|waiting|worker|blocked|simon) *\|(.*)$")
DAY_QUEUE_ITEM = re.compile(r"\((?:high|normal|low), (?:queued|paused)[^)]*\)")
DAY_HIS_ROW = re.compile(r"(?:ask|work-ask|task|outcome|proof|rw|sa|o-|r[0-9a-f]{6}$|s[0-9a-f]{12}$)")


def role_peer(name):
    """A terminal the Orchestrator may talk to, by the name in front of its message ("t4 sub-orchestrator-checks")."""
    return name.lower().startswith(("sub-orchestrator", "reviewer"))


def another_areas_row(line, tops=()):
    """True when one hook row line hands the Orchestrator work that is an area's: a merged PR's live check, a worker's
    or a PR's row. A row with a reason ("| up: ...") came up on purpose; his own asks and its own tasks are its own,
    also those under its terminal's address (`tops`: 26 Dec 2026, its one counted row was its own promise)."""
    m = DAY_ROW.match(line.strip())
    if not m or "| up: " in line:
        return False
    ident, item, owner, status, rest = (x.strip() for x in m.groups())
    if status == "simon" or owner.lower().startswith(("simon", "you")) or owner.rsplit("/", 1)[-1] in tops or DAY_HIS_ROW.match(ident):
        return False
    return (ident.startswith("product-") or bool(re.match(r"(?:[\w.-]+/)?t\d", owner))
            or bool(re.search(r"#\d{2,6}\b", ident + " " + item + " " + rest)))


def orchestrator_day(path, day, roles=(), tops=()):
    """Four counts for one local day ("YYYY-MM-DD") of one Orchestrator transcript, read as a stream: production reads,
    messages to or from anyone but Sub-orchestrators and the Reviewer (`roles`: their addresses), hook rows of another
    area, and the lines and tool calls shown between a message of Simon's and its answer. Counts only, no text."""
    from datetime import date, datetime, timedelta
    wanted = [(date.fromisoformat(day) + timedelta(days=n)).isoformat().encode() for n in (-1, 0, 1)]
    own = _typed_reader()
    reads = sends = started = 0
    received, rows, handed, open_asks, shown, names = set(), set(), 0, [], [], {}
    queued_rows, tries = 0, {}
    with open(path, "rb") as stream:
        for raw in stream:
            if not any(d in raw for d in wanted):
                continue
            try:
                entry = json.loads(raw)
                at = datetime.fromisoformat(str(entry.get("timestamp")).replace("Z", "+00:00")).astimezone()
            except ValueError:
                continue
            if at.date().isoformat() != day or entry.get("isSidechain"):
                continue
            kind, att = entry.get("type"), entry.get("attachment") or {}
            if kind == "attachment" and att.get("type") == "hook_additional_context":
                content = att.get("content")
                text = "\n".join(map(str, content)) if isinstance(content, list) else str(content or "")
                for line in text.split("\n"):
                    if another_areas_row(line, tops):
                        handed += 1
                        rows.add(line.split("]", 1)[0])
                    elif line.startswith("QUEUE NEXT"):
                        queued_rows += max(0, len(DAY_QUEUE_ITEM.findall(line)) - line.count(", up: "))
                continue
            if kind in ("user", "attachment"):
                body = att.get("prompt") if kind == "attachment" else (entry.get("message") or {}).get("content")
                for block in body if isinstance(body, list) else []:
                    if isinstance(block, dict) and block.get("type") == "tool_result" and agent_door.HANDED_ON in str(block.get("content")):
                        n = tries.pop(block.get("tool_use_id"), (0, 0, 0))  # the guard refused it: nothing was read or sent
                        reads, sends, started = reads - n[0], sends - n[1], started - n[2]
                body = _text(body or "")
                for sender, said in DAY_FROM.findall(body):
                    address, _, name = sender.partition(" ")
                    names[address] = name
                    if not (role_peer(name) or address.rsplit("/", 1)[-1] in roles):
                        received.add((address, hashlib.sha256(said.encode()).hexdigest()))
                typed = _is_typed(entry, own)
                if typed and not _sent_by_agent(typed, at.timestamp()):
                    open_asks.append(0)
                continue
            if kind != "assistant":
                continue
            message = entry.get("message") or {}
            blocks = message.get("content") if isinstance(message.get("content"), list) else []
            if message.get("stop_reason") == "end_turn":
                shown += open_asks
                open_asks = []
                continue
            seen = 0
            for block in blocks:
                if block.get("type") == "text":
                    seen += sum(1 for x in str(block.get("text", "")).split("\n") if x.strip())
                if block.get("type") != "tool_use":
                    continue
                seen += 1
                tool, args = str(block.get("name", "")), block.get("input") or {}
                command, before = str(args.get("command", "")), (reads, sends, started)
                reads += agent_door.reads_production(tool, args)
                if tool == "Bash":
                    for address in DAY_SEND.findall(command):
                        if not (role_peer(names.get(address, "")) or address.rsplit("/", 1)[-1] in roles):
                            sends += 1
                    started += len(DAY_START.findall(command))
                if tool == "SendMessage" and not role_peer(str(args.get("to", ""))):
                    sends += 1
                if (reads, sends, started) != before:
                    tries[block.get("id")] = (reads - before[0], sends - before[1], started - before[2])
            open_asks = [n + seen for n in open_asks]
    return {"day": day, "productionReads": reads, "workerMessages": sends + started + len(received),
            "sent": sends, "started": started, "received": len(received),
            "otherAreaRows": handed + queued_rows, "otherAreaRowsDistinct": len(rows),
            "asksAnswered": len(shown), "linesToAnswerMedian": statistics.median(shown) if shown else None,
            "linesToAnswerTotal": sum(shown)}


def orchestrator_days(day=None, state=None, now=None, record=False):
    """orchestrator_day for each Orchestrator session of this machine (state/agent-role, written by
    hooks/foreground-wait-guard.py) that wrote on `day` (yesterday when unnamed). --record appends one
    t=orchestrator-day row per session to the orchestrator log; `kpi.py units` shows the newest."""
    day = day or time.strftime("%Y-%m-%d", time.localtime((now or time.time()) - DAY))
    state = Path(state or os.environ.get("AGENT_ROLE_STATE_DIR") or CONFIG / "state" / "agent-role")
    since = time.mktime(time.strptime(day, "%Y-%m-%d"))
    import agent_roles  # noqa: PLC0415
    roles, tops = agent_roles.role_addresses(), (agent_roles.seats(me="") or {}).get("tops", ())
    out = []
    for mark in sorted(state.glob("*")) if state.is_dir() else []:
        if mark.read_text().strip() != "orchestrator":
            continue
        for path in PROJECTS.glob(f"*/{mark.name}.jsonl"):
            if path.stat().st_mtime >= since:
                got = orchestrator_day(path, day, roles, tops)
                if got["asksAnswered"] or got["workerMessages"] or got["otherAreaRows"] or got["productionReads"]:
                    out.append(dict(got, session=mark.name))
    if record and out:
        olog = _orchestrator_log()
        olog._append([dict(t="orchestrator-day", at=olog._now(), **row) for row in out], olog.log_path())
    return out


def slo_report(summary):
    """{sli: {"value", "target", "met"}} for every SLO the summary carries."""
    out = {}
    for key, target in SLOS.items():
        group, name = key.split(".")
        value = (summary.get(group) or {}).get(name)
        if value is not None:
            out[key] = {"value": value, "target": target, "met": value <= target}
    return out


def summarize(requests):
    """The KPIS.md table for a list of request records."""
    if not requests:
        return {"requests": 0}
    def med(key):
        values = [r[key] for r in requests if r[key] is not None]
        return statistics.median(values) if values else None
    def p90(key):
        values = sorted(r[key] for r in requests if r[key] is not None)
        return values[min(len(values) - 1, int(0.9 * len(values)))] if values else None
    small = [r for r in requests if r["edits"] <= 5]
    return {
        "requests": len(requests),
        "coverage": {"reAskRate": round(sum(r["reask"] for r in requests) / len(requests), 3)},
        "quality": {"reworkRate": round(sum(r["correction"] for r in requests) / len(requests), 3),
                    "correctedAnswerRate": round(sum(r.get("answerCorrected", False) for r in requests) / len(requests), 3),
                    "unneededHumanSteps": sum(r.get("stepUnneeded", False) for r in requests)},
        "speed": {
            "turnsMedian": med("turns"), "turnsP90": p90("turns"),
            "toolsMedian": med("tools"), "toolsP90": p90("tools"),
            "repeatedChecks": sum(r["repeats"] for r in requests),
            "stopBlocksPerRequest": round(sum(r["stops"] for r in requests) / len(requests), 3),
            "polls": sum(r["polls"] for r in requests),
            "subagentsPerSmallRequest": round(sum(r["agents"] for r in small) / len(small), 3) if small else 0,
            "outputTokensMedian": med("tokensOut"),
            "wallMinMedian": med("wallMin"),
        },
    }


_SKILL_MATCH = None


def skill_routing(path, own_text=None):
    """{"matched", "honored"}: skills bin/skill_match.py matched in the session's requests and how many ran or were
    declined in one line; None when the matcher cannot load."""
    global _SKILL_MATCH
    try:
        if _SKILL_MATCH is None:
            import importlib.util
            spec = importlib.util.spec_from_file_location("_skill_match", CODE / "bin" / "skill_match.py")
            _SKILL_MATCH = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(_SKILL_MATCH)
        own_text = own_text or _typed_reader()
        return _SKILL_MATCH.adherence(path, lambda entry: _is_typed(entry, own_text))
    except Exception:
        return None


def add_skill_routing(summary, counts):
    """Put the skill-routing SLI (missed / matched) into a summary's coverage group."""
    if summary.get("requests") and counts and counts["matched"]:
        summary.setdefault("coverage", {})["skillRoutingMissRate"] = round(
            (counts["matched"] - counts["honored"]) / counts["matched"], 3)
        summary["coverage"]["skillRoutingMatched"] = counts["matched"]
    return summary


def with_slos(summary):
    if summary.get("requests"):
        summary["slo"] = slo_report(summary)
    return summary


def transcript_for(sid_or_path):
    p = Path(sid_or_path)
    if p.is_file():
        return p
    hits = list(PROJECTS.glob(f"*/{sid_or_path}.jsonl"))
    return hits[0] if hits else None


def automated(path):
    """Sessions a program prompts (bin/session_learning.py automatedSessionPaths) never count."""
    try:
        return bool(_module("session_learning").automated_root(Path(path)))
    except Exception:
        return False


def first_stamp(path):
    """The transcript's first timestamp: a resumed old session belongs to the window it started in."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for _, line in zip(range(50), handle):
                try:
                    stamp = _parse_ts(json.loads(line).get("timestamp", ""))
                except (ValueError, AttributeError):
                    continue
                if stamp:
                    return stamp
    except OSError:
        pass
    return None


def delegated(sid):
    """A session bin/session_learning.py recorded as a delegated worker or automated: its prompts are no one's typing."""
    record = CONFIG / "state" / "session-learning" / f"{sid}.json"
    try:
        source = json.loads(record.read_text()).get("source", "")
    except (OSError, ValueError):
        return False
    return source.startswith(("delegated worker", "automated session path"))


def _briefed():
    """Sessions a launcher started: the first message is a brief an agent wrote (bin/worker_launch.py receipts)."""
    out = set()
    for receipt in (CONFIG / "state" / "worker-launches").glob("*.json"):
        try:
            out |= {Path(p).stem for p in json.loads(receipt.read_text()).get("transcripts") or []}
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return out


def _measured(paths):
    """{path: requests, each with the skill routing it had}. A chat that grew is read on from its AGAIN-th last request:
    one orchestrator's chat of 800 MB grows all day. Large ones are read side by side. Keeps counts, times and hashes,
    never his words."""
    code = hashlib.sha256(b"".join((CODE / "bin" / (n + ".py")).read_bytes() for n in ("kpi", "typed_messages", "skill_match"))).hexdigest()
    out, stale = {}, []
    for path in paths:
        stat, kept = path.stat(), CACHE / f"{path.parent.name}--{path.stem}.json"
        try:
            row = json.loads(kept.read_text())
            if row["code"] != code or row["inode"] != stat.st_ino or row["size"] > stat.st_size:
                row = {}
        except (OSError, ValueError, KeyError, TypeError):
            row = {}
        done = row.get("requests") or []
        if row and row["size"] == stat.st_size:
            out[path] = done
            continue
        start = done[-AGAIN]["at"] if len(done) >= AGAIN else 0
        stale.append((stat.st_size - start, path, start, [r for r in done if r["at"] < start], kept, stat, done))
    if not stale:
        return out
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(READERS_AT_ONCE) as pool:  # each thread waits on a process of its own for a large read
        reads = [(size, path, start, what) for size, path, start, *_ in stale for what in ("requests", "routing")]
        got = dict(pool.map(_read_one, sorted(reads, key=lambda r: -r[0])))
    for _, path, start, before, kept, stat, done in stale:
        fresh, routing = got[path, "requests"], got[path, "routing"]
        if fresh and not before and done and start:
            fresh[0]["brief"] = done[0]["brief"]  # read on from the chat's first message: its start was not read again
        out[path] = None if fresh is None else before + [dict(r, routing=routing.get(str(r["at"]), [0, 0])) for r in fresh]
        try:
            CACHE.mkdir(parents=True, exist_ok=True)
            part = kept.with_suffix(f".{os.getpid()}")
            part.write_text(json.dumps({"code": code, "inode": stat.st_ino, "size": stat.st_size, "requests": out[path]}))
            part.replace(kept)
        except OSError:
            pass  # a full disk costs the next run time, not this one its answer
    return out


def _read_one(job):
    size, path, start, what = job
    if size > OWN_PROCESS:
        done = subprocess.run([sys.executable, __file__, "read-one", what, str(path), str(start)], capture_output=True, text=True)
        if done.returncode == 0:
            return (path, what), json.loads(done.stdout)
    return (path, what), _one(path, what, start)


def _one(path, what, start):
    if what == "requests":
        return session_metrics(path, start=start)
    own_text = _typed_reader()
    try:
        found = _module("skill_match").adherence_by_request(path, lambda entry: _is_typed(entry, own_text), start)
    except Exception:  # the matcher cannot load: no routing number, the rest stands
        return {}
    return {str(at): counts for at, counts in found.items()}


def trend(days, now=None):
    """Every request Simon typed, in the window he typed it in."""
    now = now or time.time()
    briefed, seen, mine = _briefed(), set(), []
    windows = {"current": [], "previous": []}
    routed = {name: {"matched": 0, "honored": 0} for name in windows}
    excluded = {"delegatedOrAutomated": 0, "unreadableOrOverCap": 0, "agentBriefs": 0}

    def window(stamp):
        age = now - (stamp or 0)
        return "current" if age < days * DAY else "previous" if age < 2 * days * DAY else None
    for path in PROJECTS.glob("*/*.jsonl"):
        if path.stat().st_mtime < now - 2 * days * DAY:
            continue
        if delegated(path.stem) or automated(path):
            excluded["delegatedOrAutomated"] += 1
            continue
        mine.append(path)
    for path, reqs in _measured(mine).items():
        if reqs is None:
            excluded["unreadableOrOverCap"] += 1
            continue
        for n, r in enumerate(reqs):
            if n == 0 and (path.stem in briefed or r["brief"]):  # an agent wrote it; all he types later in that chat counts
                excluded["agentBriefs"] += window(r["t"]) is not None
                continue
            once = (round(r["t"] or 0), r["key"])
            if window(r["t"]) and once not in seen:
                seen.add(once)
                windows[window(r["t"])].append(r)
                routed[window(r["t"])]["matched"] += r["routing"][0]
                routed[window(r["t"])]["honored"] += r["routing"][1]
    return {**{name: with_slos(add_skill_routing(summarize(reqs), routed[name])) for name, reqs in windows.items()},
            "excludedSessions": excluded}


STATE = Path(__file__).resolve().parent.parent / "state"


def _iter_jsonl(path):
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    if isinstance(row,dict):
                        yield row
                except ValueError:
                    continue
    except OSError:
        pass

def _jsonl(path):
    return list(_iter_jsonl(path))


def config_landing_history(root,since):
    import config_land_queue
    if not (root/'.git').exists():
        return []
    history = config_land_queue.history(root)
    # Direct land and marshal land share the same native remote-tracking reflog on this host.
    # A fetch alone proves neither the time nor the identity of a particular landed change.
    try:
        reflog = subprocess.run(['git','-C',str(root),'reflog','show','refs/remotes/origin/main',
                                 '--since=@'+str(int(since)), '--date=raw','--format=%H %gD %gs'],
                                capture_output=True,text=True,timeout=5)
    except (OSError,subprocess.SubprocessError):
        return history
    for sha, stamp in re.findall(r'(?m)^([0-9a-f]{40}) refs/remotes/origin/main@\{(\d+) [-+]\d+\} update by push$',reflog.stdout):
        history.append(dict(result='landed',sha=sha,landed_at=int(stamp)))
    return history


def observation_coverage(landings, now):
    """A failed criterion can be detected on time. Count the read and its verdict separately."""
    counts = dict(landed=len(landings), registered=0, onTime=0, late=0, missing=0,
                  notYetDue=0, unknown=0, failedChecks=0, completedByFinalDeadline=0)
    for row in landings:
        statuses = set()
        completed=[]
        criteria = row.get('criteria') or [row]
        counts['registered'] += all(c.get('registered_at') is not None for c in criteria)
        for criterion in criteria:
            start, due = row['landed_at'], criterion.get('due_at')
            registered = criterion.get('registered_at')
            if due is None or due < start:
                statuses.add('unknown')
                completed.append(False)
                continue
            readings=criterion.get('checks',[])
            readings=[*readings,*(c['first_read'] for c in readings if c.get('first_read'))]
            checks = [c for c in readings if registered is not None and
                      c.get('evidence') and c.get('result') in ('pass', 'fail') and
                      isinstance(c.get('at'),(int,float)) and isinstance(c.get('event_at',c['at']),(int,float)) and
                      max(start,registered)<=c.get('event_at',c['at'])<=c['at']<=now]
            counts['failedChecks'] += sum(c['result'] == 'fail' for c in checks)
            required = criterion.get('required_observations',criterion.get('required',row.get('required',1)))
            def windows(rows):
                return {c.get('window_id', c.get('evidence_id',c['evidence']) if required==1 else None)
                        for c in rows} - {None}
            timely=[c for c in checks if c['at']<=min(due,c.get('due_at',due))]
            completed.append(now>=due and len(windows(c for c in checks if c['at']<=due))>=required)
            if now < due:
                statuses.add('notYetDue')
            elif len(windows(timely)) >= required:
                statuses.add('onTime')
            elif len(windows(checks)) >= required:
                statuses.add('late')
            elif criterion.get('unknown_checks'):
                statuses.add('unknown')
            else:
                statuses.add('missing')
        counts['completedByFinalDeadline']+=all(completed)
        counts[next(s for s in ('notYetDue','missing','late','unknown','onTime') if s in statuses)] += 1
    eligible = counts['landed'] - counts['notYetDue']
    counts['onTimeRatio'] = counts['onTime']/eligible if eligible else None
    return counts


def part_observations(events, since, now, landings=()):
    """Count scheduled slots, including quiet intervals and time after a missing heartbeat."""
    watches, samples, failures = {}, {}, {}
    launch_unknown = 0
    for event in events:
        kind = event.get('t')
        watch = event.get('watch')
        if kind == 'observation-unavailable' and since <= event['epoch'] <= now:
            launch_unknown += 1
        if kind == 'observation-start':
            watches.setdefault(watch, {}).update(start=event['epoch'], parts=event['parts'],
                                                 interval=event['interval_s'], grace=event['grace_s'], lease=event.get('lease_s'),last=event['epoch'])
        elif kind == 'observation-stop':
            watches.setdefault(watch, {}).update(end=event['epoch'],end_unknown=event.get('end_unknown',False))
        elif kind == 'observation-sample':
            window = watches.setdefault(watch,{})
            window['last'] = max(window.get('last',0),event['epoch'])
            samples.setdefault((watch, event['part'], event['due_at']), []).append(event)
        if kind in ('observation-sample','observation-alert') and since <= event['epoch'] <= now:
            evidence = event.get('incidents') or event.get('source_incidents') or []
            if not evidence and kind=='observation-alert' and event.get('part') not in ('config-outcomes','deploys'):
                evidence = [event['incident']]
            for incident in evidence:
                if isinstance(incident,dict):
                    key = incident.get('id') or incident.get('evidence_id')
                    row = dict(event, epoch=incident.get('detected_at') or event['epoch'],
                               failed_at=incident.get('failed_at'))
                else:
                    key,row = incident,event
                if key:
                    failures.setdefault(key,row)
    for change in landings:
        for criterion in change.get('criteria') or [change]:
            for check in [*criterion.get('checks',[]),*criterion.get('smoke_checks',[]),*criterion.get('incidents',[])]:
                if check.get('result')=='fail' and check.get('evidence') and since<=check.get('at',0)<=now:
                    failures.setdefault(check.get('sha256') or check.get('incident_id') or check.get('evidence_id') or check['evidence'],dict(epoch=check['at'],failed_at=check.get('event_at'),
                            part='deploys' if change['key'].startswith('https:') else 'config'))
    parts = {}
    unknown_ends = 0
    for watch, window in watches.items():
        if 'start' not in window:
            continue
        start, period, grace = window['start'], window['interval'], window['grace']
        if period <= 0 or window.get('end',now)<since or start>now:
            continue
        lease_end = window['last'] + (window.get('lease') or 2*period+grace)
        if window.get('end_unknown') or ('end' not in window and now > lease_end):
            window['end'] = min(lease_end,window.get('end',now))
            unknown_ends += 1
        first = max(0, math.ceil((since-start)/period))
        end = min(now-grace, window.get('end', now))
        last = math.floor((end-start)/period)
        for name in window['parts']:
            stats = parts.setdefault(name, dict(targetSeconds=period, expected=0, onTime=0,
                                                late=0, unknown=0, missing=0,maxGapSeconds=0))
            stamps = [max(start,since)]
            for slot in range(first, last+1):
                due = start + slot*period
                checks = [r for r in samples.get((watch, name, due), []) if due <= r['epoch'] <= now]
                usable = [r for r in checks if r.get('heartbeat',r.get('result')) in ('pass', 'fail') and r.get('source')]
                stamps.extend(r['epoch'] for r in usable)
                if any(r['epoch'] <= due+grace for r in usable):
                    key = 'onTime'
                elif usable:
                    key = 'late'
                else:
                    key = 'unknown' if checks else 'missing'
                stats[key] += 1
                stats['expected'] += 1
            stamps.append(min(now,window.get('end',now)))
            stamps.sort()
            stats['maxGapSeconds'] = max(stats['maxGapSeconds'],max((b-a for a,b in zip(stamps,stamps[1:])),default=0))
    for stats in parts.values():
        stats['onTimeRatio'] = stats['onTime']/stats['expected'] if stats['expected'] else None
    established = bool(parts)
    for part in ('queue','workers','hooks','deploys','config-outcomes'):
        parts.setdefault(part,dict(targetSeconds=300,expected=None,onTime=0,unknown=None,
                                   missing=None,maxGapSeconds=None,onTimeRatio=None))
    if not any(p.startswith('balancer/') for p in parts):
        parts['balancer']=dict(targetSeconds=300,expected=None,onTime=0,unknown=None,
                               missing=None,maxGapSeconds=None,onTimeRatio=None)
    def detection(rows):
        delays = [r['epoch']-r['failed_at'] for r in rows if
                  isinstance(r.get('failed_at'),(int,float)) and r['failed_at']<=r['epoch']]
        bounds = [r['epoch']-r['last_good_at'] for r in rows if r.get('failed_at') is None and
                  isinstance(r.get('last_good_at'),(int,float)) and r['last_good_at']<=r['epoch']]
        return dict(boundedOnset=len(bounds),maxBoundSeconds=max(bounds,default=None),incidents=len(rows),known=len(delays),unknown=len(rows)-len(delays),
                    medianSeconds=statistics.median(delays) if delays else None,maxSeconds=max(delays,default=None))
    groups = {}
    for row in failures.values():
        groups.setdefault(row.get('part','unattributed'),[]).append(row)
    return dict(byPart=parts,unknownWatchEnds=unknown_ends,unconfirmedLaunches=launch_unknown,watchInventory='observed windows only' if established else 'unknown',
                detection=dict(detection(failures.values()),byPart={p:detection(rs) for p,rs in groups.items()}))


def adoption_coverage(features):
    reviewed = sum(f.get('mainstream_checked') is True for f in features)
    missing = sum(f.get('mainstream_checked') is False for f in features)
    unknown = len(features)-reviewed-missing
    return dict(recorded=reviewed, missing=missing, unknown=unknown,
                recordedRatio=reviewed/(reviewed+missing) if reviewed+missing and not unknown else None)


def product_inputs(state, since, now, ledger_paths):
    """Only reconciled repo/viewer inventory covers a time interval. A missing day stays unknown."""
    import obligations
    groups = {}
    for data in obligations.product_inventories(state):
        try:
            # Resolve all hints from native acquisition; never run a service or project command here.
            group = groups.setdefault((data['repo'],data['viewer']), dict(windows=[],prs={},root=data['root']))
            for window in data['windows']:
                if window['through'] < since or window['from'] > now:
                    continue
                group['windows'].append((window['from'], window['through']))
                for pr in window['prs']:
                    if pr.get('state') == 'MERGED' and pr.get('mergedAt') and pr.get('headRefOid'):
                        group['prs'][pr['number']] = pr
        except (ValueError,KeyError,OSError,TypeError):
            continue
    roots = {str(Path(p).parent.parent.resolve()) for p in ledger_paths if Path(p).parent.name == '.context'}
    registered = obligations.registered_product_roots() if state.resolve()==STATE.resolve() else []
    native_roots = {str(Path(v['root']).resolve()) for v in groups.values()}
    for root in registered:
        root = str(root.resolve())
        if root not in native_roots:
            # These facts prove individual merges only. They can never fill a coverage window.
            groups[root,None] = dict(root=root,prs={},windows=[])
        prs = obligations.product_known_merges(Path(root))
        for group in groups.values():
            if str(Path(group['root']).resolve())==root:
                for pr in prs:
                    group['prs'].setdefault(pr['number'],pr)
    roots.discard(str(state.parent.resolve()))
    known_roots = {str(Path(v['root']).resolve()) for v in groups.values()}
    uncovered = len(roots - known_roots)
    # Provider intervals end at the last verified second. Compare the same closed interval
    # across scopes and expose its unread tail. A disconnected interval never fills a hole.
    cutoffs=[]
    for group in groups.values():
        cursor=since
        windows=sorted(group['windows'])
        for start,end in windows:
            if start>cursor:
                break
            cursor=max(cursor,end)
        if not Path(group['root']).is_dir() or cursor<=since or any(start>cursor for start,_ in windows):
            uncovered+=1
        cutoffs.append(min(now,cursor))
    through=min(cutoffs,default=since)
    lag=now-through
    # One five-minute acquisition period plus its existing one-minute grace.
    import scheduled_tasks
    fresh=lag<=scheduled_tasks.FLEET_PERIOD+scheduled_tasks.FLEET_GRACE
    complete=bool(groups) and not uncovered and fresh
    end=through if complete else now
    landings, features = {}, {}
    for group in groups.values():
        units, items = obligations.product_units_inputs(Path(group['root']),list(group['prs'].values()),since,end)
        for unit in units or []:
            url = unit['key'].rsplit('#',1)[0]
            change = landings.setdefault(url,dict(key=url,landed_at=unit['landed_at'],criteria=[]))
            def timed(rows):
                return [dict(c,event_at=c.get('at'),at=c['detected_at']) for c in rows
                        if isinstance(c.get('detected_at'),(int,float))]
            checks = timed(unit.get('checks',[]))
            change['criteria'].append(dict(unit,checks=checks,smoke_checks=timed(unit.get('smoke_checks',[])),
                                           unknown_checks=len(checks)!=len(unit.get('checks',[]))))
        for item in items or []:
            features[item['key']] = item
    return list(landings.values()),list(features.values()),dict(scopes=len(groups),uncovered=uncovered,
            status='complete' if complete else 'partial' if landings else 'unknown',
            fromEpoch=since,observedThrough=through if cutoffs and through>since and not uncovered else None,
            requestedThrough=now,unobservedTailSeconds=lag if cutoffs and not uncovered else None,
            stale=bool(cutoffs and not fresh),scope='verified viewer-authored merges plus individually verified tracked PRs')


def _gh_pr(repo, pr):
    try:
        p = subprocess.run(["gh", "pr", "view", str(pr), "-R", repo, "--json", "createdAt,mergedAt"],
                           capture_output=True, text=True, timeout=20)
        return json.loads(p.stdout) if p.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}


# KPIS.md Build on giants, reuse rows: every standard or deep PR names, per component, the model-native feature,
# official SDK or library that covers it (references/code-best-practices.md § Reuse table), and review findings of
# hand-rolled logic over a listed upstream stay rare. The one parser is hooks/mainstream-first-guard.py.
REUSE_SLO = {"missingTable": 0, "findingsPerPr": 0.1}
ANY_TIER = re.compile(r"(?im)\btier\b\W{0,3}(?:hotfix|light|standard|deep)\b|\b(?:hotfix|light|standard|deep)\W{0,3}tier\b")
EXEMPT_TIER = re.compile(r"(?im)^\W*tier\W*:?\W*(?:light|hotfix)\b")


def _reuse_guard():
    spec = importlib.util.spec_from_file_location("mainstream_first_guard", CODE / "hooks/mainstream-first-guard.py")
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    return guard


def _gh_authored_prs(repo, since_date):
    """The viewer's PRs in one repo created on or after since_date, with bodies; None when the read failed."""
    try:
        p = subprocess.run(["gh", "pr", "list", "-R", repo, "--author", "@me", "--state", "all", "--limit", "300",
                            "--search", f"created:>={since_date}", "--json", "url,body,createdAt,isDraft"],
                           capture_output=True, text=True, timeout=90)
        return json.loads(p.stdout) if p.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def reuse_repos(state=STATE):
    import obligations
    return sorted({d["repo"] for d in obligations.product_inventories(state)})


def reuse_findings_path(state=STATE):
    return Path(os.environ.get("AGENT_REUSE_FINDINGS") or state / "reuse-findings.jsonl")


def record_reuse_finding(pr, component, upstream, source, state=STATE, now=None):
    """One review finding: hand-rolled logic where the named upstream covers it (sk:ship-review records each)."""
    if not re.fullmatch(r"https://github\.com/[^/\s]+/[^/\s]+/pull/\d+", pr or "") or not str(source).startswith("https://"):
        raise ValueError("needs --pr <GitHub PR URL> and an https --source owner doc")
    if not (component or "").strip() or not (upstream or "").strip():
        raise ValueError("needs --component and --upstream")
    row = dict(at=now or time.time(), pr=pr, component=component.strip()[:120], upstream=upstream.strip()[:120],
               source=source)
    path = reuse_findings_path(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    return row


def reuse(days=7, state=STATE, now=None, repos=None, list_prs=_gh_authored_prs):
    """Reuse-table coverage of the viewer's standard and deep PRs and custom-over-upstream findings per PR."""
    now = now or time.time()
    since = now - days * DAY
    guard = _reuse_guard()
    repos = reuse_repos(state) if repos is None else repos
    prs, unread = [], []
    for repo in repos:
        rows = list_prs(repo, time.strftime("%Y-%m-%d", time.gmtime(since)))
        if rows is None:
            unread.append(repo)
            continue
        prs += [r for r in rows if not r.get("isDraft") and not EXEMPT_TIER.search(r.get("body") or "")]
    missing = [r["url"] for r in prs if guard.reuse_rows(r.get("body") or "") is None]
    invalid = [r["url"] for r in prs if r["url"] not in missing and guard.reuse_errors(r.get("body") or "")]
    untiered = [url for url in missing if not ANY_TIER.search(next(r.get("body") or "" for r in prs if r["url"] == url))]
    findings = [f for f in _jsonl(reuse_findings_path(state)) if isinstance(f.get("at"), (int, float)) and f["at"] >= since]
    out = dict(windowDays=days, repos=len(repos), unreadRepos=unread, prs=len(prs), validTable=len(prs) - len(missing) - len(invalid),
               missingTable=len(missing), invalidTable=len(invalid), missingUrls=missing, invalidUrls=invalid,
               missingWithoutTier=len(untiered), withoutTierUrls=untiered,  # merged past the gate, which asks for a tier
               findings=len(findings), findingsByPr={u: sum(f["pr"] == u for f in findings) for u in sorted({f["pr"] for f in findings})},
               findingsPerPr=round(len(findings) / len(prs), 3) if prs else None)
    out["validTableRatio"] = round(out["validTable"] / len(prs), 3) if prs else None
    out["slo"] = dict(REUSE_SLO, met=None if unread or not prs else
                      (out["missingTable"] + out["invalidTable"] == 0 and out["findingsPerPr"] <= REUSE_SLO["findingsPerPr"]))
    return out


def record_reuse(result, now=None):
    """Counts only, for the acceptance observation (orchestrator-log.jsonl, t=reuse-kpi)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import orchestrator_log
    row = dict(t="reuse-kpi", at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now or time.time())),
               prs=result["prs"], missing_table=result["missingTable"], invalid_table=result["invalidTable"],
               without_tier=result["missingWithoutTier"], unread_repos=len(result["unreadRepos"]), findings=result["findings"],
               gap=result["missingTable"] + result["invalidTable"] + len(result["unreadRepos"]))
    orchestrator_log._append([row], orchestrator_log.log_path())
    return row


# ---- Model and effort per role (contracts/model_policy.json) -------------------------------------------------------
# What a worker's supervisor says when the work was wrong or incomplete, in the `<hc from=...>` messages it receives.
# Read from 941 real supervisor messages (2026-12-22): a bare "regression" or "redo" is usually a new instruction.
HC_MESSAGE = re.compile(r'<hc from="[^"]*">(.*?)</hc>', re.S)
DEFECT = re.compile(r"\bgate:? (is )?fail(ed|s)?\b|\bnot ready\b|\bci (is |went )?(red|failing|failed)\b|\bci failures?\b"
                    r"|\bstill (missing|broken|fails?|failing|red|wrong|unfixed)\b|\b(is|was|are|were) (wrong|incorrect|broken)\b"
                    r"|\byou broke\b|\bdoes(n'?t| not) work\b", re.I)
INCOMPLETE = re.compile(r"\byou (missed|forgot|skipped|did(n'?t| not))\b|\bstill (has|have) open (work|items?)\b"
                        r"|\b(is|was|are) (incomplete|not (done|finished|met))\b", re.I)
BLOCKED_END = re.compile(r"\bNOT READY\b|\bBLOCKED\b|\bnot met\b|\bcould not (finish|complete)\b")
REPAIR_NAME = re.compile(r"\b(fix(es)?|rework|redo|repair|remerge)\b")
RESUME_NAME = re.compile(r"\b(resume|continue|catchup|takeover)\b")
PR_REF = re.compile(r"(?:#|/pull/)(\d{3,5})\b")
MIN_REVERT, MIN_SAMPLE, MARGIN, ALPHA = 10, 20, 0.10, 0.05  # runs per side; share of runs; one-sided p
MODEL_WINDOW_DAYS, STEP_COOLDOWN_DAYS = 28, 90
MATURE_HOURS = 48  # a run's repair or resume launch needs time to appear; counting it sooner flatters a new setting
TARGET, STEP_UP = 0.05, 0.10  # KPIS.md rework SLO; above STEP_UP the role gets more, not less


def _agent_setup():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import agent_setup
    return agent_setup


START_PAGE = "worker-pages/start/CLAUDE.md"
REFUSED = re.compile(r"\w+:\S+ hook error: |Permission for this action (?:was|has been) denied")


def _refusals(content):
    """Tool calls of one message that a guard or a permission check stopped."""
    return sum(bool(REFUSED.match(_text(b.get("content")) or "")) for b in content if isinstance(b, dict)
               and b.get("type") == "tool_result" and b.get("is_error")) if isinstance(content, list) else 0


def _typed_correction(event, text):
    """1 when the owner typed a correction straight into the worker; a lead's arrives as a message and counts as a defect."""
    from typed_messages import typed_origin
    return int(event.get("type") == "user" and bool(typed_origin(event)) and "<hc from=" not in text
               and bool(DEFECT.search(text) or INCOMPLETE.search(text)))


def _open(path):
    """A transcript, or the packed copy bin/state_retention.py pack_evidence keeps of one from another machine."""
    return (gzip.open if path.suffix == ".gz" else open)(path, "rt", encoding="utf-8", errors="replace")


def _plain_size(path, info):
    """Its size unpacked (a gzip file ends with it), so packing a transcript never makes it look new."""
    if path.suffix != ".gz":
        return info.st_size
    with open(path, "rb") as packed:
        packed.seek(-4, os.SEEK_END)
        return int.from_bytes(packed.read(4), "little")


def worker_run(path):
    """One worker transcript as counts: its first message, model and effort by turn, supervisor defects, tokens."""
    setup, turns, seen = _agent_setup(), {}, set()
    out = {"startText": None, "startTokens": None, "firstReplyS": None, "refusals": 0, "typed": 0, "brief": None, "turns": 0, "outTokens": 0, "units": 0.0, "defects": 0, "misses": 0, "start": None, "end": None}
    last_text, briefed = "", None
    with _open(path) as lines:
        for line in lines:
            if ('"type":"assistant"' not in line and '"type":"user"' not in line and '"queued_command"' not in line
                    and '"type":"instructions"' not in line):
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if (e.get("attachment") or {}).get("type") == "instructions":  # Claude Code's own list of the rule files it loaded
                loaded = " ".join(str(f.get("path")) for f in e["attachment"].get("files") or [])
                out["startText"] = out["startText"] or ("short" if START_PAGE in loaded else "full" if "/rules/spend-approval.md" in loaded else None)
                continue
            message = e.get("message") or {}
            stamp = _parse_ts(e["timestamp"]) if e.get("timestamp") else None
            out["start"], out["end"] = out["start"] or stamp, stamp or out["end"]
            if e.get("type") == "assistant":
                said = [b["text"] for b in message.get("content") or [] if isinstance(b, dict) and b.get("type") == "text"]
                last_text = " ".join(said) or last_text
                if message.get("id") in seen or str(message.get("model")).startswith("<"):
                    continue
                seen.add(message.get("id"))
                key = (message.get("model"), e.get("effort"))
                turns[key] = turns.get(key, 0) + 1
                u = message.get("usage") or {}
                if out["startTokens"] is None:
                    out["startTokens"] = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
                    out["firstReplyS"] = round(stamp - briefed, 1) if stamp and briefed else None
                out["outTokens"] += u.get("output_tokens") or 0
                # Published price ratios inside one model (cache write 1.25x, cache read 0.1x, output 5x input):
                # a size measure for runs on the same tier, never compared across tiers.
                out["units"] += ((u.get("input_tokens") or 0) + 1.25 * (u.get("cache_creation_input_tokens") or 0)
                                 + 0.1 * (u.get("cache_read_input_tokens") or 0) + 5 * (u.get("output_tokens") or 0))
                continue
            attachment = e.get("attachment") or {}
            text = _text(attachment.get("prompt") if attachment else message.get("content")) or ""
            if out["brief"] is None:
                out["brief"], briefed = text.strip() or None, stamp
                continue
            out["refusals"] += _refusals(message.get("content"))
            out["typed"] += _typed_correction(e, text)
            for said in HC_MESSAGE.findall(text):
                out["defects"] += bool(DEFECT.search(said))
                out["misses"] += bool(INCOMPLETE.search(said))
    if not turns:
        return None
    (model, effort), _ = max(turns.items(), key=lambda kv: kv[1])
    out.update(turns=sum(turns.values()), model=model, tier=setup.tier_of(model), effort=effort,
               mixed=len(turns) > 1, blockedEnd=bool(BLOCKED_END.search(last_text)), units=round(out["units"]))
    return out


def _first_message(path):
    """The first user text, without reading the rest of the transcript."""
    try:
        with _open(path) as lines:
            for n, line in enumerate(lines):
                if n > 80:
                    return ""
                if '"type":"user"' in line:
                    return (_text((json.loads(line).get("message") or {}).get("content")) or "").strip()
    except (OSError, EOFError, ValueError):
        pass
    return ""


def _digest(text):
    import hashlib
    return hashlib.sha256((text or "").strip().encode()).hexdigest()


def model_runs(state=STATE, projects=PROJECTS, now=None, days=MODEL_WINDOW_DAYS):
    """Every launched Claude worker joined to its transcript, here or pulled from a remote machine, one row each.

    Rows are kept in state/model-runs.jsonl, so a run outlives its receipt and transcript, and a transcript that
    did not grow is not parsed again. No brief text is stored.
    """
    now, setup = now or time.time(), _agent_setup()
    policy, since = setup.model_policy(), now - days * DAY
    store = state / "model-runs.jsonl"
    rows = {r["id"]: r for r in _jsonl(store) if r.get("id")}
    receipts, launches = {}, []
    for path in sorted((state / "worker-launches").glob("*.json")):
        try:
            r = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if r.get("provider") != "anthropic" or not r.get("brief") or (r.get("created_ms") or 0) / 1000 < since:
            continue
        name = r.get("name") or ""
        task = r["brief"].partition("<!-- connector-catalog -->")[0]
        pr = PR_REF.search(name + " " + task) or re.search(r"(?<!\d)(\d{4})(?!\d)", name)
        role = r.get("role") or setup.infer_role(name, task, policy)
        launch = dict(id=r.get("launch_id") or f"{r.get('address')}@{r['created_ms']}", name=name, role=role,
                      at=r["created_ms"] / 1000, intended=r.get("setting"), pr=pr and pr[1],
                      # Difficulty proxies fixed before the run starts, so the model cannot influence them.
                      stratum=r.get("task_tier") or ("long brief" if len(task) >= 2500 else "short brief"),
                      machine=r.get("on") or "here")
        launches.append(launch)
        receipts[_digest(r["brief"])] = launch
    files = list(Path(projects).glob("*/*.jsonl")) + list((state / "remote-evidence").glob("*/claude/projects/*/*.jsonl*"))
    for path in files:
        try:
            info = path.stat()
            size = _plain_size(path, info)
        except OSError:
            continue
        if info.st_mtime < since:
            continue
        launch = receipts.get(_digest(_first_message(path)))
        known = rows.get(launch["id"]) or {} if launch else {}
        if not launch or known.get("bytes") == size and "startTokens" in known:
            continue
        run = worker_run(path)
        if run:
            run.pop("brief")
            rows[launch["id"]] = {**launch, **run, "bytes": size}
    for row in rows.values():  # a later launch on the same PR says how this one ended
        later = [x["name"] for x in launches if row.get("pr") and x["pr"] == row["pr"] and x["id"] != row["id"]
                 and 0 < x["at"] - row["at"] < 7 * DAY]
        row["repaired"] = row.get("repaired") or any(REPAIR_NAME.search(n) for n in later)
        row["resumed"] = row.get("resumed") or any(RESUME_NAME.search(n) for n in later)
    store.parent.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import atomic_file
    atomic_file.write_text(store, "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows.values()))
    return [r for r in rows.values() if r["at"] >= since and r.get("tier") and r.get("effort")], len(launches)


def run_outcome(row):
    """(rework, incomplete): the quality and ask-coverage outcome of one run, both proxies read from records."""
    return (bool(row["defects"] or row["repaired"]), bool(row["misses"] or row["resumed"] or row["blockedEnd"]))


def fisher_worse(bad_new, n_new, bad_old, n_old):
    """One-sided Fisher exact p: the chance of at least bad_new bad runs when both settings are equally good."""
    from math import comb
    bad, total = bad_new + bad_old, n_new + n_old
    return sum(comb(bad, k) * comb(total - bad, n_new - k) for k in range(bad_new, min(bad, n_new) + 1)
               if n_new - k <= total - bad) / comb(total, n_new)


def _stats(rows):
    outcomes = [run_outcome(r) for r in rows]
    if not rows:
        return {"runs": 0}
    med = lambda values: round(statistics.median(values), 1)  # noqa: E731
    return {"runs": len(rows), "reworkRate": round(sum(o[0] for o in outcomes) / len(rows), 3),
            "incompleteRate": round(sum(o[1] for o in outcomes) / len(rows), 3), "turnsMedian": med([r["turns"] for r in rows]),
            "minutesMedian": med([((r["end"] or 0) - (r["start"] or 0)) / 60 for r in rows]),
            "outTokensMedian": med([r["outTokens"] for r in rows]), "unitsMedian": med([r["units"] for r in rows])}


def _next_step(role, entry, history, now, up):
    """(step, exhausted): the neighbouring setting inside the role's allowed tiers and effort floor. exhausted says
    there is none at all; a step reverted within STEP_COOLDOWN_DAYS is withheld without being exhausted."""
    setup = _agent_setup()
    levels, order = list(setup.EFFORTS), ["small", "mid", "top"]
    at = levels.index(entry["effort"]) + (1 if up else -1)
    step = None
    if at < len(levels) and (up or at >= levels.index(entry["floor"])):
        step = {"tier": entry["tier"], "effort": levels[at]}
    elif entry["tier"] in order:
        tier_at = order.index(entry["tier"]) + (1 if up else -1)
        if 0 <= tier_at < len(order) and order[tier_at] in entry["allowed"]:
            step = {"tier": order[tier_at], "effort": "high"}
    recent = [h for h in history if h["role"] == role and h["kind"] == "revert"
              and now - (_parse_ts(h["at"] + "T00:00:00Z") or 0) < STEP_COOLDOWN_DAYS * DAY]
    return (None if any(h["from"] == step for h in recent) else step), step is None


def model_verdicts(rows, policy, now=None):
    """One verdict per role: revert | step-down | step-up | decide | keep | insufficient, compared inside one stratum.

    A worse setting goes back to the one before it when the role allows that tier; else it steps up inside the
    allowed tiers. decide: worse or above STEP_UP with nothing stronger allowed, so the tier rule itself is in question.
    """
    now, out = now or time.time(), {}
    levels = list(_agent_setup().EFFORTS)
    for role, entry in policy["roles"].items():
        current = {"tier": entry["tier"], "effort": entry["effort"]}
        mine = [r for r in rows if r["role"] == role and now - (r["end"] or r["at"]) >= MATURE_HOURS * 3600]
        on = lambda setting, group: [r for r in group if {"tier": r["tier"], "effort": r["effort"]} == setting]  # noqa: E731
        changes = [h for h in policy["history"] if h["role"] == role]
        previous = changes[-1]["from"] if changes and changes[-1]["to"] == current and changes[-1]["kind"] != "revert" else None
        now_rows = on(current, mine)
        verdict = {"setting": current, "now": _stats(now_rows), "previous": previous,
                   "before": _stats(on(previous, mine)) if previous else None, "strata": {}, "action": "insufficient"}
        worse = []
        for stratum in sorted({r["stratum"] for r in mine}) if previous else []:
            new, old = (on(x, [r for r in mine if r["stratum"] == stratum]) for x in (current, previous))
            verdict["strata"][stratum] = {"now": _stats(new), "before": _stats(old)}
            if min(len(new), len(old)) < MIN_REVERT:
                continue
            for i, metric in enumerate(("rework", "incomplete")):
                a, b = (sum(run_outcome(r)[i] for r in group) for group in (new, old))
                p, gap = fisher_worse(a, len(new), b, len(old)), a / len(new) - b / len(old)
                if p <= ALPHA or (min(len(new), len(old)) >= MIN_SAMPLE and gap >= MARGIN):
                    worse.append(f"{stratum}: {metric} {a}/{len(new)} against {b}/{len(old)} before (p={p:.3f})")
        if worse and previous["tier"] not in entry["allowed"]:
            step, exhausted = _next_step(role, entry, policy["history"], now, True)
            verdict.update(action="step-up" if step else "decide" if exhausted else "keep", evidence="; ".join(worse))
            if step:
                verdict["to"] = step
        elif worse:
            back = dict(previous, effort=levels[max(levels.index(previous["effort"]), levels.index(entry["floor"]))])
            verdict.update(action="revert", to=back, evidence="; ".join(worse))
        elif len(now_rows) >= MIN_SAMPLE:
            rates = (verdict["now"]["reworkRate"], verdict["now"]["incompleteRate"])
            evidence = f"rework {rates[0]}, incomplete {rates[1]} over {len(now_rows)} runs"
            up, down = max(rates) > STEP_UP, max(rates) <= TARGET
            step, exhausted = _next_step(role, entry, policy["history"], now, up) if up or down else (None, False)
            action = ("step-up" if up else "step-down") if step else "decide" if up and exhausted else "keep"
            verdict.update(action=action, evidence=evidence)
            if step:
                verdict["to"] = step
        out[role] = verdict
    return out


def start_texts(rows):
    """Workers that started with every rule against those that started with the short page, side by side. Medians per start;
    corrections, missed asks and refusals per 100 runs. A run without a list of loaded files is counted as unknown."""
    med = lambda group, key: round(statistics.median(v), 1) if (v := [r[key] for r in group if r.get(key) is not None]) else None  # noqa: E731
    rate = lambda group, total: round(100 * total / len(group), 1) if group else None  # noqa: E731
    out = {}
    for name in ("full", "short", "unknown"):
        group = [r for r in rows if (r.get("startText") or "unknown") == name and "refusals" in r]
        out[name] = {"runs": len(group), "startTokensMedian": med(group, "startTokens"), "firstReplySMedian": med(group, "firstReplyS"),
                     "minutesMedian": round(statistics.median(((r["end"] or 0) - (r["start"] or 0)) / 60 for r in group), 1) if group else None,
                     "correctionsPer100": rate(group, sum(r["defects"] + r["typed"] for r in group)),
                     "missedAskRunsPer100": rate(group, sum(run_outcome(r)[1] for r in group)),
                     "refusalsPer100": rate(group, sum(r["refusals"] for r in group))}
    return out


def models(state=STATE, projects=PROJECTS, now=None, days=MODEL_WINDOW_DAYS):
    """Role -> verdict, the settings runs really used, and what the comparison cannot separate."""
    now, policy = now or time.time(), _agent_setup().model_policy()
    rows, launches = model_runs(state, projects, now, days)
    intended = [r for r in rows if r.get("intended")]
    drift = [r["id"] for r in intended if (r["tier"], r["effort"]) != (r["intended"]["tier"], r["intended"]["effort"])]
    used = {}
    for r in rows:
        used.setdefault(r["role"], {}).setdefault(f"{r['tier']}/{r['effort']}", []).append(r)
    return {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "windowDays": days, "launches": launches,
            "runsJoined": len(rows), "settingDrift": len(drift), "settingDriftIds": drift[:10],
            "verdicts": model_verdicts(rows, policy, now),
            "startText": start_texts(rows),
            "bySetting": {role: {k: _stats(v) for k, v in sorted(group.items())} for role, group in sorted(used.items())},
            "limits": f"Runs count once {MATURE_HOURS} h old. Observational: runs are compared inside one role and one stratum (change tier, else brief length). "
                      "Harder work given to one setting, a model release or a config change in the window is not separated."}


def record_models(result):
    """Counts only (orchestrator-log.jsonl, t=model-kpi), for the acceptance observation."""
    olog = _orchestrator_log()
    row = dict(t="model-kpi", at=result["at"], runs=result["runsJoined"], launches=result["launches"],
               drift=result["settingDrift"], actions={k: v["action"] for k, v in result["verdicts"].items()})
    olog._append([row], olog.log_path())
    return row


def apply_models(result, path):
    """Write each revert or step into a policy file with its before, after and evidence. Returns the changes."""
    path = Path(path)
    text = path.read_text()
    policy, changes = json.loads(text), []
    for role, v in result["verdicts"].items():
        if v["action"] not in ("revert", "step-up", "step-down"):
            continue
        changes.append({"at": result["at"][:10], "role": role, "from": v["setting"], "to": v["to"], "kind": v["action"],
                        "evidence": v["evidence"]})
        row = dict(policy["roles"][role], **v["to"])
        text = re.sub(rf'(?m)^  "{role}": \{{.*?\}}(,?)$', lambda m: f'  "{role}": {json.dumps(row)}{m[1]}', text)
    if changes:
        tail = ",\n".join("  " + json.dumps(c) for c in changes)
        text = re.sub(r"\n \]\n\}\s*$", lambda _: ",\n" + tail + "\n ]\n}\n", text)
        json.loads(text)
        path.write_text(text)
    return changes


def merge_orders(rows, since, now, roots=None):
    """Simon's merge orders (KPIS.md § Units): minutes to the merge, orders he had to repeat, and ordered PRs that had no
    live worker: caught and restarted in the window, and the ones without one now. {"error"} when a record is unreadable."""
    try:
        import decision_ledger
        import lost_machine
        if roots is None:
            import obligations
            roots = {Path(p).resolve().parent.parent for p in obligations.registered()}
        states = [decision_ledger.replay(r) for r in sorted({decision_ledger.root_of(r) for r in roots})]
        caught = [r for r in rows if r.get("t") == "ordered-unowned"]
        return dict(decision_ledger.order_metrics(states, since), unownedNow=lost_machine.unowned_now(now),
                    unownedCaught=len(caught), unownedMinutesMax=max((r.get("minutes") or 0 for r in caught), default=0))
    except Exception as why:  # noqa: BLE001 - one unreadable record never hides the other units
        return {"error": type(why).__name__}


# The log rows `units` counts; the queue's own journal, most of the file, holds none of them.
UNIT_KINDS = ("snap", "wait", "move", "moved", "belt", "cap", "live", "ordered-unowned", "orchestrator-day", "observation-unavailable",
              "observation-start", "observation-stop", "observation-sample", "observation-alert")


def units(days=7, with_gh=False, state=STATE, now=None, gh_pr=_gh_pr):
    """One view over every unit's own record, judged together (KPIS.md § Units): the finish-line verdicts and
    post-deploy follow-ups, placement and rebalancing, heavy-step admission, split or whole. With --with-gh it
    adds the whole-system SLI, PR opened to merged for finish-line merges, and the finish-line wrong count."""
    now = now or time.time()
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - days * DAY))
    out = {"windowDays": days}
    verdicts = [r for r in _jsonl(state / "finish-line-verdicts.jsonl") if r.get("at", "") >= since]
    fl = {"verdicts": len(verdicts), "merge": 0, "close": 0, "flag": 0,
          "followUps": sum(1 for r in verdicts if str(r.get("reason", "")).lower().startswith("follow-up"))}
    for r in verdicts:
        key = str(r.get("verdict", "")).lower()
        if key in fl:
            fl[key] += 1
    if with_gh:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import finish_line_ledger
        fl["wrong"] = sum(1 for r in verdicts
                          if finish_line_ledger.classify(r, finish_line_ledger.gh_facts(r["repo"], r["pr"]))[1] is False)
        hours = []
        for r in verdicts:
            if r.get("verdict") != "MERGE":
                continue
            pr = gh_pr(r["repo"], r["pr"])
            if pr.get("createdAt") and pr.get("mergedAt"):
                hours.append((_parse_ts(pr["mergedAt"]) - _parse_ts(pr["createdAt"])) / 3600)
        out["wholeSystem"] = {"prOpenToMergedHoursMedian": round(statistics.median(hours), 1) if hours else None,
                              "merges": len(hours)}
    out["finishLine"] = fl
    rows, observation_events = [], []
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import orchestrator_log
    for r in orchestrator_log._rows(str(state/'orchestrator-log.jsonl'), kinds=UNIT_KINDS):
        recent = r['at'] >= since
        if recent:
            rows.append(r)
        if (r['t'].startswith('observation-') and
                (recent or r['t'] in ('observation-start','observation-stop'))):
            observation_events.append(r)
    per = {}
    for r in rows:
        m = per.setdefault(r.get("machine", "?"), {"working": 0, "idle": 0, "waits": 0})
        if r.get("t") == "snap" and r.get("status") in ("working", "idle"):
            m[r["status"]] += 1
        elif r.get("t") == "wait":
            m["waits"] += 1
    idle = [name for name, m in per.items() if m["idle"] > m["working"]]
    waiting = [name for name, m in per.items() if m["waits"]]
    done = {r["space"]: r for r in rows if r.get("t") == "moved"}
    moves = [r for r in rows if r.get("t") == "move" and r.get("space") in done]
    out["placement"] = {"idleWhileAnotherWaited": len([n for n in idle if any(w != n for w in waiting)]),
                        "movesFinished": len(moves),
                        "movesThatLostTime": sum(1 for r in moves
                                                 if r["handoff_s"] + done[r["space"]]["actual_s"] >= r["stay_s"])}
    out["reviewBelt"] = orchestrator_log.belt_metrics(rows)
    out["loadBalancing"] = orchestrator_log.lb_metrics(rows)
    out["mergeOrders"] = merge_orders(rows, now - days * DAY, now)
    out["orchestratorDays"] = [{k: v for k, v in r.items() if k != "t"} for r in rows if r.get("t") == "orchestrator-day"]
    tele = [r for r in _jsonl(state / "local-capacity" / "telemetry.jsonl")
            if r.get("event") == "deferred" and r.get("time", 0) >= now - days * DAY]
    out["admission"] = {"deferred": len(tele),
                        "waitHours": round(sum(r.get("wait_seconds", 0) or 0 for r in tele) / 3600, 1),
                        "handOffs": sum(1 for r in _jsonl(state / "local-capacity" / "telemetry.jsonl")
                                        if str(r.get("event", "")).startswith("handoff") and r.get("time", 0) >= now - days * DAY)}
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import obligations
    out["obligations"] = obligations.stats([Path(p).read_text(encoding="utf-8") for p in obligations.registered()],
                                           obligations.events())
    import outcome_verification
    asks=[]
    ledgers={Path(p) for p in obligations.registered()}
    ledgers.update(state.glob('remote-evidence/*/agents/.intent-ledger/*.md'))
    for path in sorted(ledgers):
        text=path.read_text(encoding='utf-8')
        asks.extend(obligations.ask_verdicts([a for a in obligations.ledger_asks(text) if a[0]>=now-days*DAY],text,now))
    records=outcome_verification.with_failures(outcome_verification.read())
    for proof in state.glob('remote-evidence/*/agents/state/outcomes.json'):
        try:
            for key,row in json.loads(proof.read_text()).items():
                old=records.get(key,{})
                freshness=lambda r:max([r.get('registered_at',0)]+[h.get('at',0) for h in r.get('history',[])])
                if freshness(row)>freshness(old):records[key]=row
        except (OSError,ValueError):
            continue
    out['outcomes']=outcome_verification.metrics(asks,records)
    window_start = now-days*DAY
    root = state.parent
    history = config_landing_history(root,window_start)
    config = outcome_verification.config_observations(history, records, window_start, now)
    products, features, inventory = product_inputs(state, window_start, now, ledgers)
    guard_spec = importlib.util.spec_from_file_location('mainstream_first_guard', CODE/'hooks/mainstream-first-guard.py')
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    config_features = guard.config_feature_units(root,config,now) if config else []
    # A window may begin before the reporting period. Keep its start for quiet/missed slots.
    cadence = part_observations(observation_events, window_start, now, [*config,*products])
    product_checks = observation_coverage(products,inventory['observedThrough'] if inventory['status']=='complete' else now)
    product_features = adoption_coverage(features)
    if inventory['status']!='complete':
        product_checks['knownLandingsOnTimeRatio'] = product_checks['onTimeRatio']
        product_checks['onTimeRatio'] = None
        product_features['knownFeaturesRecordedRatio'] = product_features['recordedRatio']
        product_features['recordedRatio'] = None
    out['observability'] = dict(config=observation_coverage(config,now),products=product_checks,
                                productInventory=inventory,**cadence)
    out['buildOnGiants'] = dict(config=adoption_coverage(config_features),products=product_features,
                                productInventory=inventory)
    if with_gh:
        out['buildOnGiants']['reuse'] = reuse(days, state, now)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("session")
    s.add_argument("target")
    s.add_argument("--record", action="store_true")
    t = sub.add_parser("trend")
    t.add_argument("--days", type=int, default=14)
    u = sub.add_parser("units", help="every unit's own SLIs in one view, plus the whole-system SLI with --with-gh")
    u.add_argument("--days", type=int, default=7)
    u.add_argument("--with-gh", action="store_true")
    r = sub.add_parser("reuse", help="Reuse-table coverage of your PRs and custom-over-upstream findings per PR (gh)")
    r.add_argument("--days", type=int, default=7)
    r.add_argument("--record", action="store_true")
    f = sub.add_parser("reuse-finding", help="record one review finding: hand-rolled logic a listed upstream covers")
    f.add_argument("--pr", required=True)
    f.add_argument("--component", required=True)
    f.add_argument("--upstream", required=True)
    f.add_argument("--source", required=True)
    m = sub.add_parser("models", help="model and effort per worker role against its KPI outcomes, with one verdict per role")
    m.add_argument("--days", type=int, default=MODEL_WINDOW_DAYS)
    m.add_argument("--record", action="store_true")
    m.add_argument("--apply", metavar="POLICY", help="write each revert or step into this contracts/model_policy.json")
    d = sub.add_parser("day", help="ten numbers per long chat for one day, the Orchestrator first")
    d.add_argument("mode", nargs="?", choices=("show", "line"), default="show")
    d.add_argument("--date", help="local day, YYYY-MM-DD; default yesterday")
    d.add_argument("--record", action="store_true")
    d.add_argument("--orchestrator", action="append", default=[], help="a chat id that held that role")
    one = sub.add_parser("read-one")  # trend's own helper: one transcript's part, as JSON
    one.add_argument("what", choices=("requests", "routing"))
    one.add_argument("path")
    one.add_argument("start", type=int)
    od = sub.add_parser("orchestrator-day", help="the Orchestrator's day: production reads, worker messages, rows of "
                        "another area, lines before an answer")
    od.add_argument("--day")
    od.add_argument("--transcript")
    od.add_argument("--record", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "orchestrator-day":
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        if a.transcript:
            wanted = a.day or time.strftime("%Y-%m-%d", time.localtime(time.time() - DAY))  # not `day`: that name is the command below
            print(json.dumps(orchestrator_day(a.transcript, wanted), indent=1))
        else:
            print(json.dumps(orchestrator_days(a.day, record=a.record), indent=1))
        return 0
    if a.cmd == "read-one":
        print(json.dumps(_one(Path(a.path), a.what, a.start)))
        return 0
    if a.cmd == "day":
        if a.mode == "line":
            print(day_line())
            return 0
        got = day(a.date, a.record, a.orchestrator)
        for row in got["rows"]:
            who = "Orchestrator" if row["orchestrator"] else "chat"
            print(f"{got['day']} {who} {row['chat'][:8]}: {ten_text(row)}")
            print("  beside: " + json.dumps(row["beside"]))
        for number, v in sorted((got["rows"][0]["ten"] if got["rows"] else {}).items(), key=lambda kv: int(kv[0])):
            if v.get("unread") or v.get("none"):
                print(f"  {number} {TEN[int(number) - 1]}: {v.get('unread') or v.get('none')}")
        print(f"{len(got['rows'])} long chat(s); {got['cpuSeconds']} s of processor time")
        return 0
    if a.cmd == "models":
        result = models(days=a.days)
        if a.record:
            record_models(result)
        if a.apply:
            result["applied"] = apply_models(result, a.apply)
        print(json.dumps(result, indent=1))
        return 0
    if a.cmd == "session":
        path = transcript_for(a.target)
        reqs = session_metrics(path) if path else None
        if reqs is None:
            print(f"kpi: no readable transcript for {a.target}", file=sys.stderr)
            return 1
        summary = with_slos(add_skill_routing(
            {"session": Path(path).stem, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **summarize(reqs)},
            skill_routing(path)))
        summary["loadBalancing"] = session_load_balancing(path)
        print(json.dumps(summary, indent=1))
        if a.record:
            HISTORY.parent.mkdir(parents=True, exist_ok=True)
            others = [row for row in _jsonl(HISTORY) if row.get("session") != summary["session"]]  # one row per session
            part = HISTORY.with_suffix(f".{os.getpid()}")
            part.write_text("".join(json.dumps(row) + "\n" for row in [*others, summary]), encoding="utf-8")
            part.replace(HISTORY)
        return 0
    if a.cmd == "reuse":
        result = reuse(a.days)
        if a.record:
            record_reuse(result)
        print(json.dumps(result, indent=1))
        return 0
    if a.cmd == "reuse-finding":
        try:
            print(json.dumps(record_reuse_finding(a.pr, a.component, a.upstream, a.source)))
        except ValueError as exc:
            print(f"kpi: {exc}", file=sys.stderr)
            return 2
        return 0
    if a.cmd == "units":
        print(json.dumps(units(a.days, a.with_gh), indent=1))
        return 0
    print(json.dumps(trend(a.days), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
