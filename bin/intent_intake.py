"""Durable plain-text prompt intake for the shared dispatcher. Rich prompts use intent-ledger.sh."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "hooks" / "intent-ledger.sh"
REL = ".context/intent-ledger.md"
MAX_PEER_SPILL_BYTES = 4 * 1024 * 1024
REDACTION_NOTICE = "> A credential-shaped value was REDACTED from this record."


@lru_cache(maxsize=1)
def ledger_format():
    # Consume the same credential expression and first-page header as the legacy entry point.
    script = SCRIPT.read_text()
    pattern = re.search(r"^CRED_RE='([^'\n]+)'$", script, re.M)
    header = re.search(r"header_if_new\(\) \{.*?\n'(# Intent ledger\n.*?)' >>", script, re.S)
    if not pattern or not header:
        raise ValueError("unknown ledger format")
    return re.compile(pattern[1], re.I), header[1] + "\n"


def git(root, *args):
    foreground = os.environ.get("AGENT_PROMPT_DISPATCH") == "1" and os.environ.get("AGENT_PROMPT_BACKGROUND") != "1"
    return subprocess.run(["git", "-C", str(root), *args], text=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=.35 if foreground else 3)


def location(cwd, sid, state):
    home = Path.home().resolve()
    config = Path(os.environ.get("AGENT_HOME") or home / ".agents").resolve()
    anchors = Path(os.environ.get("AGENT_SESSION_ROOT_DIR") or home / ".agents/.session-root")
    memo = anchors / sid
    try:
        start = Path(memo.read_text().strip())
    except FileNotFoundError:
        start = Path(os.environ.get("CLAUDE_PROJECT_DIR") or cwd or os.getcwd())
    found = git(start, "rev-parse", "--show-toplevel")
    if found.returncode:
        return None
    root = Path(found.stdout.strip()).resolve()
    if root == home:
        return None
    if not memo.exists():
        # Link a fully written private file: a concurrent intake can win the anchor, never see a partial path.
        import tempfile
        anchors.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=anchors) as temp:
            temp.write(str(root) + "\n")
            temp.flush()
            try:
                os.link(temp.name, memo)
            except FileExistsError:
                if memo.read_text().strip() != str(root):
                    return None
    if root == config or config in root.parents:
        slug = re.sub(r"[^A-Za-z0-9]+", "-", str(root)).strip("-")
        return root, state / (slug + ".md"), True
    target = root / REL
    if target.parent.is_symlink() or target.is_symlink() or git(root, "check-ignore", "-q", "--", REL).returncode:
        return None  # tracked paths and unignored paths both decline; shell owns the diagnostic
    return root, target, False


def pending_dir(sid):
    return Path.home() / ".agents/.intent-ledger/pending" / sid


def save_pointer(path, record):
    import atomic_file
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps(record), mode=0o600)


def native_lines(record):
    """Yield complete JSONL records intersecting the pointer's original byte neighborhood."""
    with Path(record["trace"]).open("rb") as stream:
        start = max(0, record["offset"] - 1024 * 1024)
        end = start + 4 * 1024 * 1024
        while start:
            step = min(start, 64 * 1024)
            start -= step
            stream.seek(start)
            newline = stream.read(step).rfind(b"\n")
            if newline >= 0:
                start += newline + 1
                break
        stream.seek(start)
        while stream.tell() < end:
            line = stream.readline()
            if not line:
                break
            yield line


GIVE_UP_S = 600   # the transcript holds a prompt seconds after it is typed; one still absent by then never comes
TRIES = 20       # passes that find the words but cannot write them: the ledger is locked, or the folder has none
PASS_S = 5        # one recovery pass: its caller stops it after 8 s
OLD_PEER_S = 86400


