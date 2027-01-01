#!/usr/bin/env python3
"""What he typed and the answer he got, written as raw facts (`config.fact`, read by bin/overview.py) when it happens. The hooks start it apart
from his prompt, with the chat's data on its stdin: at each message of his (bin/obligations.py list_in_background) and at the end of each turn.

It reads the chat's own file, so each fact has the same id whoever writes it, and a message no hook saw (one queued while an agent works) goes
with the next turn. What did not go yet goes with the next start: the chat's file and the saved prompt hold it, then the list of bin/config_db.py.
Only words that bin/typed_messages.py proves his count, and a message that is pasted text and nothing else: a dictation tool pastes. Such a one
opens with obligations.DICTATED, so that nothing takes it for an order. A message that names a work project goes to that profile's database alone; one that
looks like it holds a key, or whose side is not clear, goes as a note that it stayed here.
"""
import contextlib
import datetime as dt
import json
from pathlib import Path
import re
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import boundaries  # noqa: E402
from data_broker import without_sign_in_codes  # noqa: E402
import config_db as db  # noqa: E402
import overview  # noqa: E402
import pr_status  # noqa: E402
import record_sync  # noqa: E402
import transcript_index  # noqa: E402
import typed_messages  # noqa: E402

ROW_S = 30  # Claude Code writes the chat's row some seconds after the hooks end
BACK_S, GIVE_UP_S = 2 * 86400, 3600  # a saved prompt whose chat never held it as his is no message of his
# One reply he can give: `merge 12`, bold when it is our pick, with what it does behind it as "= ..." or "(...)". No command and no path.
REPLY = re.compile(r"(\*\*)?`((?=[^`]*[a-z])[a-z0-9#' ,-]{2,60})`(?:\*\*)?(?:\s*=\s*([^;|.\n]+)|\s*\(([^)|\n]+)\))?", re.I)
TAIL_BYTES = 32 * 1024 * 1024  # a picture a chat opens is a line of about 1 MB: with 4 MB his message was gone before its answer came (0.08 s)
PICTURE = re.compile(r"\[([^\]\n]*)\]\(((?:/|~/|https://)[^)\s]+\.(?:png|jpe?g|webp|gif|mp4|mov|webm)|https://github\.com/user-attachments/assets/[^)\s]+)\)", re.I)
LINKED = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/\d", re.I)


def ident(session, at, kind):
    return str(uuid.uuid5(overview.FACTS, f"{session}|{int(at.timestamp())}|{kind}"))


def answer_of(ident_):
    return str(uuid.uuid5(overview.FACTS, f"{ident_}|replied"))


def reply_ident(session, at, text):
    return str(uuid.uuid5(overview.FACTS, f"{session}|{at.isoformat()}|reply|{text}"))


def his(text):
    """His words as they are kept, "" for a brief or a report of an agent that stands in the chat as if typed."""
    if not pr_status.his_words(text) or pr_status.AGENT_OPENING.match(text):
        return ""
    return re.sub(r"[ \t]*[\u2500-\u257f][\u2500-\u257f \t]*", " ", text).strip()


class Replies(list):
    """Visible native texts plus input boundaries and final markers, without changing the tuple reader API."""
    def __init__(self):
        super().__init__()
        self.boundaries = set()
        self.completed = set()


class Said(list):
    """Authorization-reader texts, with independently guarded display text by native timestamp."""
    def __init__(self, rows=(), display=None):
        super().__init__(rows)
        self.display = display or {}


