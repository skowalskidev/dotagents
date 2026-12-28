#!/usr/bin/env python3
# mainstream: {"capability":"questions-to-him-stay-listed","option":"Python standard library","selected":"Python standard library","adoption":{"kind":"official","value":"Python Software Foundation","source":"https://docs.python.org/3/library/re.html"},"maintenance":{"at":"2026-12-08","source":"https://www.python.org/downloads/","event":"Python 3.15.3 released 2026-12-08"},"decision":{"kind":"extend"}}
"""asked_questions.py: a question put to Simon stays listed until he answers it, or somebody withdraws it with a reason.

  asked_questions.py show --root DIR [--days N]   read-only: the questions without an answer, last asked first
  asked_questions.py keep --root DIR [--days N]   write them down as rows of source his-question (bin/obligations.py)

A question counts as put to him only when it stands alone: one numbered step, paragraph or table row in the closing block of a
reply (Your call, Questions, Needs you) that offers one choice with its own reply words. Several choices in one step are bundled:
they are named, so that each is put again alone. A question ends when he types one of its reply words, when the pull request it
wants merged, closed or held has ended, or with `obligations.py close <id> --evidence "withdrawn: <why>"`. Any other question
outlives its pull request: 24 Dec 2026, a choice about a check that a merged one had brought was asked on two days, never
answered, and fell off the list when the next day's list was written from memory.

An act only he can do is a row of the same list: a sign-in, an id or a key asked of him on a `Your part:` line or in a numbered
step of the closing block, or anywhere as `BLOCKED: needs Simon …`. It stays until he types the reply words given with it, or
it is closed with the proof that he did it or "withdrawn: <why>". 24 Dec 2026: two such acts were asked once, in a chat he
seldom opens, and fell off every later list.

Since 28 Dec 2026 the top Orchestrator's reply is read when it is sent: note() writes each ask with reply words down at once, wherever
it stands in the reply, with its question, what each reply does and our pick. catch_up() closes it on his words at his next message,
and bin/pr_status.py prints every open one. That day five asks without a pull request were on no status he asked for.
"""
import argparse
import hashlib
import re
import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
DAY = 86400
SOURCE = "his-question"
ENDED = ("closed", "withdrawn")
NEXT = "Put it to him again, alone and with its reply words, or withdraw it with a reason"
ACT_NEXT = 'Name it on every list until he did it (close with --evidence "done: <proof>"), or withdraw it with a reason'

FENCE = re.compile(r"```.*?(?:```|\Z)|^\s*>[^\n]*$", re.S | re.M)
STEP = re.compile(r"(?m)^(?=\s{0,3}\d+[.)]\s|\s{0,3}\|)|\n\s*\n(?=\S)")
CHOICE = r"(?:\*\*[“\"`]?[^*\n|]{2,70}?[”\"`]?\*\*|[“\"][^”\"\n|]{2,70}[”\"]|`[^`\n|]{2,70}`)"
OFFER = re.compile(rf"{CHOICE}(?:\s*(?:\([^)\n]{{0,120}}\))?\s*(?:,\s*or\b|,|/|\bor\b)\s*{CHOICE})+", re.I)
BULLETS = re.compile(rf"(?m)^\s+[-*]\s+({CHOICE})")
PR = re.compile(r"(?:#|/pull/)(\d{3,6})\b")
ON_THE_PR = re.compile(r"(?:merge|close|hold|ship|land)\b")
NO_ANSWER = re.compile(r"\b(?:not|don t|dont|why|if|should|did|does|what)\b")


YOUR_PART = re.compile(r"(?mi)^\W{0,4}Your part\b[^:\n]{0,30}:\**[ \t]*(.+)$")
BLOCKED = re.compile(r"\bBLOCKED\W{0,3}needs?\s+Simon\b[\s:,*]*(?=[A-Za-z#\[])([^\n]{8,300})", re.I)
HIS_ACT = re.compile(r"\b(?:sign(?:ed)? in|log(?:ged)? ?in|re-?connect|re-?authori[sz]e|authori[sz]e|approve|grant|invite|send|paste|"
                     r"give|copy|create|add|generate|rotate|buy|pay|unlock|enable|upload|submit|publish|enter)\b", re.I)
HIS_THING = re.compile(r"\bids?\b|\bproj_|\b(?:key|token|secret|password|passcode|code|console|dashboard|account|permission|access|"
                       r"certificate|billing|2fa|vault)\b|app store connect|sign(?:ed)?[ -]in|log(?:ged)?[ -]?in", re.I)
