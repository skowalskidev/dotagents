#!/usr/bin/env python3
"""His messages behind a row, whole and word for word, for whoever takes the work over or takes it up again later.

Simon, 28 Dec 2026: "make sure that you pass on. Like verbatim all of the raw inputs ... it should be saved raw, such that it can be passed on." A row that
was put off held an agent's summary and none of his words. The record of open work keeps the messages he typed whole. So a row that is put off or handed over
names them (`words`), and they stand together in one private file outside every checkout, in the folder of the row's profile. A machine that lacks one of
them keeps its id and names it in the file as missing.
"""
import gzip
import os
import re
import sys
import time
import zlib
from pathlib import Path

FOR_HIM = re.compile(r"\b(?:Simon|he) (?:has )?(?:asked|typed|ordered|wants|wanted|said|says)\b|\b(?:his|Simon's) (?:own )?(?:words?|orders?|asks?|wish(?:es)?|messages?)\b", re.I)
PULL = re.compile(r"(?:#|\bpull/)(\d{2,6})\b")
NUMBER = re.compile(r"(?<![\w.,$€-])(?!20[23]\d\b)(\d{3,6})(?![\w%-]|[.,]\d)")  # "4100" alone, in a message of his; no year, price or date
MESSAGE = re.compile(r"work-ask-[0-9a-f]{12}")
BY_HAND = ("promise", "request", "plan", "handoff")  # the sources an agent writes; every other one is a program's, and carries out no ask of his
NOT_HIS = "none"  # --words "none: <why>": this row carries out no ask of his
COMMON = set("""about after again also always and anything because been before being both could does doing done each even every everything from going have here into
    just like make maybe more most much need only other over please really same should simon some something still such sure than that their them then there these
    they thing think this those through very want wanted wants asked said says ordered typed well were what when where which while will with would your yours""".split())
HEAD = re.compile(r"^## (work-ask-[\w-]+), typed .*$", re.M)
ROW = re.compile(r"\b(?:work-ask-[0-9a-f]{12}(?:-\d+)?|p[0-9a-f]{6})\b")
KEPT_DAYS = 30
LONG = 8


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def base():
    state = os.environ.get("DECISION_LEDGER_HOME")  # a test's own state never reaches the real folder
    return Path(state) / "raw-words" if state else Path.home() / ".local/state/agents/raw-words"


def folder(root):
    """One folder for each profile: words about work and personal words never lie side by side."""
    import boundaries
    return base() / safe(boundaries.profile_of(boundaries.origin(root), str(root)))


# This list knows only the messages typed in its own project's chats, and nothing here looks into another one.
ELSEWHERE = "If he typed it in another project's chat, keep this row in that project's list (--root <project>), where his message stands."


def named(text):
    """What --words says: ids, or (none, the reason)."""
    if re.match(NOT_HIS + r"\b", text.strip(), re.I):
        return [NOT_HIS, text.strip()[len(NOT_HIS):].strip(" :,.-")]
    return [w.strip() for w in text.split(",") if w.strip()]


def whole_messages(items):
    """His messages by id: each row that is one, an old row without parts included."""
    return {i: r for i, r in items.items() if his_message(r) and not r.get("part")}


def his_message(row):
    return row.get("part") is not None or bool(MESSAGE.fullmatch(str(row.get("id") or "")))


def typed_at(message):
    return (message.get("source_message") or {}).get("at") or message.get("ts") or 0


def content(text):
    return {re.sub(r"(?<=\w{4})(?:ing|ed|s)$", "", w) for w in re.findall(r"[a-z]{4,}", str(text or "").lower()) if w not in COMMON}


