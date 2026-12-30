#!/usr/bin/env python3
"""One pass over the old rows of the to-do list: what is really open stays, each once.

WHY (30 Dec 2026): the list held thousands of rows for a few hundred open things. One message stood twice (a resumed chat's copy), stood
again under the older path's `ask-` id, and work that was merged long ago was still asked for.

  backlog.py --root DIR --dry-run --out DIR [--judged FILE]   reads only: the list of what would close (close-list.json and .md) and
                                                              what a reading agent still has to judge (candidates.jsonl)
  backlog.py apply LIST                                       copies the store first, then closes exactly the rows of that list
  backlog.py undo LIST                                        opens again exactly what apply closed

Without a new judgement the list holds: the same message twice (same words, same moment); a prompt the chat file marks as a program's; an
ask the audit's own reading agent has already judged finished on proof its code accepted (every word of the row, no open ask in it); and a
row that holds only the audit's verdict word, which gets his message back or closes while his message stands elsewhere. Every other close
is a line of a reading agent in --judged ({"id", "why", "proof"}), and only for a row that was offered as a candidate; {"id", "keep"} holds
a row open against any of these. No word decides a close; no line means open.
Nothing is deleted: a closed row keeps its text, gets its reason and can be opened again."""
# mainstream: {"capability":"ask-audit","option":"Python standard library","selected":"Python standard library","adoption":{"kind":"official","value":"Python Software Foundation","source":"https://docs.python.org/3/library/json.html"},"maintenance":{"at":"2026-12-08","source":"https://www.python.org/downloads/","event":"Python 3.15.3 released 2026-12-08"},"decision":{"kind":"extend"}}
import argparse
import difflib
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ask_audit  # noqa: E402
import atomic_file  # noqa: E402
import auditor  # noqa: E402
import obligations  # noqa: E402

BY = "backlog"  # on each close row of this pass: the daily list counts them apart, and undo knows its own
SAME_S = ask_audit.TWIN_S  # one message read twice in its chat: the same words this close
AT_ONCE_S = 2  # two rows written together are one reading, when no chat can show it
COPY_S = ask_audit.SAME_S  # and in another chat, a resumed one's copy: the same moment
SHOWN = 200  # the reading agent judges a whole message only when it saw all of it
REPORT_BEFORE_S = 2 * 86400  # a report's pull requests that all ended long before it are not what it waits for
SAMPLE = 40
LIVE = ("open", "blocked")
LINK = re.compile(r"https?://\S+")
PR = re.compile(r"(?:(?<![\w&])#|/pull/)(\d{2,6})\b")
CODE_KINDS = ("double", "not his", "audit", "verdict word", "his words back")


def sha(text):
    return hashlib.sha256(" ".join(str(text).split()).encode()).hexdigest()[:16]


def listed_sha(ident, text):
    """What a list remembers of a row's words: of a ledger ask the 200 characters its id is made of."""
    return sha(" ".join(str(text).split())[:200] if ident.startswith("ask-") else text)


def message_of(ident, row):
    """The message id of a row of his message: its own for the whole message, the part before the number for a part."""
    return ident.rpartition("-")[0] if row.get("part") else ident


def messages(items):
    """{message id: {"rows": {id: row}, "text", "at", "sid"}} of every message of his that has a row, in every state."""
    out = {}
    for ident, row in items.items():
        if ident.startswith("work-ask-") and isinstance(row.get("source_message"), dict) and "part" in row:
            got = out.setdefault(message_of(ident, row), {"rows": {}})
            got["rows"][ident] = row
    for ident, got in out.items():
        whole = got["rows"].get(ident) or min(got["rows"].values(), key=lambda r: r["part"])
        said = whole["source_message"]
        got.update(at=said.get("at") or 0, sid=said.get("session") or "", transcript=said.get("transcript") or "",
                   text=whole["item"] if not whole.get("part") else "\n".join(r["item"] for r in got["rows"].values()))
    return out


def same_messages(msgs, one=None):
    """[[message id]] of the messages that are one message listed again, the one to keep first: the one somebody has worked on.
    `one(a, b)`: whether two of the same chat are one message of his, not the same word sent twice."""
    groups = {}
    for ident, m in msgs.items():
        groups.setdefault(ask_audit.flat(m["text"]), []).append(ident)
    out = []
    for ids in groups.values():
        ids.sort(key=lambda i: msgs[i]["at"])
        run = [ids[0]]
        for i in ids[1:]:
            a, c = msgs[run[-1]], msgs[i]
            if c["at"] - a["at"] <= (SAME_S if c["sid"] == a["sid"] else COPY_S) and (c["sid"] != a["sid"] or not one or one(a, c)):
                run.append(i)
                continue
            out.append(run)
            run = [i]
        out.append(run)
    worked = lambda i: sum(r["state"] in ("closed", "blocked") for r in msgs[i]["rows"].values())  # noqa: E731
    return [sorted(run, key=lambda i: (-worked(i), msgs[i]["at"], i)) for run in out if len(run) > 1]