REPLY_WITH = re.compile(r"\b(?:reply|say|answer|send)\b[^`\"“\n]{0,40}[`\"“]([^`\"”\n]{2,60})[`\"”]", re.I)
CELL = re.compile(r"\|\s*`[^`|\n]{2,40}`\s*\|")  # a table row is an ask only with its own reply word
OUR_ACT = re.compile(r"\b(?:should|may|can|shall|could) (?:I|we)\b|\bdo you want\b|\bwant me to\b", re.I)
POLITE = re.compile(r"\b(?:can|could|will) you\b|\bplease\b", re.I)
SMALL = set("the and your you with for from that this then them its are can will into me my one all has have".split())


def plain(text):
    """Lower case, no punctuation: how a reply word and what he types are compared."""
    return " ".join(re.sub(r"[^\w#$ ]", " ", str(text).lower()).split())


def words_of(offer):
    words = [plain(re.sub(r"\([^)]*\)", " ", w)) for w in re.findall(CHOICE, offer, re.I)]  # without "(recommended)"
    return list(dict.fromkeys(w for w in words if 1 <= len(w.split()) <= 8))


def offered(text):
    """(questions, bundled): [(reply words, its text, pull requests)] of the steps in the closing block of one reply."""
    import obligations
    body = FENCE.sub("", text or "")
    block = obligations.ASK_BLOCK.search(body)
    alone, bundled = [], []
    for part in STEP.split(body[block.end():]) if block else ():
        offers = [w for w in (words_of(o[0]) for o in OFFER.finditer(part)) if len(w) > 1]
        if not offers:
            offers = [w for w in [words_of(" ".join(BULLETS.findall(part)))] if len(w) > 1]
        offers = [w for i, w in enumerate(offers) if not any(set(w) & set(b) for b in offers[:i])]  # the same choice said twice
        found = [(w, " ".join(part.split())[:900], sorted(set(PR.findall(part)))) for w in offers]
        (alone if len(found) == 1 else bundled).extend(found)
    return alone, bundled


def act_steps(reply):
    """The acts only he can do that one reply or report asks of him. A choice with reply words is a question, not an act."""
    import obligations
    body = FENCE.sub("", reply.get("text") or "")
    found = [m[1] for m in BLOCKED.finditer(body)]
    if not reply.get("kind"):
        asked = [m[1] for m in YOUR_PART.finditer(body)]
        block = obligations.ASK_BLOCK.search(body)
        asked += [p for p in STEP.split(body[block.start():]) if not any(len(words_of(o[0])) > 1 for o in OFFER.finditer(p))
                  and (not p.lstrip().startswith("|") or CELL.search(p))] if block else []  # a status table is no ask
        for part in (" ".join(a.split()) for a in asked):
            # "tap", "try" or "look" first is a walk he is in the middle of; "should I ..." asks for our act, not his;
            # a question counts only as a polite order ("can you open ...?")
            if not (re.match(r"[\W\d]*(?:nothing|none|tap|try|look|walk|test|watch)\b", part, re.I) or OUR_ACT.search(part)
                    or "?" in part and not POLITE.search(part)) and HIS_ACT.search(part) and HIS_THING.search(part):
                found.append(part)
    return list(dict.fromkeys(re.sub(r"^\d+[.)]\s*", "", " ".join(re.sub(r"\*\*|\]\([^)]*\)|\[", "", a).split()))[:300] for a in found))


def acts(replies):
    """Each act only he can do once, with when it was first and last asked. A brief's text never reached him."""
    out = []
    for r in sorted(replies, key=lambda r: r["t"]):
        if r.get("kind") == "brief":
            continue
        for text in act_steps(r):
            words = [w for w in (plain(x) for x in REPLY_WITH.findall(text)) if w]
            new = dict(words=words, text=text, prs=sorted(set(PR.findall(text))), first=r["t"], last=r["t"], times=1, sid=r["sid"], act=True)
            old = next((q for q in out if same(q, new)), None)
            if old:
                old.update(words=list(dict.fromkeys(old["words"] + words)), text=text, last=r["t"], times=old["times"] + 1)
            else:
                out.append(new)
    return out


LEAD = re.compile(r"\s*(?:[-*•]|\d+[.)])\s+")
ALL_PICKS = re.compile(r"\ball (?:of )?(?:your|my) picks\b", re.I)  # his answer to every open ask that has one
JOINED = re.compile(r"(?:\bor\b|/)\W*(?:just\s+|say\s+|reply\s+)?\Z", re.I)
NEXT_ASK = re.compile(r"(?:,|\band\b)\W*\Z|\b(?:reply|say)\b", re.I)
SAYS_NOTHING = ("wait", "hold", "keep it", "leave it", "changes", "yes", "no", "ok", "done")  # alone it names no question
DOES = re.compile(r"\A\**(?:\s*\(my pick[^)]*\))?\s*((?:to|until|if|when)\b[^`]{8,}?)(?:,?\s*(?:\bor\b|\band\b)?\W*)\Z", re.I)
LABEL = re.compile(r"\A\W*(?:your part|still (?:open|waiting))\b[^:]{0,20}:\W*", re.I)
SAID_IN = re.compile(r"\*\*(.+?)\*\*")


