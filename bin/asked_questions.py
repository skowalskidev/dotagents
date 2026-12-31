#!/usr/bin/env python3
"""asked_questions.py: a question put to Simon stays listed until he answers it, or somebody withdraws it with a reason.

  asked_questions.py show --root DIR [--days N]   read-only: the questions without an answer, last asked first
  asked_questions.py keep --root DIR [--days N]   write them down as rows of source his-question (bin/obligations.py)
  asked_questions.py tried ID 'Tried: WHAT: "EXACT ANSWER"' --root DIR   note on a step only he can do that we tried it first

A question counts as put to him only when it stands alone: one numbered step, paragraph or table row in the closing block of a
reply (Your call, Questions, Needs you) that offers one choice with its own reply words. Several choices in one step are bundled:
they are named, so that each is put again alone. A question ends when he types one of its reply words, when the pull request it
wants merged, closed or held has ended, or with `obligations.py close <id> --evidence "withdrawn: <why>"`. Any other question
outlives its pull request: 24 Dec 2026, a choice about a check that a merged one had brought was asked on two days, never
answered, and fell off the list when the next day's list was written from memory.

An act only he can do is a row of the same list: a sign-in, an id or a key asked of him on a `Your part:` line or in a numbered
step of the closing block, or anywhere as `BLOCKED: needs Simon …`. It stays until he types the reply words given with it, or
it is closed with the proof that he did it or "withdrawn: <why>". 24 Dec 2026: two such acts were asked once, in a chat he
seldom opens, and fell off every later list. note_acts() writes it down where it is first said, in a reply or in another agent's message,
and whoever repeats it finds that row. It holds what was tried before he is asked; without that it reads "not tried yet", and the chat
that has it gets it back as its own next step. 31 Dec 2026: four agents passed on "only Simon can unlock it" for a key that his
keychain opened all along, because a locked screen had been read as "it is not there".

Since 28 Dec 2026 the top Orchestrator's reply is read when it is sent: note() writes each ask with reply words down at once, wherever
it stands in the reply, with its question, what each reply does and our pick. catch_up() reads his next message, and bin/pr_status.py
prints every open one. That day five asks without a pull request were on no status he asked for.

One rule decides every doubt: a question kept open by mistake costs one line, one closed by mistake is lost. Two asks are one only when
a reply word of their own and the subject agree (same()), and only listen() says when his words close one. Anything else he writes about
it stands in its row as "not read as an answer", for the Orchestrator to close with his words or to ask again.
"""
import argparse
import contextlib
import hashlib
import re
import subprocess
import sys
import time
from functools import lru_cache, partial
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
DAY = 86400
SOURCE = "his-question"
ENDED = ("closed", "withdrawn")
NEXT = "Put it to him again, alone and with its reply words, or withdraw it with a reason"
ACT_NEXT = 'Name it on every list until he did it (close with --evidence "done: <proof>"), or withdraw it with a reason'
TRY_NEXT = "Ours first: try the saved ways and note the answer (asked_questions.py tried); then he is asked"

FENCE = re.compile(r"```.*?(?:```|\Z)|^\s*>[^\n]*$", re.S | re.M)
STEP = re.compile(r"(?m)^(?=\s{0,3}\d+[.)]\s|\s{0,3}\|)|\n\s*\n(?=\S)")
CHOICE = r"(?:\*\*[“\"`]?[^*\n|]{2,70}?[”\"`]?\*\*|[“\"][^”\"\n|]{2,70}[”\"]|`[^`\n|]{2,70}`)"
OFFER = re.compile(rf"{CHOICE}(?:\s*(?:\([^)\n]{{0,120}}\))?\s*(?:,\s*or\b|,|/|\bor\b)\s*{CHOICE})+", re.I)
BULLETS = re.compile(rf"(?m)^\s+[-*]\s+({CHOICE})")
PR = re.compile(r"(?:#|/pull/)(\d{3,6})\b")
ON_THE_PR = re.compile(r"(?:merge|close|hold|ship|land)\b")


YOUR_PART = re.compile(r"(?mi)^\W{0,4}Your part\b[^:\n]{0,30}:\**[ \t]*(.+)$")
BLOCKED = re.compile(r"\bBLOCKED\W{0,3}needs?\s+Simon\b[\s:,*]*(?=[A-Za-z#\[])([^\n]{8,300})", re.I)
HIS_ACT = re.compile(r"\b(?:sign(?:ed)? in|log(?:ged)? ?in|re-?connect|re-?authori[sz]e|authori[sz]e|approve|grant|invite|send|paste|"
                     r"give|copy|create|add|generate|rotate|buy|pay|unlock|enable|upload|submit|publish|enter|type|run (?:this|it|the (?:line|command|block)))\b", re.I)
HIS_THING = re.compile(r"\bids?\b|\bproj_|\b(?:key|token|secret|password|passcode|code|console|dashboard|account|permission|access|"
                       r"certificate|billing|2fa|vault|passphrase|keychain|ssh|terminal)\b|app store connect|sign(?:ed)?[ -]in|log(?:ged)?[ -]?in", re.I)
THE_SENTENCE = r"(?:[^.\n]|\.(?!\s)){0,260}"
ONLY_HIM = re.compile(rf"\bonly (?:Simon|you) (?:can|knows?|may)\b(?! approve){THE_SENTENCE}", re.I)
SIMON_DOES = re.compile(rf"\bSimon (?:(?:must|has to|needs to|should) )?(?:signs? in|logs? in|types?|pastes?|enters?|unlocks?|approves?|grants?|adds?|creates?)\b{THE_SENTENCE}")
SHOWN = re.compile(r"(:\**)[ \t]*\n\s*(?:```\w*\n([^\n`]+)\n```|`([^`\n]+)`[ \t]*(?=\n|\Z))")  # the one line he shall paste
TRIED = re.compile(r"\btried\b[:,]?\s*([^“\"]{3,200}[“\"][^”\"]{2,200}[”\"])", re.I)
NOT_OURS = re.compile(r"\bnot ours to try\b\W*([^.\n]{4,160})", re.I)
UNSEEN = re.compile(r"\blocked screen|screen (?:is|was) locked|interaction is not allowed|time[sd]? ?-?out|unreachable|not reachable|no route to host|connection refused|"
                    r"could(?:n.t| not) (?:look|read|reach)|can(?:.t|not) be (?:reached|read)|needs[ _]a?[ _]?login", re.I)
SAVED = re.compile(r"passphrase|keychain|\bssh\b|unlock", re.I)  # such a thing may lie saved on a machine, so an agent can always try it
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


def bare(text):
    return " ".join(re.sub(r"\*\*|\]\([^)]*\)|\[", "", text).split())


def step_body(text):
    """The text without its fenced blocks, but with the one command that stands under "paste this:"; without it a row does not say what to paste."""
    from outbound_message import SHELL_START
    return FENCE.sub("", SHOWN.sub(lambda m: f"{m[1]} `{m[2] or m[3]}`" if SHELL_START.search(m[2] or m[3]) else m[0], text or ""))