def holders(text, message, states=(*LIVE, "closed")):
    """The rows of this message whose words hold this text and are in one of these states. A superseded or withdrawn row stands for
    nothing. Empty when a sentence of the text is in none of them."""
    standing = {i: ask_audit.flat(r["item"]) for i, r in message["rows"].items() if r["state"] in states}
    found = []
    for sentence in filter(None, (ask_audit.flat(s) for s in str(text).split("\n"))):
        hit = sorted((i for i, words in standing.items() if f" {sentence} " in f" {words} "), key=lambda i: standing[i] != sentence)
        if not hit:
            return []
        found.append(hit[0])
    return list(dict.fromkeys(found))


def shut(text, message):
    """The closed rows of this message that are a piece of this text. Such a text is no double: what it asks may stand nowhere open."""
    want = f" {ask_audit.flat(text)} "
    return [i for i, r in message["rows"].items() if r["state"] == "closed" and not verdict_word(r, message)
            and ask_audit.flat(r["item"]) and f" {ask_audit.flat(r['item'])} " in want]


def doubles(msgs, one=None):
    """{row id: (the row it is kept as, why, the rows that hold it, whether one of those is closed)} for each open row of a copy
    whose words the kept message holds."""
    out = {}
    for keep, *copies in same_messages(msgs, one):
        for copy in copies:
            for ident, row in msgs[copy]["rows"].items():
                if row["state"] not in LIVE or verdict_word(row, msgs[copy]):  # the audit's word is not his: nothing is its twin
                    continue
                opened, closed = holders(row["item"], msgs[keep], LIVE), shut(row["item"], msgs[keep])
                if opened and not closed:
                    out[ident] = (opened[0], f"the same message stands as {keep}", opened, False)
                elif kept := holders(row["item"], msgs[keep]):
                    out[ident] = (kept[0], f"the same message stands as {keep}", closed or kept, True)
    return out


def verdict_word(row, message):
    """A part whose whole text is one of the audit's verdict words ("done", "missing") and not his message: the audit wrote its verdict
    where his sentence belongs (30 Dec 2026, bin/ask_audit.py every_sentence)."""
    word = str(row.get("item") or "").strip()
    return bool(row.get("part")) and word in ask_audit.STATES and word != ask_audit.flat(message["text"])


def ledger_rows(root, items, overrides, now):
    """{id: row} of the open asks only the intent ledger holds, as `open` lists them."""
    text = obligations._ledger_text(root)
    out = {}
    for a in obligations.ask_verdicts(obligations.ledger_asks(text, follow_up=True), text, now, overrides):
        over = overrides.get(a["id"]) or {}
        if a["verdict"] == "none" and over.get("t") != "close":
            out[a["id"]] = {"item": a["ask"], "at": a["ts"], "sid": a["session"], "state": "blocked" if over.get("t") == "block" else "open"}
    return out


def twin_message(ask, by_time, msgs=None, one=None):
    """The message of the newer path that this ledger ask is part of: typed within obligations.LATE_S of it, holding its words."""
    want = ask_audit.flat(ask["item"].removeprefix(obligations.DICTATED))
    near = sorted((abs(at - ask["at"]), sid != ask["sid"], ident, text) for at, sid, ident, text in by_time
                  if abs(at - ask["at"]) <= (obligations.LATE_S if sid == ask["sid"] else COPY_S))
    said = {"sid": ask["sid"], "transcript": "", "text": ask["item"], "at": ask["at"]}
    return next((ident for _, other, ident, text in near if want and f" {want} " in f" {text} " and (other or not one or one(said, msgs[ident]))), "")


def together(said, rows):
    """Whether these rows hold the text where it stands, not word by word: all but a tenth of its words lie in runs of three or more
    (or a whole shorter row) that one of them has too."""
    said = said.split()
    covered = [False] * len(said)
    for row in rows:
        words = ask_audit.flat(row).split()
        for at, _, size in difflib.SequenceMatcher(None, said, words, autojunk=False).get_matching_blocks():
            if size and size >= min(3, len(words), len(said)):
                covered[at:at + size] = [True] * size
    return covered.count(False) <= len(said) // 10