def offers(text):
    """Every ask with reply words in one reply: [dict(words, question, about, look, effects, pick, prs, effect)]. The words are read as
    bin/pr_status.py reads them. "or" and "/" join the replies of one ask, and so do list items under one question."""
    import pr_status as ps
    asks, group, head, about, title = [], None, "", "", ""
    for line in FENCE.sub("", text or "").splitlines():
        tokens = [m for m in ps.REPLY_TOKEN.finditer(line) if not ps.CODE_WORD.search(m[1]) and len(m[1].split()) <= 8 and not ALL_PICKS.search(m[1])]
        option = bool(tokens and re.match(r"\s*(?:[-*•]|\d+[.)])\s+\**`", line))
        before = line[:tokens[0].start()] if tokens else line
        if not tokens or ps.SETTLED.search(before) or not (option or ps.ASKS_HIM.search(line)):
            if line.strip():
                head, about, group = line, head, None
                title = title if LEAD.match(line) else line
            continue
        parts, between = [[tokens[0]]], [line[a.end():b.start()] for a, b in zip(tokens, tokens[1:])]
        item = LEAD.match(line)
        for i, token in enumerate(tokens[1:]):
            later = next((b for b in between[i:] if b.strip(" ,")), "")  # "`a`, `b` or `c`" is one ask, "`a`, `b` and `c`" are three
            (parts[-1].append if JOINED.search(between[i] if between[i].strip(" ,") else later) or item and not NEXT_ASK.search(between[i]) else lambda t: parts.append([t]))(token)
        lead = ps.plain_line(before if not option else head, 500)
        for part in parts:
            words = [m[1].strip() for m in part]
            if all(ps.MERGE_WORD.match(w) and not re.search(r"\d{3}", w) for w in words):
                continue  # "merge all five" stands for rows of the pull request table
            effects = {w: re.sub(r"\s*\((?:my pick|rec\w*)[^)]*\)", "", t) for w, t in ps.ask_details(line, "", words)[1].items() if not re.match(r"I.?(?:d| would)\b", t)}
            told = effects.get(words[-1], "")
            if len(words) > 1 and set(effects) == {words[-1]} and JOINED.search(line[part[-2].end():part[-1].start()]):
                effects = {}  # "- `a` or `b`: what it is about"
            else:
                told = ""
            for m in part:
                end = next((t.start() for t in tokens if t.start() > m.start()), len(line))
                does = DOES.match(line[m.end():end])
                if does:
                    effects.setdefault(m[1].strip(), re.sub(r"\s*\(my pick[^)]*\)", "", re.sub(r"[.;,]\s*(?:say|reply)\W*\Z", "", ps.plain_line(does[1], 300), flags=re.I)).rstrip(" .,"))
            pick = next((m[1].strip() for i, m in enumerate(part) if m[2] or "(my pick" in line[m.end():(part[i+1].start() if i+1 < len(part) else
                         next((t.start() for t in tokens if t.start() > m.start()), len(line)))]), "")
            if option and group and len(part) == 1:
                ask = group  # the next choice under the same question
                ask["words"] += [w for w in words if w not in ask["words"]]
            else:
                asked = [x for x in re.split(r"(?<=[.?!])\s+", lead) if x.endswith("?")]
                own = re.sub(r"^\W*(?:your part|still (?:open|waiting)|reply)\b[^:]{0,30}:?\W*|\W*\b(?:just )?(?:reply|say)\W*\Z", "", ps.plain_line(before, 500), flags=re.I).strip(" :*-")
                named = SAID_IN.search(before if not option else head)
                ask_text = LABEL.sub("", ask_text) if (ask_text := option and told or " ".join(asked) or told or (lead if option else own)) else ""
                refs = [n for w in words for n in re.findall(r"(?<![\w.])#?(\d{3,6})\b", w)] or PR.findall((named or [""])[0])
                sole = next((some for some in (set(PR.findall(before)), set(PR.findall(title)) if item else ()) if some), ())
                refs = refs or (sole if len(sole) == 1 else [])
                if len(words) == 1 and plain(words[0]) in SAYS_NOTHING:
                    continue
                ask = dict(words=words, question=ask_text, about=ps.plain_line("" if option and LEAD.match(head) else title if item and not option else about if option or not own else head, 300), look="", effects={},
                           pick="", prs=sorted(set(refs)), effect=None)
                asks.append(ask)
                group = ask if option and "?" in head or option and LEAD.match(head) and len(line) - len(line.lstrip()) > len(head) - len(head.lstrip()) else None
            ask["effects"].update({w: t for w, t in effects.items() if w not in ask["effects"]})
            ask["pick"] = ask["pick"] or pick
            ask["look"] = ask["look"] or ps.ask_details(line, "", words)[0]
            ask["effect"] = ask["effect"] or ps.effect_of(line)
    return folded(asks)


