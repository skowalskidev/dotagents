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


def his(text):
    """His words as they are kept, "" for a brief or a report of an agent that stands in the chat as if typed."""
    if not pr_status.his_words(text) or pr_status.AGENT_OPENING.match(text):
        return ""
    return re.sub(r"[ \t]*[\u2500-\u257f][\u2500-\u257f \t]*", " ", text).strip()  # the lines of a table copied from the terminal


def finals(lines):
    """[(time, text)] of the last reply of each turn in these lines of a chat, oldest first."""
    out = []
    for line in lines:
        if '"end_turn"' not in line or '"assistant"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        message = row.get("message") or {}
        text = typed_messages.part_text(message.get("content")).strip()
        if row.get("type") == "assistant" and message.get("stop_reason") == "end_turn" and not row.get("isSidechain") and text and row.get("timestamp"):
            out.append((overview.when(row["timestamp"]), text))
    return sorted(out)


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
    if row.get("timestamp") and (words := ask_audit.his_words(row)):
        streams.append("pasted", json.dumps([row["timestamp"], words, not state["began"]]) + "\n")
    state["began"] = True
    return state


def pasted(path):
    """[(ISO time, words, the chat's first message)] of his messages, his pastes included. Only what was appended is read again."""
    _, streams = transcript_index.fold(path, "pasted", "2", lambda: {"began": False}, paste_step, ("pasted",), budget_s=ROW_S)
    return [json.loads(line) for line in streams.lines("pasted")]


def read(path, since):
    """(his messages since then, the last replies, from when on the replies are whole, the times of the messages that are pasted text or a line of ours)."""
    import ask_audit
    import human_record
    import obligations
    said = [(stamp, text) for text, stamp in human_record._typed_stamped(path) if stamp]
    typed = {stamp for stamp, _ in said}
    worker = Path(path).stem in ask_audit.worker_chats()  # a launcher's chat opens with an agent's brief
    said = [m for m in said[worker:] if not m[1].startswith(ask_audit.sub_brief())]
    said += [(stamp, text) for stamp, _, text in typed_messages.subagent_typed(path, since) if stamp]
    lines = [line.decode("utf-8", "replace") for line in obligations.native_tail(path, TAIL_BYTES)]
    first = next((m[1] for line in reversed(lines) if (m := re.search(r'"timestamp":\s*"([^"]+)"', line))), None)
    blocks = []
    with contextlib.suppress(OSError, RuntimeError):  # a fold another program holds: the typed ones still go, and these with the next start
        blocks = [(stamp, words) for stamp, words, opens in pasted(path) if stamp not in typed and not (worker and opens) and not words.startswith(ask_audit.sub_brief())]
    mine = sorted((overview.when(stamp), text) for stamp, text in said + blocks)
    return ([m for m in mine if m[0].timestamp() >= since], finals(lines), overview.when(first) if first else None,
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
    for at, text in said:
        own = ident(session, at, "said")
        told = next(((t, words) for t, words in ends if t > at), None) if whole and at >= whole else None
        where, name = home(text, profile, project)
        if not name or own in sent and (not told or answer_of(own) in sent):
            continue
        base = {"project": name, "session": session, "machine": machine, "data": "{}"}
        if own not in sent:
            named = [] if boundaries.names_other(text, where) else numbers(text, root, where, name)
            before = [t for t, _ in ends if t < at]
            mark = obligations.DICTATED if at in dictated else ""
            out.append((where, {"id": own, "kind": "said", "at": at.isoformat(), "prs": "{" + ",".join(map(str, named)) + "}", "words": mark + kept(text, where, machine),
                                "reply_to": ident(session, before[-1], "reply") if before else None, **base}))
        if told and answer_of(own) not in sent:
            out.append((where, {"id": answer_of(own), "kind": "replied", "at": told[0].isoformat(), "prs": "{}", "reply_to": own,
                                "words": kept(told[1], where, machine), **base}))
    # What we asked him in a chat he types in is a question on the status until he answers or its lead looks again (the view shows open ones alone).
    for at, text in ends if said and project else ():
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
        said = [(t, words) for t, text in said if (words := his(text))]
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


if __name__ == "__main__":
    data = json.load(sys.stdin)
    if run(data) and data.get("kept"):
        import obligations
        obligations.took(data["kept"], "fact")