def twins(asks, msgs, one=None):
    """{ask id: (where it is kept, why, the rows that hold it, whether one of those is closed)}: a ledger ask whose message has a row
    of its own, or the same ask of a resumed chat's copy."""
    by_time = [(m["at"], m["sid"], i, ask_audit.flat(m["text"])) for i, m in msgs.items()]
    out, first = {}, {}
    for ident, a in sorted(asks.items(), key=lambda kv: (kv[1]["at"], kv[0])):
        message = twin_message(a, by_time, msgs, one)
        said = ask_audit.flat(a["item"].removeprefix(obligations.DICTATED))
        words = set(said.split())
        rows = msgs[message]["rows"] if message else {}  # each word of the ask stands in a row of the message
        held = lambda states: words <= set(" ".join(ask_audit.flat(r["item"]) for r in rows.values() if r["state"] in states).split())  # noqa: E731
        if message and held((*LIVE, "closed")):
            closed = shut(said, msgs[message])
            live = {i: f" {ask_audit.flat(r['item'])} " for i, r in rows.items() if r["state"] in LIVE}
            # the rows that are a piece of the ask or hold it whole; where its words lie scattered, every row that shares one
            opened = [i for i, w in live.items() if w in f" {said} " or f" {said} " in w] or [i for i, w in live.items() if words & set(w.split())]
            gone = not held(LIVE) or bool(closed)
            kept = closed or [i for i, r in rows.items() if r["state"] == "closed" and words & set(ask_audit.flat(r["item"]).split())]
            if gone or together(said, [rows[i]["item"] for i in opened]):
                out[ident] = (message, f"the newer path holds this message as {message}", kept if gone else opened, gone)
                continue
        key = (round(a["at"]), ask_audit.flat(a["item"]))
        if key in first and first[key][1] != a["sid"]:
            out[ident] = (first[key][0], f"the same ask of the same second stands as {first[key][0]}", [first[key][0]], False)
        else:
            first[key] = (ident, a["sid"])
    return out


# ------------------------------------------------------------------------------------------- what the chats themselves say
def chat_file(sid, named=""):
    if named and Path(named).is_file():
        return Path(named)
    for home in [ask_audit.PROJECTS, *ask_audit.other_logins()]:
        hit = next(iter(home.glob(f"*/{sid}.jsonl")), None) if sid else None
        if hit:
            return hit
    return None


def chat(path):
    """(the prompts of one chat file as {t, words the reader takes, all the words}, its turn-ending replies as (t, uuid, text))."""
    prompts, replies = [], []
    with open(path, "rb") as stream:
        for line in stream:
            end = b'"end_turn"' in line
            if not end and b'"type":"user"' not in line and b'"queued_command"' not in line or b'"tool_result"' in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            t = ask_audit.epoch(row.get("timestamp"))
            if row.get("type") == "assistant":
                content = (row.get("message") or {}).get("content") or []
                text = ask_audit.text_of([p for p in content if p.get("type") == "text"])
                if end and text and not row.get("isSidechain"):
                    replies.append((t, row.get("uuid") or "", text))
                continue
            att = row.get("attachment") or {}
            raw = ask_audit.text_of(att.get("prompt") or (row.get("message") or {}).get("content") or "")
            if t and raw:
                prompts.append({"t": t, "his": ask_audit.his_words(row), "raw": ask_audit.PASTE_TAG.sub("", raw), "row": row})
    return prompts, replies


def replied(replies, a, b):
    """Whether a turn of ours ended between these two times of one chat."""
    return any(min(a, b) < r[0] < max(a, b) for r in replies)


class Chats:
    def __init__(self):
        self.kept, self.workers = {}, ask_audit.worker_chats()

    def one(self, a, b):
        """Whether two rows of one chat with the same words are one message of his. Where the chat cannot show it, only rows written
        together are: in doubt both stand."""
        x, y = (self.look(m["sid"], m["transcript"], m["text"], m["at"])[0] for m in (a, b))
        if not x or not y:
            return abs(a["at"] - b["at"]) <= AT_ONCE_S
        x, y = (min(rows, key=lambda p: abs(p["t"] - m["at"]))["t"] for rows, m in ((x, a), (y, b)))
        return not replied(self.read(a["sid"], a["transcript"])[1], x, y)

    def read(self, sid, named=""):
        path = chat_file(sid, named)
        if path is None:
            return None
        if path not in self.kept:
            try:
                self.kept[path] = chat(path)
            except OSError:
                return None
        return self.kept[path]

    def look(self, sid, named, text, at):
        """(the prompt rows of the one message with these words nearest that time, the reply that ended its turn or None); ([], None)
        when the chat is not here or does not hold them. He sends a word such as "done" again after our next step: another message."""
        got = self.read(sid, named)
        want = ask_audit.flat(str(text).removeprefix(obligations.DICTATED))[:300]
        if not got or not want:
            return [], None
        prompts, replies = got
        # in a prompt that is not his words the text must begin it: a hook or an agent quoting him is not the prompt he typed
        rows = [p for p in prompts if abs(p["t"] - at) <= obligations.LATE_S
                and (want in ask_audit.flat(p["his"]) or ask_audit.flat(p["raw"]).startswith(want))]
        if not rows:
            return [], None
        if his := [p for p in rows if p["his"]]:  # with none of his, not_his() judges every reading of it
            near = min(his, key=lambda p: abs(p["t"] - at))["t"]
            rows = [p for p in rows if abs(p["t"] - near) <= SAME_S and not replied(replies, p["t"], near)]
        asked = min(p["t"] for p in rows)
        after = next((p["t"] for p in prompts if p["t"] > asked + SAME_S and p["his"]), float("inf"))
        return rows, next((r for r in replies if asked < r[0] < after), None)


def origin_of(row):
    att = row.get("attachment") or {}
    origin = row.get("origin") or att.get("origin")
    return origin.get("kind") if isinstance(origin, dict) else origin