def folded(asks):
    """One ask per subject: the same words said twice in a reply, and the choices that a longer reply word takes together
    ("build it, blue, at night" holds the asks for the colour and for the time)."""
    out = []
    for ask in asks:
        old = next((o for o in out if same(as_question(o), as_question(ask))), None)
        if old:
            fill(old, ask)
        else:
            out.append(ask)
    whole = [a for a in out if any("," in w for w in a["words"])]
    for ask in list(out):
        into = next((a for a in whole if a is not ask and {p.strip() for w in a["words"] for p in w.split(",")} & set(ask["words"])), None)
        if into:
            into["effects"] = {**ask["effects"], **into["effects"]}
            into["question"] = " ".join(filter(None, [into["question"], ask["question"]]))
            out.remove(ask)
    return out


def as_question(ask):
    return dict(words=[plain(w) for w in ask["words"]], prs=ask["prs"], text=ask["question"])


def fill(old, new):
    """The fullest text of an ask that was put more than once; True when something came in."""
    before = dict(old)
    for name in ("question", "about"):
        if (("?" in new[name]), len(new[name])) > (("?" in old[name]), len(old[name])):
            old[name] = new[name]
    old["words"] = [*old["words"], *(w for w in new["words"] if plain(w) not in map(plain, old["words"]))]
    old["effects"] = {**new["effects"], **old["effects"]}
    old.update({k: old.get(k) or new.get(k) for k in ("look", "pick", "effect")}, prs=old["prs"] or new["prs"])
    return old != before


def same(a, b):
    """One question asked twice: a reply word of its own in common ("wait" is none), and no two different pull requests.
    One act asked twice: half of the shorter wording's words stand in the other."""
    if bool(a.get("act")) != bool(b.get("act")):
        return False
    if a["prs"] and b["prs"] and not set(a["prs"]) & set(b["prs"]):
        return False
    if a.get("act"):
        x, y = ({w for w in plain(q["text"]).split() if len(w) > 2 and w not in SMALL} for q in (a, b))
        return x == y or len(x & y) >= max(3, min(len(x), len(y)) / 2)
    x, y = set(a["words"]), set(b["words"])
    if (x <= y or y <= x) and any(len(w) > 3 and w not in SAYS_NOTHING for w in x & y):
        return True  # "beech" or "holly", asked again
    return any(len(w.split()) > 1 for w in x & y) or (
        set(a["words"]) == set(b["words"]) and (a["prs"] and b["prs"] or a["text"] == b["text"])) or False


def questions(replies):
    """(put alone, only ever bundled), each question once with when it was first and last asked. The newest wording stands."""
    alone, bundled = [], []
    for r in sorted(replies, key=lambda r: r["t"]):
        if r.get("kind"):
            continue  # an agent's brief or report never reached him
        for into, found in zip((alone, bundled), offered(r["text"])):
            for words, text, prs in found:
                new = dict(words=words, text=text, prs=prs, first=r["t"], last=r["t"], times=1, sid=r["sid"])
                old = next((q for q in into if same(q, new)), None)
                if old:
                    old.update(words=list(dict.fromkeys(old["words"] + words)), text=text, prs=prs or old["prs"], last=r["t"], times=old["times"] + 1)
                else:
                    into.append(new)
    return alone, [q for q in bundled if not any(same(q, a) for a in alone)]


def answer(question, said, others=()):
    """The message in which he typed one of the reply words after the question, else None. A message that holds several of them
    repeats the question; a single word ("wait") counts only alone and when no other open question offers it."""
    for m in said:
        if m["t"] <= question["first"]:
            continue
        whole, hits = plain(m["text"]), set()
        for w in question["words"]:
            if len(w.split()) == 1:
                rival = any(o is not question and w in o["words"] and o["first"] < m["t"] for o in others)
                if whole == w and not rival:
                    hits.add(w)
                continue
            for sentence in re.split(r"(?<=[.!?])\s|\n", m["text"]):
                before, found, _ = f" {plain(sentence)} ".partition(f" {w} ")
                if found and "?" not in sentence and not NO_ANSWER.search(before):
                    hits.add(w)
        if len(hits) == 1:
            return m
    return None


def ended(question, states):
    """The end of the pull request this question wanted merged, closed or held, else ''."""
    for n in question["prs"]:
        its = [w for w in question["words"] if ON_THE_PR.match(w) and (n in w.split() or len(question["prs"]) == 1 and not re.search(r"\d{3}", w))]
        if its and states.get(n) in ("MERGED", "CLOSED"):
            return f"#{n} {states[n].lower()}"
    return ""


