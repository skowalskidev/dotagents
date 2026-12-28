#!/usr/bin/env python3
"""His messages behind a row, whole and word for word, for whoever takes the work over or takes it up again later.

Simon, 28 Dec 2026: "make sure that you pass on. Like verbatim all of the raw inputs ... it should be saved raw, such that it can be passed on." A row that
was put off held an agent's summary and none of his words. The record of open work already keeps each message he typed whole, on every machine. So a row that is
put off or handed over names them all (`words`), and they stand together in one private file outside every checkout, which each machine can write again.
"""
import os
import re
import time
from pathlib import Path

FOR_HIM = re.compile(r"\bSimon\b|\bhis (?:own )?(?:words?|orders?|asks?|wish(?:es)?|messages?)\b|\bhe (?:asked|typed|ordered|wants|wanted|said|says)\b", re.I)
NUMBER = re.compile(r"(?<![\w.])#?(\d{3,6})(?![\w%])")
NOT_HIS = "none"  # --words none: this row carries out no ask of his


def folder():
    state = os.environ.get("DECISION_LEDGER_HOME")  # a test's own state never reaches the real folder
    return Path(state) / "raw-words" if state else Path.home() / ".local/state/agents/raw-words"


def whole_messages(items):
    return {i: r for i, r in items.items() if r.get("part") == 0 and r.get("source_message")}


def behind(row, items, named=()):
    """Ids of his messages behind this row, oldest first: the one it is a part of, those it names already or now, and those about its pull request."""
    messages = whole_messages(items)
    unknown = [i for i in named if i not in messages]
    if unknown:
        raise SystemExit(f"--words: {', '.join(unknown)} is no message he typed; each id is work-ask-... without a part number")
    ids = {row["id"].rpartition("-")[0] if row.get("part") else row["id"], *(row.get("words") or ()), *named}
    text = str(row.get("item") or "")
    about = {str(row["pr"])} if row.get("pr") else set(re.findall(r"#(\d{3,6})\b", text))
    ids |= {i for i, r in messages.items() if about & set(NUMBER.findall(r["item"]))}
    return sorted(ids & set(messages), key=lambda i: messages[i]["source_message"]["at"])


def nearest(row, items, count=3):
    """The messages that share the most rare words with the row, for the refusal: an agent picks, the program doesn't guess."""
    messages = whole_messages(items)
    words = {i: set(re.findall(r"[a-z]{4,}", r["item"].lower())) for i, r in messages.items()}
    mine = set(re.findall(r"[a-z]{4,}", str(row.get("item") or "").lower()))
    in_how_many = {w: sum(w in one for one in words.values()) for w in mine}
    score = {i: sum(1 / in_how_many[w] for w in mine & one) for i, one in words.items()}
    return [messages[i] for i in sorted(score, key=score.get, reverse=True)[:count] if score[i]]


def line(message):
    return f"{message['id']} | {time.strftime('%d %b %H:%M', time.localtime(message['source_message']['at']))} | {' '.join(message['item'].split())[:100]}"


def needed(row, items, named=()):
    """Ids of his messages for a row that is put off or handed over; [] for work that carries out no ask of his. A row for his ask whose
    messages can't be found is refused, with the nearest ones to choose from."""
    if NOT_HIS in named:
        if row.get("part") is not None:
            raise SystemExit(f"--words {NOT_HIS}: {row['id']} is his own message")
        return []
    ids = behind(row, items, named)
    if ids or row.get("part") is not None or not FOR_HIM.search(str(row.get("item") or "")):
        return ids
    raise SystemExit("\n".join([f"{row.get('id') or 'add'}: this is work for an ask of his, and none of his messages stands with it. Name every one: --words <id>[,<id>], "
                                f"or --words {NOT_HIS} when he asked for no part of it. Nearest:"] + ["  " + line(m) for m in nearest(row, items)]))


def write(row, items, ids=None):
    """The one file with these messages whole. It is a copy: the record holds the words, so it is written again whenever somebody asks."""
    ids = row.get("words") or [] if ids is None else ids
    messages = whole_messages(items)
    here = [messages[i] for i in ids if i in messages]
    if not here:
        return None
    path = folder() / f"{re.sub(r'[^A-Za-z0-9._-]', '_', row['id'])}.md"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = [f"# His messages behind {row['id']}, whole and word for word", f"The work: {' '.join(str(row.get('item') or '').split())}", ""]
    for m in here:
        text += [f"## {m['id']}, typed {time.strftime('%d %b %Y %H:%M %z', time.localtime(m['source_message']['at']))}", "", m["item"], ""]
    half = path.with_suffix(".half")
    with open(os.open(half, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as out:
        out.write("\n".join(text))
    os.replace(half, path)
    return path
