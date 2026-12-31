#!/usr/bin/env python3
"""human_record.py: one shared record of the mode words Simon types, read by every session, host and machine.

WHY (2026-12-11): Simon typed merge orders and "implement" in the Claude orchestrator, but the Codex orchestrator
held its draft mode until he typed "implement" again in ITS terminal, and every reply asked him to "type implement".
Simon: "if I tell you to do something in any orchestrator or anywhere, actually, then you should do that."
Draft mode lived in each session's own context, so an exit reached only the session it was typed in.

WHAT: bin/draft_mode.py `hook` (run by hooks/task-intake.sh on UserPromptSubmit, on Claude and on Codex through
bin/agent_runtime.py) appends one line here for each of Simon's own typed mode words: `exit` (done, implement,
ship it, implementation mode, leaving), `merge` (an explicit typed merge order, with its PR numbers) and `draft`
(his typed design feedback that entered draft mode in that session). Every session's draft check reads it:
an exit or merge typed in session A releases draft mode in session B on its next prompt (relays included) and
in bin/obligations.py's heartbeat.

TRUST (an agent cannot forge an exit): this file has no write command; only the hook path writes, and only text
that survives decision_ledger.typed_only (an <hc> relay or a worker report writes nothing). Each line is signed with
the relay key (state/decision-relay.key, mode 600, the same on each registered machine), and a reader accepts a
local line only when its quote is re-found in a message Simon typed in that line's own session transcript (a
Claude transcript through bin/typed_messages.py typed_messages, a Codex rollout's user message that is not a
relay). A line with a bad signature, or whose words are not typed in its transcript, is ignored. Lines from another
machine arrive only through `receive`, which checks the signature. As with decision_ledger, an agent that reads the
key and edits a transcript could still forge one: this blocks a mistake, a relay and a copied line, not an attacker.

BACKFILL: `backfill [--hours H] [TRANSCRIPT ...]` writes lines for mode words Simon typed before a session's hook
could record them (2026-12-11: his "implement" in the Codex root predated this record, so it held 0 verified exits).
It reads only the host's own native transcript (a Claude session's typed_messages, a Codex rollout's own user
messages), classifies each message with bin/draft_mode.py, and stamps the message's own time; with no path it reads
every transcript changed in the window. It cannot add words that are not typed there, since readers re-verify.

CLI: receive (signed lines on stdin) | sync (push verified lines to every registered machine) | list | backfill
Env: DECISION_LEDGER_HOME (state dir, tests), HUMAN_RECORD_NOW (ISO clock, tests).
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hmac
import hashlib
from functools import lru_cache
import json
import mmap
import pwd
import re
import os
import socket
import subprocess
import sys
import uuid
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import decision_ledger as dl  # noqa: E402

MODES = ("exit", "merge", "draft")
WINDOW_H = 24          # an exit older than this releases nothing new
MERGE_WINDOW_H = 72    # decision_ledger.CARRY_WINDOW_H: how long a merge order stays live
NAME = "human-record.jsonl"


def _path() -> Path:
    return dl._home() / NAME


def _now() -> dt.datetime:
    stamp = os.environ.get("HUMAN_RECORD_NOW")
    return dt.datetime.fromisoformat(stamp) if stamp else dt.datetime.now(dt.timezone.utc)


def _at(stamp: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None


def _signed(entry: dict) -> bool:
    return isinstance(entry, dict) and hmac.compare_digest(str(entry.get("sig", "")), dl._relay_sig(entry))


def _append(lines: list) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(NAME + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            for e in lines:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")


def log(session: str, mode: str, quote: str, transcript: str = "", host: str = "", prs=(), ts: str = "") -> dict:
    """Append one signed line. Called only from draft_mode.py's hook path and backfill, on text typed_only kept."""
    if mode not in MODES or not quote.strip():
        return {}
    e = {"t": "mode", "id": uuid.uuid4().hex[:12], "mode": mode, "session": session, "host": host,
         "machine": socket.gethostname(), "transcript": transcript, "quote": quote.strip()[:300],
         "prs": [str(p) for p in prs], "ts": ts or _now().isoformat(timespec="seconds")}
    e["sig"] = dl._relay_sig(e)
    _append([e])
    return e