def read(root, days, now):
    import ask_audit
    said, replies = ask_audit.read_chats(root, now - days * DAY, now)
    # A worker's own chat put nothing to him, and a chat of the config repo stands on that project's list, never on two.
    here = {m["sid"] for m in said if m.get("origin_root") == str(root)}
    return said, [r for r in replies if r["sid"] in here]


def listed(question, text):
    """Whether the Orchestrator's newest list of questions names it: one of its own reply words stands there."""
    return any(len(w.split()) > 1 and f" {w} " in f" {plain(text)} " for w in question["words"]) or bool(
        question.get("act") and plain(question["text"])[:60] in plain(text))


def newest_list():
    import work_queue
    files = sorted(work_queue.questions_dir().glob("questions-*.md"), key=lambda p: p.stat().st_mtime)
    return files[-1].read_text(encoding="utf-8", errors="replace") if files else ""


def rows(root):
    """(his questions in the store by id, when each closed one was closed)."""
    import obligations
    stored = {i: r for i, r in obligations.store_state(root)[0].items() if r.get("source") == SOURCE}
    return stored, {r["id"]: r["ts"] for r in obligations.store_rows(root) if r.get("t") == "close" and r.get("id") in stored}


def closed_since(question, stored, shut):
    """Whether its row was closed, answered or withdrawn, after he was last asked."""
    return any(r["state"] in ENDED and same(of_row(r), question) and question["last"] <= shut.get(i, question["last"]) for i, r in stored.items())


ASK_PARTS = ("question", "about", "look", "effects", "pick", "effect")
ANSWER_HOLDS_S = 7 * DAY  # so long an answered question stays away when a reply repeats it
HE_TYPED = "he typed "


def answered_before(row, shut, words, now):
    """His own words closed this row, and the ask offers nothing new. 28 Dec 2026: three answered ones stood in the status again."""
    return bool(row["state"] in ENDED and str(shut.get("evidence", "")).startswith(HE_TYPED) and now - shut["ts"] < ANSWER_HOLDS_S
                and set(map(plain, words)) <= set(row["reply_words"]))


def closes(root):
    import obligations
    return {r["id"]: r for r in obligations.store_rows(root) if r.get("t") == "close" and r.get("id")}


def note(root, sid, text, at, listed_prs=None, have=None):
    """Write the asks of one sent reply down, each once: put again it keeps its first time and takes the fuller text. A withdrawn one opens
    again when it is put again; one he answered does not. `listed_prs`: pull requests whose row in the status shows their asks already. `have`: the rows and closings already read."""
    import obligations
    import pr_status
    try:
        text = pr_status.split_glance_table(text or "")[1]  # the status repeats what is open, and asks nothing new
    except ValueError:
        pass
    found = offers(text)
    if not found:
        return []
    listed = []
    if any(a["prs"] for a in found):
        known = own_prs(root) if listed_prs is None else set(listed_prs)
        seen = pr_status.asked_words(text)  # what its own row will ask; one that this reader does not find is kept here
        listed = [a for a in found if a["prs"] and not set(a["prs"]) - known and all(n in seen and set(a["words"]) & set(seen[n][0]) for n in a["prs"])]
    (stored, shut), out = have or (rows(root)[0], closes(root)), []
    for ask in found:
        twins = [r for r in stored.values() if same(of_row(r), as_question(ask))]
        old = next((r for r in twins if r["state"] not in ENDED), None) or max(twins, key=lambda r: r["ts"], default=None)
        if ask in listed and not (old and old["state"] not in ENDED):
            continue  # the pull request's own row asks it
        whole, first = dict(ask), at
        if old and old["state"] not in ENDED:
            whole = dict(words=old.get("replies") or old["reply_words"], prs=old["prs"], **{k: old.get(k) or ({} if k == "effects" else None if k == "effect" else "") for k in ASK_PARTS})
            first = old["ts"]
            if not fill(whole, ask):
                continue
        elif old:
            if at <= shut.get(old["id"], {}).get("ts", 0) or answered_before(old, shut.get(old["id"], {}), ask["words"], at):
                continue
        words = [plain(w) for w in whole["words"]]
        ident = old["id"] if old and (old["state"] not in ENDED or set(words) <= set(old["reply_words"])) else \
            "q" + hashlib.sha256((" / ".join(sorted(words)) + " ".join(whole["prs"])).encode()).hexdigest()[:10]
        row = dict(t="open", ts=first, id=ident, source=SOURCE, owner="simon", session=sid, pr="", prs=whole["prs"], reply_words=words, replies=whole["words"],
                   item=(" / ".join(words) + ": " + (whole["question"] or whole["about"]))[:900], next=NEXT, **{k: whole[k] for k in ASK_PARTS})
        obligations.store_add(root, row, blocking=False)
        stored[ident] = {**row, "state": "open"}
        out.append(ident)
    return out