def display_words(row):
    """Recover native human text for display only. Never feed unwrapped pastes to an order parser."""
    import ask_audit
    native = row.get("payload") or {}
    if row.get("type") == "response_item" and native.get("type") == "message" and native.get("role") == "user":
        if not typed_messages.typed_origin(row) or not typed_messages.typed_origin(native):
            return ""
        row = {**row, "type": "user", "message": {"content": [
            {"type": "text", "text": p.get("text", "")} for p in native.get("content") or []
            if isinstance(p, dict) and p.get("type") == "input_text"]}}
    if row.get("type") == "attachment":
        if not typed_messages.typed_queued(row.get("attachment") or {}):
            return ""
        raw = ask_audit.text_of((row.get("attachment") or {}).get("prompt"))
    elif row.get("type") == "user":
        raw = ask_audit.text_of((row.get("message") or {}).get("content"))
    else:
        return ""
    words = ask_audit.PASTE_TAG.sub("", ask_audit.NOISE.sub("", raw)).strip()
    command = re.search(r"<command-name>\s*([^<]+?)\s*</command-name>", words)
    if command:
        args = re.search(r"<command-args>([\s\S]*?)</command-args>", words)
        # Check the sender's whole text before a command can replace its opener. Only a
        # complete, argument-free native command envelope may be empty after that check.
        raw_checked = re.sub(r"\[Image #\d+\]", "", words).strip()
        if any(pattern.match(raw_checked) for pattern in (
                pr_status.AGENT_OPENING, typed_messages.AGENT_NAME_RE,
                typed_messages.WORKER_REPORT_RE, typed_messages.PEER_OPENER_RE)):
            return ""
        raw_row = {**row, "type": "user", "message": {"content": raw_checked}}
        bare_command = re.fullmatch(
            r"(?:<command-message>[^<]*</command-message>\s*)?<command-name>[^<]+</command-name>"
            r"\s*(?:<command-args>\s*</command-args>)?", raw_checked)
        if not ask_audit.his_words(raw_row) and not bare_command:
            return ""
        if args and args[1].strip() and not ask_audit.his_words(
                {**row, "type": "user", "message": {"content": args[1]}}):
            return ""
        words = (command[1] + " " + (args[1] if args else "")).strip()
    # Image placeholders are transport wrappers, not the question. Recheck the recovered opener:
    # an image prefix must never hide an agent report or a brief inside a pasted block.
    checked = re.sub(r"\[Image #\d+\]", "", words).strip()
    if not checked:
        return ""
    check = {**row, "type": "user", "message": {"content": checked}}
    return without_sign_in_codes(words) if ask_audit.his_words(check) and overview.display_human(checked) else ""


def visible_replies(lines, since=0):
    """Every visible assistant text, separately, from Claude and Codex. Thinking/tool blocks are never text answers."""
    out, seen, last, codex = Replies(), set(), None, {}
    for line in lines:
        try:
            row = line if isinstance(line, dict) else json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("isSidechain") or row.get("isMeta") or not row.get("timestamp"):
            continue
        at = overview.when(row["timestamp"])
        if at.timestamp() < since:
            continue
        message = row.get("message") or {}
        native = row.get("payload") or {}
        kind, text, final = row.get("type"), "", False
        if kind == "user" and not any(p.get("type") == "tool_result" for p in message.get("content") or [] if isinstance(p, dict)) or kind == "attachment" and (row.get("attachment") or {}).get("type") == "queued_command":
            out.boundaries.add(at)  # Also cut attribution on automation/peer input, even though it is never his question.
            last, codex = None, {}
        if kind == "assistant":
            text = transcript_index.content_text(message.get("content"))
            final = message.get("stop_reason") == "end_turn"
        elif kind == "response_item" and native.get("type") == "message":
            if native.get("role") == "user":
                out.boundaries.add(at)
                last, codex = None, {}
            elif native.get("role") == "assistant" and native.get("channel") != "analysis":
                text = "\n".join(p.get("text", "") for p in native.get("content") or [] if p.get("type") in ("output_text", "text"))
                final = native.get("phase") == "final_answer" or native.get("channel") == "final"
        elif kind == "event_msg":
            if native.get("type") == "user_message":
                out.boundaries.add(at)
                last, codex = None, {}
            elif native.get("type") in ("agent_message", "task_complete"):
                text = native.get("message") if native.get("type") == "agent_message" else native.get("last_agent_message")
                final = native.get("type") == "task_complete" or native.get("phase") == "final_answer"
        if text and kind in ("response_item", "event_msg") and text in codex and (codex[text][1] != kind or native.get("type") == "task_complete"):
            if final:
                out.completed.add(codex[text][0])
            continue
        if final and not text and last:
            out.completed.add(last[0])
        if text and text.strip():
            key = at, text
            if key not in seen:
                seen.add(key)
                out.append(key)
            if final:
                out.completed.add(at)
            last = key
            if kind in ("response_item", "event_msg"):
                codex[text] = at, kind
    out.sort()
    return out