def meant_by_a_program(p):
    """What on this prompt row says that nobody typed it, "" when nothing does: a row the reader merely cannot use is no proof."""
    row, raw = p["row"], p["raw"].strip()
    att = row.get("attachment") or {}
    kind = origin_of(row)
    if (row.get("isMeta") or att.get("isMeta")) and kind != "human":
        return "a program's prompt"
    if row.get("isCompactSummary") or row.get("isSidechain"):
        return "a summary or a subagent's prompt"
    if kind and kind != "human":
        return f"sent by {kind}"
    if (ask_audit.PROGRAM.match(raw) or obligations.PEER_OPENER.search(raw) or ask_audit.typed_messages.AGENT_NAME_RE.match(raw)
            or ask_audit.typed_messages.WORKER_REPORT_RE.match(raw) or raw.startswith("SESSION WAKE [")
            or ask_audit.intent_intake.peer_transport_only(raw) or ask_audit.agent_sends.noted(raw, ask_audit.epoch(row.get("timestamp")))):
        return "an agent's or a program's message"
    return ""


def typed_command(p):
    """A slash command he typed: his even with no words behind it."""
    row = p["row"]
    return "<command-name>" in p["raw"] and not row.get("isMeta") and origin_of(row) in (None, "human") and not ask_audit.typed_messages.headless(row)


def not_his(rows):
    """Why the reader takes none of these prompt rows as his, "" when one is his, when there is none, or when one carries no mark of a
    program or an agent."""
    if not rows or any(p["his"] or typed_command(p) for p in rows):
        return ""
    marks = [meant_by_a_program(p) for p in rows]
    return f"the chat shows {marks[0]}, not typed by him, at {ask_audit.local(rows[0]['t'])}" if all(marks) else ""


# ------------------------------------------------------------------------------------------- proof a reader can judge from
def merged_prs(root, numbers):
    """{number: (when merged or closed, "merged <time> <commit> <title>")} of the pull requests that ended."""
    numbers, ends = sorted(numbers, key=int), {}
    for n in range(0, len(numbers), 100):
        ends.update(obligations.pr_ends(root, numbers[n:n + 100]))
    log = subprocess.run(["git", "-C", str(root), "log", "origin/HEAD", "--format=%h%x09%s", "-n", "6000"], capture_output=True, text=True).stdout
    made = {}
    for line in log.splitlines():
        sha_, _, subject = line.partition("\t")
        hit = re.search(r"\(#(\d+)\)\s*$|^Merge pull request #(\d+)\b", subject)
        if hit:
            made.setdefault(hit[1] or hit[2], (sha_, subject))
    return {n: (t, f"#{n} {state.lower()} {ask_audit.local(t)} {' '.join(made.get(n, ()))}".strip()) for n, (state, t) in ends.items()}


def verdicts(memory, prompts):
    """(finished, open): the asks of this message as the audit's reading agent last judged them, finished ones as (quote, state, why,
    proof) with the proof that bin/ask_audit.py holds() accepted, open ones as their quote."""
    done, left = [], []
    for p in prompts:
        if not p["his"]:
            continue
        key = ask_audit.digest(round(p["t"]), p["his"])
        for a in (memory.lists.get(key) or {}).get("asks", ()):
            got = memory.verdicts.get(ask_audit.digest(key, ask_audit.flat(a["quote"]))) or {}
            if got.get("state") in ("done", "answered") and got.get("proof"):
                done.append((a["quote"], got["state"], got.get("why") or "", got["proof"]))
            else:
                left.append(a["quote"])
    return done, left


def audit_proof(item, done, left):
    """The proof of the finished asks that together hold every word of this row, "" when a word is left over or an open ask of the
    message is in it: a row closes whole or not at all."""
    words = set(ask_audit.flat(item).split())
    if not words or any(q and len(q & words) >= len(q) / 2 for q in (set(ask_audit.flat(x).split()) for x in left)):
        return ""
    mine = [v for v in done if set(ask_audit.flat(v[0]).split()) & words]
    covered = set().union(set(), *(set(ask_audit.flat(v[0]).split()) for v in mine))
    if len(words - covered) > len(words) // 10:
        return ""
    return "; ".join(f"audit {state}: {one_line(why, 160)} [{', '.join(proof[:4])}]" for _, state, why, proof in mine)