def native_match(record):
    """The recorded prompt's text; "" when the transcript shows that it was no human's; None when it is not there.
    WHY (23 Dec 2026): Simon's words typed through Herdr carry promptSource "sdk" and a message typed mid-turn is first a
    queue-operation. Neither was known here, so 3,774 messages in four sessions never reached the ledger."""
    queued, foreign = None, False
    for line in native_lines(record):
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(row, dict):
            continue
        human = not (row.get("isMeta") or row.get("isSidechain") or row.get("turnOrigin") not in (None, "human")
                     or row.get("promptSource") not in (None, "typed", "queued", "queued_command", "sdk"))
        native = row.get("payload") or {}
        if row.get("type") == "event_msg" and native.get("type") == "user_message":
            text = native.get("message")
        elif row.get("sessionId") == record["sid"] and row.get("type") == "queue-operation":
            text = row.get("content") if row.get("operation") == "enqueue" else None
            if isinstance(text, str) and hashlib.sha256(text.encode()).hexdigest() == record["sha256"]:
                queued = text  # a later row of the same words says whose they are
            continue
        elif row.get("sessionId") == record["sid"] and row.get("type") == "user":
            human = human and (row.get("origin") or {}).get("kind") in (None, "human")
            text = (row.get("message") or {}).get("content")
            if isinstance(text, list):
                text = "\n".join(p.get("text","") for p in text if p.get("type") == "text")
        elif row.get("sessionId") == record["sid"] and row.get("type") == "attachment":
            att = row.get("attachment") or {}
            if att.get("type") != "queued_command":
                continue
            human = human and (att.get("commandMode") in (None, "prompt") and not att.get("isMeta")
                               and (att.get("origin") or {}).get("kind") in (None, "human"))
            text = att.get("prompt")
        else:
            continue
        if isinstance(text,str) and hashlib.sha256(text.encode()).hexdigest() == record["sha256"]:
            if human:
                return text
            foreign = True
    return "" if foreign else queued


def set_aside(pointer, sid):
    """Keep an entry that cannot be recorded, out of the line, and mark the session's record as incomplete."""
    state = Path.home() / ".agents/.intent-ledger"
    (state / "unread" / sid).mkdir(mode=0o700, parents=True, exist_ok=True)
    pointer.replace(state / "unread" / sid / pointer.name)
    (state / (sid + ".unrecorded")).touch()


def append_once(target, body, *, header=b"", pending=None, record=None):
    """The caller holds the ledger/spill lock. Publish the byte receipt before the append."""
    if record and record.get("target"):
        try:
            with Path(record["target"]).open("rb") as prior:
                prior.seek(record["position"])
                if hashlib.sha256(prior.read(record["length"])).hexdigest() == record["body_hash"]:
                    return
        except FileNotFoundError:
            pass
    fd = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        position = os.fstat(fd).st_size
        data = (header if not position else b"") + body
        if pending is not None:
            record.update(target=str(target),position=position,length=len(data),
                          body_hash=hashlib.sha256(data).hexdigest())
            save_pointer(pending, record)
        if os.write(fd, data) != len(data):
            raise OSError("incomplete ledger append")
    finally:
        os.close(fd)


_TRANSPORT_TAG = re.compile(r"<(/?)(hc|agent-message|cross-session-message|pasted_content)\b[^<>]*>", re.I)
_NAMED_SENDER = re.compile(r"\[from [\w.:/ -]+\]")
_WHOLE_PASTE = re.compile(r"<pasted_content\b[^<>]*>\s*(.*?)\s*</pasted_content\b[^<>]*>", re.S)
_PEER_OPENER = re.compile(r"^(?:Another Claude session\b|\[from [\w.:/ -]+\]|(?:From|Relayed from|Forwarded from|Message from)"
                          r"\s+(?:the\s+)?[A-Za-z0-9._-]+(?:\s+session\b(?!['’])|\s*\(session\b))")


def peer_transport_only(prompt):
    """Classify transport framing in one pass. Keep every character outside a complete peer packet."""
    if _PEER_OPENER.match(prompt.lstrip()):
        return True  # attribution applies to the entire report, including quoted markup
    whole = _WHOLE_PASTE.fullmatch(prompt.strip())
    if whole and "pasted_content" not in whole[1] and _NAMED_SENDER.match(whole[1]):
        return True  # one paste that opens with an agent's name: Herdr delivers long messages that way
    tags = iter(_TRANSPORT_TAG.finditer(prompt))
    outside = []
    end = 0
    for opening in tags:
        if opening[1]:
            return False
        outside.append(prompt[end:opening.start()])
        tag = opening[2].lower()
        wrapped = tag == "pasted_content"
        if wrapped:
            envelope = next(tags, None)
            if (envelope is None or envelope[1] or envelope[2].lower() != "hc"
                    or prompt[opening.end():envelope.start()].strip()):
                return False
            tag = "hc"
        close = next(tags, None)
        while close is not None and close[2].lower() == "pasted_content" and not wrapped:
            close = next(tags, None)  # quoted paste inside a native peer message belongs to that peer
        if close is None or not close[1] or close[2].lower() != tag:
            return False
        end = close.end()
        if wrapped:
            wrapper = next(tags, None)
            if (wrapper is None or not wrapper[1] or wrapper[2].lower() != "pasted_content"
                    or prompt[end:wrapper.start()].strip()):
                return False
            end = wrapper.end()
    outside.append(prompt[end:])
    own = re.sub(r"(?m)^[ \t]*>[ \t]*$", "", "".join(outside)).strip()
    return not own or bool(_PEER_OPENER.match(own))