def finals(lines):
    """The final-only API used by the historical PR backfill, never intermediate progress text."""
    replies = visible_replies(lines)
    return [(at, text) for at, text in replies if at in replies.completed]


def kept(words, profile, machine):
    """The words as they may go out: whole, or a note that they stay on this machine. A sign-in code never goes with them."""
    words = without_sign_in_codes(words)
    return f"[kept on {machine}: looks like a key or names other work]" if record_sync.private(json.dumps(words, ensure_ascii=False), profile) else words


def home(text, profile, project):
    """(profile, project) whose database a message belongs to. One that names a work project by the link of its pull request goes there, from
    whatever folder he typed it in."""
    if boundaries.names_other(text, profile):
        other, linked = boundaries.side(text, ""), {slug.lower() for slug in LINKED.findall(text)}
        if other and len(linked) == 1 and boundaries.profile_of("github.com/" + min(linked)) == other:
            return other, min(linked)
    return profile, project


def numbers(text, root, profile, project):
    """The pull requests he names. A bare number counts when it is an open one."""
    import obligations
    found, there = obligations.user_pr_refs(text, root, project), set()
    if re.search(r"(?<![\w/#.-])\d{3,6}(?![\w/.-])", re.sub(r"https?://\S+", " ", text)):
        with contextlib.suppress(db.Away, db.Refused):
            there = {str(n) for n in db.query(profile, db.login_for(profile), "select coalesce(json_agg(number), '[]') from config.pr "
                                              f"where state = 'OPEN' and project = {db.literal(project)};")}
    return sorted({int(n) for n in found | pr_status.prompt_prs(text, root, there, project) if len(n) < 8})


def paste_step(state, row, streams):
    """One row of a chat: keeps [time, words, the chat's first message] of each message that bin/ask_audit.py his_words takes for his (an agent's
    pasted message is not). read() takes from here what the typed reader drops whole: a paste alone, or a line of ours he sent back."""
    import ask_audit
    kind = row.get("type")
    if kind not in ("user", "attachment") or row.get("isMeta") or row.get("isSidechain"):
        return state
    content = (row.get("attachment") or {}).get("prompt") if kind == "attachment" else (row.get("message") or {}).get("content")
    raw = ask_audit.text_of(content or "")
    if not raw:
        return state
    if row.get("timestamp") and (words := display_words(row)):
        streams.append("pasted", json.dumps([row["timestamp"], ask_audit.his_words(row), not state["began"], words]) + "\n")
    state["began"] = True
    return state


def pasted(path):
    """[(ISO time, authorization-reader words, first message, display words)]. Only appended input is read again."""
    _, streams = transcript_index.fold(path, "pasted", "4", lambda: {"began": False}, paste_step, ("pasted",), budget_s=ROW_S)
    return [json.loads(line) for line in streams.lines("pasted")]


