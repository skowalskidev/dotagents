#!/usr/bin/env python3
"""ask_binding.py: a relayed or bare "reply / send it / post it" is bound to Simon's own newest open ask, never to a
relayer's guess of its subject.

WHY (2026-12-21): Simon asked the orchestrator for a heavy-hitter table for a teammate's group-chat question (a pasted
thread, then five typed follow-ups). He then typed "will you reply to <teammate> where i told you in slack?ie <channel
URL>" in the Reviewer's terminal. The Reviewer forwarded it WITH its own reading of the subject (an older, unrelated
summary); the orchestrator followed the relayer's reading, posted the wrong summary top-level, and Simon deleted it.
Then a second relay carried a second wrong guess. The relayed words were only a pointer; the content was in Simon's
own typed asks in the orchestrator's session.

WHAT
  forward  the relayer's side: Simon's words verbatim, checked against the relayer's own transcript (a quote he did not
           type there exits 1), with the source session and time; a subject guess goes on its own line marked
           "Relayer's guess (unverified)". bin/agent_roles.py forward composes and sends it.
  bind     the receiver's side: the recipient terms (names after a send verb, Slack channel ids and URLs, plus --to)
           pick the newest group of Simon's typed prompts naming that recipient (in his own words or in a block he
           pasted), with its follow-ups typed within FOLLOW_GAP_S of each other. A group whose asks are all pointers
           (a send verb with at most one content word) carries no content and is skipped. The newest group wins; older
           ones are listed as "also open", and a group already cited by a send is skipped while another is open.
  cite     before the send: the draft answers one ask id; it must be one Simon typed in this session and sit in the
           newest bound group for the recipient, else exit 1 naming the bound ask and its words. On success the
           citation is recorded (state/ask-citations.json) for hooks/outbound-message-guard.py.
  pending  the newest relayed send instruction (an <hc> block forwarding Simon's typed words, with a send verb) that
           arrived after his last typed prompt, or nothing: the guard requires a citation newer than it before a Slack
           send. A worker's own report ("READY ... replied to the thread") forwards nothing of his and never counts.

CLI
  ask_binding.py forward --quote "<his words>" [--guess "<subject>"] [--transcript T] [--source <terminal>]
  ask_binding.py bind [--transcript T] [--to <name|channel>]... [--text "<relayed or bare ask>"] [--json]
  ask_binding.py cite --ask <ask id> [--draft <file|->] [--transcript T] [--to ...]... [--text ...]
  ask_binding.py pending [--transcript T]
T defaults to this Claude session's transcript (CLAUDE_CODE_SESSION_ID). Env: ASK_BINDING_STATE (state file),
ASK_BINDING_NOW (epoch, tests).
"""
# mainstream: {"capability":"relayed-ask-binding","option":"Python standard library","selected":"Python standard library","adoption":{"kind":"official","value":"Python Software Foundation","source":"https://docs.python.org/3/library/re.html"},"maintenance":{"at":"2026-12-08","source":"https://www.python.org/downloads/","event":"Python 3.15.3 released 2026-12-08"},"decision":{"kind":"extend"}}
# Closest checked: dialogue state tracking in Rasa (https://github.com/RasaHQ/rasa) resolves a reference to an earlier
# turn's slot, but needs a trained NLU pipeline and its own message store; this extends the transcript readers the
# config already owns (obligations.py ask ids, human_record.py typed texts) with the same "newest open slot" rule.
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import obligations as ob  # noqa: E402  ask ids, own words and bundled-ask splitting have one owner

FOLLOW_GAP_S = 15 * 60       # a follow-up typed within this of the previous prompt belongs to the same ask
TAIL_BYTES = 64 << 20        # read a multi-day transcript from its last 64 MB: asks older than that are not "open"
CITE_KEEP_S = 24 * 3600
STATE = Path(os.environ.get("ASK_BINDING_STATE") or BIN.parent / "state" / "ask-citations.json")

SEND_VERB = re.compile(r"\b(?:repl(?:y|ies|ied)|respond|answer|send|post|dm|message|msg|tell|ping|forward|share)\b", re.I)
NAME_AFTER = re.compile(r"\b(?:repl(?:y|ies)|respond|answer|send|post|dm|message|msg|tell|ping|ask|remind|inform)"
                        r"\s+(?:back\s+)?(?:to\s+)?@?([a-z][a-z'-]{2,})", re.I)