def act_steps(reply):
    """The acts only he can do that one reply or report asks of him. A choice with reply words is a question, not an act."""
    import obligations
    body = step_body(reply.get("text"))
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
    # Said in a sentence: "only you know its passphrase", and in an agent's message "Simon unlocks it once with ssh-add".
    said = [] if found else [m[0] for p in (ONLY_HIM, *([SIMON_DOES] if reply.get("kind") else [])) for m in p.finditer(body)]
    found += [s for s in said if HIS_THING.search(s) and "?" not in s]
    return list(dict.fromkeys(re.sub(r"^\d+[.)]\s*", "", bare(a))[:300] for a in found))


def tried_in(text):
    """What was tried before he is asked, with the exact answer, or why no agent can try it; '' without one. A locked screen, a time-out or a
    machine that is away answered nothing, so it is no try. What may lie saved on a machine is never "not ours to try"."""
    said, his = TRIED.search(text), NOT_OURS.search(text)
    if said and not UNSEEN.search(said[1]):
        return "Tried: " + said[1].strip()
    return "Not ours to try: " + his[1].strip() if his and not SAVED.search(his[1]) else ""


def tries(reply, texts):
    """{act: its try}: each act has the words from itself to the next one, the first one also those before it."""
    flat = bare(step_body(reply.get("text")))
    spots = sorted((max(flat.find(t[:60]), 0), t) for t in texts)
    ends = [at for at, _ in spots[1:]] + [len(flat)]
    return {t: tried_in(flat[at if i else 0:end]) for i, ((at, t), end) in enumerate(zip(spots, ends))}


def acts(replies):
    """Each act only he can do once, with when it was first and last asked. A brief's text never reached him."""
    out = []
    for r in sorted(replies, key=lambda r: r["t"]):
        if r.get("kind") == "brief":
            continue
        steps = act_steps(r)
        held = tries(r, steps)
        for text in steps:
            words = [w for w in (plain(x) for x in REPLY_WITH.findall(text)) if w]
            new = dict(words=words, text=text, prs=sorted(set(PR.findall(text))), first=r["t"], last=r["t"], times=1, sid=r["sid"], act=True, tried=held[text])
            old = next((q for q in out if same(q, new)), None)
            if old:
                old.update(tried=new["tried"] or old["tried"], words=list(dict.fromkeys(old["words"] + words)), text=text, last=r["t"], times=old["times"] + 1)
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
CLOSING = re.compile(r"\W*(?:questions|your call|needs you|your part|still (?:open|waiting))\b", re.I)
PUTS = re.compile(r"\b(?:your call|still open|waits? for (?:you|your)|tell me|choose|recommend)\b", re.I)
SAYS = re.compile(r"\b(?:reply|say|answer|type)\b(?:\s+(?:with|just|either))?\W*\Z", re.I)


def offers(text):
    """Every ask with reply words in one reply: [dict(words, question, about, look, effects, pick, prs, effect)]. The words are read as
    bin/pr_status.py reads them. "or" and "/" join the replies of one ask, and so do list items under one question."""
    import pr_status as ps
    asks, group, head, about, title, closing, put = [], None, "", "", "", False, None
    for line in FENCE.sub("", text or "").splitlines():
        tokens = [m for m in ps.REPLY_TOKEN.finditer(line) if not ps.CODE_WORD.search(m[1]) and len(m[1].split()) <= 8 and not ALL_PICKS.search(m[1])]
        option = bool(tokens and re.match(r"\s*(?:[-*•]|\d+[.)])\s+\**`", line))
        before = line[:tokens[0].start()] if tokens else line
        closing = closing or bool(CLOSING.match(line))
        if not tokens or ps.SETTLED.search(before) or not (option or ps.ASKS_HIM.search(line)):
            if line.strip():
                head, about, group, put = line, head, None, None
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
            if option and not group and len(part) == 1 and put and words[0] in put["words"]:
                ask = put  # "Reply `a` or `b`." and then "- `a`: what it does", with no other line between
            elif option and group and len(part) == 1:
                ask = group  # the next choice under the same question
                ask["words"] += [w for w in words if w not in ask["words"]]
            else:
                asked = [x for x in re.split(r"(?<=[.?!])\s+", lead) if x.endswith("?")]
                own = re.sub(r"^\W*(?:your part|still (?:open|waiting)|reply)\b[^:]{0,30}:?\W*|\W*\b(?:just )?(?:reply|say)\W*\Z", "", ps.plain_line(before, 500), flags=re.I).strip(" :*-")
                named = SAID_IN.search(before if not option else head)
                ask_text = LABEL.sub("", ask_text) if (ask_text := option and told or " ".join(asked) or told or (lead if option else own)) else ""
                ask_text = "" if re.match(r"(?:reply|say|answer)\b[^?]*:\Z", ask_text, re.I) else ask_text  # "Reply with any of these:"
                refs = [n for w in words for n in re.findall(r"(?<![\w.])#?(\d{3,6})\b", w)] or PR.findall((named or [""])[0])
                sole = next((some for some in (set(PR.findall(before)), set(PR.findall(title)) if item else ()) if some), ())
                refs = refs or (sole if len(sole) == 1 else [])
                if not (refs or closing or "?" in line or (option or not own_words(before)) and ("?" in head or ps.ASKS_HIM.search(head))
                        or SAYS.search(before) or SAYS.search(line[:part[0].start()]) or any(m[2] for m in part) or PUTS.search(before)):
                    continue  # "I changed the reply words `Save` / `Cancel`" tells him something and asks nothing
                common = len(words) == 1 and plain(words[0]) in SAYS_NOTHING
                if common and not (option and head):
                    continue  # as the first of a list it waits for the others: "- `yes`: ..." and "- `no`: ..."
                ask = dict(words=words, question=ask_text, about=ps.plain_line("" if option and LEAD.match(head) else title if item and not option else about if option or not own else head, 300), look="", effects={},
                           pick="", prs=sorted(set(refs)), effect=None)
                if not (ask["question"] or ask["about"]):
                    ask["about"] = LABEL.sub("", ps.plain_line(line, 300))  # "Reply `end them` so I can end the old loops": the line says what it is about
                asks.append(ask)
                group = ask if option and ("?" in head or common) or option and LEAD.match(head) and len(line) - len(line.lstrip()) > len(head) - len(head.lstrip()) else None
            put = ask
            ask["effects"].update({w: t for w, t in effects.items() if w not in ask["effects"]})
            ask["pick"] = ask["pick"] or pick
            ask["look"] = ask["look"] or ps.ask_details(line, "", words)[0]
            ask["effect"] = ask["effect"] or ps.effect_of(line)
    return folded([a for a in asks if len(a["words"]) > 1 or plain(a["words"][0]) not in SAYS_NOTHING])


def own_words(before):
    return re.search(r"[A-Za-z]", before)


@lru_cache(maxsize=64)
def asks_of(text):
    """The asks of one reply of ours as same() compares them, those that a status in it repeats too."""
    return [*map(as_question, offers(text)), *status_asks(text)]


ALSO = "Also open, with the same reply words: "