def replay_relevant(row, state):
    """Offsets for input/boundary/text events only. No recovered text or verdict enters scan state."""
    kind, native = row.get("type"), row.get("payload") or {}
    if row.get("isMeta") or row.get("isSidechain"):
        return False
    if kind == "user":
        content = (row.get("message") or {}).get("content")
        tool = isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "tool_result" for p in content)
        first = not state.get("input", False)
        if not transcript_index.content_text(content).lstrip().startswith(("# AGENTS.md", "<environment_context", "<INSTRUCTIONS")):
            state["input"] = True
        return not tool or first
    if kind == "attachment":
        return (row.get("attachment") or {}).get("type") == "queued_command"
    if kind == "assistant":
        message = row.get("message") or {}
        return bool(transcript_index.content_text(message.get("content"))) or message.get("stop_reason") == "end_turn"
    if kind == "response_item":
        return native.get("type") == "message" and (native.get("role") == "user" or
            native.get("role") == "assistant" and native.get("channel") != "analysis")
    return kind == "event_msg" and native.get("type") in ("user_message", "agent_message", "task_complete")


def read(path, since, *, replay=False, indexed=False):
    """(his messages since then, the last replies, from when on the replies are whole, the times of the messages that are pasted text or a line of ours)."""
    import ask_audit
    import human_record
    import obligations
    worker = Path(path).stem in ask_audit.worker_chats()  # a launcher's chat opens with an agent's brief
    if replay:
        # Indexing is opt-in only after the caller verifies this exact local session/project.
        display, began = {}, False
        with contextlib.ExitStack() as stack:
            lines = (transcript_index.offset_rows(path, "overview-replay", "1", replay_relevant) if indexed else
                     stack.enter_context(Path(path).open(encoding="utf-8")))
            def rows():
                for line in lines:
                    with contextlib.suppress(ValueError, TypeError):
                        row = line if isinstance(line, dict) else json.loads(line)
                        if isinstance(row, dict):
                            yield row
            def displayed():
                nonlocal began
                for row in rows():
                    yield row
                    native = row.get("payload") or {}
                    input_row = row.get("type") == "user" or (
                        row.get("type") == "attachment" and typed_messages.typed_queued(row.get("attachment") or {})) or (
                        row.get("type") == "response_item" and native.get("type") == "message" and native.get("role") == "user")
                    if not input_row:
                        continue
                    native_text = (ask_audit.text_of((row.get("attachment") or {}).get("prompt") or (row.get("message") or {}).get("content"))
                                   if row.get("type") != "response_item" else "\n".join(
                                       p.get("text", "") for p in native.get("content") or [] if isinstance(p, dict) and p.get("type") == "input_text"))
                    context_only = native_text.lstrip().startswith(("# AGENTS.md", "<environment_context", "<INSTRUCTIONS"))
                    if input_row and not context_only and not row.get("isMeta") and not row.get("isSidechain"):
                        first_input, began = not began, True
                        if worker and first_input:
                            continue
                    if row.get("timestamp"):
                        at = overview.when(row["timestamp"])
                        if at.timestamp() >= since and (words := display_words(row)):
                            display[at] = words
            try:
                replies = visible_replies(displayed(), since)
            except (OSError, ValueError, TypeError):
                if not indexed:
                    raise
                return read(path, since, replay=True)  # Discard the partial in-memory result and replay the source.
        # Replay is presentation-only and cannot be used to manufacture original order facts.
        return Said([(at, "") for at in sorted(display)], display), replies, min(display, default=None), set(display)
    said = [(stamp, text) for text, stamp in human_record._typed_stamped(path) if stamp]
    typed = {stamp for stamp, _ in said}
    said = [m for m in said[worker:] if not m[1].startswith(ask_audit.sub_brief())]
    said += [(stamp, text) for stamp, _, text in typed_messages.subagent_typed(path, since) if stamp]
    lines = [line.decode("utf-8", "replace") for line in obligations.native_tail(path, TAIL_BYTES)]
    first = next((m[1] for line in reversed(lines) if (m := re.search(r'"timestamp":\s*"([^"]+)"', line))), None)
    blocks, cached = [], []
    with contextlib.suppress(OSError, RuntimeError):  # a fold another program holds: the typed ones still go, and these with the next start
        cached = [(stamp, words, shown) for stamp, words, opens, shown in pasted(path) if not (worker and opens) and not words.startswith(ask_audit.sub_brief())]
        blocks = [(stamp, words) for stamp, words, _ in cached if stamp not in typed and words]
    mine = sorted((overview.when(stamp), text) for stamp, text in said + blocks)
    # Native human guards independently admit pasted-only text even when the typed reader kept
    # just image placeholders at this timestamp. Keep the authorization-reader text separate.
    raw = {overview.when(stamp): shown for stamp, _, shown in cached}
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("timestamp") and (text := display_words(row)):
            at = overview.when(row["timestamp"])
            if not worker or any(t == at for t, _ in mine):
                raw[at] = text
    known = {at for at, _ in mine}
    mine += [(at, "") for at in raw if at not in known]
    return (Said(sorted(m for m in mine if m[0].timestamp() >= since), {at: text for at, text in raw.items() if at.timestamp() >= since}), visible_replies(lines), overview.when(first) if first else None,
            {overview.when(stamp) for stamp, _ in blocks})