CHANNEL_ID = re.compile(r"(?<![A-Za-z0-9])([CDG][A-Z0-9]{8,12})(?![A-Za-z0-9])")
URL = re.compile(r"https?://\S+")
HARNESS = re.compile(r"<(hc|task-notification|system-reminder|system_instruction|agent-message|cross-session-message|"
                     r"command-name|command-message|local-command-std(?:out|err)|bash-input|bash-std(?:out|err))\b"
                     r"[^>]*>[\s\S]*?</\1\b[^>]*>", re.I)
PASTED = re.compile(r"<pasted_content\b", re.I)
RELAY = re.compile(r"<hc\b[^>]*>([\s\S]*?)</hc\b[^>]*>", re.I)
FORWARDED = re.compile(r"^\W*FORWARD\b|\bSimon\b[^\n]{0,40}\btyped\b|\bforward(?:ed|s)?\b[^\n]{0,60}\bSimon\b", re.I | re.M)
FORWARD_QUOTE = re.compile(r"^FORWARD\b.*\n((?:> ?.*(?:\n|\Z))+)", re.M)
NOT_NAME = set("it that this the them him her me us you all everyone anyone chat channel thread slack group dm here "
               "there back now again yes his hers their it's its".split())
FILLER = ob.STOP | set("a an i im i'm it is ie eg in on at to of me my him her his them where told tell said asked "
                       "top level thread threads channel chat slack dm group there please now again already yes ok okay "
                       "so and then just also do that the will you via under not new as is was it's link one same "
                       "back up".split())


def now() -> float:
    return float(os.environ.get("ASK_BINDING_NOW") or time.time())


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def digest(text: str) -> str:
    return hashlib.sha256(_norm(text).encode()).hexdigest()[:24]


def _lev1(a: str, b: str) -> bool:
    """True when a and b differ by at most one edit (a typo of a name)."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    if len(a) > len(b):
        a, b = b, a
    return any(a == b[:k] + b[k + 1:] for k in range(len(b)))


def terms_from(text: str) -> set:
    """Recipient terms in a relayed or bare ask: names after a send verb, and Slack channel ids (also from URLs)."""
    text = text or ""
    found = {m.group(1) for m in CHANNEL_ID.finditer(text)}
    for m in NAME_AFTER.finditer(URL.sub(" ", text)):
        name = m.group(1).lower().strip("'-")
        if name not in NOT_NAME and name not in FILLER:
            found.add(name)
    return found


def mentions(text: str, terms: set) -> bool:
    words = set(re.findall(r"[a-z][a-z'-]+", (text or "").lower()))
    for term in terms:
        if CHANNEL_ID.fullmatch(term):
            if term in (text or ""):
                return True
        elif term in words or (len(term) >= 5 and any(_lev1(term, w) for w in words if len(w) >= 4)):
            return True
    return False


def pointer(text: str, terms: set = frozenset()) -> bool:
    """A bare send ask: a send verb and at most one content word once recipients, places and fillers are removed."""
    if not SEND_VERB.search(text or ""):
        return False
    rest = CHANNEL_ID.sub(" ", URL.sub(" ", text.lower()))
    words = [w.strip("'-") for w in re.findall(r"[a-z0-9'-]+", rest)]
    content = [w for w in words if w and w not in FILLER and not SEND_VERB.fullmatch(w) and not mentions(w, terms)]
    return len(content) <= 1


def transcript_for(given: str = "") -> str:
    if given:
        return given
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not sid:
        return ""
    hits = sorted((Path.home() / ".claude" / "projects").glob(f"*/{sid}.jsonl"), key=lambda p: p.stat().st_mtime)
    return str(hits[-1]) if hits else ""


def _entries(path: str):
    """(epoch, raw text) of each main-chain user entry in the transcript tail, oldest first."""
    try:
        handle = open(path, "rb")
    except OSError:
        return
    with handle:
        size = handle.seek(0, 2)
        handle.seek(max(0, size - TAIL_BYTES))
        if size > TAIL_BYTES:
            handle.readline()
        for raw in handle:
            if b'"user"' not in raw and b"queued_command" not in raw:
                continue
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            content = None
            if e.get("type") == "user" and not e.get("isMeta") and not e.get("isSidechain"):
                content = (e.get("message") or {}).get("content")
            elif e.get("type") == "attachment" and (e.get("attachment") or {}).get("type") == "queued_command":
                content = e["attachment"].get("prompt")
            if content is None:
                continue
            if isinstance(content, list):
                content = "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
            if isinstance(content, str) and content.strip():
                yield ob._local(e.get("timestamp", "")) or 0, content


def prompts(path: str, before: float | None = None) -> list:
    """Simon's prompts: {ts, text (his words and what he pasted, harness blocks and relays removed), asks [(id, ask)]}."""
    out = []
    for ts, raw in _entries(path):
        if before is not None and ts >= before:
            break
        own = ob.own_words(raw)
        if not own and not PASTED.search(raw):
            continue  # a relay, a task notification or an acknowledgement: not an ask of his
        asks = [(ob.ask_id(ts, a), a) for a in ob.split_asks(own) if a] if own else []
        out.append(dict(ts=ts, text=HARNESS.sub("", raw), asks=asks))
    return out