def _codex_rollout(session: str) -> str:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    if not session or not home.is_dir():
        return ""
    hits = sorted(home.glob(f"*/*/*/rollout-*{session}.jsonl"))
    return str(hits[-1]) if hits else ""


def transcript_for(session: str, given: str) -> str:
    """The session's transcript: the hook payload's path, else a Codex rollout named by the session id."""
    return given if given and Path(given).is_file() else _codex_rollout(session)


def _codex_typed(path: str, stamped: bool = False) -> list:
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"user"' not in line:
                continue
            try:
                row = json.loads(line)
                p = row.get("payload") or {}
            except ValueError:
                continue
            if p.get("type") != "message" or p.get("role") != "user":
                continue
            text = "".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict))
            own = dl.typed_only(text)
            if own and not own.lstrip().startswith(("# AGENTS.md", "<environment_context", "<INSTRUCTIONS")):
                out.append((own, str(row.get("timestamp") or "")) if stamped else own)
    return out


def _is_codex(path: str) -> bool:
    with open(path, encoding="utf-8", errors="replace") as f:
        head = f.readline()
    return '"session_meta"' in head or '"response_item"' in head


def _typed_stamped(path: str, programs: bool = False) -> list:
    """[(text, ISO time)] for each message Simon typed in a native transcript, oldest first."""
    if _is_codex(path):
        return _codex_typed(path, stamped=True)
    msgs, _ = dl._typed().typed_messages(path, programs)
    return [(m[0], msgs.times[i] if i < len(msgs.times) else "") for i, m in enumerate(msgs)]


def _typed_texts(path: str) -> list:
    """Messages Simon typed in a transcript: a Codex rollout's own user messages, else Claude's typed_messages."""
    if _is_codex(path):
        return _codex_typed(path)
    msgs, _ = dl._typed().typed_messages(path)
    return [m[0] for m in msgs]


def _flat(text: str) -> str:
    return " ".join(str(text or "").lower().split())


_ARGV: dict = {}


def _launch_args(address: str) -> list:
    """The flattened launch arguments of a Herdr terminal (`hc get`), cached; [] when hc is unavailable."""
    if address not in _ARGV:
        try:
            import machine_allocator
            got = machine_allocator.run_hc(["hc", "get", address], capture_output=True, text=True, timeout=5).stdout
            _ARGV[address] = [_flat(a) for a in (json.loads(got).get("argv") or []) if len(str(a)) > 20]
        except Exception:
            _ARGV[address] = []
    return _ARGV[address]


def _all_terminals() -> list:
    try:
        import herdr
        got = json.loads(herdr.run_process(["hc", "ls", "--all"], capture_output=True, text=True, timeout=10).stdout)
        rows = got if isinstance(got, list) else got.get("terminals", [])
        return [r["address"] for r in rows if r.get("address")]
    except Exception:
        return []


@lru_cache(maxsize=8)
def _receipt_briefs(directory, changed):
    """Read launch receipts once per directory revision, without a native fleet call."""
    found = []
    for path in Path(directory).glob('*.json'):
        try:
            row = json.loads(path.read_text())
            if isinstance(row, dict) and isinstance(row.get('brief'), str):
                found.append((row.get('address'), _flat(row['brief'])))
        except (OSError, ValueError):
            continue
    return tuple(found)


def is_brief(text: str, terminal: str | None = None, *, native=True) -> bool:
    """True when the text is a launch brief another agent passed as a terminal's first prompt (hc run ... "<brief>"),
    which a host records as a user message: never Simon's words (2026-12-11: a Codex worker's brief quoting Simon
    and naming "implement" logged an exit). With no terminal, every Herdr terminal's launch arguments are checked."""
    import agent_setup
    if agent_setup.worker_role_envelope(text):
        return True  # malformed or edited role context cannot become human authority
    flat = _flat(text)
    if len(flat) < 20:
        return False
    if (terminal in (None, os.environ.get('HC_TERMINAL_ID'))
            and os.environ.get('AGENT_WORKER_LAUNCH_ID') and os.environ.get('AGENT_WORKER_BRIEF_SHA256')
            == hashlib.sha256(flat.encode()).hexdigest()):
        return True
    directory = Path.home() / '.agents/state/worker-launches'
    try:
        if any(flat == brief and (not terminal or address == terminal)
               for address, brief in _receipt_briefs(str(directory), directory.stat().st_mtime_ns)):
            return True
    except OSError:
        pass
    if not native:
        return False
    for address in ([terminal] if terminal else _all_terminals()):
        if any(flat in a or a in flat for a in _launch_args(address)):
            return True
    return False