def status_asks(text):
    """The questions of the status, which holds its reply words as ‘yes’: the rows of table 1, or without tables the lines that ask again."""
    import pr_status as ps
    try:
        tables = ps.split_glance_tables(text)[0]
    except ValueError:
        return []
    bare = lambda some: re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", some).replace(" (link unavailable)", "").strip(" *:")  # noqa: E731
    asks = []
    for line in tables.get("needs", "").splitlines()[2:]:
        cells = ps._cells(line)
        question, *rest = cells[-1].split("<br>")
        words = [plain(m[1]) for m in (re.match(r"‘([^’]+)’(?! in it)", part) for part in rest) if m]
        texts = [question, *(t for part in rest if part.startswith(ALSO) for t in part[len(ALSO):].split(" · "))]
        asks += [dict(words=words, prs=sorted(set(PR.findall(bare(cells[0])))), text=bare(t), about="") for t in texts if words]
    for line in text.partition(ps.AGAIN)[2].splitlines() if not tables else ():
        if m := re.match(r"\s*\d+[.)]\s+(.*?)((?:\s*(?:\bor\s+)?‘[^’]+’)+)\s*\Z", line):
            asks.append(dict(words=[plain(w) for w in re.findall(r"‘([^’]+)’", m[2])], prs=sorted(set(PR.findall(bare(m[1])))), text=bare(m[1]), about=""))
    return asks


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
        into = next((a for a in whole if a is not ask and {plain(p) for w in a["words"] for p in w.split(",")} & own(map(plain, ask["words"]))), None)
        if into:
            into["effects"] = {**ask["effects"], **into["effects"]}
            into["question"] = " ".join(filter(None, [into["question"], ask["question"]]))
            out.remove(ask)
    return out


def as_question(ask):
    return dict(words=[plain(w) for w in ask["words"]], prs=ask["prs"], text=ask["question"], about=ask.get("about") or "")


def fill(old, new):
    """What a repeat of an ask adds; True when something came in. A question stays as it was put: with other words it could no longer be
    told from a new one when the same reply is read again."""
    before = dict(old)
    for name in ("question", "about"):
        if new[name] and (not old[name] or name == "question" and "?" in new[name] and "?" not in old[name] and subject(dict(text=old[name])) <= subject(dict(text=new[name]))):
            old[name] = new[name]
    old["words"] = [*old["words"], *(w for w in new["words"] if plain(w) not in map(plain, old["words"]))]
    old["effects"] = {**new["effects"], **old["effects"]}
    old.update({k: old.get(k) or new.get(k) for k in ("look", "pick", "effect")}, prs=old["prs"] or new["prs"])
    return old != before


# A reply word made of these alone names no subject: it never makes two asks one, and closes one only where it can mean nothing else.
COMMON = frozenset("""yes no ok okay yep sure fine do it them this that these those not now later wait hold keep leave drop skip go ahead on off up in
    out stop start begin build make fix remove delete send run change changes done both all none yet end more first next pause cancel close open approve
    add use try take show merge turn a an the and or for with to of is me my you your i we us one please then""".split())
ASKING = frozenset("""should shall could would can may will which what when where who how why does did has have want need let still waiting about there
    here reply say answer pick question""".split())


def own(words):
    """The reply words that name their subject: "bench yes" does, "yes" and "keep it" do not."""
    return {w for w in words if not set(w.split()) <= COMMON}


HOW = frozenset("paste type run press enter return open click reply once line command terminal window tab space herdr mac simon only know then".split())  # of every step


def subject(question, besides=()):
    """What a question is about, without the words every question has and those of `besides`."""
    return {w for w in plain(question["text"]).split() if len(w) > 2} - COMMON - ASKING - SMALL - {t for w in besides for t in w.split()}


def one_act(a, b):
    """Both offer the same act on the same pull request: "merge 4100" and "close 4100" can mean one thing. "yes 4100" can not."""
    return bool({w for w in set(a["words"]) & set(b["words"]) for n in set(a["prs"]) & set(b["prs"]) if re.fullmatch(rf"(?:merge|close|review|reopen) {n}", w)})


def same(a, b):
    """One question asked twice: a reply word of its own in common and the same subject (one says all that the other is about: order 4411 is
    not order 4412); the same pull request is not enough, one act on it by its number is. With common reply words alone ("yes", "keep it") the words and the question must be the same. In doubt they are two: a
    question that stands twice costs a line, two in one row lose one (28 Dec 2026).
    One act asked twice: half of the shorter wording's words stand in the other, those of every step apart. 31 Dec 2026: "paste this in a
    Terminal window and type your Mac password" and the passphrase of a key became one row, and the first of the two was lost."""
    if bool(a.get("act")) != bool(b.get("act")):
        return False
    if a["prs"] and b["prs"] and not set(a["prs"]) & set(b["prs"]):
        return False
    if a.get("act"):
        x, y = ({w for w in plain(q["text"]).split() if len(w) > 2 and w not in SMALL | HOW} for q in (a, b))
        return x == y or len(x & y) >= max(3, min(len(x), len(y)) / 2)
    if one_act(a, b):
        return True
    x, y = set(a["words"]), set(b["words"])
    if shared := own(x & y):
        p, q = subject(a, shared), subject(b, shared)
        return p <= q or q <= p if p and q else x <= y or y <= x
    if x != y:
        return False
    p, q = (" ".join(re.sub(r"[^\w?#$ ]", " ", (some["text"] or some.get("about") or "").lower().replace("?", " ? ")).split()) for some in (a, b))
    return p == q or any(short.endswith("?") and f" {short} " in f" {long} " for short, long in ((p, q), (q, p)))


SUM = re.compile(r"(?i)[$€£฿]\s?\d(?:[\d.,]*\d)?|\b\d(?:[\d.,]*\d)?\s?(?:[$€£฿]|(?:usd|eur|thb|gbp|euros?|dollars?|baht|pounds?)\b)"
                 r"|(?<=\brefund )\d(?:[\d.,]*\d)?\b")
MERGE_LINE = re.compile(r"merge((?: #?\d+)+)")
NOT_YET = re.compile(r"(?:changes?|hold|leave|wait|wait for me|later|not yet|no)(?: #?\d+)*")  # beside a merge line it asks nothing else


def replaces(old, new):
    """Does the newer row's question take the place of the older one's? 1 yes, 0 perhaps, -1 they are two. A yes needs what can be
    compared by itself: a longer merge line that holds every pull request of the older one, or the same words with another sum of money.
    The same reply words alone are a perhaps: order 4411 and order 4412, or the export page and the login page, share them."""
    a, b = of_row(old), of_row(new)
    x, y = set(map(plain, a["words"])), set(map(plain, b["words"]))
    line = lambda words: [set(re.findall(r"\d+", m[1])) for w in words if (m := MERGE_LINE.fullmatch(w))]  # noqa: E731
    if mine := line(x):
        numbers = set().union(*mine, map(str, a["prs"]))
        if any(numbers <= longer for longer in line(y)):
            return 1 if all(MERGE_LINE.fullmatch(w) or NOT_YET.fullmatch(w) for w in x) else 0
    said = lambda row, q: " ".join([*(row.get("replies") or row.get("reply_words") or []), "|", q["text"]])  # noqa: E731
    one, two = said(old, a), said(new, b)
    sums = lambda text: sorted(m.replace(" ", "").lower() for m in SUM.findall(text))  # noqa: E731
    if set(a["prs"]) == set(b["prs"]) and sums(one) and sums(two) and sums(one) != sums(two):
        if plain(SUM.sub(" SUM ", one)) == plain(SUM.sub(" SUM ", two)) and len(subject(a, x)) >= 2:
            return 1
        if len(subject(a, x) & subject(b, y)) > min(len(subject(a, x)), len(subject(b, y))) / 2:
            return 0
    return 0 if x and x == y and set(a["prs"]) == set(b["prs"]) and subject(a, x) & subject(b, x) else -1