def own_prs(root):
    """The pull requests that have a row in his status, as the last read saw them."""
    import json
    import pr_status
    try:
        return {str(n) for n in json.loads(pr_status.facts_path(root).read_text())["snapshot"]["authored_open"]}
    except (OSError, ValueError, KeyError, TypeError):
        return set()


ASKS_BACK = re.compile(r"\bcontext\b|\bexplain\b|\broot cause\b|\bsuggest an?\b|\bwhat do you\b|\bgive me\b|\btell me (?:what|why|how|more)\b|"
                       r"\bdon.?t (?:know what|understand|get)\b", re.I)


@lru_cache(maxsize=512)
def his_own(text, said=()):  # said: a tuple; one message is held against every open ask
    """What he wrote in a message, dictated text included, without what he copied from our replies; '' for an agent's message."""
    import pr_status as ps
    import typed_messages
    text = re.sub(r"</?pasted_content\b[^>]*>", "\n", text or "")
    if ps.AGENT_OPENING.match(text) or not typed_messages.own_text(text) or ps._reports_a_result(text):
        return ""
    return typed_messages.strip_echoes(typed_messages.own_text(text), list(said))


def decides(own):
    """He says something about it, and does not only ask back."""
    import pr_status as ps
    return bool(not ASKS_BACK.search(own) and re.search(r"[A-Za-z]{2,}", ps._statements(re.sub(r"(?<!\S)/[a-z][\w:-]+", " ", own))))


def bound(question, message, said):
    """His free words when they clearly belong to this ask: written beside a copy of it, or behind its number in our last numbered list."""
    whole, own = plain(re.sub(r"</?pasted_content\b[^>]*>", " ", message["text"])), his_own(message["text"], said)
    if not own:
        return ""
    if len(question["words"]) > 1 and all(f" {w} " in f" {whole} " for w in question["words"]):
        if not said:  # our replies are not at hand to tell his words from the copy: only what follows the last reply word is his
            flat = " ".join(message["text"].split())
            ends = [m.end() for w in question["words"] for m in re.finditer(re.escape(w), re.sub(r"</?pasted_content\b[^>]*>", lambda t: " " * len(t[0]), flat), re.I)]
            own = re.sub(r"\A\W*(?:\([^)]*\)\W*)+", "", re.sub(r"</?pasted_content\b[^>]*>", " ", flat[max(ends):])).strip() if ends else ""
            return own if decides(own) else ""
        lines = [l for l in own.splitlines() if not re.match(r"\s*[-*•]\s", l)]
        last = max(question["words"], key=lambda w: plain(own).rfind(w))
        beside = [re.split(re.escape(last), l, flags=re.I)[-1] if last in plain(l) else l for l in
                  (lines + [l for l in own.splitlines() if l not in lines and last in plain(l)])]
        beside = " ".join(re.sub(r"\A\s*(?:\([^)]*\)\s*)+", "", x).strip() for x in beside).strip(" .")
        return beside if decides(beside) else ""
    for reply in reversed(list(said)):
        steps = {m[1]: plain(m[2]) for m in re.finditer(r"(?ms)^\s*(\d{1,2})[.)]\s+(.+?)(?=^\s*(?:\d{1,2}[.)]\s|$)|\Z)", reply)}
        if steps:
            mine = [n for n, line in steps.items() if any(f" {w} " in f" {line} " for w in question["words"])]
            words = re.search(rf"(?m)^\s*{mine[0]}[.):]?\s+(\S.*)$", own) if len(mine) == 1 else None
            return words[1].strip() if words and re.search(r"(?m)^\s*1[.):]?\s+\S", own) and decides(words[1]) else ""
    return ""


def settled(question, message, others=(), said=()):
    """His words in this message that answer the question, or ''."""
    if message["t"] <= question["first"]:
        return ""
    said = tuple(said)
    text = his_own(message["text"], said)
    if text and answer(question, [dict(message, text=text)], others):
        return text
    first = re.sub(r"\A(?:ok|okay|yes) | (?:please|then|it is)\Z", "", plain(re.split(r"[,.!\n]", text.strip(), maxsplit=1)[0]))
    if "?" not in text and first in question["words"] and not any(first in o["words"] for o in others if o["words"] != question["words"]):
        return text  # "beech, and make it quick"
    if text and question.get("pick") and ALL_PICKS.search(text) and "?" not in text:
        return text
    return bound(question, message, said)