def asks(text):
    """{pull request: (the question, its data)} of each row, step or paragraph of a reply that asks him about one pull request and gives him the
    reply words in code marks, as in "Merge it? `merge 12` or `close 12`"; of the whole reply when it is about one alone. The bold one, the one under
    or behind "my pick", or the only one is ours, and a picture linked beside it is what he decides from. The print of the status is made of these, so
    it is not read."""
    out, header, text = {}, [], re.sub(r"```.*?(?:```|\Z)", "", text, flags=re.S)
    if "/overview/" in text:
        return out
    for part in re.split(r"\n\s*\n|\n(?=\s*(?:\||[-*\u2022]\s|\d+[.)]\s))", text):
        cells = [c.strip() for c in part.strip().strip("|").split("|")] if part.lstrip().startswith("|") else []
        header = cells and (header or cells)
        out.update(ask_of(part, cells, header))
    return out or ask_of(text)


def ask_of(part, cells=(), header=()):
    said = [m for n, m in enumerate(REPLY.finditer(part)) if n < 12]
    named = {int(n) for m in said for n in re.findall(r"(?<!\d)\d{3,6}(?!\d)", m[2])}
    looks = [{"name": m[1].strip("* ") or "the picture", "url": m[2]} for m in PICTURE.finditer(part)]
    bare = lambda some: re.sub(r"\[([^\]\n]*)\]\([^)\s]*\)", r"\1", PICTURE.sub("", REPLY.sub("", some))).replace("*", "")  # noqa: E731
    questions = re.findall(r"[^|?.!\n]*\?", bare(part))
    if len(named) != 1 or not questions:
        return {}
    column = next((cells[n] for n, title in enumerate(header) if "pick" in title.lower() and n < len(cells)), "")
    under = [m for m in REPLY.finditer(column)]
    ours = next((m for m in said if m[1]), None) or next((m for m in said if re.search(r"\bpick\W{0,5}(?:is\W{0,3})?$", part[:m.start()], re.I)), None) or next(
        (some[0] for some in (under, said) if len({m[2] for m in some}) == 1), None)
    asked_in = bare(next((c for c in cells if "?" in bare(c)), ""))
    why = cells[-1] if len(cells) > 3 and "`" not in cells[-1] else asked_in.rpartition("?")[2].strip(" ,;")
    options = {m[2]: (m[3] or m[4] or "").strip() for m in reversed(said)}  # said twice: what the first one says it does
    return {named.pop(): (" ".join(questions[-1].split()).lstrip("#-0123456789.) "), {
        "options": [{"reply": reply, "effect": options[reply]} for reply in dict.fromkeys(m[2] for m in said)], "pick": ours[2] if ours else "",
        **({"why": why} if why else {}), **({"look": looks} if looks else {})})}