def replacements(rows):
    """({older id: the newer row that takes its place}, {older id: the id of one that perhaps does}) among the open questions put to him.
    Only those: never an ask he typed, never a step only he can do, and one he wrote something about stays."""
    asks = sorted((r for r in rows if r.get("source") == SOURCE and not r.get("act") and r["state"] in ("open", "blocked")),
                  key=lambda r: r.get("ts") or 0)
    sure, maybe = {}, {}
    for k, old in enumerate(asks):
        for new in reversed(asks[k + 1:]):
            got = replaces(old, new) if (new.get("ts") or 0) > (old.get("ts") or 0) else -1
            if got == 1 and not old.get("perhaps"):
                sure[old["id"]] = new
                break
            if got >= 0:
                maybe.setdefault(old["id"], new["id"])
    return sure, {i: n for i, n in maybe.items() if i not in sure}


def close_replaced(root, now, store=None):
    """Close each question that a newer one replaced, with that one's id as the proof. How many."""
    import obligations
    store = store or Store(root)
    sure, _ = replacements(store.rows.values())
    for ident, new in sure.items():
        row = dict(t="close", ts=now, id=ident, replaced_by=new["id"],
                   evidence=f"withdrawn: replaced by {new['id']} ({' / '.join(new.get('reply_words') or [])[:120]})")
        obligations.store_add(root, row, blocking=False)
        store.shut[ident], store.rows[ident] = row, {**store.rows[ident], "state": "closed"}
    return len(sure)


def adds_nothing(ask, row):
    """The ask is about nothing that the row does not name. Its reply words are no subject."""
    return bool(ask.get("act")) or subject(ask, ask["words"]) <= subject(row)


def alike(a, b):
    """Perhaps one question in other words, with the same reply words. Good enough to show them together or to mark both, never to make them one.
    Two that differ in a number (order 4411, order 4412) are two."""
    x, y, p, q = set(a["words"]), set(b["words"]), subject(a), subject(b)
    named = own(x | y)
    if not (x and y and (a["prs"] == b["prs"] or named and not (a["prs"] and b["prs"]))) or a.get("act") or b.get("act"):
        return False
    if named:
        if x == y and any(n in w.split() for n in a["prs"] for w in named):
            return True  # `yes 4100` twice: both stand under that pull request
        if x != y or any(re.search(r"\d", w) and w.strip("#") not in {*a["prs"], *b["prs"]} for w in p ^ q):
            return False
    return bool((x <= y or y <= x) and 2 * len(p & q) > min(len(p), len(q)) > 0)


def asked_in(step):
    """The question of a whole step, as offers() takes it, so that the daily read finds the row that note() wrote."""
    step = re.sub(r"\*\*|\A\s*\d+[.)]\s+", "", step)
    first = OFFER.search(step)
    before = step[:first.start()] if first else ""
    return " ".join(s.strip() for s in re.findall(r"[^.?!\n]*\?", step)) or (before if own_words(before) else step)


def questions(replies):
    """(put alone, only ever bundled), each question once with when it was first and last asked. The newest wording stands."""
    alone, bundled = [], []
    for r in sorted(replies, key=lambda r: r["t"]):
        if r.get("kind"):
            continue  # an agent's brief or report never reached him
        for into, found in zip((alone, bundled), offered(r["text"])):
            for words, text, prs in found:
                new = dict(words=words, text=asked_in(text), whole=text, prs=prs, first=r["t"], last=r["t"], times=1, sid=r["sid"])
                old = next((q for q in into if same(q, new)), None)
                if old:
                    old.update(words=list(dict.fromkeys(old["words"] + words)), text=new["text"], whole=text, prs=prs or old["prs"], last=r["t"], times=old["times"] + 1)
                else:
                    into.append(new)
    return alone, [q for q in bundled if not any(same(q, a) for a in alone)]


FILLERS = r"(?:(?:ok|okay|yes|yeah|yep|sure|please|then|so|and|let s|i|we|d|ll|would|want|take|choose|pick|go|with|agree|do|the)[ |]+)*"
AFTER = r"(?=[ ]*(?:\||\Z)|[ ]+(?:please|thanks|thank you|ok|okay|it is|then|for me)\b)"
HEDGE = re.compile(r"\b(?:not|dont|(?:don|doesn|didn|isn|won|can|wouldn|shouldn) t|cannot|never|no|nor|neither|either|why|if|should|did|does|what|which|how|whether|unless|"
                   r"until|except|but|without|instead|maybe|perhaps|or|think|wait|hold|rest|apart|other than)\b")
TAKES_BACK = re.compile(r"\W*(?:no|not|but|except|unless|wait|actually|hmm|sorry|only|if|or|maybe|perhaps)\b", re.I)
DOUBT = re.compile(r"\b(?:let me (?:think|check|look|see|ask|talk)|think about (?:it|that|this)|not sure|(?:don t|dont) know|chang\w+ my mind|on second thought|hold on|not yet|"
                   r"never mind|forget (?:it|that)|scratch that|take (?:it|that) back)\b")


def spoken(words, text):
    """The reply words that stand in a text; one inside a longer one ("bench" in "no bench") doesn't count by itself."""
    left, found = f" {plain(text)} ", set()
    for w in sorted(words, key=len, reverse=True):
        if f" {w} " in left:
            found.add(w)
            left = left.replace(f" {w} ", " | ").replace(f" {w} ", " | ")
    return found


def unsure(line, word):
    """A question, a refusal, a condition or an exception stands beside the word."""
    return "?" in line or bool(HEDGE.search(f" {plain(line)} ".replace(f" {word} ", " | ")))


def answers_in(line, words):
    """The answers on one line, each by itself ("bench yes, wall no"). A line with anything else in it stays whole, so that a doubt in one
    part ("if it is cheap, bench yes") counts for all of it."""
    if not words:
        return [line]
    known = "|".join(r"\W+".join(map(re.escape, w.split())) for w in sorted(words, key=len, reverse=True))
    parts = re.split(rf"\s*(?:[,;]\s*(?:and\s+)?|\band\s+)(?=(?:{known})(?!\w))", line, flags=re.I)
    if all(any(opens(part, w, whole=True) and not unsure(part, w) for w in words) for part in parts):
        return parts
    return [line]


def opens(line, word, whole):
    """A sentence of the line begins with the word. `whole`: nothing but a pause or a "please" may follow it."""
    for sentence in re.split(r"(?<=[.!?])\s+", line):
        flat = " ".join(re.sub(r"[^\w#$| ]", " ", re.sub(r"[,;:.!()\u2013\u2014]+", " | ", sentence.lower())).split())
        if re.match(r"[| ]*" + FILLERS + r"[ |]+".join(map(re.escape, word.split())) + (AFTER if whole else r"(?!\w)"), flat):
            return True
    return False


def fills(line, word):
    """The word is all he says on the line."""
    return "?" not in line and re.fullmatch(rf"(?:(?:ok|okay|yes|please|then|so) )*{re.escape(word)}(?: (?:please|thanks|thank you|then|it is|ok|okay))*", plain(line))