def peer_spill(data, sid):
    """Accept only complete writer-framed records of this session that hold nothing but an agent's words."""
    header = ledger_format()[1]
    if not data.startswith(header) or any(char in data for char in ("\0", "\x1e", "\x1f")):
        return False
    lines = iter(data[len(header):].split("\n"))
    heading = re.compile(r"## \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ · peer · session " + re.escape(sid))
    records = 0
    for blank in lines:
        if blank:
            return False
        title = next(lines, None)
        if title is None:
            return records > 0
        if not heading.fullmatch(title) or next(lines, None) != "":
            return False
        fence = next(lines, "")
        if fence == REDACTION_NOTICE:
            if next(lines, None) != "":
                return False
            fence = next(lines, "")
        if not re.fullmatch(r"`{3,}", fence):
            return False
        body = []
        for line in lines:
            if line == fence:
                break
            if fence in line:
                return False
            body.append(line)
        else:
            return False
        # The rule that filed the record as an agent's, never a second one: on 24 Dec 2026 a report pasted under an
        # agent's name and Herdr's own "is blocked" note were filed here and then refused, and closed a merge gate.
        if not peer_transport_only("\n".join(body)):
            return False
        records += 1
    return False


@contextlib.contextmanager
def spill_lock(path, *, wait):
    """Kernel releases the shared directory lock even if a spill writer or archiver dies."""
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


def archive_peer_spill(payload):
    """Atomically retire a classified peer-only spill without changing ledger order."""
    if os.environ.get("AGENT_DELEGATED_WORKER") == "1" or os.environ.get("AGENT_INTENT_LEDGER") == "off":
        return
    sid = payload.get("session_id") or ""
    if sid == "unknown" or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", sid):
        return
    try:
        where = location(payload.get("cwd"), sid, Path.home() / ".agents/.intent-ledger")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return
    if not where:
        return
    root, target, redirected = where
    spill = target.with_name(target.stem + "." + sid + ".md")
    directory = target.parent / ".peer-archive"
    lock = target.with_name(target.name + ".lock")
    try:
        with spill_lock(spill, wait=False):
            if (not target.is_file() or target.is_symlink() or not spill.is_file() or spill.is_symlink()
                    or spill.stat().st_nlink != 1 or directory.is_symlink()):
                return
            lock.mkdir()
            try:
                # Recovery verifies an interrupted append by its original file and byte range.
                # Other pending inputs keep their own guard closed independently of this spill.
                for pointer in pending_dir(sid).glob("*.json"):
                    try:
                        record = json.loads(pointer.read_bytes())
                    except FileNotFoundError:
                        continue
                    if not isinstance(record, dict):
                        return
                    receipt_target = record.get("target")
                    if receipt_target is not None and (not isinstance(receipt_target,str)
                                                       or Path(receipt_target).resolve() == spill.resolve()):
                        return
                if spill.stat().st_size > MAX_PEER_SPILL_BYTES:
                    return
                with spill.open("rb") as source:
                    data = source.read(MAX_PEER_SPILL_BYTES + 1)
                if len(data) > MAX_PEER_SPILL_BYTES or not peer_spill(data.decode("utf-8"), sid):
                    return
                archive = directory / (hashlib.sha256(data).hexdigest() + "-" + uuid.uuid4().hex)
                if not redirected and any(git(root, "check-ignore", "-q", "--", path.relative_to(root)).returncode
                                          for path in (spill, archive)):
                    return
                directory.mkdir(mode=0o700, exist_ok=True)
                spill.rename(archive)
            finally:
                lock.rmdir()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return