def facts(path, root, profile, project, said, ends, whole, sent, dictated=frozenset()):
    """[(profile, row)] of what is not in SENT: each message, and its answer once that is there."""
    import obligations
    session, machine, out = Path(path).stem, record_sync.me(), []
    if not said:
        return out
    display = getattr(said, "display", {})
    for at, text in said:
        own = ident(session, at, "said")
        shown = display.get(at, text)
        where, name = home(shown, profile, project)
        if not name:
            continue
        base = {"project": name, "session": session, "machine": machine, "data": "{}"}
        original = his(text)
        original_where, original_name = home(original, profile, project) if original and original != shown else (where, name)
        original_base = {**base, "project": original_name}
        if own not in sent and original:
            named = [] if boundaries.names_other(original, original_where) else numbers(original, root, original_where, original_name)
            before = [t for t, _ in ends if t < at and (not isinstance(ends, Replies) or t in ends.completed)]
            mark = obligations.DICTATED if at in dictated else ""
            out.append((original_where, {"id": own, "kind": "said", "at": at.isoformat(), "prs": "{" + ",".join(map(str, named)) + "}", "words": mark + kept(original, original_where, machine),
                                "reply_to": ident(session, before[-1], "reply") if before else None, **original_base}))
        # Preserve the original authorization facts' per-question ID and first-final join.
        # The separate display attribution below also respects every intervening input.
        told = next(((t, words) for t, words in ends if t > at and
                     (not isinstance(ends, Replies) or t in ends.completed)), None) if whole and at >= whole else None
        if original and told and answer_of(own) not in sent:
            out.append((original_where, {**original_base, "id": answer_of(own), "kind": "replied", "at": told[0].isoformat(),
                                        "prs": "{}", "reply_to": own, "words": kept(told[1], original_where, machine)}))
        correction = str(uuid.uuid5(overview.FACTS, f"{own}|display-v1|{shown}"))
        if shown and (shown != original or not original) and correction not in sent:
            out.append((where, {**base, "id": correction, "kind": "said", "at": at.isoformat(), "prs": "{}", "reply_to": None,
                                "words": kept(shown, where, machine), "data": json.dumps({"replaces": own, "display_only": True})}))
    # Keep each actual reply once. Only the newest human input before it can be an automatic target, and any other input cuts the link.
    inputs = getattr(ends, "boundaries", set()) | {at for at, _ in said}
    for at, text in ends:
        own = reply_ident(session, at, text)
        final = at in ends.completed if isinstance(ends, Replies) else True
        if final:
            own = str(uuid.uuid5(overview.FACTS, f"{own}|display-final-v1"))
        if not project or own in sent:
            continue
        before = max((t for t in inputs if t < at), default=None)
        target = next(((t, words) for t, words in reversed(said) if t == before), None) if whole and before and before >= whole else None
        if not target:
            continue
        where, name = home(display.get(target[0], target[1]), profile, project)
        if not name:
            continue
        question = ident(session, target[0], "said")
        data = {"final": final, "question": question, "display_only": True}
        first_final = next(((t, words) for t, words in ends if t > target[0] and
                           (not isinstance(ends, Replies) or t in ends.completed)), None)
        if final and his(target[1]) and first_final == (at, text) and reply_ident(session, at, text) not in sent:
            continue  # The unchanged legacy answer already supplies this exact visible final.
        if final and reply_ident(session, at, text) in sent:
            data["replaces"] = reply_ident(session, at, text)
        out.append((where, {"id": own, "kind": "replied", "at": at.isoformat(), "project": name, "session": session, "machine": machine,
                            "prs": "{}", "reply_to": None,
                            "words": kept(text, where, machine), "data": json.dumps(data)}))
    # What we asked him in a chat he types in is a question on the status until he answers or its lead looks again (the view shows open ones alone).
    legacy_inputs = {at for at, text in said if his(text)}
    for at, text in ends if legacy_inputs and project else ():
        if (isinstance(ends, Replies) and at not in ends.completed or
                max((t for t in inputs if t < at), default=None) not in legacy_inputs):
            continue
        for number, (question, data) in (asks(text) if at.timestamp() >= time.time() - BACK_S else {}).items():
            own = ident(session, at, f"asked {number}")
            if own not in sent and not record_sync.private(json.dumps(data, ensure_ascii=False), profile):
                out.append((profile, {"id": own, "kind": "asked", "at": at.isoformat(), "project": project, "prs": "{" + str(number) + "}", "reply_to": ident(session, at, "reply"),
                                      "words": kept(question, profile, machine), "session": session, "machine": machine, "data": json.dumps(data, ensure_ascii=False)}))
    return out