STANDING_SCHEMA = 2
_TYPED_SOURCE = re.compile(rb'"promptSource"\s*:\s*"typed"|"type"\s*:\s*"queued_command"')
_SENSITIVE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY|\bBearer\s+\S+|"
    r"\b(?:password|passwd|secret|token|api[_ -]?key)\s*[:=]\s*\S+|"
    r"\b(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-|AKIA)[A-Za-z0-9_-]{10,}", re.I)
_MAX_EVENT = 1 << 20


def _standing_path(path, session, root):
    """Only the native Claude interactive session layout has the typed origin fields used here."""
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    project = Path(root).resolve(strict=True)
    if not isinstance(session, str) or str(uuid.UUID(session)) != session:
        raise ValueError("invalid session")
    import boundaries
    homes = {home / ".claude"}
    identity = boundaries.identity(home / ".agents" / "identity.local.json")
    for profile in boundaries.profiles(identity).values():
        value = profile["logins"].get("claude")
        if isinstance(value, str):
            candidate = home / value[2:] if value.startswith("~/") else Path(value)
            # A declaration cannot designate a fixture in a repo, tmpdir or agent state.
            if candidate.parent == home and re.fullmatch(r"\.claude-[a-zA-Z0-9_-]+",candidate.name):
                homes.add(candidate)
    expected = Path(path)
    if (expected.parent.parent not in {h / "projects" for h in homes}
            or expected.name != session + ".jsonl" or expected.resolve(strict=True) != expected
            or not expected.is_file()):
        raise ValueError("unexpected transcript path")
    return expected, project


def _repo_identity(directory, cache):
    if directory not in cache:
        git = subprocess.run(["/usr/bin/git", "-C", str(directory), "rev-parse", "--path-format=absolute",
                              "--git-common-dir"], capture_output=True, text=True, timeout=2,
                             env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
                                  "GIT_CONFIG_GLOBAL": os.devnull})
        cache[directory] = Path(git.stdout.strip()).resolve(strict=True) if git.returncode == 0 else None
    return cache[directory]


def source_tail_pending(raw):
    """A complete, explicitly nonhuman queue envelope does not invalidate a reconciled cursor."""
    for line in raw.splitlines(keepends=True):
        if not _TYPED_SOURCE.search(line):
            continue
        if not line.endswith(b"\n"):
            return True
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            return True
        a = row.get("attachment") if isinstance(row,dict) else None
        origin = a.get("origin") if isinstance(a,dict) else None
        if (isinstance(origin,dict) and origin.get("kind") and origin["kind"] != "human"
                and row.get("type") == "attachment" and a.get("type") == "queued_command"
                and a.get("humanTurn") is not True):
            continue
        return True
    return False