def numbered(text):
    """{number: its step as plain words} of the last numbered list in a reply."""
    steps, last = {}, 0
    for m in re.finditer(r"(?ms)^\s*(\d{1,2})[.)]\s+(.+?)(?=^\s*(?:\d{1,2}[.)]\s|$)|\Z)", FENCE.sub("", text)):
        if int(m[1]) <= last:
            steps = {}
        steps[m[1]], last = plain(m[2]), int(m[1])
    return steps


def places(questions, said):
    """{number: index} of the questions in our newest numbered list. Two questions at one number, or one at two, have no place."""
    steps = next((found for found in map(numbered, reversed(said)) if found), {})
    at = {}
    for i, q in enumerate(questions):
        mine = [n for n, step in steps.items() if (any(f" {w} " in f" {step} " for w in own(q["words"])) or q["words"] and not own(q["words"]) and
                                                   all(f" {w} " in f" {step} " for w in q["words"])) and subject(q) <= set(step.split())]
        if len(mine) == 1:
            at.setdefault(mine[0], []).append(i)
    return {n: found[0] for n, found in at.items() if len(found) == 1}


def asked_alone(reply, word, question):
    """This reply put exactly one question that has this word, this one, and no other question. A status must hold no other row to answer."""
    import pr_status as ps
    asks = [a for a in asks_of(reply) if word in a["words"]]
    if len(asks) != 1 or not same(asks[0], question) or status_asks(reply) and len(asks_of(reply)) != 1:
        return False
    try:
        reply = ps.split_glance_table(reply)[1]
    except ValueError:  # one table twice
        return False
    mine = plain(asks[0]["text"])
    return all(plain(s) in mine or mine and mine in plain(s) for s in re.findall(r"[^.?!\n]*\?", re.sub(r"https?://\S+", "", FENCE.sub("", reply))) if plain(s))


def listen(questions, message, said=(), only=None):
    """What one message of his means for the questions open then: {index: (whether it answers, his words)}. `said`: our replies before it, the
    oldest first. It answers with
    - a reply word that belongs to one open question alone, opening a sentence of his own, with no doubt beside it;
    - a common word ("yes") that is all he says on its line, when our newest reply asked one question and with that word;
    - either of them on his line N, for question N of our newest numbered list;
    - "all your picks", for the questions of our newest reply that asked any.
    What else he writes about a question is no answer: his words beside a copy of it, two of its words, a condition, a refusal."""
    said, text = tuple(said), message["text"] or ""
    mine = his_own(text, said)
    if not mine:
        return {}
    then = [i for i, q in enumerate(questions) if q["first"] < message["t"]]
    every, whole = {w for i in then for w in own(questions[i]["words"])}, []
    for raw in filter(str.strip, mine.splitlines()):
        number = re.match(r"\s*(\d{1,2})(?:[.):]+\s*|\s+)(\S.*)", raw)
        whole.append((number[1], number[2]) if number else ("", re.sub(r"\A\s*[-*•]\s+", "", raw)))
    lines, steady = [], []
    for (n, line), (number, after) in zip(whole, [*whole[1:], ("", "")]):
        back = not number and not any(opens(after, w, whole=True) for w in every) and (TAKES_BACK.match(after) or DOUBT.search(plain(after)))
        for part in answers_in(line, every):
            lines.append((n, part))
            steady.append(not back)
    at = {n: then[k] for n, k in places([questions[i] for i in then], said).items()}
    listed = any(n in at and spoken(questions[at[n]]["words"], line) for n, line in lines)  # he answers our list, and gives no list of his own
    copy, asking = plain(re.sub(r"</?pasted_content\b[^>]*>", " ", text)), next((r for r in reversed(said) if asks_of(r)), "")
    ours = {plain(line) for reply in said for line in reply.splitlines()}  # "Your part:" is too short to be known as a copy
    free = "\n".join(line for line in mine.splitlines() if plain(line) not in ours) or mine
    found = {}
    for i in then if only is None else [i for i in then if i in only]:
        q = questions[i]
        its, words = own(q["words"]), set(q["words"])
        named, clear, about, bare = set(), set(), [], set()
        for (n, line), firm in zip(lines, steady):
            here = at.get(n) == i if n else False
            heard = spoken(words if here else its, line)
            if heard or here and (listed or subject(q) & set(plain(line).split())):
                about.append(line)
            named |= heard
            for w in heard:
                put = [a for a in asks_of(asking) if w in a["words"]]  # two open ones have it: it answers the one we put last
                alone = here or not any(w in questions[o]["words"] for o in then if o != i) or len(put) == 1 and same(put[0], q) and not any(
                    (subject(questions[o], [w]) - subject(q)) & set(plain(line).split()) for o in then if o != i and w in questions[o]["words"])  # nor does he name the other
                clear.add((w, bool(firm and alone and not unsure(line, w) and opens(line, w, whole=True)), line))
            if not n:
                bare |= {(w, firm, line) for w in words - its if fills(line, w)}
        if len(named) == 1 and all(good for _, good, _ in clear):
            found[i] = (True, about[0])
        elif not named and len(bare) == 1 and said and [f for _, f, _ in bare] == [True] and asked_alone(said[-1], next(iter(bare))[0], q):
            found[i] = (True, next(iter(bare))[2])
        elif q.get("pick") and ALL_PICKS.search(mine) and any(same(a, q) for a in asks_of(asking)):
            k = next(k for k, (_, line) in enumerate(lines) if ALL_PICKS.search(line)) if any(ALL_PICKS.search(line) for _, line in lines) else 0
            rest = set(plain(ALL_PICKS.sub(" ", mine)).split())
            good = steady[k] and not unsure(lines[k][1], "") and re.match(FILLERS + r"all (?:of )?(?:your|my) picks", plain(lines[k][1])) \
                and not rest & (subject(q) | {t for w in its for t in w.split()} - COMMON)
            found[i] = (bool(good), lines[k][1] if good else free)
        elif about:
            found[i] = (False, " / ".join(about))
        elif on_it := [line for _, line in whole for n in q["prs"] if re.search(rf"(?<![\w.])#?{n}\b", line)]:
            found[i] = (False, " / ".join(dict.fromkeys(on_it)))  # he wrote about its pull request
        elif any(opens(line, w, whole=False) for n, line in lines if not n for w in words - its) and any(same(a, q) or alike(a, q) for a in asks_of(asking)):
            found[i] = (False, free)
        elif words and all(f" {w} " in f" {copy} " for w in words) and not all(f" {w} " in f" {plain(mine)} " for w in words) \
                and (its or plain(q["text"]) and plain(q["text"]) in copy):
            found[i] = (False, free)  # written beside a copy of it
    return {i: verdict for i, verdict in found.items() if re.search(r"[A-Za-z]", verdict[1])}


def answer(question, said, others=(), before=None):
    """His message that answers the question, with the words that do it, else None. `before(message)`: our replies of that chat until then."""
    every = [question, *(o for o in others if o is not question and not same(o, question))]
    for m in said:
        if m["t"] > question["first"]:
            closes, words = listen(every, m, before(m) if before else (), only=(0,)).get(0, (False, ""))
            if closes:
                return {**m, "words": words}
    return None