def settle(root, messages, said=None, have=None):
    """Close each open question that one of his messages answers, with his words as the proof. `said(t)`: our replies before that time."""
    import obligations
    import pr_status
    known, shut = have or (rows(root)[0], {})
    stored, done = {i: r for i, r in known.items() if r["state"] not in ENDED}, []
    for m in sorted(messages, key=lambda m: m["t"]):
        others = [of_row(r) for r in stored.values()]
        for i, r in list(stored.items()):
            q = next(o for o, k in zip(others, stored) if k == i)
            words = settled(q, m, others, said(m["t"]) if said else ())
            if words:
                shut[i] = dict(t="close", ts=m["t"], id=i, evidence=f"{HE_TYPED}in chat {m['sid'][:8]} at " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(m["t"]))
                                                 + ': "' + pr_status.his_text(words)[:300] + '"')
                obligations.store_add(root, shut[i], blocking=False)
                known[i] = {**r, "state": "closed"}
                done.append(i)
        stored = {i: r for i, r in stored.items() if i not in done}
    return done


TAIL_BYTES = 4 * 1024 * 1024


def catch_up(root, sid, path, listed_prs=None, limit=TAIL_BYTES):
    """The end of the Orchestrator's own chat in order: each reply noted, each message of his read as an answer. A second read adds nothing."""
    import json
    import obligations
    import typed_messages
    entries = []
    for raw in obligations.native_tail(path, limit) if path and Path(path).is_file() else ():
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        at = obligations._local(e.get("timestamp") or "") if isinstance(e, dict) else None
        if not at or e.get("isSidechain") or e.get("isMeta") or e.get("isCompactSummary"):
            continue
        message, kind, extra = e.get("message") or {}, e.get("type"), e.get("attachment") or {}
        if kind == "assistant" and message.get("stop_reason") == "end_turn":
            entries.append((at, "reply", typed_messages.part_text(message.get("content"))))
        elif kind == "user" and typed_messages.typed_origin(e):
            content = message.get("content")
            entries.append((at, "his", content if isinstance(content, str) else typed_messages.part_text(content)))
        elif kind == "attachment" and extra.get("type") == "queued_command" and extra.get("commandMode") != "task-notification" and \
                (extra.get("origin") or {}).get("kind") not in ("task-notification", "peer"):
            entries.append((at, "his", typed_messages._content_text(extra.get("prompt") or "")))
    entries.sort(key=lambda e: e[0])
    replies = [(at, text) for at, kind, text in entries if kind == "reply"]
    listed_prs, have = own_prs(root) if listed_prs is None else listed_prs, (rows(root)[0], closes(root))  # read once: the store is large
    before = lambda t: tuple([text for at, text in replies if at < t][-20:])  # noqa: E731
    for at, kind, text in entries:
        if kind == "reply":
            note(root, sid, text, at, listed_prs, have)
        elif text.strip():
            settle(root, [dict(t=at, sid=sid, text=text)], before, have)


def open_rows(root, typed=(), asked_there=None):
    """What still waits for him, for the status: every open question and act of the store, but one that its pull request's own row asks:
    `asked_there` holds the reply words of each such row by number. `typed` are his newest messages [(time, text)], so that one he answered a moment ago is not asked again."""
    import obligations
    there = {n: set(map(plain, words)) for n, words in (asked_there or {}).items()}
    left = [r for r in obligations.ours(rows(root)[0].values()) if r["state"] in ("open", "blocked")
            and not (r["prs"] and all(there.get(n, set()) & set(r["reply_words"]) for n in r["prs"]))]
    all_of_them = [of_row(r) for r in left]
    return [r for r, q in zip(left, all_of_them) if not any(settled(q, dict(t=at, text=text, sid=""), all_of_them) for at, text in typed)]


def of_row(row):
    return dict(words=row["reply_words"], prs=row["prs"], text=row["item"].partition(": ")[2], first=row["ts"], act=row.get("act", False), pick=row.get("pick", ""))