def _standing_frame(raw, path, session, project, offset, cache, *, native_text=False, same_project=True):
    row = json.loads(raw)
    if (not isinstance(row, dict) or row.get("isSidechain") is not False or row.get("isMeta")
            or row.get("via") or row.get("sessionId") != session or not isinstance(row.get("cwd"), str)
            or dl._typed().headless(row)):
        return None
    if row.get("type") == "attachment":
        a = row.get("attachment")
        if (not isinstance(a, dict) or a.get("type") != "queued_command" or a.get("origin") != {"kind":"human"}
                or a.get("commandMode") != "prompt" or a.get("humanTurn") is not True or a.get("isMeta")
                or a.get("via") or a.get("timestamp") != row.get("timestamp")
                or row.get("origin") not in (None, {"kind":"human"}) or row.get("turnOrigin") not in (None, "human")
                or row.get("promptSource") not in (None, "queued")):
            return None
        content = a.get("prompt")
    elif (row.get("type") == "user" and row.get("origin") == {"kind":"human"}
          and row.get("promptSource") == "typed" and row.get("turnOrigin") == "human"):
        msg = row.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "user":
            return None
        content = msg.get("content")
        if native_text and isinstance(content,list):
            # Interactive first submissions can contain one typed text block plus native images.
            if not all(isinstance(block,dict) and block.get("type") in ("text","image") for block in content):
                return None
            texts = [block.get("text") for block in content if block.get("type") == "text"]
            content = texts[0] if len(texts)==1 else None
    else:
        return None
    cwd = Path(row["cwd"])
    if not cwd.is_absolute():
        return None
    if same_project and path.parent.name != re.sub(r"[^A-Za-z0-9]", "-", str(cwd)):
        return None
    if same_project and cwd != project:
        source_repo = _repo_identity(cwd, cache)
        if not source_repo or source_repo != _repo_identity(project, cache):
            return None
    if not isinstance(content, str) or _SENSITIVE.search(content):
        return None
    text = dl.typed_only(content)
    event_id = row.get("uuid")
    stamp = row.get("timestamp")
    if not text or not isinstance(event_id, str) or str(uuid.UUID(event_id)) != event_id:
        return None
    at = _at(stamp.replace("Z","+00:00")) if isinstance(stamp,str) else None
    if at is None or at.tzinfo is None:
        return None
    return dict(event_id=event_id, ts=stamp, message=text, session=session, project=str(cwd),
                transcript=str(path), source_offset=offset, source_length=len(raw))


def standing_page(path, session, root, terminal="", cursor=None, limit=4 << 20, tail=False, *, native_text=False, same_project=True):
    """Read a bounded byte window. Cursors are hints; only the running merge-hold reader opts out of cwd scope."""
    rows = []
    repos = {}
    cursor = cursor if isinstance(cursor,dict) else {}
    try:
        path, project = _standing_path(path, session, root)
        with path.open("rb") as f:
            stat = os.fstat(f.fileno())
            identity = [stat.st_dev,stat.st_ino]
            if (cursor.get("schema") != STANDING_SCHEMA or cursor.get("identity") != identity
                    or not 0 <= int(cursor.get("offset",0)) <= stat.st_size):
                cursor = {}
            start = int(cursor.get("offset",0))
            prior = cursor.get("prior")
            if not (isinstance(prior,list) and len(prior)==2 and all(type(v) is int for v in prior)):
                prior = None
            if not stat.st_size:
                return rows, {}
            with mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as data:
                if tail:
                    start = max(start,len(data)-limit)
                stop = min(len(data), start + limit)
                # Look behind the window for a marker crossing its edge. Offset-keyed
                # journal deduplication also covers overlap after an interrupted write.
                left = max(0,start-64)
                next_offset = stop
                for hit in _TYPED_SOURCE.finditer(data,left,stop):
                    if hit.end() <= start:
                        continue
                    low = max(0,hit.start()-_MAX_EVENT)
                    frame = data.rfind(b"\n",low,hit.start())+1
                    if frame == 0 and low:
                        continue
                    end = data.find(b"\n",hit.end(),min(len(data),frame+_MAX_EVENT))
                    if end < 0:
                        if len(data)-frame < _MAX_EVENT:
                            next_offset = min(next_offset,hit.start())
                        continue
                    try:
                        event = _standing_frame(data[frame:end+1],path,session,project,frame,repos,
                                                native_text=native_text,same_project=same_project)
                    except (TypeError,ValueError):
                        continue
                    if not event:
                        continue
                    if prior is None:
                        prior = [frame,end+1-frame]
                        rows.append(dict(event, first_frame=True, eligible_for_grant=False))
                        continue
                    if frame <= prior[0] or terminal and is_brief(event["message"],terminal):
                        continue
                    event["prior_offset"],event["prior_length"] = prior
                    rows.append(dict(event, first_frame=False, eligible_for_grant=True))
                return rows, dict(schema=STANDING_SCHEMA,identity=identity,offset=next_offset,prior=prior,size=len(data))
    except (OSError,TypeError,ValueError,RuntimeError,subprocess.TimeoutExpired):
        return rows, {}