def ended(question, states):
    """The end of the pull requests this question wanted merged, closed or held, else ''. Every one it names has ended: a merge line
    of three is still open while one of them is."""
    found = ""
    for n in question["prs"]:
        if not any(ON_THE_PR.match(w) and (n in w.split() or len(question["prs"]) == 1 and not re.search(r"\d{3}", w)) for w in question["words"]):
            continue
        if states.get(n) not in ("MERGED", "CLOSED"):
            return ""
        found = found or f"#{n} {states[n].lower()}"
    return found


def read(root, days, now):
    import ask_audit
    said, replies = ask_audit.read_chats(root, now - days * DAY, now)
    # A worker's own chat put nothing to him, and a chat of the config repo stands on that project's list, never on two.
    here = {m["sid"] for m in said if m.get("origin_root") == str(root)}
    return said, [r for r in replies if r["sid"] in here]


def listed(question, text):
    """Whether the Orchestrator's newest list of questions names it: one of its own reply words, or the question, stands there."""
    return any(f" {w} " in f" {plain(text)} " for w in own(question["words"])) or bool(
        plain(question["text"]) and plain(question["text"])[:60] in plain(text))


def newest_list():
    import work_queue
    files = sorted(work_queue.questions_dir().glob("questions-*.md"), key=lambda p: p.stat().st_mtime)
    return files[-1].read_text(encoding="utf-8", errors="replace") if files else ""


class Store:
    """His questions as the store of this machine holds them. One that only another machine has is that machine's to show."""

    def __init__(self, root):
        self.root = root
        self.read()

    def read(self):
        import obligations
        import record_sync
        lines = obligations.store_rows(self.root)
        every = obligations.state_of(lines, record_sync.kept_reports(self.root))[0]
        self.taken = set(every)
        self.elsewhere = [r for r in every.values() if r.get("source") == SOURCE and r.get("on_machine") and r["state"] in ("open", "blocked")]
        self.rows = {i: r for i, r in every.items() if r.get("source") == SOURCE and not r.get("on_machine")}
        self.shut = {r["id"]: r for r in lines if r.get("t") == "close" and r.get("id") in self.rows}
        self.heard = {r["id"]: r["ts"] for r in lines if r.get("t") == "perhaps" and r.get("id") in self.rows}

    def twin(self, question):
        """Its row: the open one, else the one closed last. A question that names more than the row's own ("... for order 4412?") is a new one."""
        twins = [r for r in self.rows.values() for q in [of_row(r)] if same(q, question) and (
            "?" not in q["text"] or adds_nothing(question, q) or one_act(q, question))]
        return next((r for r in twins if r["state"] not in ENDED), None) or max(twins, key=lambda r: self.shut.get(r["id"], r)["ts"], default=None)

    def new_id(self, kind, words, prs, text):
        """The question is part of its id: with the reply words alone a second "yes" or "no" took the place of the first (28 Dec 2026)."""
        ident = kind + hashlib.sha256(" / ".join([*sorted(words), *prs, plain(text)]).encode()).hexdigest()[:10]
        while ident in self.taken:
            ident += "x"
        return ident

    def keep(self, row):
        self.rows[row["id"]] = {**row, "state": "open"}
        self.taken.add(row["id"])


def rows(root):
    """(his questions in the store by id, when each closed one was closed)."""
    store = Store(root)
    return store.rows, {i: r["ts"] for i, r in store.shut.items()}


def closed_since(question, stored, shut):
    """Whether its row was closed, answered or withdrawn, after he was last asked."""
    return any(r["state"] in ENDED and same(of_row(r), question) and question["last"] <= shut.get(i, question["last"]) for i, r in stored.items())


ASK_PARTS = ("question", "about", "look", "effects", "pick", "effect")
ANSWER_HOLDS_S = 7 * DAY  # so long an answered question stays away when a reply repeats it
HE_TYPED = "he typed"


def answered_before(row, shut, ask, now):
    """His closing words hold a reply word of this very question, and the ask offers nothing new. 28 Dec 2026: three answered ones stood in
    the status again. Any other close opens again when the question is put again, so that a wrong one can be repaired."""
    evidence = str(shut.get("evidence", ""))
    said, words = plain(evidence.partition(": ")[2]), ask["words"]
    return bool(row["state"] in ENDED and evidence.startswith(HE_TYPED) and now - shut["ts"] < ANSWER_HOLDS_S
                and set(map(plain, words)) <= set(row.get("reply_words") or ()) and (own(words) or of_row(row)["text"])
                and any(f" {w} " in f" {said} " for w in row["reply_words"]) and adds_nothing(ask, of_row(row)))


def proof(message, words, pick=""):
    """His words, and the pick that "all your picks" stands for: with it a repeat of the question stays closed."""
    import pr_status
    return (f"{HE_TYPED} in chat {message['sid'][:8]} at " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(message["t"]))
            + ': "' + pr_status.his_text(words)[:300] + '"' + (f", our pick: {pick}" if pick and ALL_PICKS.search(words) else ""))


def row_for(store, ask, sid, at, elsewhere):
    """The row that this ask adds or fills, or None. `elsewhere`: the row of its pull request asks it."""
    old = store.twin(as_question(ask))
    still, whole, first = bool(old and old["state"] not in ENDED), dict(ask), at
    if elsewhere and not still:
        return None
    if still:
        whole = dict(words=old.get("replies") or old.get("reply_words") or [], prs=old.get("prs") or [],
                     **{k: old.get(k) or ({} if k == "effects" else None if k == "effect" else "") for k in ASK_PARTS})
        first = old["ts"]
        if not fill(whole, ask):
            return None
    elif old:
        shut = store.shut.get(old["id"], {})
        if at <= shut.get("ts", 0) or answered_before(old, shut, as_question(ask), at):
            return None
    words = [plain(w) for w in whole["words"]]
    ident = old["id"] if old and (still or set(words) <= set(old.get("reply_words") or ())) else \
        store.new_id("q", words, whole["prs"], whole["question"] or whole["about"])
    return dict(t="open", ts=first, id=ident, source=SOURCE, owner="simon", session=sid, pr="", prs=whole["prs"], reply_words=words, replies=whole["words"],
                item=(" / ".join(words) + ": " + (whole["question"] or whole["about"]))[:900], next=NEXT, **{k: whole[k] for k in ASK_PARTS}, **({"perhaps": old["perhaps"]} if still and old.get("perhaps") else {}))


def act_row(store, q, old):
    """The row of a step only he can do, new or `old` with what was tried since."""
    still = bool(old and old["state"] not in ENDED)
    tried = q.get("tried") or still and old.get("tried") or ""
    text = q.get("whole", q["text"])
    return dict(t="open", ts=old["ts"] if still else q["last"] if old else q["first"], id=old["id"] if old else store.new_id("a", [], q["prs"], q["text"]), source=SOURCE,
                owner="simon", session=old["session"] if still else q["sid"], pr="", prs=q["prs"], reply_words=q["words"], act=True, tried=tried,
                item=f"only he can{'' if tried else ', not tried yet'}: {text}", next=ACT_NEXT if tried else TRY_NEXT)


