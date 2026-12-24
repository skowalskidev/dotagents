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
"""
import argparse
import hashlib
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
DAY = 86400
SOURCE = "his-question"
NEXT = "Put it to him again, alone and with its reply words, or withdraw it with a reason"
FENCE = re.compile(r"```.*?(?:```|\Z)|^\s*>[^\n]*$", re.S | re.M)
STEP = re.compile(r"(?m)^(?=\s{0,3}\d+[.)]\s|\s{0,3}\|)|\n\s*\n(?=\S)")
CHOICE = r"(?:\*\*[“\"`]?[^*\n|]{2,70}?[”\"`]?\*\*|[“\"][^”\"\n|]{2,70}[”\"]|`[^`\n|]{2,70}`)"
OFFER = re.compile(rf"{CHOICE}(?:\s*(?:\([^)\n]{{0,120}}\))?\s*(?:,\s*or\b|,|/|\bor\b)\s*{CHOICE})+", re.I)
BULLETS = re.compile(rf"(?m)^\s+[-*]\s+({CHOICE})")
PR = re.compile(r"(?:#|/pull/)(\d{3,6})\b")
ON_THE_PR = re.compile(r"(?:merge|close|hold|ship|land)\b")
NO_ANSWER = re.compile(r"\b(?:not|don t|dont|why|if|should|did|does|what)\b")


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


def same(a, b):
    """One question asked twice: a reply word of its own in common ("wait" is none), and no two different pull requests."""
    if a["prs"] and b["prs"] and not set(a["prs"]) & set(b["prs"]):
        return False
    return any(len(w.split()) > 1 for w in set(a["words"]) & set(b["words"])) or (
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
    return any(len(w.split()) > 1 and f" {w} " in f" {plain(text)} " for w in question["words"])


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
    return any(r["state"] == "closed" and same(of_row(r), question) and question["last"] <= shut.get(i, question["last"]) for i, r in stored.items())


def of_row(row):
    return dict(words=row["reply_words"], prs=row["prs"], text=row["item"].partition(": ")[2], first=row["ts"])


def keep(root, days=3, now=None, since=0):
    """Write down each question asked after `since` once, close each that ended; returns (opened, closed, the choices that stood
    bundled). One he was asked again after its row closed opens again."""
    import obligations
    now = time.time() if now is None else now
    said, replies = read(root, days, now)
    alone, bundled = questions(replies)
    stored, shut = rows(root)
    asked = alone + [of_row(r) for r in stored.values() if r["state"] != "closed"]
    states = obligations.pr_states(root, sorted({n for q in asked + bundled for n in q["prs"]}))
    over = lambda q: answer(q, said, asked) or ended(q, states)  # noqa: E731
    opened = closed = 0
    for q in alone:
        old = next((r for r in stored.values() if same(of_row(r), q)), None)
        if q["last"] < since or old and (old["state"] != "closed" or q["last"] <= shut.get(old["id"], now)):
            continue
        if over(q if not old else {**q, "first": shut[old["id"]]}):
            continue
        ident = old["id"] if old else "q" + hashlib.sha256((" / ".join(sorted(q["words"])) + " ".join(q["prs"])).encode()).hexdigest()[:10]
        row = dict(t="open", ts=q["last"] if old else q["first"], id=ident, source=SOURCE, owner="simon", session=q["sid"], pr="",
                   prs=q["prs"], reply_words=q["words"], item=" / ".join(q["words"]) + ": " + q["text"], next=NEXT)
        obligations.store_add(root, row)
        stored[ident] = {**row, "state": "new"}
        opened += 1
    for r in stored.values():
        if r["state"] in ("open", "blocked"):
            done = over(next(q for q in asked if q["words"] == r["reply_words"] and q["first"] == r["ts"]))
            if done:
                proof = done if isinstance(done, str) else (f"he typed his answer in chat {done['sid'][:8]} at "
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
    missing = [r for r in obligations.store_state(root)[0].values() if r.get("source") == SOURCE and r["state"] == "open"
               and not listed(of_row(r), text)]
    return ([f"- {r['id']} | asked {time.strftime('%d %b', time.localtime(r['ts']))}, no answer, not on your newest list | {' / '.join(r['reply_words'])[:100]}"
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
    states, text = obligations.pr_states(root, sorted({n for q in alone + bundled for n in q["prs"]})), newest_list()
    stored, shut = rows(root)
    for name, some in (("put alone", alone), ("bundled", bundled)):
        left = [q for q in some if not answer(q, said, alone) and not ended(q, states) and not closed_since(q, stored, shut)]
        print(f"{name}: {len(left)} of {len(some)} have no answer")
        for q in sorted(left, key=lambda q: -q["last"]):
            print(f"  {time.strftime('%d %b %H:%M', time.localtime(q['last']))} | {q['times']}x | {'listed' if listed(q, text) else 'NOT LISTED'} | "
                  f"{' / '.join(q['words'])} | {', '.join('#' + n + ' ' + states.get(n, '?') for n in q['prs'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