def standing_events(path, session, root, terminal="", *, native_text=False, same_project=True):
    """Compatibility reader for an entire transcript; hooks use one bounded page at a time."""
    rows, cursor = [], {}
    while True:
        events, next_cursor = standing_page(path,session,root,terminal,cursor,
                                          native_text=native_text,same_project=same_project)
        rows.extend(events)
        if not next_cursor or next_cursor.get("offset")==cursor.get("offset") or next_cursor["offset"]>=next_cursor["size"]:
            return rows
        cursor = next_cursor


def verify_standing_event(entry, root, *, allow_first=False, native_text=False, same_project=True):
    """Re-read a complete newline-delimited source frame. Journal fields and offsets are untrusted."""
    if not isinstance(entry, dict) or entry.get("via"):
        return False
    try:
        path, project = _standing_path(entry["transcript"], entry["session"], root)
        repos = {}
        def frame_at(f, offset, length):
            if type(offset) is not int or type(length) is not int or offset < 0 or not 0 < length <= _MAX_EVENT:
                return None
            f.seek(max(0, offset - 1))
            if offset and f.read(1) != b"\n":
                return None
            raw = f.readline(length + 1)
            if len(raw) != length or not raw.endswith(b"\n"):
                return None
            return _standing_frame(raw, path, entry["session"], project, offset, repos,
                                   native_text=native_text,same_project=same_project)

        with path.open("rb") as f:
            event = frame_at(f, entry["source_offset"], entry["source_length"])
            if entry.get("first_frame") is True:
                return bool(allow_first and entry.get("eligible_for_grant") is False
                            and event and all(entry.get(k) == v for k, v in event.items()))
            if entry.get("eligible_for_grant", True) is not True:
                return False
            prior = frame_at(f, entry["prior_offset"], entry["prior_length"])
        return bool(event and prior and prior["event_id"] != event["event_id"]
                    and prior["source_offset"] < event["source_offset"]
                    and all(entry.get(k) == v for k, v in event.items()))
    except (KeyError, OSError, OverflowError, TypeError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        return False


def typed_in(entry: dict) -> bool:
    """True when the line's quote is in a message its session's owner typed, read from its transcript."""
    if entry.get("via") == "relay":
        return True  # another machine's line: its signature was checked in receive()
    path = entry.get("transcript") or ""
    if not path or not Path(path).is_file():
        return False
    try:
        quote = _flat(entry.get("quote"))
        return bool(quote) and any(quote in _flat(t) for t in _typed_texts(path))
    except Exception:
        return False


_PROMPT_LINE = re.compile(rb'"type"\s*:\s*"(?:user|message|queued_command)"')
_RESULT_BLOCK = re.compile(rb'"type"\s*:\s*"tool_result"')
_LINE_TIME = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')
INDEX_BEHIND = 8 << 20  # bytes a saved index may be behind and still answer at once; and how much older text in a row ends the look back


def _read_already(path: str) -> bool:
    """Whether the saved index of his typed messages in this transcript is of this version and at most INDEX_BEHIND bytes behind."""
    typed = dl._typed()
    try:
        now, saved = os.stat(path), json.loads((typed._transcript_index().key_dir(path) / "typed.json").read_text(encoding="utf-8"))
        return (saved["v"], saved["ino"]) == (typed._typed_version(), now.st_ino) and 0 <= now.st_size - saved["offset"] <= INDEX_BEHIND
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _may_hold(path: str, words: str, floor: str) -> bool:
    """False only when no prompt line since `floor` has every one of the words; the real reader judges the rest. It reads from the end back
    and stops at older text, so a transcript of months costs its last day."""
    probes = [w.encode() for w in set(re.findall(r"[a-z0-9]+", words))]
    older = 0
    for line in dl._typed()._transcript_index().reverse_lines(path):
        stamp = _LINE_TIME.search(line)
        if stamp and (_iso(stamp[1].decode("ascii", "replace")) or floor) < floor:
            older += len(line)
            if older > INDEX_BEHIND:
                return False
            continue
        older = 0 if stamp else older
        if _PROMPT_LINE.search(line) and not _RESULT_BLOCK.search(line):
            low = line.lower()
            if all(p in low for p in probes):
                return True
    return False


def typed_message(quote: str, hours: float = 24, whole_words: bool = False, accept=None) -> str:
    """The message he typed or dictated within `hours`, in any session on this machine, that holds these words, else "". A brief
    that quotes him is another agent's text. Under 12 characters proves nothing, unless the caller asks for `whole_words`: then
    the words must stand in the message between word boundaries (worker_launch.py's short orders). `accept`: passes over a
    message for which it answers False."""
    words = _flat(quote)
    if len(words) < 12 and not whole_words:
        return ""
    whole = re.compile(r"(?<![\w-])%s(?![\w-])" % re.escape(words)) if whole_words else None
    floor = (_now() - dt.timedelta(hours=hours)).isoformat(timespec="seconds")
    for path in sorted(recent_transcripts(hours), key=lambda p: -Path(p).stat().st_mtime):
        try:
            if not _read_already(path) and not _may_hold(path, words, floor):
                continue
            for text, stamp in _typed_stamped(path):
                if ((whole.search(_flat(text)) if whole else words in _flat(text)) and _iso(stamp) >= floor and not is_brief(text)
                        and (accept is None or accept(text))):
                    return text
        except Exception:  # noqa: BLE001 - an unreadable session proves nothing
            continue
    return ""


def _unrelayed(e: dict) -> dict:
    return {k: v for k, v in e.items() if k != "via"}


def entries(verify: bool = True) -> list:
    """Every signed line, oldest first; with verify, only lines whose quote is re-found as typed."""
    try:
        lines = _path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out, seen = [], set()
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not _signed(_unrelayed(e)) or e.get("mode") not in MODES or e.get("id") in seen:
            continue
        seen.add(e.get("id"))
        out.append(e)
    return [e for e in out if classifies(e) and typed_in(e)] if verify else out


def classifies(entry: dict) -> bool:
    """True while bin/draft_mode.py still reads the line's quote as its mode, so a rule fix also retires a line
    recorded under the old rule."""
    import draft_mode
    got = draft_mode.line(entry.get("quote") or "")
    if entry.get("mode") == "exit":
        return got.startswith(draft_mode.EXIT_LINE)
    if entry.get("mode") == "merge":
        return got.startswith("DRAFT MODE ENDED")
    return got.startswith("DRAFT MODE (")


def _recent(es: list, hours: float) -> list:
    floor = _now() - dt.timedelta(hours=hours)
    return [e for e in es if (_at(e.get("ts")) or floor) > floor]


def last_draft(session: str) -> str:
    """The newest time this session entered draft mode from Simon's typed feedback, or ""."""
    return max((e["ts"] for e in entries(verify=False) if e["mode"] == "draft" and e.get("session") == session),
               default="")


def release_for(session: str, since: str = "") -> dict | None:
    """The newest verified exit typed in ANY session after `since` (default: this session's last draft entry),
    within WINDOW_H; None when nothing released it."""
    since = since or last_draft(session)
    later = [e for e in _recent(entries(), WINDOW_H) if e["mode"] == "exit" and e["ts"] > since]
    return later[-1] if later else None


def merge_prs(hours: float = MERGE_WINDOW_H) -> set:
    """PR numbers Simon ordered merged in any session, verified, within `hours`."""
    return {p for e in _recent(entries(), hours) if e["mode"] == "merge" for p in e.get("prs") or []}


def _session_of(path: str) -> str:
    stem = Path(path).stem
    if stem.startswith("rollout-"):
        return "-".join(stem.split("-")[-5:])  # rollout-<time>-<uuid>: the uuid is the Codex session id
    return stem


def _iso(stamp: str) -> str:
    at = _at(str(stamp).replace("Z", "+00:00"))
    if at is None:
        return ""
    if at.tzinfo is None:
        at = at.replace(tzinfo=dt.timezone.utc)
    return at.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def recent_transcripts(hours: float = WINDOW_H) -> list:
    """Native transcripts changed in the window: Codex rollouts and Claude session files."""
    floor = _now().timestamp() - hours * 3600
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    found = list(codex.glob("*/*/*/rollout-*.jsonl")) + list(claude.glob("*/*.jsonl"))
    out = []
    for f in found:
        try:
            if f.stat().st_mtime >= floor:
                out.append(str(f))
        except OSError:
            pass
    return sorted(out)


def backfill(paths: list | None = None, hours: float = MERGE_WINDOW_H) -> list:
    """Record mode words Simon typed in native transcripts before a hook could: one signed line per exit or merge
    order inside the window, stamped with the message's own time; a line already recorded is skipped."""
    import draft_mode
    have = {(e.get("session"), e.get("quote"), e.get("ts")) for e in entries(verify=False)}
    floor = (_now() - dt.timedelta(hours=hours)).isoformat(timespec="seconds")
    out = []
    for path in paths if paths is not None else recent_transcripts(hours):
        if not Path(path).is_file():
            continue
        session, host = _session_of(path), "codex" if _is_codex(path) else "claude"
        try:
            typed = _typed_stamped(path)
        except Exception:
            continue
        for text, stamp in typed:
            ts = _iso(stamp)
            if not ts or ts < floor:
                continue
            got = draft_mode.line(text)
            quote = text.strip()[:300]
            if (session, quote, ts) in have or not got.startswith("DRAFT MODE ENDED") or is_brief(text):
                continue
            prs = [n for n, _, _ in dl.explicit_orders(draft_mode.INLINE_QUOTE.sub(" ", text))]
            if got.startswith(draft_mode.EXIT_LINE) and ts >= (_now() - dt.timedelta(hours=WINDOW_H)).isoformat(
                    timespec="seconds"):
                out.append(log(session, "exit", quote, path, host, ts=ts))
            if prs and got.startswith("DRAFT MODE ENDED"):
                out.append(log(session, "merge", quote, path, host, prs, ts=ts))
            have.add((session, quote, ts))
    return out


# ------------------------------------------------------------------ across machines
def receive(text: str) -> int:
    """Keep each signed line from another machine (marked via=relay); a bad signature is refused."""
    have = {e.get("id") for e in entries(verify=False)}
    keep = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not _signed(_unrelayed(e)):
            raise SystemExit("human record line signature does not verify (run decision_ledger.py relay-key-sync)")
        if e.get("id") not in have:
            keep.append({**e, "via": "relay"})
    if keep:
        _append(keep)
    return len(keep)


def sync() -> list:
    """Push this machine's verified recent lines to every registered remote machine (bin/human_record.py receive)."""
    lines = "".join(json.dumps(_unrelayed(e), ensure_ascii=False) + "\n"
                    for e in _recent(entries(), MERGE_WINDOW_H) if e.get("via") != "relay")
    try:
        registry = json.loads((Path.home() / ".config" / "agents" / "machines.json").read_text())
    except (OSError, ValueError):
        return ["registry unreadable"]
    out = []
    for m in registry.get("machines", []):
        if m.get("local") or not m.get("ssh"):
            continue
        import machine_allocator
        if why := machine_allocator.closed(m):
            out.append(f"{m['name']}: {why}")
            continue
        try:
            r = subprocess.run(machine_allocator.ssh_argv(m, timeout=10) +
                               ["python3 ~/.agents/bin/human_record.py receive"], input=lines.encode(),
                               capture_output=True, timeout=30)
            out.append(f"{m['name']}: {'synced' if r.returncode == 0 else 'failed'}")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            out.append(f"{m['name']}: failed")
    return out


def main(argv: list) -> int:
    cmd = argv[0] if argv else ""
    if cmd == "receive":
        print(f"kept {receive(sys.stdin.read())}")
    elif cmd == "sync":
        print("\n".join(sync()))
    elif cmd == "backfill":
        args, hours = argv[1:], MERGE_WINDOW_H
        if "--hours" in args[:-1]:
            k = args.index("--hours")
            hours, args = float(args[k + 1]), args[:k] + args[k + 2:]
        for e in backfill(args or None, hours):
            print(f"{e['ts']} {e['mode']:5} {e.get('host')} {e['session'][:8]} {e['quote'][:80]}")
    elif cmd == "list":
        for e in entries():
            print(f"{e['ts']} {e['mode']:5} {e.get('host') or '?'} {e.get('session', '')[:8]} {e['quote'][:80]}")
    else:
        print("usage: human_record.py receive|sync|list|backfill [--hours H] [TRANSCRIPT ...]", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