def groups(items: list, terms: set) -> list:
    """Groups of prompts, newest first: each opens at a prompt naming a recipient term (any content prompt when no
    term is given) and keeps every prompt typed within FOLLOW_GAP_S of the one before. Only content asks count."""
    out, cur = [], None
    for p in items:
        if cur and p["ts"] - cur["last"] <= FOLLOW_GAP_S:
            cur["prompts"].append(p)
            cur["last"] = p["ts"]
            continue
        cur = None
        opens = mentions(p["text"], terms) if terms else any(not pointer(a) for _, a in p["asks"])
        if opens:
            cur = dict(start=p["ts"], last=p["ts"], prompts=[p])
            out.append(cur)
    result = []
    for g in out:
        asks = [(i, a) for p in g["prompts"] for i, a in p["asks"] if not pointer(a, terms)]
        if asks:
            result.append(dict(id=asks[0][0], start=g["start"], last=g["last"], asks=asks,
                               pasted=any(bool(PASTED.search(p["text"])) for p in g["prompts"])))
    return list(reversed(result))


def cited(state: dict | None = None) -> set:
    state = read_state() if state is None else state
    return {c["ask"] for rows in state.values() for c in rows}


def bind(path: str, terms: set, before: float | None = None) -> list:
    """Candidate groups, the one to answer first: newest uncited group, then the others newest first."""
    found = groups(prompts(path, before), terms)
    done = cited()
    fresh = [g for g in found if not any(i in done for i, _ in g["asks"])]
    return fresh + [g for g in found if g not in fresh] if fresh else found


def quote_of(text: str) -> str:
    """The verbatim words inside a FORWARD block, else the text itself."""
    m = FORWARD_QUOTE.search(text or "")
    return re.sub(r"(?m)^> ?", "", m.group(1)).strip() if m else (text or "")


def forward_text(quote: str, transcript: str, guess: str = "", source: str = "") -> str:
    """The relay of Simon's words: verbatim, verified typed in the relayer's transcript; a guess on its own line."""
    import human_record as hr
    flat = hr._flat(quote)
    if not flat:
        raise ValueError("forward needs Simon's words (--quote)")
    if not transcript or not Path(transcript).is_file():
        raise ValueError("no transcript to verify the quote against; pass --transcript <this session's transcript>")
    if not any(flat in hr._flat(t) for t in hr._typed_texts(transcript)):
        raise ValueError("those words are not in a message Simon typed in this session; forward his exact words")
    when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now()))
    head = f"FORWARD from {source or Path(transcript).stem[:8]} (Simon typed, verbatim, {when}):"
    lines = [head] + ["> " + ln for ln in quote.strip().splitlines()]
    if guess.strip():
        lines.append("Relayer's guess (unverified): " + _norm(guess))
    lines.append("Bind before acting: python3 ~/.agents/bin/ask_binding.py bind --text \"<the quote>\"")
    return "\n".join(lines)