def recover(payload):
    """Copy waiting prompts to the ledger, oldest first. One that cannot be recorded holds the line for GIVE_UP_S, never
    for good (a dead-letter queue): on 15 Dec 2026 one entry stopped every later message of its session for eight days."""
    sid = payload.get("session_id") or ""
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", sid):
        return
    if not pending_dir(sid).is_dir():
        return
    # One pass per session: two on the same entry would write it twice.
    with open(pending_dir(sid) / ".recover.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        copy_waiting(sid)


def copy_waiting(sid):
    until, locate = time.monotonic() + PASS_S, lru_cache(maxsize=None)(location)
    for path in sorted(pending_dir(sid).glob("*.json")):
        if time.monotonic() > until:
            break  # the next prompt's pass goes on from here
        try:
            record = json.loads(path.read_text())
            age = time.time() - record["at"]
            if age < 2:
                break  # the foreground writer still owns its time slice
            text = native_match(record)
            if text == "" or (text and age > OLD_PEER_S and peer_transport_only(text)):
                path.unlink(missing_ok=True)  # never Simon's; the transcript keeps it
                continue
            if text is not None:
                retry = dict(session_id=sid, cwd=record["cwd"], prompt=text, transcript_path=record["trace"],
                             hook_event_name="UserPromptSubmit", _intent_pointer=path.name)
                if fast_submit(retry, pending=path, record=record, locate=locate) is None and path.exists():
                    subprocess.run([str(SCRIPT), "submit"], input=json.dumps(retry), text=True, cwd=record["cwd"],
                                   env=dict(os.environ, AGENT_PROMPT_DISPATCH="1"),
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            if path.exists():
                if text is not None:  # known words: a locked ledger is tried again, a folder with no ledger is not for good
                    record = json.loads(path.read_text())
                    record["tries"] = record.get("tries", 0) + 1
                    save_pointer(path, record)
                    if record["tries"] < TRIES:
                        break
                elif age < GIVE_UP_S:
                    break
                set_aside(path, sid)
        except (ValueError, OSError, KeyError):
            continue


def fast_submit(payload, *, pending=None, record=None, locate=None):
    """Return native context text, or None to dispatch the original command unchanged."""
    if os.environ.get("AGENT_INTENT_LEDGER") == "off" or os.environ.get("AGENT_DELEGATED_WORKER") == "1" or os.environ.get("AGENT_SESSION_RESUMED") == "1":
        return ""
    prompt = payload.get("prompt")
    sid = payload.get("session_id")
    origin = payload.get("origin") or {}
    if payload.get("isMeta") or payload.get("isSidechain") or not isinstance(origin, dict) or origin.get("kind") not in (None, "human"):
        return None
    if not isinstance(prompt, str) or not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", sid) or sid in (".", "..", "unknown"):
        return None
    if not prompt.strip() or prompt.startswith("SESSION WAKE ["):
        return ""
    import typed_messages
    waited = pending is not None
    if not waited and typed_messages.headless():
        return None  # the shell records a headless chat's prompt as an agent's, never as his ask
    legacy = prompt.lstrip().startswith(("/", ">", "Another Claude session", "From ", "Relayed from ", "Forwarded from ", "Message from ")) or "<" in prompt
    words = re.sub(r"<(task-notification|system-reminder)>.*?</\1>", "", prompt, flags=re.S).strip()
    if "\x00" in prompt or not words:
        return None  # the shell handles unreadable and pure infrastructure events
    state = Path.home() / ".agents/.intent-ledger"
    if pending is None and payload.get("transcript_path"):
        trace = Path(payload["transcript_path"])
        try:
            pending = pending_dir(sid) / (f"{time.time_ns():020d}-" + uuid.uuid4().hex + ".json")
            try:
                offset = trace.stat().st_size
            except FileNotFoundError:
                offset = 0
            record = dict(sid=sid, trace=str(trace), offset=offset, cwd=payload.get("cwd") or os.getcwd(),
                          at=time.time(), legacy=legacy, sha256=hashlib.sha256(prompt.encode()).hexdigest())
            save_pointer(pending, record)
        except OSError:
            return None
    if pending is not None and any(other.name < pending.name for other in pending.parent.glob("*.json")):
        return ""  # the reconciliation worker must commit this session's older accepted inputs first
    # A waiting entry needs no start of its own, but for the receipt of a typed command and the split of a pasted chat.
    if legacy and (not waited or words[0] == "/" or "<pasted_content" in prompt and re.search("[❯›] | said:", prompt)):
        if pending is not None:
            payload["_intent_pointer"] = pending.name
        return None
    try:
        pattern, header = ledger_format()
        where = (locate or location)(payload.get("cwd"), sid, state)
        if where is None:
            if pending is not None and not legacy:
                (state / (sid + ".unrecorded")).touch()
                pending.unlink(missing_ok=True)
            return None
        root, target, redirected = where
        state.mkdir(parents=True, exist_ok=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        lock = target.with_name(target.name + ".lock")
        if lock.is_dir() and time.time() - lock.stat().st_mtime > 120:
            lock.rmdir()  # its writer died with it, as in the shell's acquire()
        try:
            lock.mkdir()
            held = True
        except FileExistsError:
            if pending is not None:
                return ""  # Native input remains durable until canonical recovery acquires the lock.
            held = False
            target = target.with_name(target.stem + "." + sid + ".md")
            if not redirected and git(root, "check-ignore", "-q", "--", str(target.relative_to(root))).returncode:
                return None
        try:
            clean, redactions = pattern.subn("[REDACTED CREDENTIAL]", prompt)
            fence = "`" * max(3, max((len(m[0]) + 1 for m in re.finditer(r"`+", clean)), default=3))
            stamp = datetime.fromtimestamp(record["at"] if record else time.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            mark = REDACTION_NOTICE + "\n\n" if redactions else ""
            kind = "peer" if legacy and (peer_transport_only(words) or typed_messages.headless()) else "ask"
            body = f"\n## {stamp} · {kind} · session {sid}\n\n{mark}{fence}\n{clean}\n{fence}\n"
            with contextlib.nullcontext() if held else spill_lock(target, wait=True):
                append_once(target, body.encode(), header=header.encode(), pending=pending, record=record)
        finally:
            if held:
                try:
                    lock.rmdir()
                except OSError:
                    pass
        if pending is not None:
            pending.unlink(missing_ok=True)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "" if pending is not None else None

    # Once the atomic append succeeds, no later diagnostic or background failure can request a second append.
    messages = []
    for condition, kind, message in (
        (True, "active", f"INTENT LEDGER ACTIVE for this worktree: {target}"),
        (redirected, "redirect", "The config ledger is stored outside the tracked checkout."),
        (bool(redactions), "redacted", "A credential-shaped value was redacted from the recorded prompt."),
        (not held, "lockfail", f"Preserved the input in {target.name} while the main ledger was locked.")):
        if condition:
            try:
                (state / (sid + "." + kind)).touch(exist_ok=False)
                messages.append(message)
            except OSError:
                pass
    links = sorted(set(url.rstrip(".,;:") for url in re.findall(r"https?://[^\s<>\[\]()\x22\x27\x60]+", clean)))
    if links:
        messages.append("LINKS TO READ NOW: " + "\n".join(links[:20]))
    messages.append("GAUNTLET UPDATE: reconcile this ask with the living plan and preserve unfinished work.")
    return "\n".join(messages)


if __name__ == "__main__":
    import sys
    if os.environ.get("AGENT_DELEGATED_WORKER") == "1" or os.environ.get("AGENT_INTENT_LEDGER") == "off":
        raise SystemExit(0)
    if sys.argv[1:2] in (["write"], ["spill"]):
        _, mode, sid, name, target = sys.argv
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", sid):
            raise SystemExit(2)
        pointer = record = None
        if name or mode == "write":
            if not re.fullmatch(r"\d{20}-[a-f0-9]{32}\.json", name):
                raise SystemExit(2)
            pointer = pending_dir(sid) / name
            record = json.loads(pointer.read_text())
            if record.get("sid") != sid or not record.get("legacy"):
                raise SystemExit(2)
        target = Path(target)
        if mode == "spill":
            where = location(None, sid, Path.home() / ".agents/.intent-ledger")
            if not where:
                raise SystemExit(2)
            root, canonical, redirected = where
            if (target != canonical.with_name(canonical.stem + "." + sid + ".md")
                    or target.is_symlink() or (target.exists() and target.stat().st_nlink != 1)
                    or (not redirected and git(root, "check-ignore", "-q", "--", target.relative_to(root)).returncode)):
                raise SystemExit(2)
        body = sys.stdin.buffer.read()
        with spill_lock(target, wait=True) if mode == "spill" else contextlib.nullcontext():
            append_once(target, body, header=ledger_format()[1].encode() if mode == "spill" else b"",
                        pending=pointer, record=record)
    elif sys.argv[1:] == ["classify-input"]:
        # "program": a headless chat's words, kept as an agent's and never as his (hooks/intent-ledger.sh).
        import typed_messages
        print("peer" if peer_transport_only(sys.stdin.read()) else "program" if typed_messages.headless() else "ask")
    elif sys.argv[1:] == ["archive-peer-spill"]:
        archive_peer_spill(json.load(sys.stdin))
    else:
        recover(json.load(sys.stdin))