def send(profile):
    """What waits for this database goes now. Another sender may hold the list: then once more."""
    for _ in range(5):
        with contextlib.suppress(db.Away, db.Wrong):
            db.tell_refused(db.send_waiting(profile)[1])
        if not db.kept(db.waiting_room(profile)):
            return
        time.sleep(1)


def run(given):
    """Writes each fact of this chat that did not go yet. True when nothing of the message is missing, so its saved file may go."""
    import obligations
    path, there = str(given.get("transcript_path") or ""), [p for p in db.services().sections() if db.holds(p, "hook")]
    if not there or not path:  # no database on this machine, or none for his words
        return True
    root = Path(obligations._root(given.get("cwd")))
    profile, project = db.profile_here(root), None
    with contextlib.suppress(ValueError):
        project = record_sync.project(root)
    # One list for all profiles: a chat that moved to another folder keeps each message where it was typed.
    memory = db.private(db.waiting_room(profile).parent, "facts") / f"{Path(path).stem}.json"
    try:
        sent = set(json.loads(memory.read_text()))
    except (OSError, ValueError):
        sent = set()
    typed_at, flat = given.get("at"), lambda text: " ".join(text.split())
    end = (typed_at or time.time()) + ROW_S
    while True:
        said, ends, whole, dictated = read(path, time.time() - BACK_S)
        if typed_at:
            seen = any(t.timestamp() >= typed_at - 3 or t.timestamp() >= typed_at - 60 and flat(text) == flat(obligations.PASTE_MARK.sub(" ", given["prompt"])) for t, text in said)
        # read() already proved these inputs human. Display has no size cap; PR/order parsing retains his() and its guards.
        said = Said([(t, text) for t, text in said if t in said.display or overview.display_human(text)], said.display)
        if not typed_at:
            seen = flat(given["reply"]) in (flat(text) for _, text in ends) or all(answer_of(ident(Path(path).stem, t, "said")) in sent for t, _ in said)
        if seen or time.time() >= end:
            break
        time.sleep(1)
    with db.one_line():  # many messages at once ask which pull requests are open and go out: one connection
        new = [(where, row) for where, row in facts(path, root, profile, project, said, ends, whole, sent, dictated) if where in there]
        keep(new, memory, sent)
    return bool(seen or typed_at and time.time() - typed_at > GIVE_UP_S)


def keep(new, memory, sent):
    """Puts the new facts on the waiting list, notes them as sent from here, and sends."""
    for where, row in new:
        db.keep(db.waiting_room(where), {"verb": "add", "what": "fact", "login": db.login_for(where, "hook"), "values": row})
    if new:
        atomic_file.write_text(memory, json.dumps(sorted(sent | {row["id"] for _, row in new})), mode=0o600)
        for old in memory.parent.glob("*.json"):
            with contextlib.suppress(OSError):
                if time.time() - old.stat().st_mtime > BACK_S:
                    old.unlink()
    for where in {where for where, _ in new}:
        send(where)


def main():
    data = json.load(sys.stdin)
    if run(data) and data.get("kept"):
        import obligations
        obligations.took(data["kept"], "fact")


if __name__ == "__main__":
    main()