def one_line(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def about(reply, text):
    """The paragraph of a reply that shares most with the question."""
    want = {w[:6] for w in obligations._tokens(text)}
    return max(obligations.PARAGRAPH.split(reply), key=lambda p: len(want & {w[:6] for w in obligations._tokens(p)}))


def epoch_of(value):
    return value if isinstance(value, (int, float)) else ask_audit.epoch(value)


def reports(items):
    """{id: (row, the pull requests it names)} of the open reports of workers and agents."""
    out = {}
    for ident, r in items.items():
        if r["state"] in LIVE and r.get("source") == "handoff" and not r.get("after") and not r.get("standing"):
            text = str(r.get("report") or "") + " " + str(r.get("item") or "")
            prs = set(PR.findall(text)) | ({str(r["pr"])} if r.get("pr") else set())
            if prs:
                out[ident] = (r, prs)
    return out


def hold_test(items, memory):
    """Whether words are a hold of his, or hold one: a row marked so, or an ask the audit's reading agent listed as one. A row of the
    intent ledger carries no mark of its own."""
    holds = {ask_audit.flat(r.get("item") or "") for r in items.values() if r.get("kind_of") == "hold"
             # not a part that holds only the audit's verdict word: its mark belongs to the sentence that word replaced, never to "done"
             and not (r.get("part") and str(r.get("item") or "").strip() in ask_audit.STATES)}
    holds |= {ask_audit.flat(a.get("quote") or "") for got in memory.lists.values() for a in got.get("asks", ()) if a.get("type") == "hold"}
    long = [f" {h} " for h in holds if len(h.split()) >= 3]  # a short one only as the whole text: "wait" stands in any message

    def test(text):
        words = ask_audit.flat(str(text).removeprefix(obligations.DICTATED))
        return bool(words) and (words in holds or any(h in f" {words} " or len(words.split()) >= 3 and f" {words} " in h for h in long))
    return test


def plan(root, now=None, chats=None, ends=None):
    """(rows the code closes by itself {id: entry}, candidates for a reading agent {id: entry}, counts of what stays without either)."""
    now, chats = now or time.time(), chats or Chats()
    items, overrides = obligations.store_state(root)
    msgs, asks = messages(items), ledger_rows(root, items, overrides, now)
    auto, look, stays = {}, {}, {}

    def entry(ident, kind, text, why="", proof="", state="open"):
        return {"id": ident, "kind": kind, "why": why, "proof": proof, "text": text, "sha": listed_sha(ident, text), "state": state}

    try:
        memory = ask_audit.Memory(auditor.STATE / "asks.json")
    except (OSError, ValueError, KeyError):
        memory = ask_audit.Memory()
    is_hold, apart = hold_test(items, memory), set()
    for row in [*(r for m in msgs.values() for r in m["rows"].values()), *asks.values()]:
        if row["state"] in LIVE and is_hold(row["item"]):
            row["kind_of"] = "hold"
    for ident, (kept, why, holding, gone) in {**doubles(msgs, chats.one), **twins(asks, msgs, chats.one)}.items():
        row = items.get(ident) or asks[ident]
        if row.get("kind_of") == "hold":  # never a double: it stands until his word ends it
            continue
        if not gone:
            auto[ident] = dict(entry(ident, "double", row["item"], why, kept, row["state"]), twins=holding)
            continue
        proof = "; ".join(f"{i} closed: {one_line(items[i].get('evidence') or 'no proof kept', 200)}" for i in holding)
        message = ident if ident in asks else message_of(ident, row)
        look[ident] = dict(entry(ident, "twin closed", row["item"], "", "", row["state"]), found={"twin closed": proof}, message=message,
                           at=row.get("at") or msgs[message]["at"], said=one_line(msgs[message]["text"] if message in msgs else row["item"], 400),
                           alone=False)
        apart.add(ident)
    kept_of = {copy: run[0] for run in same_messages(msgs, chats.one) for copy in run[1:]}
    for message, m in msgs.items():  # first of all: a verdict word is nobody's ask, and his sentence behind it must not get lost
        junk = sorted((j for j, r in m["rows"].items() if r["state"] in LIVE and j not in auto and j not in apart and verdict_word(r, m)),
                      key=lambda j: m["rows"][j]["part"])
        if not junk:
            continue
        if message in kept_of:  # the message it repeats gets its words back; a copy never does
            for j in junk:
                auto[j] = entry(j, "verdict word", m["rows"][j]["item"], "the row held only the audit's verdict word, in a second listing of the message",
                                kept_of[message], m["rows"][j]["state"])
            continue
        real = holders(m["text"], {"rows": {j: r for j, r in m["rows"].items() if not verdict_word(r, m) and j not in auto}})
        if not real:
            first, junk = junk[0], junk[1:]
            prompts, _ = chats.look(m["sid"], m["transcript"], m["text"], m["at"])
            settled = audit_proof(m["text"], *verdicts(memory, prompts))
            row = m["rows"][first]
            if settled:
                auto[first] = dict(entry(first, "audit", row["item"], "the audit's reading agent judged the whole message finished", settled, row["state"]),
                                   said=one_line(m["text"], 400))
            else:
                auto[first] = dict(entry(first, "his words back", row["item"], "the row held the audit's verdict word; it now holds his message",
                                         message, row["state"]), item=m["text"], chars=len(m["text"]))
            real = [first]
        for j in junk:
            auto[j] = entry(j, "verdict word", m["rows"][j]["item"], "the row held only the audit's verdict word; his message stands whole in another row",
                            real[0], m["rows"][j]["state"])
    unheard = lambda j, r: r["state"] in LIVE and j not in auto and j not in apart  # noqa: E731
    open_messages = {i: m for i, m in msgs.items() if any(unheard(j, r) for j, r in m["rows"].items())}
    units = [(i, m["sid"], m["transcript"], m["text"], m["at"], {j: r for j, r in m["rows"].items() if unheard(j, r)})
             for i, m in open_messages.items()]
    units += [(i, a["sid"], "", a["item"], a["at"], {i: a}) for i, a in asks.items() if unheard(i, a)]
    report = reports(items)
    named = set().union(set(), *(PR.findall(u[3]) for u in units), *(prs for _, prs in report.values()))
    ends = merged_prs(root, named) if ends is None else ends
    for message, sid, transcript, text, at, rows in units:
        prompts, reply = chats.look(sid, transcript, text, at)
        foreign = not_his(prompts)
        if foreign:
            for ident, row in rows.items():
                auto[ident] = entry(ident, "not his", row["item"], foreign, "the chat file", row["state"])
            continue
        prs = set(PR.findall(text))
        for ident, row in rows.items():
            item, kind_of = row["item"], row.get("kind_of") or ""
            if kind_of in ("hold", "rule"):  # a hold or a rule stands until his word ends it
                stays["a hold or a rule of his"] = stays.get("a hold or a rule of his", 0) + 1
                continue
            mine = set(PR.findall(item)) or (prs if not row.get("part") else set())
            found = {}
            if mine and all(n in ends and ends[n][0] > at for n in mine):
                found["merged"] = "; ".join(ends[n][1] for n in sorted(mine, key=int))
            settled = audit_proof(item, *verdicts(memory, prompts))
            if settled:  # a reading agent has judged every word of it finished, on a proof the code accepted
                auto[ident] = entry(ident, "audit", item, "the audit's reading agent judged it finished", settled, row["state"])
                continue
            if reply and (kind_of == "question" or obligations.question_only(item)):
                found["reply"] = f"{obligations.reply_link(sid, reply[0], reply[1])}: {one_line(about(reply[2], item), 260)}"
            if not row.get("part") and ask_audit.flat(item) in ask_audit.STATES and prompts:
                # his whole message is one status word: it may ask for nothing. A reader sees what it answered and judges.
                asked = min(p["t"] for p in prompts)
                said_before = chats.read(sid, transcript)[1]
                before = next((r for r in reversed(said_before) if r[0] < asked), None)
                took = reply or next((r for r in said_before if r[0] > asked), None)  # one turn of ours can answer it and his next message
                if before and took:
                    found["one word"] = (f"he wrote only \"{item.strip()}\" after: {one_line(about(before[2], item), 260)} | "
                                         f"{'' if reply else 'he wrote again before it, so read what it takes up: '}"
                                         f"taken up by {obligations.reply_link(sid, took[0], took[1])}")
            words = LINK.sub(" ", item).split()
            if row.get("part") and (len(words) <= 3 or prompts and not any(ask_audit.flat(item) in ask_audit.flat(obligations.own_words(p["raw"])) for p in prompts)):
                found["no ask"] = f"a part of: {one_line(text, 260)}"
            if found:
                look[ident] = dict(entry(ident, "+".join(found), item, "", "", row["state"]), found=found, message=message, at=at,
                                   said=one_line(text, 400), alone=message.startswith("ask-") or sum(
                                       r["state"] in LIVE and j not in auto for j, r in msgs[message]["rows"].items()) < 2)
            else:
                stays["no proof found"] = stays.get("no proof found", 0) + 1
    for ident, (row, prs) in report.items():
        at = row.get("ts") or row.get("since") or 0
        if ident not in auto and all(n in ends for n in prs) and max(ends[n][0] for n in prs) > epoch_of(at) - REPORT_BEFORE_S:
            proof = "; ".join(ends[n][1] for n in sorted(prs, key=int))
            text = f"{row['item']} | next: {row.get('next') or ''}"
            look[ident] = dict(entry(ident, "report", row["item"], "", "", row["state"]), found={"report": proof}, message=ident,
                               at=at, said=one_line(text, 400))
    return auto, look, stays


def judged_lines(path):
    """({id: (why, proof)} the reading agent closes, {id: what is missing} it holds open, also over a close the code proposed)."""
    closes, held = {}, {}
    for line in Path(path).read_text(encoding="utf-8").splitlines() if path else ():
        if not line.strip():
            continue
        got = json.loads(line)
        if "keep" in got:
            held[got["id"]] = " ".join(str(got["keep"]).split())
        else:
            closes[got["id"]] = (" ".join(str(got["why"]).split()), str(got.get("proof") or ""))
    return closes, held


def private(path, text):
    """Whole or not at all, on the disk when this returns."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_file.write_text(path, text, mode=0o600, encoding="utf-8")


def write_list(root, out, auto, look, stays, judged):
    wanted, held = judged
    closes = {i: e for i, e in auto.items() if i not in held}
    for ident, (why, proof) in wanted.items():
        got, repair = look.get(ident), closes.get(ident) or {}
        if not why or ident in held:
            continue
        if repair.get("kind") == "his words back" and repair["chars"] <= SHOWN:  # the reader saw the whole message and judged it
            closes[ident] = {k: repair[k] for k in ("id", "text", "sha", "state")} | {"kind": "verdict word", "why": why,
                                                                                    "proof": proof or "the reply named in the reason",
                                                                                    "said": one_line(repair["item"], 400)}
        elif got:  # only what was offered, and only with its reason
            closes[ident] = {k: got[k] for k in ("id", "kind", "text", "sha", "state")} | {
                "why": why, "proof": proof or "; ".join(got["found"].values()), "message": got["message"]}
    standing = {}
    for i, r in obligations.store_state(root)[0].items():
        if r["state"] in LIVE and not verdict_word(r, {"text": ""}):
            standing.setdefault(message_of(i, r), []).append(i)
    for ident, e in list(closes.items()):  # a fragment goes only while its message still stands in another row
        if e["kind"] == "no ask" and not any(i != ident and i not in closes for i in standing.get(e["message"], ())):
            del closes[ident]
    counts = {}
    for e in closes.values():
        kind = e["kind"] if e["kind"] in CODE_KINDS else f"judged, {e['kind']}"
        counts[kind] = counts.get(kind, 0) + 1
    unsure = {i: e for i, e in look.items() if i not in closes}
    back = sum(e["kind"] == "his words back" for e in closes.values())
    head = [f"Would close: {len(closes) - back} rows, and put his message back into {back} rows. Nothing is written by this run.", ""]
    head += [f"- {n} {kind}" for kind, n in sorted(counts.items(), key=lambda kv: -kv[1])]
    head += ["", f"Stays open: {len(unsure)} with a proof that is not enough, " + ", ".join(f"{n} {why}" for why, n in sorted(stays.items()))]
    missing = [f"- {i} | {one_line((auto.get(i) or look.get(i) or {}).get('text', ''), 120)} | missing: {why}" for i, why in sorted(held.items())]
    lines = [f"- {e['id']} | {e['kind']} | {one_line(e.get('said') or e['text'], 160)} | why: {e['why']} | proof: {one_line(e['proof'], 240)}"
             for e in sorted(closes.values(), key=lambda e: (e["kind"], e["id"]))]
    twinned = [f"- {i} | {one_line(e['said'], 160)} | row: {one_line(e['text'], 160)} | {one_line(e['found']['twin closed'], 300)}"
               for i, e in sorted(unsure.items()) if e["kind"] == "twin closed"]
    head[-1:-1] = [f"Of those, {len(twinned)} repeat a row that is closed: listed apart below, for a reader to judge."]
    private(out / "close-list.json", json.dumps({"root": str(root), "made": time.time(), "closes": sorted(closes.values(), key=lambda e: e["id"])},
                                                 ensure_ascii=False, indent=0) + "\n")
    private(out / "close-list.md", "\n".join(head + ["", "## Every row that would close", *lines, "", "## Held open by the reader, with what is missing", *missing,
                                          "", "## Twin closed, for a reader to judge", *twinned]) + "\n")
    private(out / "candidates.jsonl", "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in look.values()))
    step = max(1, len(lines) // SAMPLE)
    return "\n".join(head + ["", f"A sample of {min(SAMPLE, len(lines))}:", *lines[::step][:SAMPLE], "", f"The whole list: {out / 'close-list.md'}"])


# ------------------------------------------------------------------------------------------- closing, and opening again
def now_of(root):
    """{id: (state, digest of its words, when it took that state)} as the list stands now."""
    items, overrides = obligations.store_state(root)
    asks = ledger_rows(root, items, overrides, time.time())
    got = {i: (r["state"], listed_sha(i, r.get("item") or ""), r.get("since") or 0) for i, r in items.items()}
    got.update({i: (a["state"], listed_sha(i, a["item"]), 0) for i, a in asks.items()})
    return got


def copy_first(root, to):
    """The store as it is, in a private folder: this machine's file, and every line of every machine as it was read."""
    mine = obligations.record_sync.path_of(root, "obligations")
    if mine.exists():
        shutil.copyfile(mine, to / "this-machine.jsonl")
    private(to / "every-row.jsonl", "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in obligations.store_rows(root)))


def journal_of(path):
    """The one undo file of a list: every start of the same list adds to it."""
    path = Path(path)
    return path.with_name(f"applied-{hashlib.sha256(path.read_bytes()).hexdigest()[:12]}.json")


def apply(path, now=None):
    """(closed, skipped): each row of the list that still stands as it was listed gets one close row with its reason. The undo file
    names every row before the first one is saved, so a run that broke is finished by starting it again, or taken back by `undo`."""
    path = Path(path)
    listed, journal = json.loads(path.read_text(encoding="utf-8")), journal_of(path)
    root, now = Path(listed["root"]), now or time.time()
    path.parent.mkdir(exist_ok=True)
    copy_first(root, Path(tempfile.mkdtemp(prefix=f"copy-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-", dir=path.parent)))
    with obligations.store_lock(root):
        before = json.loads(journal.read_text(encoding="utf-8")) if journal.exists() else {}
        if before.get("undoing") and not before.get("undone"):
            raise SystemExit(f"backlog: an undo of this list did not finish: run backlog.py undo {journal} first")
        before = {} if before.get("undone") else before
        at = before.get("at") or now  # one time for every start, so one undo takes back all of them
        ids, reshaped = list(before.get("ids", [])), dict(before.get("reshaped", {}))
        ours = set(ids) | set(reshaped)
        have, rows, closed, skipped, stands, opened = now_of(root), [], [], [], {}, {}
        for i, (s, _, since) in have.items():  # a keeper stands open, or closed before the list was read, or closed by this list
            if s in LIVE or s == "closed" and (since <= listed["made"] or i in ours):
                for key in {i, i if i.startswith("ask-") else i.rpartition("-")[0]}:
                    stands.setdefault(key, set()).add(i)
                    if s in LIVE or i in ours:
                        opened.setdefault(key, set()).add(i)
        for e in sorted(listed["closes"], key=lambda e: e["kind"] != "his words back"):  # first: others rest on these rows
            state, words, _ = have.get(e["id"], ("gone", "", 0))
            back = e["kind"] == "his words back"
            if e["id"] in ours and (words == sha(e["item"]) if back else state not in LIVE):
                continue  # done by an earlier start
            keeper = e["proof"] if e["kind"] in ("double", "verdict word") and e["proof"].startswith(("work-ask-", "ask-")) else ""
            gone = keeper and not stands.get(keeper, set()) - set(skipped)
            if e["kind"] == "double":  # its twin stands open now, or this list closes it
                gone = not all(opened.get(t, set()) - set(skipped) for t in e.get("twins") or [keeper])
            if state not in LIVE or words != e["sha"] or gone:
                skipped.append(e["id"])
                continue
            if back:
                rows.append(json.dumps(dict(ts=at, t="shape", id=e["id"], by=BY, parts={"item": e["item"]})))
                reshaped[e["id"]] = e["text"]
                continue
            evidence = f"{'withdrawn: ' if e['kind'] == 'not his' else ''}{e['why']} ({one_line(e['proof'], 300)})"
            rows.append(json.dumps(obligations.record_sync.ending(root, dict(ts=at, t="close", id=e["id"], by=BY, evidence=evidence, shows=e["why"]))))
            closed.append(e["id"])
        if rows:
            private(journal, json.dumps({"root": str(root), "at": at, "ids": list(dict.fromkeys(ids + closed)), "reshaped": reshaped,
                                         "skipped": skipped}, indent=0, ensure_ascii=False) + "\n")
            obligations.record_sync.save(root, "obligations", rows)
    return closed, skipped


def undo(path, now=None):
    """Open again what every start of one list closed: a `reopen` row each, which takes back that close and nothing later. A row
    whose words the list put back and somebody wrote again since keeps the newer words."""
    path = Path(path)
    done = json.loads(path.read_text(encoding="utf-8"))
    root, now = Path(done["root"]), now or time.time()
    if done.get("undone"):
        return []
    with obligations.store_lock(root):
        private(path, json.dumps({**done, "undoing": True}, indent=0, ensure_ascii=False) + "\n")
        since = {r.get("id") for r in obligations.store_rows(root) if r.get("t") in ("shape", "update") and r.get("ts", 0) > done["at"]
                 and "item" in (r.get("parts") or r.get("changes") or {})}
        if kept := sorted(since & set(done["reshaped"])):
            print(f"backlog: written again after the apply, so their words stay as they are: {', '.join(kept)}")
        obligations.record_sync.save(root, "obligations", [json.dumps(dict(ts=now, t="reopen", id=i, closed_at=done["at"])) for i in done["ids"]]
                                     + [json.dumps(dict(ts=now, t="shape", id=i, parts={"item": was})) for i, was in done["reshaped"].items() if i not in since])
        private(path, json.dumps({**done, "undone": True}, indent=0, ensure_ascii=False) + "\n")
    return done["ids"]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] in (["apply"], ["undo"]):
        if len(argv) != 2:
            raise SystemExit("backlog.py apply <close-list.json> | undo <applied-....json>")
        if argv[0] == "apply":
            closed, skipped = apply(argv[1])
            print(f"Closed {len(closed)} rows, left {len(skipped)} that changed since the list. To take it back: backlog.py undo {journal_of(argv[1])}")
        else:
            print(f"Opened {len(undo(argv[1]))} rows again.")
        return 0
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--root", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--judged", default="", help="the reading agent's closes, one JSON line each")
    p.add_argument("--dry-run", action="store_true", required=True)
    a = p.parse_args(argv)
    root, out = Path(a.root).resolve(), Path(a.out).resolve()
    auto, look, stays = plan(root)
    print(write_list(root, out, auto, look, stays, judged_lines(a.judged)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