def matches(row, messages):
    """(strong, all): his messages by the words they share with the row, the best first, for the proposals of a refusal and never for a link. A shared word
    weighs more the fewer messages have it, and the sum is divided by the root of the message's length (cosine normalisation), so a long message is no match for
    everything. Strong is half of the row's words, three at least, two of them rare, in a message of at most LONG times as many words as they share."""
    mine, words = content(row.get("item")), {i: content(r["item"]) for i, r in messages.items()}
    count = {w: sum(w in one for one in words.values()) for w in mine}
    rare = {w for w in mine if 0 < count[w] <= max(2, len(messages) // 50)}
    score = {i: sum(1 / count[w] for w in rare & one) / max(1, len(one)) ** 0.5 for i, one in words.items()}
    best = [i for i in sorted(score, key=score.get, reverse=True) if score[i]]
    shared = {i: len(mine & words[i]) for i in best}
    return [i for i in best if shared[i] >= max(3, len(mine) / 2, len(words[i]) / LONG) and len(rare & words[i]) > 1], best


def behind(row, items, ids=()):
    """Ids of his messages behind this row, oldest first: the one it is a part of, or is, those it names already or now, and those about its
    pull requests. Shared words link nothing: a wrong order is worse than none (28 Dec 2026: one long message fitted five rows). An id that the row holds and this machine lacks stays, at the end."""
    messages = whole_messages(items)
    unknown = [i for i in ids if i not in messages and i not in (row.get("words") or ())]
    if unknown and messages:
        raise SystemExit(f"--words: {', '.join(unknown)} is no message he typed; each id is work-ask-... without a part number. {ELSEWHERE}")
    stays = [*(row.get("words") or ()), *ids]
    if his_message(row):
        stays.append(row["id"].rpartition("-")[0] if row.get("part") else row["id"])
    about = {str(n) for n in (row.get("pr"), *((row.get("after") or {}).get("prs") or ()), *PULL.findall(str(row.get("item") or ""))) if n}
    found = {i for i, r in messages.items() if about & {*PULL.findall(r["item"]), *NUMBER.findall(r["item"])}}
    found |= {r["id"].rpartition("-")[0] for r in items.values() if r.get("part") and str(r.get("pr") or "") in about} & set(messages)
    here = sorted((found | set(stays)) & set(messages), key=lambda i: typed_at(messages[i]))
    return here + [i for i in dict.fromkeys(stays) if i not in messages]


def line(message):
    return f"{message['id']} | {time.strftime('%d %b %H:%M', time.localtime(typed_at(message)))} | {' '.join(message['item'].split())[:100]}"


def near(row, items, ids=()):
    """Up to three messages that share a rare word with the row and are not linked, a line each."""
    messages = whole_messages(items)
    return [line(messages[i]) for i in matches(row, messages)[1] if i not in ids][:3]


def needed(row, items, ids=(), refuse=True, by_hand=False):
    """Ids of his messages for a row that is put off or handed over; [] for work that carries out no ask of his. A row that an agent wrote by hand and that
    says it is for him, or shares much with a message of his, is refused once while nothing is linked: the agent names the messages, or says why it is none."""
    if NOT_HIS in ids:
        if his_message(row):
            raise SystemExit(f"--words {NOT_HIS}: {row['id']} is his own message")
        if not ids[1]:
            raise SystemExit(f'--words {NOT_HIS} needs a reason: --words "{NOT_HIS}: <why he asked for no part of it>"')
        return []
    if row.get("no_words") and not ids:
        return []
    found, messages = behind(row, items, ids), whole_messages(items)
    if found or not refuse or not messages or not (by_hand or row.get("source") in BY_HAND) or not (FOR_HIM.search(str(row.get("item") or "")) or matches(row, messages)[0]):
        return found
    choices = near(row, items)
    raise SystemExit("\n".join([f"{row.get('id') or 'add'}: not saved. This looks like work for an ask of his, and none of his messages is linked. Run it again with one of these:"]
                               + [f"  --words {c}" for c in choices] + ["  --words <id>,<id> for more than one" if choices else "  --words <id> of each message of his on it"]
                               + [f'  --words "{NOT_HIS}: <why>" when he asked for no part of it', ELSEWHERE]))


def sections(path):
    """What a file holds already, by message id."""
    try:
        parts = HEAD.split(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {i: text.strip("\n") for i, text in zip(parts[1::2], parts[2::2])}


def write(root, row, items, ids):
    """(path, the ids whose words are not here): the one file with these messages whole. It is a copy, written again whenever somebody asks; words that an
    earlier copy has and this machine's record lacks stay in it."""
    path, messages = folder(root) / f"{safe(row['id'])}.md", whole_messages(items)
    before, missing = sections(path), []
    text = [f"# His messages behind {row['id']}, whole and word for word", f"The work: {' '.join(str(row.get('item') or '').split())}", ""]
    for i in ids:
        if i in messages:
            text += [f"## {i}, typed {time.strftime('%d %b %Y %H:%M %z', time.localtime(typed_at(messages[i])))}" + ("" if messages[i].get("source_message") else ", from an old row that may hold only its start"), "", messages[i]["item"], ""]
        elif i in before:
            text += [f"## {i}, typed earlier: from the last copy of this file", "", before[i], ""]
        else:
            missing.append(i)
            text += [f"## {i}: NOT ON THIS MACHINE", "", f"His message is missing here. On the machine that has it, `obligations.py words {row['id']}` writes it.", ""]
    import atomic_file
    for one in (base(), path.parent):
        one.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_file.write_text(path, "\n".join(text), encoding="utf-8", mode=0o600)
    return path, missing


def along(text, root):
    """A message or brief for another agent that names a row takes the link to his words along. Whatever fails here, the message goes out as it is."""
    try:
        import obligations
        idents = [i for i in dict.fromkeys(ROW.findall(text)) if f"words {i}" not in text]
        items = obligations.store_state(root)[0] if idents else {}
        for row in [items[i] for i in idents if i in items]:
            ids = needed(row, items, refuse=False) if row.get("words") or his_message(row) else []
            if ids:
                text += f"\nHis words on {row['id']}, whole: {write(root, row, items, ids)[0]} (on another machine: obligations.py words {row['id']})"
    except (Exception, SystemExit):
        pass
    return text


def record(root):
    """Every row of a project, those that the clean-up moved to this machine's archive included. An archive file that is broken is named and left out."""
    import obligations
    import record_sync
    import state_retention
    rows = []
    for path in sorted((state_retention.ARCHIVE / state_retention.slug(Path(root))).glob("obligations-*.gz")):
        try:
            with gzip.open(path, "rt", encoding="utf-8") as lines:
                for one in lines:
                    rows += [r for r in [record_sync.row_of(one)] if r]
        except (OSError, EOFError, ValueError, zlib.error) as err:
            print(f"raw words: {path} can't be read to its end ({type(err).__name__}); copies whose words stand only there stay", file=sys.stderr)
    return obligations.state_of([*rows, *obligations.store_rows(root)])[0]


def prune(roots, now, dry=False):
    """Files untouched for 30 days whose row is closed go, when the record has each of their messages whole; any other file stays."""
    old = [f for f in (*base().glob("*.md"), *base().glob("*/*.md")) if now - f.stat().st_mtime > KEPT_DAYS * 86400]
    gone = []
    for root in roots if old else ():
        items = record(root)
        rows, messages = {safe(i): r for i, r in items.items()}, whole_messages(items)
        for f in [f for f in old if f not in gone and rows.get(f.stem, {}).get("state") not in (None, "open", "blocked")]:
            text = f.read_text(encoding="utf-8")
            ids = HEAD.findall(text)
            if ids and all(i in messages and messages[i]["item"] in text for i in ids):
                gone.append(f)
                if not dry:
                    f.unlink()
    return [f.name for f in gone]