def note_acts(root, sid, text, at, kind=""):
    """Write each step for him down where it is first said: in a reply, or with a `kind` in another agent's message. One that stands already
    takes only the try it lacked, one that was closed opens again. Returns the ids written."""
    import obligations
    import pr_status
    if not kind:
        with contextlib.suppress(ValueError):
            text = pr_status.split_glance_table(text or "")[1]  # the status repeats what is open
    found, out = acts([dict(t=at, sid=sid, text=text, kind=kind)]), []

    def stands(store, q):
        old = store.twin(q)
        return old and (at <= store.shut.get(old["id"], old)["ts"] or answered_before(old, store.shut.get(old["id"], {}), q, at) if old["state"] in ENDED
                        else old.get("tried") or not q["tried"])

    if not found or all(map(partial(stands, Store(root)), found)):
        return out  # the usual case, and it holds no lock while the store is read
    with obligations.store_lock(root, blocking=False):
        store = Store(root)
        for q in found:
            if stands(store, q):
                continue
            row = act_row(store, q, store.twin(q))
            obligations.append_locked(root, row)
            store.keep(row)
            out.append(row["id"])
    return out


def key_is_open(row):
    """The step is about a machine's key, and the ssh agent of his Mac holds it now: nobody has to unlock anything."""
    import tab_resume
    text = row["item"]
    if not SAVED.search(text) or not tab_resume.his_mac():
        return False
    files = [f for name, some in tab_resume.keys().items() for f in some if re.search(rf"\b{re.escape(name)}\b|\b{re.escape(Path(f).name)}\b", text)]
    return any(map(tab_resume.in_agent, files))


def untried(root, sid, lines):
    """[(key, line)] for the chat that holds a step nobody tried yet, with the way it was opened last time. One whose key is open is closed.
    It reads the lines of the store as they stand: folding them all once more at every prompt costs a second."""
    import obligations
    held, done, out = {}, {}, []
    for r in sorted((r for r in lines if r.get("t") == "close" or r.get("t") == "open" and r.get("act") and not r.get("on_machine")), key=lambda r: r.get("ts") or 0):
        if r["t"] == "open":
            held[r["id"]] = r
        elif held.pop(r.get("id"), None) and str(r.get("evidence", "")).startswith("done"):
            done[r["id"]] = f" Last time: {r['evidence'][:160]}."
    for ident, r in held.items():
        if r.get("tried"):
            continue
        if key_is_open(r):
            obligations.store_add(root, dict(t="close", id=ident, ts=time.time(), evidence="done: the key is open in the ssh agent, read by asked_questions.py"))
        elif r.get("session") == sid:
            out.append(("untried:" + ident, f"[{ident}] named as a step only Simon can do, and no try stands with it: \"{r['item'].partition(': ')[2][:160]}\".{done.get(ident, '')} Try it now: "
                        f"the saved route or keychain, and the way it worked last time. It works: obligations.py close {ident} --evidence \"done: <how>\". It does not: asked_questions.py tried {ident} "
                        "'Tried: <what>: \"<exact answer>\"', then ask him. A locked screen, a time-out or a machine that is away is no answer: look again later. His own account's sign-in, "
                        "his money, his yes or his phone: 'Not ours to try: <which>'"))
    return out[:5]


def note(root, sid, text, at, listed_prs=None, store=None):
    """Write the asks of one sent reply down, each once: put again it keeps its first time and takes what was missing. A closed one opens
    again when it is put again, but not one that he answered. `listed_prs`: pull requests whose row in the status shows their asks already."""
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
        listed = [a for a in found if a["prs"] and not set(a["prs"]) - known and all(n in seen and set(a["words"]) <= set(seen[n][0]) for n in a["prs"])
                  and all(pr_status.ONLY_MERGE.fullmatch(w) for w in a["words"])]  # its row shows the newest ask only: a choice asked before the merge word was lost
    store, out = store or Store(root), []
    if not any(row_for(store, a, sid, at, a in listed) for a in found):
        return out
    with obligations.store_lock(root, blocking=False):
        store.read()  # his answer can have come in since: an older read opened it again
        for ask in found:
            row = row_for(store, ask, sid, at, ask in listed)
            if row:
                obligations.append_locked(root, row)
                store.keep(row)
                out.append(row["id"])
    if out:
        with contextlib.suppress(OSError):  # a busy store: the daily list closes it
            close_replaced(root, max(at, time.time()), store)
    return out


def own_prs(root):
    """The pull requests that have a row in his status, as the last read saw them."""
    import json
    import pr_status
    try:
        return {str(n) for n in json.loads(pr_status.facts_path(root).read_text())["snapshot"]["authored_open"]}
    except (OSError, ValueError, KeyError, TypeError):
        return set()


@lru_cache(maxsize=512)
def his_own(text, said=()):  # said: a tuple; one message is held against every open ask
    """What he wrote in a message, dictated text included, without what he copied from our replies; '' for an agent's message."""
    import pr_status as ps
    import typed_messages
    text = re.sub(r"</?pasted_content\b[^>]*>", "\n", text or "")
    if ps.AGENT_OPENING.match(text) or not typed_messages.own_text(text) or ps._reports_a_result(text):
        return ""
    return typed_messages.strip_echoes(typed_messages.own_text(text), list(said))


def settle(root, messages, said=None, store=None):
    """Close each open question that one of his messages answers, with his words as the proof, and write down in the row of any other what
    he wrote about it. `said(t)`: our replies before that time. A message is read once for each question."""
    import obligations
    import pr_status
    store, done = store or Store(root), []
    for m in sorted(messages, key=lambda m: m["t"]):
        left = [r for r in store.rows.values() if r["state"] not in ENDED]
        unread = [k for k, r in enumerate(left) if store.heard.get(r["id"], 0) < m["t"]]
        for k, (closes, words) in listen([of_row(r) for r in left], m, said(m["t"]) if said else (), only=unread).items():
            i = left[k]["id"]
            if closes:
                store.shut[i] = dict(t="close", ts=m["t"], id=i, evidence=proof(m, words, left[k].get("pick")))
                obligations.store_add(root, store.shut[i], blocking=False)
                store.rows[i] = {**left[k], "state": "closed"}
                done.append(i)
            else:
                heard = " / ".join([*filter(None, str(left[k].get("perhaps") or "").split(" / ")), pr_status.his_text(words)[:200]][-3:])  # his newest three
                obligations.store_add(root, dict(t="perhaps", ts=m["t"], id=i, reply=heard), blocking=False)
                store.heard[i], store.rows[i] = m["t"], {**left[k], "perhaps": heard}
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
    listed_prs, store = own_prs(root) if listed_prs is None else listed_prs, Store(root)  # read once: the store is large
    before = lambda t: tuple([text for at, text in replies if at < t][-20:])  # noqa: E731
    unread = 0
    for at, kind, text in entries:
        try:
            if kind == "reply":
                note(root, sid, text, at, listed_prs, store)
            elif text.strip():
                settle(root, [dict(t=at, sid=sid, text=text)], before, store)
        except OSError:
            raise  # a busy store: the next prompt reads the same end again
        except Exception:  # one text that cannot be read keeps none of the others from being read
            unread += 1
    if unread:
        log_unread(sid, unread)


def log_unread(sid, count):
    """One line a day for a chat with texts that catch_up() could not read: how many and which chat, never a text. The same end is read at each prompt."""
    try:
        import orchestrator_log
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if not any(r.get("chat") == sid and r.get("unread") == count for r in orchestrator_log._rows(orchestrator_log.log_path(), day, ("asks-unread",))):
            orchestrator_log.signal("asks-unread", chat=sid, unread=count)
    except Exception:  # side work: the prompt goes on
        pass