def pending(path: str) -> float | None:
    """Epoch of a relay forwarding Simon's words with a send verb, newer than his last typed prompt, else None."""
    last_typed, last_relay = 0.0, 0.0
    for ts, raw in _entries(path):
        if ob.own_words(raw):
            last_typed = ts
        for body in RELAY.findall(raw):
            if FORWARDED.search(body) and SEND_VERB.search(body):
                last_relay = ts
    return last_relay if last_relay > last_typed else None


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def record(session: str, ask: str, text: str, terms: set) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with open(STATE.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_state()
        floor = now() - CITE_KEEP_S
        state = {s: [c for c in rows if c.get("ts", 0) > floor] for s, rows in state.items()}
        state.setdefault(session or "-", []).append(dict(ask=ask, ts=now(), digest=digest(text) if text else "",
                                                         to=sorted(terms)))
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps({s: rows for s, rows in state.items() if rows}))
        os.replace(tmp, STATE)


def citation(session: str, since: float, text: str | None = None) -> dict | None:
    """The newest citation this session recorded after `since`, matching the message text when one is given."""
    for c in reversed(read_state().get(session or "-", [])):
        if c.get("ts", 0) >= since and (text is None or not c.get("digest") or c["digest"] == digest(text)):
            return c
    return None


def cite(path: str, ask: str, text: str, terms: set, session: str) -> tuple:
    """(ok, line): the ask is Simon's own and the newest bound one for the recipient."""
    typed = {i: a for p in prompts(path) for i, a in p["asks"]}
    if ask not in typed:
        return False, f"{ask} is not an ask Simon typed in this session; run ask_binding.py bind and cite its id"
    found = bind(path, terms)
    if found and ask not in {i for i, _ in found[0]["asks"]}:
        g = found[0]
        words = " | ".join(a[:120] for _, a in g["asks"])
        return False, (f"{ask} (\"{typed[ask][:80]}\") is not the newest open ask for "
                       f"{', '.join(sorted(terms)) or 'this send'}; the newest is {g['id']}: {words}. "
                       f"Answer that one, or ask Simon which.")
    record(session, ask, text, terms)
    return True, f"cites {ask}: {typed[ask][:160]}"


def show(found: list, terms: set) -> str:
    if not found:
        return f"no open ask of Simon's names {', '.join(sorted(terms)) or 'a recipient'}; ask him what to send"
    g = found[0]
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(g["start"]))
    out = [f"BOUND {g['id']} ({when}{', with a pasted thread' if g['pasted'] else ''}): answer these asks, nothing else:"]
    out += [f"  - {a[:200]}" for _, a in g["asks"]]
    if len(found) > 1:
        out.append(f"also open, older ({len(found) - 1}); the newest wins, say so in the reply:")
        out += [f"  {o['id']}: {o['asks'][0][1][:100]}" for o in found[1:4]]
    out.append(f"cite before sending: python3 ~/.agents/bin/ask_binding.py cite --ask {g['id']} --draft <file> "
               + " ".join(f"--to {t}" for t in sorted(terms)))
    return "\n".join(out)


def _args(argv: list) -> dict:
    opts = {"to": []}
    it = iter(argv)
    for a in it:
        if a == "--json":
            opts["json"] = True
        elif a == "--to":
            opts["to"].append(next(it, ""))
        elif a.startswith("--"):
            opts[a[2:]] = next(it, "")
    return opts


def main(argv: list) -> int:
    cmd, o = (argv[0] if argv else ""), _args(argv[1:])
    path = transcript_for(o.get("transcript", ""))
    text = quote_of(o.get("text", ""))
    terms = {t if CHANNEL_ID.fullmatch(t) else t.lower() for t in o["to"] if t} | terms_from(text)
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "") or (Path(path).stem if path else "")
    if cmd == "forward":
        try:
            print(forward_text(o.get("quote", ""), path, o.get("guess", ""), o.get("source", "")))
        except ValueError as err:
            print(f"ask_binding: {err}", file=sys.stderr)
            return 1
        return 0
    if cmd in ("bind", "cite", "pending") and not path:
        print("ask_binding: no transcript (pass --transcript)", file=sys.stderr)
        return 2
    if cmd == "bind":
        found = bind(path, terms)
        print(json.dumps(found[:4], indent=1) if o.get("json") else show(found, terms))
        return 0 if found else 1
    if cmd == "cite":
        draft = o.get("draft", "")
        body = sys.stdin.read() if draft == "-" else (Path(draft).read_text() if draft else "")
        ok, line = cite(path, o.get("ask", ""), body, terms, session)
        print(line, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    if cmd == "pending":
        at = pending(path)
        print(time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(at)) if at else "none")
        return 0 if at else 1
    print(__doc__.split("CLI")[1].split("T defaults")[0].strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