def keep(root, days=3, now=None, since=0):
    """Write down each question asked after `since` once, close each that ended; returns (opened, closed, the choices that stood
    bundled). One he was asked again after its row closed opens again."""
    import obligations
    now = time.time() if now is None else now
    said, replies = read(root, days, now)
    alone, bundled = questions(replies)
    # A worker's report is a row of the store, not a reply to him: its BLOCKED line is read from there.
    reports = [dict(t=r["ts"], sid=r.get("session") or "", text=r.get("report") or r.get("item") or "", kind="report")
               for r in obligations.ours(obligations.store_rows(root)) if r.get("t") == "open" and r.get("source") == "handoff"]
    alone = alone + acts(replies + reports)
    (stored, shut), ends = rows(root), closes(root)
    mine = {i: of_row(r) for i, r in stored.items() if r["state"] not in ENDED}
    asked = alone + list(mine.values())
    states = obligations.pr_states(root, sorted({n for q in asked + bundled for n in q["prs"]}))
    over = lambda q: answer(q, said, asked) or ended(q, states)  # noqa: E731
    opened = closed = 0
    for q in alone:
        old = next((r for r in stored.values() if same(of_row(r), q)), None)
        if q["last"] < since or old and (old["state"] not in ENDED or q["last"] <= shut.get(old["id"], now)):
            continue
        if old and answered_before(old, ends.get(old["id"], {}), q["words"], q["last"]):
            continue
        if over(q if not old else {**q, "first": shut[old["id"]]}):
            continue
        key = q["text"] if q.get("act") else " / ".join(sorted(q["words"])) + " ".join(q["prs"])
        ident = old["id"] if old else ("a" if q.get("act") else "q") + hashlib.sha256(key.encode()).hexdigest()[:10]
        row = dict(t="open", ts=q["last"] if old else q["first"], id=ident, source=SOURCE, owner="simon", session=q["sid"], pr="",
                   prs=q["prs"], reply_words=q["words"], item=("only he can" if q.get("act") else " / ".join(q["words"])) + ": " + q["text"],
                   next=ACT_NEXT if q.get("act") else NEXT, **({"act": True} if q.get("act") else {}))
        obligations.store_add(root, row)
        stored[ident] = {**row, "state": "new"}
        opened += 1
    for r in stored.values():
        if r["state"] in ("open", "blocked"):
            done = over(mine[r["id"]])
            if done:
                proof = done if isinstance(done, str) else (f"{HE_TYPED}his answer in chat {done['sid'][:8]} at "
                                                            + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(done["t"])))
                obligations.store_add(root, dict(t="close", ts=now, id=r["id"], evidence=proof))
                closed += 1
    return opened, closed, [" / ".join(q["words"]) for q in bundled if q["last"] >= since and not over(q) and not closed_since(q, stored, shut)]


def daily(root, now=None):
    """The lines about his questions for the daily list: open ones that the newest list of questions does not name, and choices
    that stood bundled. The chats are read once a day; a read that fails is tried again on the next pass."""
    import obligations
    now, last = time.time() if now is None else now, None
    for r in obligations.store_rows(root):
        if r.get("t") == "questions-read":
            last = r
    if not last or now - last["ts"] >= DAY:
        try:
            # What was asked before the first read was judged by hand (24 Dec 2026); a missed day is read later, never skipped.
            since = last["ts"] if last else now - DAY
            last = dict(t="questions-read", ts=now, bundled=keep(root, max(3, (now - since) / DAY + 1), now, since)[2])
        except (OSError, RuntimeError, ValueError, KeyError, SystemExit, subprocess.SubprocessError):
            last = last or {}
        else:
            obligations.store_add(root, last)
    text = newest_list()
    missing = [r for r in obligations.ours(obligations.store_state(root)[0].values()) if r.get("source") == SOURCE and r["state"] == "open"
               and not listed(of_row(r), text)]
    return ([f"- {r['id']} | asked {time.strftime('%d %b', time.localtime(r['ts']))}, "
             + (f"not done, not on your newest list | {r['item'][:120]}" if r.get("act") else
                f"no answer, not on your newest list | {' / '.join(r['reply_words'])[:100]}")
             for r in sorted(missing, key=lambda r: -r["ts"])]
            + [f"- asked together with others in one step, put it alone | {b[:100]}" for b in last.get("bundled") or ()])


def main(argv=None):
    p = argparse.ArgumentParser(description="Questions put to Simon that he has not answered.")
    p.add_argument("mode", choices=("show", "keep"))
    p.add_argument("--root", required=True)
    p.add_argument("--days", type=float, default=14)
    a = p.parse_args(argv)
    root = Path(a.root).expanduser()
    if a.mode == "keep":
        opened, closed, bundled = keep(root, a.days)
        print(f"{opened} written down, {closed} ended, {len(bundled)} stood bundled")
        return 0
    import obligations
    said, replies = read(root, a.days, time.time())
    alone, bundled = questions(replies)
    alone = alone + acts(replies)
    states, text = obligations.pr_states(root, sorted({n for q in alone + bundled for n in q["prs"]})), newest_list()
    stored, shut = rows(root)
    for name, some in (("put alone", alone), ("bundled", bundled)):
        left = [q for q in some if not answer(q, said, alone) and not ended(q, states) and not closed_since(q, stored, shut)]
        print(f"{name}: {len(left)} of {len(some)} have no answer")
        for q in sorted(left, key=lambda q: -q["last"]):
            print(f"  {time.strftime('%d %b %H:%M', time.localtime(q['last']))} | {q['times']}x | {'listed' if listed(q, text) else 'NOT LISTED'} | "
                  f"{q['text'][:120] if q.get('act') else ' / '.join(q['words'])} | {', '.join('#' + n + ' ' + states.get(n, '?') for n in q['prs'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