def open_rows(root, asked_there=None):
    """What still waits for him, for the status: every open question and act of the store, but one that its pull request's own row asks:
    `asked_there` holds the reply words of each such row by number. Only a close in the store takes one off: his "yes" in another chat is
    about something else."""
    there = {n: set(map(plain, words)) for n, words in (asked_there or {}).items()}
    return [r for r in Store(root).rows.values() if r["state"] in ("open", "blocked")
            and not (r.get("prs") and all(there.get(n, set()) & own(r.get("reply_words") or ()) for n in r["prs"]))]


def elsewhere(root):
    """{machine: how many open questions to him stand only there}."""
    store, count = Store(root), {}
    for r in store.elsewhere:
        if not any(same(of_row(r), of_row(o)) for o in store.rows.values()):
            count[r["on_machine"]] = count.get(r["on_machine"], 0) + 1
    return count


def gathered(rows):
    """The rows for the status: one question put again in other words, with common reply words like `end them`, takes one line there. Each
    wording stands in that line and each row stays in the store, so two questions that only look alike are both seen."""
    out, wordings = [], {}
    for row in sorted(rows, key=lambda r: -(r.get("ts") or 0)):  # the newest wording leads
        q = of_row(row)
        q["text"] = q["text"] or q["about"]
        first = next((r for r in out if any(alike(w, q) for w in wordings[r["id"]])), None)
        wordings.setdefault((first or row)["id"], []).append(q)
        if first:
            first.update(ts=row.get("ts") or 0, prs=first.get("prs") or row.get("prs") or [], also=[*first.get("also", []), q["text"]], effects={**(row.get("effects") or {}), **(first.get("effects") or {})},
                         pick=first.get("pick") or row.get("pick") or "", perhaps=" / ".join(filter(None, (row.get("perhaps"), first.get("perhaps")))))
        else:
            out.append({**row, "reply_words": row.get("reply_words") or []})
    return out


def of_row(row):
    """A row by hand (`obligations.py add`) can lack every part but its item."""
    item = str(row.get("item") or "")
    return dict(words=row.get("reply_words") or [], prs=row.get("prs") or [], text=row["question"] if "question" in row else item.partition(": ")[2] or item,
                about=row.get("about") or "", first=row.get("ts") or 0, act=row.get("act", False), pick=row.get("pick") or "")


def replies_before(replies):
    """The replies of a message's own chat until then, for listen()."""
    return lambda m: tuple(r["text"] for r in sorted(replies, key=lambda r: r["t"]) if r["sid"] == m["sid"] and r["t"] < m["t"] and not r.get("kind"))[-20:]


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
    store = Store(root)
    stored, shut = store.rows, {i: r["ts"] for i, r in store.shut.items()}
    mine = {i: of_row(r) for i, r in stored.items() if r["state"] not in ENDED}
    asked = alone + list(mine.values())
    states = obligations.pr_states(root, sorted({n for q in asked + bundled for n in q["prs"]}))
    before = replies_before(replies)
    over = lambda q: answer(q, said, asked, before) or ended(q, states)  # noqa: E731
    opened = closed = 0
    for q in alone:
        old = store.twin(q)
        still = bool(old and old["state"] not in ENDED)
        if q["last"] < since or still and (old.get("tried") or not q.get("tried")) or old and not still and q["last"] <= shut.get(old["id"], now):
            continue
        if old and answered_before(old, store.shut.get(old["id"], {}), q, q["last"]):
            continue
        if over(q if not old else {**q, "first": shut.get(old["id"], old["ts"])}):
            continue
        row = act_row(store, q, old) if q.get("act") else dict(
            t="open", ts=q["last"] if old else q["first"], id=old["id"] if old else store.new_id("q", q["words"], q["prs"], q["text"]), source=SOURCE, owner="simon",
            session=q["sid"], pr="", prs=q["prs"], reply_words=q["words"], item=" / ".join(q["words"]) + ": " + q.get("whole", q["text"]), next=NEXT)
        obligations.store_add(root, row)
        store.keep(row)
        opened += 1
    for r in list(stored.values()):
        if r["state"] in ("open", "blocked"):
            done = over(mine.get(r["id"]) or of_row(r))
            if done:
                obligations.store_add(root, dict(t="close", ts=now, id=r["id"], evidence=done if isinstance(done, str) else proof(done, done["words"], r.get("pick"))))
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
    with contextlib.suppress(OSError):  # a busy store: tried again on the next list
        close_replaced(root, now)
    missing = unlisted(root)
    _, maybe = replacements(missing)
    return ([f"- {r['id']} | asked {time.strftime('%d %b', time.localtime(r['ts']))}, "
             + (f"not done{'' if r.get('tried') else ', not tried yet'}, not on your newest list | {r['item'][:120]}" if r.get("act") else
                f"no answer, not on your newest list | {' / '.join(r.get('reply_words') or [])[:100] or r['item'][:100]}")
             + (f" | maybe replaced by {maybe[r['id']]}" if r["id"] in maybe else "")
             for r in sorted(missing, key=lambda r: -r["ts"])]
            + [f"- asked together with others in one step, put it alone | {b[:100]}" for b in last.get("bundled") or ()])


def unlisted(root):
    """The open questions to him that the newest list of questions does not name."""
    import obligations
    text = newest_list()
    return [r for r in obligations.ours(obligations.store_state(root)[0].values()) if r.get("source") == SOURCE and r["state"] == "open"
            and not listed(of_row(r), text)]


def main(argv=None):
    p = argparse.ArgumentParser(description="Questions put to Simon that he has not answered.")
    p.add_argument("mode", choices=("show", "keep", "tried"))
    p.add_argument("id", nargs="?")
    p.add_argument("words", nargs="?", default="")
    p.add_argument("--root", required=True)
    p.add_argument("--days", type=float, default=14)
    a = p.parse_args(argv)
    root = Path(a.root).expanduser()
    if a.mode == "tried":
        import obligations
        with obligations.store_lock(root):
            store, held = Store(root), tried_in(a.words)
            row = store.rows.get(a.id)
            if not row or not row.get("act") or row["state"] in ENDED:
                p.error("no open step with this id")
            if not held:
                p.error("say 'Tried: <what>: \"<exact answer>\"' or 'Not ours to try: <his account, money, yes or phone>'. A locked screen or a time-out is no answer, "
                        "and a saved key can always be tried")
            obligations.append_locked(root, act_row(store, {**of_row(row), "tried": held}, row))
        print(f"{a.id}: {held}")
        return 0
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
        left = [q for q in some if not answer(q, said, alone, replies_before(replies)) and not ended(q, states) and not closed_since(q, stored, shut)]
        print(f"{name}: {len(left)} of {len(some)} have no answer")
        for q in sorted(left, key=lambda q: -q["last"]):
            print(f"  {time.strftime('%d %b %H:%M', time.localtime(q['last']))} | {q['times']}x | {'listed' if listed(q, text) else 'NOT LISTED'} | "
                  f"{q['text'][:120] if q.get('act') else ' / '.join(q['words'])} | {', '.join('#' + n + ' ' + states.get(n, '?') for n in q['prs'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
