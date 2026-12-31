#!/usr/bin/env python3
"""Shared native transcript reader and pure typed-instruction parsing.

Used by learning, metrics, memory, outbound messages and the decision journal.
This module parses text only. It does not intercept or authorize Git commands.
"""
import hashlib
import functools
import json
import os
import re
import sys
from pathlib import Path

def _content_text(content):
    """bin/transcript_index.py content_text: text blocks only, never a screenshot's base64 (2026-12-12)."""
    return _transcript_index().content_text(content)


def part_text(parts) -> str:
    return " ".join(str(x.get("text", "")) for x in parts or [] if isinstance(x, dict) and x.get("type", "text") == "text")


SYSTEM_BLOCK_RE = re.compile(r"<(system-reminder|task-notification|agent-message|cross-session-message|system_instruction"
                             r"|command-message|command-name|local-command-std(?:out|err)|bash-input|bash-std(?:out|err))"
                             r"\b[^>]*>[\s\S]*?</\1>", re.I)


PASTED_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[\s\S]*?^[ \t]*\1[ \t]*$|^[ \t]*>.*$", re.M)


RELAYED_RE = re.compile(r"<(hc|pasted_content)\b[^>]*>[\s\S]*?</\1\b[^>]*>", re.I)


# The second half of an agent's message the terminal delivered in two pieces: its words, then a closing tag nothing
# opened. Read after the complete pairs are gone, so Simon's words before a whole message stay his.
CUT_RELAY_RE = re.compile(r"\A(?:(?!<(?:hc|pasted_content)\b)[\s\S])*</(?:hc|pasted_content)\b[^>]*>", re.I)


UNCLOSED_RELAY_RE = re.compile(r"(?:<|&lt;)(?:hc|pasted_content)\b[^>&]*(?:>|&gt;)[\s\S]*\Z", re.I)


PEER_OPENER_RE = re.compile(r"\A\W*(?:from (?!this\b|that\b|my\b|our\b|the current\b)(?:the )?[\w .'/-]{1,60}? session\b"
                            r"|another claude session sent a message"
                            r"|this came from another claude session|\[?(?:peer|agent) message\b)", re.I)


WORKER_REPORT_RE = re.compile(r"\A\W*(?:REPORT TO ORCHESTRATOR\b|(?:READY|BLOCKED|DONE|EVIDENCE|STATUS|REPORT)(?=[ :#(\-])"
                              r"|\[from [\w.:/ -]{1,60}\])")  # "[from obligation safety net]" too: shown as his words until 28 Dec 2026


# An agent's message whose `<hc from=...>` tag is missing opens with the sender's own name ("simcheck-2661: ...",
# "t17y: ...", "Orchestrator: ..."). 22 Dec 2026: "simcheck-2661: #2706 accepted. Order is ..." became a merge order.
# A replay of 14,334 messages from three weeks: 65 distinct openers of this shape, none typed by Simon.
# "pr-2706: merge" stays his own shorthand. The name may carry its terminal or its state: "simcheck-2661 (t18z): ...",
# "dropped-tests-learnings done: ..." (23 Dec 2026: ten of these stood in the list of his asks).
# "From t17y: ..." and "From t3c on #12 (head ...): ..." name the sending terminal (24 Dec 2026: shown as his question).
# So do "FYI from t1: ..." and "Orchestrator, two things from t1bv for #12. ...". A replay of 6,974 messages: 38 more openers of
# these shapes ("Reviewer: ..." among them), none typed by Simon. A question to the role ("Orchestrator, is t1 done?") stays his.
AGENT_NAME_RE = re.compile(r"\A\W*(?:(?:fyi|pause|resume|task|stop|note|update)(?: again)? )?from (?:[\w.-]+/)?t\d+[a-z0-9]*\b[^\n:,]{0,60}[:,]\s"
                           r"|\A\W*(?:orchestrator|reviewer)\s*[,:](?!\s*(?:what|which|who|where|when|why|how|is|are|was|did|does|do|has|have|can"
                           r"|could|should|would|will|any)\b)[^\n?.:]{0,60}\bfrom\b[^\n?.:,]{0,60}\bt\d+[a-z0-9]*\b[^\n?.:,]{0,60}[.:]\s"
                           r"|\A\W*(?:(?!prs?-)(?=[\w.-]*\d)[a-z][a-z0-9.]*(?:-[a-z0-9.]+)+|t\d+[a-z0-9]*|orchestrator|reviewer"
                           r"|[a-z][a-z0-9.]*(?:-[a-z0-9.]+)+(?=\s+(?:done|ready|blocked|status|report)\b|\s*\(t\d+[a-z0-9]*\)))"
                           r"(?:\s+(?:done|ready|blocked|status|report))?(?:\s*\([^)\n]{1,30}\))?\s*:\s", re.I)


STATUS_HEAD_RE = re.compile(r"^[ \t>#*_-]*(merged|approved, merging|needs your ok|in progress|deferred / blocked"
                            r"|pr status|your call|questions)\b[*_ \t]*(?::|$)", re.I | re.M)


ACTION_LINE_RE = re.compile(r"^[\s>*_`-]*(?:action needed|your part)\b[^\n]*", re.I | re.M)


END_BLOCK_RE = re.compile(r"^[\s>*_`#-]*(?:your call|questions)\b[^\n]*$", re.I | re.M)


ASK_STEP_RE = re.compile(r"^[ \t>*_`-]*\d+[.)][ \t]+[^\n]*", re.M)


def needs_your_ok(text: str) -> set:
    """Every #N under the PR status block's `Needs your ok` group(s)."""
    heads = list(STATUS_HEAD_RE.finditer(text))
    found = set()
    for k, head in enumerate(heads):
        if head.group(1).lower() != "needs your ok":
            continue
        group = text[head.start():heads[k + 1].start() if k + 1 < len(heads) else len(text)]
        found |= set(re.findall(r"#(\d+)\b", re.split(r"\n[ \t]*\n", group, maxsplit=1)[0]))
    return found


ASK_WORD_RE = re.compile(r"\bmerge\s+#(\d+)\b", re.I)


class AskList(set):
    """The PRs a hand-back asked a merge word for. `fresh` is False once a later hand-back asked nothing new:
    the referent carries forward ("merge both" after a status line), a bare "yes" no longer does."""
    fresh = True


def handback_merge_list(text: str) -> set:
    """The PRs a hand-back asks Simon to give a merge word for: its PR status block's `Needs your ok` group, else
    every #N on an `Action needed` line or an end-block numbered step that carries a merge verb. It only names the
    referent of his own reply ("merge both"); his typed words still have to give the order."""
    found = needs_your_ok(text)
    if found:
        return found
    ends = list(END_BLOCK_RE.finditer(text))
    asks = ACTION_LINE_RE.findall(text) + (ASK_STEP_RE.findall(text, ends[-1].end()) if ends else [])
    found = {n for line in asks if MERGE_VERB_RE.search(line) for n in re.findall(r"#(\d+)\b", line)}
    return found | set(ASK_WORD_RE.findall(text or ""))


MERGE_WORD_SKILLS = ("sk:ship-finish-line-merge-or-close",)


TYPED_SKILL_RE = re.compile(r"\A\s*<command-message>[^<]*</command-message>\s*<command-name>/?([\w:.-]+)</command-name>"
                            r"\s*(?:<command-args>([\s\S]*?)</command-args>)?", re.I)


def skill_merge_order(text: str) -> str:
    """'merge #N #M' for a typed merge-word skill invocation whose arguments name PRs, else ""."""
    m = TYPED_SKILL_RE.match(text or "")
    if not m or m.group(1).lower() not in MERGE_WORD_SKILLS:
        return ""
    args = m.group(2) or ""
    if HOLD_MERGE_RE.search(args) or re.search(r"\bnot\b", args, re.I):
        return ""  # a hold or exclusion inside the arguments: the plain words and the judge decide
    bare = [t.lstrip("#") for t in re.split(r"[\s,]+", args) if re.fullmatch(r"#?\d+", t)]  # "1533 1546"
    numbers = list(dict.fromkeys(PR_REF_RE.findall(args) + bare))
    return f"merge {' '.join('#' + n for n in numbers)} (typed /{m.group(1)})" if numbers else ""


COMMAND_ARGS_RE = re.compile(r"<command-args>([\s\S]*?)</command-args>", re.I)


def own_text(text: str) -> str:
    """Simon's own words in a typed turn: system blocks and pasted material removed, a typed slash command's
    arguments kept; "" for a relayed note."""
    import agent_setup
    if agent_setup.worker_role_envelope(text or '') or TEST_HOME_RE.search(text or ''):
        return ''
    order = skill_merge_order(text or "")
    text = COMMAND_ARGS_RE.sub(lambda m: "\n" + m.group(1) + "\n", text or "")
    text = PASTED_RE.sub("", UNCLOSED_RELAY_RE.sub("", CUT_RELAY_RE.sub("", RELAYED_RE.sub("", SYSTEM_BLOCK_RE.sub("", text))))).strip()
    if order:
        return f"{order}. {text}".strip()
    return "" if PEER_OPENER_RE.match(text) or WORKER_REPORT_RE.match(text) or AGENT_NAME_RE.match(text) else text


def pasted_text(text: str) -> str:
    """What stands in his pastes, without what an agent or a program sent. Who wrote the rest no program can tell, so it orders nothing
    by itself: the agent that reads the message decides (references/git-pr-deploy.md, Native typed orders)."""
    return own_text("\n".join(m[1] for m in re.finditer(r"<pasted_content\b[^>]*>([\s\S]*?)</pasted_content\b[^>]*>", text or "", re.I)))


ECHO_MIN_CHARS = 20  # a shorter line ("merge #1830") is his own even when a reply once said the same words


# A file handed to a chat from a temporary home folder: a test of the picker in a throwaway window typed it, not Simon (22 Dec 2026).
TEST_HOME_RE = re.compile(r"^(?:/private)?/(?:tmp|var/tmp|var/folders/[^/\s]+/[^/\s]+/T)/\S*/\.local/state/\S*$", re.M)


def _flat(text: str) -> str:
    return " ".join(str(text or "").translate(APOSTROPHES).replace("*", "").replace("`", "").lower().split())


def strip_echoes(text: str, said: list, corpus: list = None) -> str:
    """Simon's typed text with every line removed that repeats an earlier assistant message (a reply he pasted back
    to ask about it): a line of at least ECHO_MIN_CHARS characters, quote and bullet marks aside, found inside any
    assistant text of the session. `corpus` is `said` already flattened: typed_messages builds it once per
    assistant message, since re-flattening the whole session per typed message took 20 s on a 947 MB transcript
    and delayed readers (2026-12-10). Only his own new words can order a merge (2026-12-08: a pasted reply, "#1830,
    #1834, #1833, #1728 and #1655 pass their final check with your waiver", logged five merge orders)."""
    if corpus is None:
        corpus = said if isinstance(said, str) else [_flat(s) for s in said or [] if s]
    if not text or not corpus:
        return text
    # said: a list of assistant texts, or said_corpus()'s flattened lines. A core holds no newline, so a match in
    # the joined corpus is a match inside one text.
    corpus = corpus if isinstance(corpus, str) else "\n".join(corpus)
    keep = []
    recent = LINK_LABEL_RE.sub(r"\1", "\n".join(corpus.rstrip("\n").rsplit("\n", QUOTED_FROM)[-QUOTED_FROM:]))
    alone = len([x for x in text.split("\n") if x.strip()]) == 1
    for line in text.split("\n"):
        core = _flat(re.sub(r"^\s*(?:>+\s*|[-*•]\s+|\d+[.)]\s+)*", "", line))
        if len(core) >= ECHO_MIN_CHARS and core in corpus and not asked_order(line, core, corpus, alone):
            continue
        keep.append(without_quote(line, recent))
    return "\n".join(keep).strip()


QUOTED_FROM, QUOTED_WORDS = 20, 5  # a quote inside his own line is looked for in the newest replies, and from this many words
LINK_LABEL_RE = re.compile(r"\[([^\]\n]*)\]\([^)\s]*\)")  # copied from the screen, a link is only its label
QUOTE_MARK_RE = re.compile("[\"\u201c\u201d]")
STOP_WORD_RE = re.compile(r"\b(?:hold|wait|stop|pause|cancel|not yet|don'?t|do not)\b", re.I)
ASSENT = frozenset("yes yep yeah ok okay sure please go ahead do it now also and then so great perfect good".split())


def without_quote(line: str, recent: str) -> str:
    """His line without the words of a recent reply he quoted beside his own (2026-12-23: a complaint about missing links with
    the reply's closing line behind it, "... Still open with you: merge 1 2 ..., merge 3", logged four merge orders). The
    quote stays when his own order leads into it ("merge these 2", then the pasted rows), or when it is nothing but the reply words he was asked for: it opens with the order itself, and is short or
    stands beside plain assent only ("ok merge #2116 when ready")."""
    words = [(m.start(), m.end(), w) for m in re.finditer(r"\S+", line) for w in [_flat(QUOTE_MARK_RE.sub("", m.group()))] if w]
    recent, quotes, i = "\n".join(f" {' '.join(QUOTE_MARK_RE.sub('', x).split())} " for x in recent.split("\n")), [], 0
    said = lambda a, b: f" {' '.join(w for _, _, w in words[a:b])} " in recent  # noqa: E731
    while i + QUOTED_WORDS <= len(words):
        j = i + QUOTED_WORDS
        if not said(i, j):
            i += 1
            continue
        while j < len(words) and said(i, j + 1):
            j += 1
        if words[j - 1][1] - words[i][0] >= ECHO_MIN_CHARS:
            quotes.append((i, j))
        i = j
    own = [w.strip(".,:;!") for k, (_, _, w) in enumerate(words) if not any(a <= k < b for a, b in quotes)]
    if not own:
        return line  # nothing of his own beside it: the whole-line rule above has decided
    for a, b in reversed(quotes):
        quote = line[words[a][0]:words[b - 1][1]].translate(APOSTROPHES)
        order = (EXPLICIT_VERB_RE.match(quote.lstrip("`*\"'")) and
                 (unnamed_order(quote) or any(explicit_order(quote, (x or y).lstrip("0")) for x, y in PR_NUMBERS_RE.findall(quote))))
        stop = STOP_WORD_RE.search(quote) and not EXPLICIT_VERB_RE.search(quote)  # keeping a hold is the safe side
        lead = line[:words[a][0]].translate(APOSTROPHES)  # "merge these 2" typed, the reply's "#12 ... #13 ..." pasted behind it
        verb = any(_verb_orders(lead, m) and (ORDER_LEAD_RE.match(lead[:m.start()]) or CLAUSE_START_RE.search(lead[:m.start()]))
                   for m in EXPLICIT_VERB_RE.finditer(lead))
        if not stop and not verb and not (order and (b - a <= ORDER_LINE_MAX_WORDS or set(own) <= ASSENT)):
            line = line[:words[a][0]] + "\n" + line[words[b - 1][1]:]
    return line


ORDER_LINE_MAX_WORDS = 10


ASKED_TO_TYPE_RE = r'(?:\b(?:say|type|reply|send|write|answer)\W{0,3}|")'


def asked_order(line: str, core: str, corpus: str, alone: bool = True) -> bool:
    """True when a typed line that repeats assistant text is still Simon's own order: it is an explicit merge order
    (explicit_order) and either the whole message and short (at most ORDER_LINE_MAX_WORDS words) or quoted by the
    assistant as words for him to type ('say "merge #2116 when ready"'). A short order line inside a pasted
    multi-line reply stays an echo. 2026-12-10: the hand-back said `Action needed: say "merge #2116
    when ready"`, he typed exactly that, and strip_echoes dropped it as a pasted reply, so the decision
    journal missed the order. A pasted status sentence ("#1830, #1834 ... then merge once their checks
    pass.") is longer and unquoted, so it stays an echo."""
    flat = line.translate(APOSTROPHES)
    if not any(explicit_order(flat, (a or b).lstrip("0")) for a, b in PR_NUMBERS_RE.findall(flat)):
        return False
    return ((alone and len(core.split()) <= ORDER_LINE_MAX_WORDS)
            or bool(re.search(ASKED_TO_TYPE_RE + re.escape(core), corpus)))


def headless(row=None) -> bool:
    """A headless chat (`claude -p`, an Agent SDK run: entrypoint sdk*). Its prompts are a program's words, never his.
    `row` is a transcript row, which names its own entrypoint; without one, this hook's own chat. A row that Claude Code marked as
    typed by a human is his: a terminal chat that a program's shell started inherits the program's entrypoint."""
    if row is not None and row.get("promptSource") == "typed" and (row.get("origin") or {}).get("kind") == "human":
        return False
    entrypoint = os.environ.get("CLAUDE_CODE_ENTRYPOINT") if row is None else row.get("entrypoint")
    return str(entrypoint or "").startswith("sdk")


def typed_origin(entry: dict) -> bool:
    """True when a user entry is a prompt Simon typed: no origin (older Claude Code) or origin kind "human"
    (Claude Code 2.1.33x tags every typed prompt so). A task notification, a peer delivery or any other
    origin is not his."""
    origin = entry.get("origin")
    return not origin or (isinstance(origin, dict) and origin.get("kind") == "human")


class Typed(list):
    """typed_messages' list of (text, merge list, hand-backs); `times[i]` is message i's transcript timestamp
    (ISO, UTC) or ""."""

    def __init__(self):
        super().__init__()
        self.times = []


def _transcript_index():
    """bin/transcript_index.py (the incremental transcript reader), loaded once."""
    mod = sys.modules.get("_transcript_index")
    if mod is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_transcript_index", Path(__file__).resolve().parent / "transcript_index.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules["_transcript_index"] = mod
    return mod


def _agent_sends():
    """bin/agent_sends.py, imported on first use: it reads own_text from here."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import agent_sends
    return agent_sends


def _epoch(stamp):
    """The time of a transcript line, or None."""
    import datetime as dt
    try:
        return dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def stamped(line):
    """The time of one raw transcript line, or None."""
    try:
        return _epoch(json.loads(line).get("timestamp") or "")
    except (ValueError, AttributeError):
        return None


LAUNCH_S, TYPING_CPS = 30, 5


def from_another_chat(line) -> bool:
    """Claude Code's own mark at the top of a chat that another chat started (raw transcript line)."""
    return b'"derived-from"' in line and b'"subprocess"' in line


def launched_opener(row: dict, text: str, began, marked=False) -> bool:
    """True when the FIRST message of a chat came from a launcher: Claude Code marks an agent's brief as typed by a human.
    `text` is that message as the caller reads it, `began` the time of the chat's first stamped row before it. Over 146 chats of
    7 days (24 Dec 2026) such briefs came 0 to 22 s after that row, faster than anyone types; the one chat he opened himself had
    its first message after 60 s. With no row before it nothing was measured, and a pasted block is quick by nature: both stay his.
    The desktop app starts a chat with the message he sends, so there speed says nothing; it left out his first message in 17 chats.
    `marked` (from_another_chat) needs no typing speed, only that nobody waited before the first message."""
    at = _epoch(row.get("timestamp") or "")
    raw = _content_text((row.get("attachment") or {}).get("prompt") or (row.get("message") or {}).get("content") or "")
    if at is None:
        return False
    if marked:
        return began is None or 0 <= at - began <= LAUNCH_S
    if began is None or row.get("entrypoint") == "claude-desktop" or "<pasted_content" in raw:
        return False
    return 0 <= at - began <= LAUNCH_S and len(text) > TYPING_CPS * (at - began)


def _typed_init() -> dict:
    return {"merge": [], "fresh": True, "handbacks": 0, "replied": True}


def typed_queued(att: dict) -> bool:
    """A queued_command attachment Simon typed mid-turn. Claude Code marks the one it routes into a RUNNING
    SUBAGENT isMeta but keeps origin kind "human"; a coordinator, peer or task notification is never his."""
    origin = att.get("origin") if isinstance(att.get("origin"), dict) else {}
    return (att.get("type") == "queued_command" and att.get("commandMode") != "task-notification"
            and origin.get("kind") not in ("task-notification", "peer", "coordinator")
            and (not att.get("isMeta") or origin.get("kind") == "human"))


def subagent_typed(transcript: str, since: float = 0.0) -> list:
    """[(iso time, agent id, text)] Simon typed while one of this session's subagents ran. Claude Code delivers
    such a message to the subagent only (<session>/subagents/agent-*.jsonl), so the session's own transcript never
    shows it (2026-12-17: "let ana know once these upgrade prs are live" reached a reviewer subagent, the
    orchestrator called its relay an unverified ask, and the promise died). Reads only files modified since
    `since` and only lines naming a human-origin queued_command."""
    folder = Path(transcript).with_suffix("") / "subagents" if transcript else None
    out = []
    try:
        files = sorted(folder.glob("agent-*.jsonl")) if folder and folder.is_dir() else []
    except OSError:
        files = []
    for path in files:
        try:
            if path.stat().st_mtime < since:
                continue
            with open(path, "rb") as stream:
                for raw in stream:
                    if b"queued_command" not in raw or b'"human"' not in raw:
                        continue
                    try:
                        e = json.loads(raw)
                    except ValueError:
                        continue
                    att = e.get("attachment") or {}
                    if e.get("type") == "attachment" and typed_queued(att) and not headless(e):
                        text = own_text(_content_text(att.get("prompt") or ""))
                        if text:
                            out.append((str(e.get("timestamp") or ""), str(e.get("agentId") or path.stem[6:]), text))
        except OSError:
            continue
    return sorted(out)


def _typed_step(state: dict, e: dict, streams) -> dict:
    """One transcript entry folded into the typed-message state (typed_messages). Streams: "said" holds every
    main-chain assistant text, flattened (_flat), one per line; "typed" one JSON row per message Simon typed."""
    kind, message = e.get("type"), e.get("message") or {}
    if kind == "assistant" and not e.get("isSidechain"):
        flat = _flat(part_text(message.get("content")))
        if flat:
            streams.append("said", flat + "\n")
    if kind == "assistant" and message.get("stop_reason") == "end_turn":
        state["handbacks"] += 1
        found = handback_merge_list(part_text(message.get("content")))
        if found:
            # Asks since Simon's last typed message add up ("merge #1539" then "merge #1339", then "merge both");
            # an ask made before his last message is not carried into a new one (it was answered or dropped).
            state["merge"] = sorted(found if state["replied"] else set(state["merge"]) | found)
            state["fresh"], state["replied"] = True, False
        elif state["merge"]:
            # A hand-back with no merge ask (a status line) keeps the last ask as the referent of "merge both",
            # the fix for "merge both" refused after a one-line status reply (2026-12-02).
            state["fresh"] = False
        return state
    text = None
    if kind == "attachment":
        att = e.get("attachment") or {}
        if typed_queued(att):
            text = _content_text(att.get("prompt") or "")
    elif (kind == "user" and not e.get("isMeta") and not e.get("isSidechain") and not e.get("isCompactSummary")
          and typed_origin(e)):
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list) and not any(isinstance(x, dict) and x.get("type") == "tool_result"
                                                   for x in content):
            text = part_text(content)
    text = own_text(text) if text else ""
    if text and _agent_sends().noted(text, _epoch(e.get("timestamp"))):
        text = ""  # an agent's send that lost its label (bin/agent_sends.py)
    text = strip_echoes(text, streams.read("said")) if text else ""
    if text:
        streams.append("typed", json.dumps([text, state["merge"], state["fresh"], state["handbacks"],
                                            str(e.get("timestamp") or ""), headless(e)]) + "\n")
        state["replied"] = True
    return state


def _typed_version() -> str:
    """The typed fold's version: this file's hash, so any change to what counts as typed rebuilds the index."""
    try:
        return hashlib.sha1(Path(__file__).read_bytes()).hexdigest()[:16]
    except OSError:
        return "unknown"


_TYPED_CACHE: dict = {}


def _typed_fold(path: str):
    """(state, streams) of the typed fold: the incremental index (bin/transcript_index.py), parsing only what was
    appended since the last read; the whole transcript in memory only when the index cannot be used."""
    try:
        st = os.stat(path)
        memo = (path, st.st_ino, st.st_size, st.st_mtime_ns)  # the same file, unchanged since the last read
    except OSError:
        memo = None
    if memo and memo in _TYPED_CACHE:
        return _TYPED_CACHE[memo]
    ti = _transcript_index()
    try:
        got = ti.fold(path, "typed", _typed_version(), _typed_init, _typed_step, streams=("said", "typed"))
    except Exception:
        got = ti.fold_memory(path, _typed_init, _typed_step)
    if memo:
        _TYPED_CACHE[memo] = got
    return got


def said_corpus(path: str) -> str:
    """Every main-chain assistant text of the session, flattened, one per line: strip_echoes' corpus."""
    if not path:
        return ""
    return _typed_fold(path)[1].read("said")


def typed_messages(path: str, programs: bool = False) -> tuple:
    """([(text, merge list it answers, hand-backs before it)], hand-backs in all) for every message Simon
    typed, oldest first:
    turn-opening prompts and prompts queued mid-turn. Tool results (an AskUserQuestion answer included),
    isMeta entries, harness prompts (a task notification, a peer delivery) and sidechains are not his.
    Read from the session's transcript index (_typed_fold), so a 136 MB transcript costs only its new bytes.
    A headless chat's prompts are left out; `programs` keeps them, for a reader that only takes a hold from them."""
    msgs = Typed()
    if not path:
        return msgs, 0
    state, streams = _typed_fold(path)
    for line in streams.lines("typed"):
        try:
            text, merge, fresh, handbacks, stamp, program = json.loads(line)
        except ValueError:
            continue
        if program and not programs:
            continue
        asked = AskList(merge)
        asked.fresh = fresh
        msgs.append((text, asked, handbacks))
        msgs.times.append(stamp)
    return msgs, state["handbacks"]


NEGATORS = {"don't", "dont", "do", "not", "never", "no", "without", "stop", "hold", "cancel", "won't", "shouldn't",
            "cannot", "can't", "wait"}


def _negated_before(text: str, at: int) -> bool:
    """A negator among the last three words before `at`, inside the same clause (a comma, colon or a
    then/and/so/ok/ie/but join ends a clause, so "no regressions then merge" is no negation)."""
    clause = re.split(r"[.,;:!?\n()]|\b(?:then|and|so|ok|okay|ie|yes|but)\b", text[:at].casefold())[-1]
    return any(w.strip("'\"*_") in NEGATORS for w in clause.split()[-3:])


MERGE_VERB_RE = re.compile(r"\b(?:merg\w*|ship\w*|deploy\w*|land\w*|releas\w*|push\w*|enqueue\w*|go(?:es|ing)? live"
                           r"|roll(?:ing)? (?:it |them )?out)\b", re.I)


BARE_HOLD_RE = re.compile(r"^\W*(?:stop|hold|wait|pause|cancel|halt|freeze|not now|not yet)\b", re.I)


BARE_HOLD_TAIL_RE = re.compile(
    r"(?:\s+(?:off|on|up|now|please|pls|plz|it|that|this|them|all|everything|there|those|these|merging|merges?|"
    r"for now|for a (?:sec|second|moment|minute|bit)|a (?:sec|second|moment|minute|bit)|the (?:merges?|prs?|queue)|"
    r"(?:pr\s*)?#?\d+)\b)*\W*", re.I)


def bare_hold(text: str) -> bool:
    """A whole message of at most 4 words that is a bare hold: a hold word (BARE_HOLD_RE) followed only by
    BARE_HOLD_TAIL_RE words. "wait", "hold on", "stop it", "pause for now" hold; "cancel clicked" does not."""
    flat = " ".join(str(text or "").translate(APOSTROPHES).split())
    m = BARE_HOLD_RE.match(flat)
    return bool(m and len(flat.split()) <= 4 and BARE_HOLD_TAIL_RE.fullmatch(flat[m.end():]))


HOLD_MERGE_RE = re.compile(r"\b(?:don't|dont|do not|didn't|didnt|did not|never|stop|hold|wait|pause|cancel|halt|freeze|not yet|not now)"
                           r"(?:\s+\S+){0,3}?\s+(?:merg|ship|deploy|land|releas|enqueue)\w*|\bhold off\b"
                           r"|\b(?:un-?|de-?)queue\w*", re.I)


PR_REF_RE = re.compile(r"(?:#|\bprs?\s*#?\s*|\bpull requests?\s*#?\s*|/pulls?/)(\d+)\b", re.I)


QUESTION_RE = re.compile(r"^\W*(?:(?:so|ok|okay|and|but|then)\W+)?(?:should|shall|can|could|would|is|are|was|what|why|how|which|who|does|did"
                         r"|do (?:we|you|i))\b", re.I)


CLAUSE_START_RE = re.compile(r"(?:^|[,;:(]|\b(?:and|then|so|now|please|pls|just))\W*$", re.I)


APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "“": '"', "”": '"'})


def names_pr(text: str, number: str) -> bool:
    n = number.lstrip("0") or "0"
    return bool(re.search(rf"(?:#|\bprs?\s*#?\s*|\bpull requests?\s*#?\s*|/pulls?/|\bmerge\s+)0*{n}(?!\d)", text, re.I)
                or (len(n) >= 3 and re.search(rf"(?<![\w.#/:-]){n}(?![\w:]|\.\d)", text)))


def _verb_orders(sentence: str, m) -> bool:
    """This merge-verb match is used as one: not past tense, not negated, not a noun after a determiner, not
    inside a retraction ("i didn't tell you to merge them all")."""
    return (not m.group(0).lower().endswith("ed") and not _negated_before(sentence, m.start())
            and not re.search(r"(?:\b(?:the|a|an|this|that|my|our|your|its)\W+|[/:-])$", sentence[:m.start()], re.I)
            and not RETRACTED_BEFORE_RE.search(sentence[:m.start()].translate(APOSTROPHES)))


RETRACTED_BEFORE_RE = re.compile(r"\b(?:didn'?t|did not|never)\s+(?:tell|told|ask|asked|say|said|want|wanted)\b"
                                 r"[^.!?\n]{0,24}$", re.I)


def holds(text: str, number: str) -> bool:
    """A typed message that holds merging #N, as narrow as the order rule: a short standalone hold ("wait",
    "pause for now"), "hold #N", or a hold aimed at merging (HOLD_MERGE_RE) for #N or no PR in particular.
    A hold word about other work ("doesn't stop till it works", "stop the bot posting alerts") never holds, and
    neither does a question: "did i already approve all those merges before if so then fix config to stop asking
    to merge" (2026-12-08) asks about his approval and holds nothing."""
    text = text.translate(APOSTROPHES)
    n = number.lstrip("0") or "0"
    told = " ".join(s for s in SENTENCE_SPLIT_RE.split(text)
                    if s.strip() and not s.rstrip().endswith("?") and not QUESTION_RE.match(s))
    if bare_hold(told) or re.search(
            rf"\b(?:hold|pause|freeze|stop)\s+(?:off\s+)?(?:on\s+)?(?:pr\s*)?#?0*{n}(?!\d)", told, re.I):
        return True
    return bool(_hold_on_merging(told) and (names_pr(told, number) or not PR_REF_RE.search(told)))


MERGE_NOUN_RE = re.compile(r"\b(?:the|a|an|this|that|my|our|your|its|each|every)\s+(?:\w+\s+)?$", re.I)


def _hold_on_merging(text: str) -> bool:
    """A HOLD_MERGE_RE match whose merge word is a verb: "wait for the merge cycle" (a noun after a determiner, Simon
    on 2026-12-07 going to sleep) holds nothing, "don't merge it" and "hold off" do."""
    for m in HOLD_MERGE_RE.finditer(text):
        verb = re.search(r"(?:merg|ship|deploy|land|releas|enqueue)\w*$", m.group(0), re.I)
        if REPORT_RE.match(m.group(0)) and re.search(r"\b(?:you|u)\s+$", text[:m.start()], re.I):
            continue  # "you didn't message sam after merging": a report on work already merged, not a hold
        if verb and ASKING_RE.search(m.group(0)) and not re.match(r"(?:didn'?t|didnt|did not|never)\b", m.group(0), re.I):
            continue  # "stop asking to merge": the hold aims at the asking, not the merge
        if verb and MERGE_MODIFIER_RE.match(text, m.end()):
            continue  # "those don't need merge word": a noun compound about the order, not a hold on merging
        if not verb or not MERGE_NOUN_RE.search(text[:m.start() + verb.start()]):
            return True
    return False


# Simon, 18 Dec 2026: "you didn't message sam after merging like i asked" held every PR in a standing order for four
# days. Only this shape is a report: "you didn't <other work> after merging". A hold word as the other work, another
# subject, "before", "when" or "while" stays a hold, because the meaning is then unclear.
REPORT_RE = re.compile(r"(?:didn'?t|did not)\s+(?!(?:stop|hold|wait|pause|cancel|halt|freeze|listen|ask)\b)\S+(?:\s+\S+)?"
                       r"\s+after\s+(?:merg|ship|deploy|land|releas)ing$", re.I)


MERGE_MODIFIER_RE = re.compile(r"\s+(?:words?|orders?|approvals?|asks?|requests?|buttons?|commands?)\b", re.I)


ASKING_RE = re.compile(r"\b(?:ask\w*|tell\w*|tellin\w*|prompt\w*|request\w*|making me|make me|bother\w*|repeat\w*)\b",
                       re.I)


def _hold_scope_covers(text: str, asked: set, number: str) -> bool:
    """A hold covers #N when it names #N, or names no PR and is a short bare hold ("wait") or was given with no
    merge list in view; a hold given against a merge list that lacks #N was scoped to those PRs."""
    if PR_REF_RE.search(text):
        return names_pr(text, number) or bare_hold(text)
    return not asked or number in asked or bare_hold(text)


EXPLICIT_VERB_RE = re.compile(r"\b(?:auto[- ]?)?merge\b", re.I)


ORDER_LEAD_RE = re.compile(r"\A\W*(?:(?:ok(?:ay)?|also|yes|yeah|yep|so|then|now|please|pls|just|and|right|great|cool"
                           r"|go ahead and|you can|i want you to|i told you to|let'?s)\W+)*\Z", re.I)


NOT_AN_ORDER_AFTER_RE = re.compile(r"\A[\s-]*(?:ready|readiness|able|queue[ds]?|conflicts?|guard|state|status|commits?"
                                   r"|order|button|requests?|words?|checks?|gate|prep|window|main|master|origin"
                                   r"|upstream|base|the base)\b", re.I)


REFERENT_AFTER_RE = re.compile(r"\A\W*(?:it|this|that|them|both|these|those)\b", re.I)


# The tag Claude Code puts where he attached a picture or a paste. Its number is no PR, and it is no word of his (24 Dec 2026:
# "[Image #N] <link> merge but ensure it doesn't regress" was logged with no PR, because the tag stood before the link).
ATTACHMENT_TAG = r"\[(?:Image|Pasted text) #\d+[^\]\n]*\]"


PR_NUMBERS_RE = re.compile(r"(?:(?<!\[Image )(?<!\[Pasted text )#|/pulls?/|\bprs?\s*#?\s*)(\d+)\b"
                           r"|(?<![\w.#/:%$-])(\d{3,6})(?![\w:%]|\.\d)", re.I)


SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+|\n+")


BARE_OBJECT_RE = re.compile(r"\b(?:all|both|it|this|that|them|these|those|everything|each)\b", re.I)


def bare_merge_word(text: str) -> bool:
    """A whole typed message of at most 3 words that orders a merge and names no PR number, link, referent or "all"
    ("merge v", "ok merge", "yes merge"). It binds to nothing; the agent asks which PR. A longer order that
    describes the work ("ok when you are done auto merge") is the decision ledger's to bind."""
    flat = " ".join(str(text or "").translate(APOSTROPHES).split())
    if (not flat or len(re.findall(r"[A-Za-z]+", flat)) > 3 or PR_NUMBERS_RE.search(flat) or "/pull/" in flat
            or BARE_OBJECT_RE.search(flat) or flat.endswith("?") or QUESTION_RE.match(flat)):
        return False
    return any(_verb_orders(flat, m) for m in EXPLICIT_VERB_RE.finditer(flat))


def unnamed_order(text: str) -> bool:
    """A whole typed message that only says to merge, with its conditions, and names nothing: "merge when ready v",
    "ok merge", "merge it when green". Any describing word, "all", a hold or a question makes it another message."""
    flat = " ".join(str(text or "").translate(APOSTROPHES).split())
    words = re.findall(r"[a-z]+", flat.lower())
    if (not flat or len(words) > 12 or "/" in flat or PR_NUMBERS_RE.search(flat) or flat.endswith("?")
            or QUESTION_RE.match(flat) or HOLD_MERGE_RE.search(flat)
            or re.search(r"\b(?:merge|land)\s+(?:them\s+)?(?:all|both|them|these|those|everything|each)\b", flat, re.I)
            or any(w not in BAR_WORDS and w not in ("that", "land", "yes") and len(w) > 1 for w in words)):
        return False
    return any(_verb_orders(flat, m) for m in EXPLICIT_VERB_RE.finditer(flat))


LEADING_REFS_RE = re.compile(rf"(?:{ATTACHMENT_TAG}|https?://\S+/pull/\d+\S*|(?:\bprs?\s*)?#\d+|(?<![\w.])\d{{3,6}}(?![\w.])|,|&|\band\b)",
                             re.I)


# An order that opens with the word and goes on to a second act, naming no PR: "merge and deploy it and tell Sam". Never one
# that names what to merge ("merge main into it", "merge the other one").
OPENING_ORDER_RE = re.compile(r"\W*(?:(?:ok(?:ay)?|also|yes|yeah|so|then|now|please|pls|just|and)\W+)*(?:auto[- ]?)?merge"
                              r"(?:\s+(?:it|this|that))?(?=\s*$|[.!,]|\s+(?:and|then|when|if|once|but)\b)", re.I)


def opening_order(text: str) -> bool:
    """A short typed message that opens with a merge order and names no PR. Only the link he sends right after it says
    which PR it means (bin/decision_ledger.py pair_orders); alone it orders nothing here."""
    flat = " ".join(str(text or "").translate(APOSTROPHES).split())
    return bool(OPENING_ORDER_RE.match(flat) and len(flat) <= 200 and not PR_NUMBERS_RE.search(flat) and "/pull/" not in flat
                and not flat.endswith("?") and not QUESTION_RE.match(flat) and not HOLD_MERGE_RE.search(flat)
                and not re.search(r"\b(?:not|don'?t|never|them|both|all|these|those)\b", flat, re.I))


# "i said merge #12 what's stopping you?" (24 Dec 2026) repeats an order; the question after it takes nothing back. Only a
# clean repeat counts: the PR, then nothing or one of these tags, so "i said merge #12 but that was a mistake" is none.
RESTATED_ORDER_RE = re.compile(
    r"(?:\A|[.!?;,\n]\s*|\b(?:but|and|so|ok(?:ay)?)\s+)(?:i(?:'ve| have)?(?: already| just)? (?:said|told you|asked you)"
    r"|as i(?: already)? said)(?:,|:| to| again)*\s+[\"']?(?=(?:auto[- ]?)?merge\b"
    r"(?:[\s,&]+(?:https?://\S+/pull/\d+\S*|(?:pr ?)?#?\d+|and|it|this|that|them|both|now|already|in|please|too))*[\"']?"
    r"(?:[\s,.!]*(?:what(?:'s| is) stopping you|right|why (?:is it not|isn't it) merged)\s*[?.!]*|[\s.!]*)$)", re.I)


# The numbers a sentence leaves out of the order it gives, so that they get no order row.
NO_WAIT_RE = re.compile(r"\b(?:no need to|need(?:n't| not)|don't|dont|do not|without|not)\s+(?:wait(?:ing)?|hold(?:ing)?)\b[^.,;\n]*", re.I)  # "no need to wait for 102"
LEFT_OUT_RE = re.compile(r"\b(?:(?:don't|dont|do not|never)\s+merge|hold(?:\s+off)?(?:\s+on)?|wait\s+(?:with|for|on)|pause|skip|leave|close|stop|cancel)\s+"
                         r"(?:(?:prs?\s*)?(?:\S*/pull/|#)?\d+\b\S*?(?:\s*,\s*|\s+(?:and|&)\s+|(?=[\s.;!]|$)))+"
                         r"|(?:\S*/pull/|#)?\d+\s+(?:nah|nope|stays|can\s+wait)\b", re.I)


def left_out(text: str, number: str) -> bool:
    """Does the last word of this message on #N leave it out of the order ("hold 101 and merge 102")? It ends no order he gave before."""
    text = NO_WAIT_RE.sub(" ", text)
    last = max((m.start() for m in re.finditer(rf"(?<!\d)0*{int(number)}(?!\d)", text)), default=-1)
    return any(m.start() <= last < m.end() for m in LEFT_OUT_RE.finditer(text))


# One "merge" orders the numbers of its own clause. 31 Dec 2026: "101 is broken, don't merge it, merge 102" ordered both, because every number
# of the sentence took the neighbour's verb. A number the verb does not reach is no order: it is told to the lead (unclear_orders).
_LINK_RE = re.compile(r"\[[^\[\]\n]{0,300}\]\(\S*?/pull/(\d+)[^)\s]*\)|(?<![\w./-])(?:https?://)?[\w./-]*/pull/(\d+)(?:/\w+)*/?(?:[?#][\w=&.-]+)?")
_JOINT_RE = re.compile(r"[,;:()\u00b7\u2022|&+\n]|\s[-\u2013\u2014*]\s|\b(?:and|but|then|so|also|plus|while|though|because|since|which)\b", re.I)
_LIST_WORD = r"and|also|then|plus|too|both|prs?|pull requests?|next|now|please|pls|first|last|lastly|finally|afterwards|after that|together with|along with|as well(?: as)?|(?:when|if|once) (?:ready|green)"
_LISTED_RE = re.compile(rf"(?:[\s,;:&/+()<>|*.\u00b7\u2022\u2013\u2014-]|\b(?:{_LIST_WORD})\b|\b\d{{1,2}}[.)](?=\s))*", re.I)  # nothing but a list goes on here
_THE_ONE_RE = re.compile(r"\s*(?:the|my|our|this|that|these|those)\s+(?:(?!(?:for|of|from|in|on|after|before|with|to|about|into|behind|by|is|are)\b)[\w'-]+\s+){0,3}", re.I)
_AND_DEPLOY_RE = re.compile(r"(?:\s*(?:(?:[,/&+]|\b(?:and|then)\b)\s*)+[a-z]+)+\s+(?:(?:the|prs?)\s*)*", re.I)  # "merge and deploy 101": two acts, one object
_ONLY_NAMED_RE = re.compile(r"\b(?:after|before|until|till|into|onto|from|instead of|rather than|than|like|not|except|without|against|behind|for|of|by|on|once|when|if)"
                            r"\s+(?:(?:the|pr|prs)\s+)*$", re.I)  # "after 101", "the fix for 101": what it is about, not what it merges
_SAYS_RE = re.compile(r"\s*(?:(?:is|are|was|were|has|have|does|did|can|could|should|must|will|would)(?:n't)?|cannot|won't|needs?|waits?|stays?|goes|fail(?:s|ed|ing)?|breaks?|broken?|red|blocked|stuck"
                      r"|depends|never|nope|nah|still (?:not|is|has|needs|fails|open|red)|not (?:yet|ready|now|done|green|good|ok|working))\b", re.I)
_CHOICE_RE = re.compile(r"[\s,;:.()-]*(?:\b(?:or|no|nope|wait|sorry|actually|rather|i mean|i meant|make (?:it|that)|scratch that|prs?)\b[\s,;:.()-]*)+", re.I)  # "101 or 102", "101, no wait, 102"
_AGAINST_RE = re.compile(r"n't\b|\b(?:not|dont|never|no|broke|broken|breaks|fail\w*|red|wrong|bugs?|wait\w*|hold|stop|cancel|close|skip|leave|pause|revert|block\w*|draft|later)\b", re.I)
_COUNTS_RE = re.compile(rf"\s+(?!(?:{_LIST_WORD}|or|but|when|if|once|after|before|as|asap|today|tonight|tomorrow|later|in|at|on|unless|only|with|it|this|merge)\b)[a-z]{{3,}}", re.I)
_OTHER_ONE_RE = re.compile(r"\W*(?:(?:only|just)\s+)?(?:the\s+)?(?:other|others|another|rest|remaining)\b", re.I)
_BARE_VERB_RE = re.compile(r"\W*(?:$|[.,;:!)]|(?:when|if|once|now|please|pls|asap|and|but|then|after|before|as|today|tonight|tomorrow|in|later|unless|only|too|first|so|because|v)\b)", re.I)


@functools.lru_cache(maxsize=512)
def _own_numbers(sentence: str, verb: tuple) -> tuple:
    """(the numbers this merge verb orders, those it leaves open, every number of the sentence). Its own come behind it as one list
    ("merge 101, 102 too"), or stand before it when it has none ("#101 merge when ready", "101 and 102 are ready, merge both"). A number
    with an act or a statement of its own ("deploy 101", "101 is broken") is none of them, and what could be either is left open."""
    s = _LINK_RE.sub(lambda m: ("#" + (m[1] or m[2])).ljust(len(m[0])), re.sub(ATTACHMENT_TAG, lambda m: " " * len(m[0]), sentence))
    refs = [(m.start(), m.end(), (m[1] or m[2]).lstrip("0")) for m in PR_NUMBERS_RE.finditer(s)]
    everyone = {n for *_, n in refs}
    if signed := {m[1].lstrip("0") for m in PR_NUMBERS_RE.finditer(s) if m[1]}:  # beside "#12" a plain "the 300 limit" or "300 members" counts something
        refs = [r for r in refs if r[2] in signed or not (re.search(r"\b(?:the|a|an)\s+$", s[:r[0]], re.I) or _COUNTS_RE.match(s, r[1]))]
    amounts = everyone - {n for *_, n in refs}
    everyone -= amounts
    if len(everyone) < 2:  # "101 is broken, merge the other one" speaks of another; "101 is broken, merge it when fixed" does not
        other = refs and refs[0][1] <= verb[0] and _OTHER_ONE_RE.match(s, verb[1])
        return (set(), everyone, everyone | amounts) if other else (everyone, set(), everyone | amounts)
    verbs = [m.span() for m in EXPLICIT_VERB_RE.finditer(s)]
    until = min((a for a, _ in verbs if a > verb[0]), default=len(s))
    behind, before = [r for r in refs if verb[1] <= r[0] < until], [r for r in refs if r[1] <= verb[0]]

    def part(ref):  # what stands with this number between two joints
        start = max((m.end() for m in _JOINT_RE.finditer(s, 0, ref[0])), default=0)
        end = _JOINT_RE.search(s, ref[1])
        return s[start:end.start() if end else len(s)]
    against = {r[2] for r in refs if _AGAINST_RE.search(part(r))}
    own, open_, named, at = set(), set(), set(), verb[1]
    for i, (start, end, n) in enumerate(behind):
        gap = s[at:start]
        joints = list(_JOINT_RE.finditer(gap))
        last = gap[joints[-1].end():] if joints else gap
        if i and _CHOICE_RE.fullmatch(gap):
            open_ |= {behind[i - 1][2], n}
        elif not (listed := _LISTED_RE.fullmatch(last) or _THE_ONE_RE.fullmatch(last)) and _ONLY_NAMED_RE.search(gap):
            named.add(n)
        elif (listed or not i and (not joints or len(gap) < 80 and _AND_DEPLOY_RE.fullmatch(gap) and not _AGAINST_RE.search(gap))) and not _SAYS_RE.match(s, end):
            own.add(n)
        at = end
    own -= open_
    if not own and not open_ and before:
        rest, taken = s[verb[1]:until], set()
        for a, b in verbs:
            if b < verb[0]:
                taken |= {r[2] for r in refs if b <= r[0] and _LISTED_RE.fullmatch(s, b, r[0])}
        meant = [r for r in before if r[2] not in taken] or before
        run = [meant[-1]]
        for r in reversed(meant[:-1]):
            if not _LISTED_RE.fullmatch(s, r[1], run[0][0]):
                break
            run.insert(0, r)
        several, one = re.match(r"\W*(?:both|them|these|those|all|everything)\b", rest, re.I), re.match(r"\W*(?:it|this|that)\b", rest, re.I)
        every, last_run = {r[2] for r in meant}, {r[2] for r in run}
        good = every - against
        if several and every != last_run:
            own = good if len(good) > 1 else set()
        elif (several or one or _BARE_VERB_RE.match(rest)) and not (one and len(last_run) > 1):
            own = last_run if every == last_run or good == last_run or not one and _LISTED_RE.fullmatch(s, run[-1][1], verb[0]) else set()
        if re.match(r"\W*both\b", rest, re.I) and len(own) != 2:
            own = set()
    return own, everyone - own - against - named | open_, everyone | amounts


_AND_AGAIN_RE = re.compile(r"\b(?:auto[- ]?)?merge\b(?:\s+(?:both|them|all|these|those))?(?=\s)", re.I)


def _live_merges(text: str):
    """(his sentence, the same in plain signs, the verb, does it open its clause) for each merge verb of a typed message that orders:
    after lead words such as "ok" or "also", not negated, no question and no noun ("merge ready", "merge queue", "merge main into")."""
    for raw, s in zip(SENTENCE_SPLIT_RE.split(text), SENTENCE_SPLIT_RE.split(text.translate(APOSTROPHES))):
        restated = RESTATED_ORDER_RE.search(s)
        if not s.strip() or not restated and (s.rstrip().endswith("?") or QUESTION_RE.match(s)):
            continue
        for m in EXPLICIT_VERB_RE.finditer(s):
            before, after = s[:m.start()], s[m.end():]
            if not _verb_orders(s, m) or NOT_AN_ORDER_AFTER_RE.match(after):
                continue
            opens = bool(ORDER_LEAD_RE.match(before) or CLAUSE_START_RE.search(before) or restated and restated.end() == m.start())
            # "#2116 merge when ready", "<url> merge it": the PR first, then the verb. "merge #7 merge #8" is an order behind an order
            if opens or ORDER_LEAD_RE.match(LEADING_REFS_RE.sub(" ", _AND_AGAIN_RE.sub(" ", before))):
                yield raw, s, m, opens


def _kept_out(s: str, n: str) -> bool:
    return bool(re.search(rf"\b(?:not|except|excluding|apart from|other than|without|but)\W+(?:pr\s*)?#?0*{n}(?!\d)", s, re.I)
                or re.search(rf"\b(?:the|a|an)\s+{n}(?!\d)", s, re.I) and n not in {x.lstrip("0") for x in PR_REF_RE.findall(s)}
                and PR_REF_RE.search(s))  # "merge <link> ... the 300 limit": an amount beside the PR he linked


def explicit_order(text: str, number: str) -> str:
    """The sentence of one typed message that orders #N merged in the imperative, else "". The verb is a live one (_live_merges) and reaches
    #N (_own_numbers: "merge #1877 and #1735", "merge if ready <url>", "merge #1848 #1649 #1857"), and he does not leave #N out; or the
    message names #N and no other number and the verb takes a referent ("1656 ... when you're done, merge this in"). A referent never
    reaches a PR another message named. The sentence is returned from the original text (the ledger's quote)."""
    flat = text.translate(APOSTROPHES)
    n = number.lstrip("0") or "0"
    if left_out(flat, n):
        return ""
    only_this = {(a or b).lstrip("0") for a, b in PR_NUMBERS_RE.findall(flat)} == {n}
    for raw, s, m, opens in _live_merges(text):
        if _kept_out(s, n):
            continue
        own, _, everyone = _own_numbers(s, m.span())
        if names_pr(s, number) and (n in own or n not in everyone) or opens and only_this and REFERENT_AFTER_RE.match(s[m.end():]):
            return " ".join(raw.split())
    return ""


def unclear_orders(text: str) -> list:
    """[(number, his sentence)] for each number beside a merge order of which nobody can tell whether it goes too ("merge 101 or 102",
    "merge 102 and ship 101"). It is no order; the lead reads the sentence. Not one he speaks against ("101 is broken, merge 102")."""
    out = {}
    for raw, s, m, _ in _live_merges(text):
        for n in sorted(_own_numbers(s, m.span())[1], key=s.find):
            if not (_kept_out(s, n) or left_out(text.translate(APOSTROPHES), n) or explicit_order(text, n)):
                out.setdefault(n, " ".join(raw.split()))
    return list(out.items())


# A leaning in his own words: "I think maybe it's worth merging in", "I'm leaning towards merging it". Every word between
# "I think" and the merge, and after it, comes from a closed list: "I think Sam wants to merge it" is no leaning of his.
_HEDGED = r"(?: (?:still|do|also|just|kind of|kinda))?"
_FILLER = (r"(?:[\s,]+(?:that's|that is|that|it's|it is|its|it|this one|this is|this|is|would be|maybe|probably|perhaps|actually"
           r"|definitely|still|also|just|yeah|um|uh|so|kind of|kinda|sort of|overall|honestly|(?:for\s+)?(?:pr ?)?#?\d{3,6}))*")
LEAN_RE = re.compile(
    rf"(?:\bi(?:'m| am|'d| would)?{_HEDGED} (?:think|guess|believe|feel|suppose|say){_FILLER}[\s,]+(?:worth (?:it to )?merg(?:e|ing)"
    r"|(?:we|you) (?:should|can)(?: (?:probably|maybe|just|still|actually|also|definitely|go ahead and))? merge)"
    rf"|(?:\bi(?:'m| am|'d| would)?{_HEDGED} lean(?:ing)?|\A\W*leaning)[\s,]+(?:to|towards?) (?:a )?merg(?:e|ing))\b"
    # What is merged: him naming the PR, never "main", "the two helpers" or "one of them".
    r"(?:[\s,]+(?:https?://\S+/pull/\d+\S*|(?:pr ?)?#?\d{2,6}|(?:both|all) of (?:them|these|those)|this one|that one|it|this|that|them"
    r"|both|these|those|all|(?:the |this |that )?(?:pr|pull request)|and|in|now|then|anyway|too|as well|as is|honestly|overall|imo))*"
    r"(?=[\s.!?;]*$|[\s,]*(?:because|since|cause|cuz)\b"
    r"|[\s,]*(?:(?:and|but|so) )?(?:what do you (?:think|reckon)|what'?s stopping (?:us|you)|right|yeah)\s*[?.!]*$)", re.I)
_UNDONE = r"n't\b|\b(?:do|does|did|is|are|was|were|wo|would|should|could|ca|have|has|had|ai)nt\b"  # typed without the apostrophe too
# Words from the leaning on that turn it around, put it off or tie it to something else.
NO_LEAN_RE = re.compile(r"\b(?:not|never|no|nor|against|before|after|until|once|when|if|unless|later|yet|tomorrow|wait|hold|first|only"
                        r"|although|though|except|but(?! what do you))\b|" + _UNDONE, re.I)
# The same before the leaning in its sentence, and words that make it a question or someone else's.
NO_LEAN_BEFORE_RE = re.compile(r"\b(?:if|when|whenever|once|after|before|until|unless|whether|later|tomorrow|why|how|used to|not|never"
                               r"|no way|nobody|no one|doubt|am i|tell|reply|draft)\b|\b(?:do|did|does|would) $|" + _UNDONE +
                               r"|(?:\b(?:wrote|writes|says|said|saying|reckons|thinks|thought)\b\W*(?:that\W+)?|[:\"'>]\s*)$", re.I)
# A later sentence that opens like this takes the leaning back.
TAKEN_BACK_RE = re.compile(r"^\W*(?:(?:um|uh|so|and|oh|ok|okay|yeah|well)\W+)*(?:but|however|actually|although|though|except|only|or"
                           r"|no|nah|nope|not|wait|hold|don'?t|do not|let'?s (?:not|wait|hold)|leave|scratch|never ?mind|on second"
                           r"|then again|if|once|when|after|before|unless|first|later|tomorrow|i(?:'m| am) not|i don'?t|let me|let'?s (?:see|check|look)|give me"
                           r"|hang on|hmm+|maybe|perhaps|ask|check|i(?:'ll| will| need| should| want to)|(?:just )?(?:kidding|joking))\b", re.I)


def leaning(text: str, number: str) -> str:
    """The sentence in which he leans to merging #N ("I think maybe it's worth merging in"), else "". It names #N (a number the
    dictation split, "28, 11", counts when the message links #N), or it names none and the
    message is about #N alone. Two named PRs need "them", "both" or the like. A later sentence about #N can take it back."""
    flat = text.translate(APOSTROPHES)
    n = number.lstrip("0") or "0"
    linked = re.search(rf"/pull/0*{n}(?!\d)|#0*{n}(?!\d)", flat)
    split = re.compile(r"(?<![\w#/])" + r"[\s,.-]{0,2}".join(n) + r"(?!\w)") if linked and len(n) >= 3 else None
    whole = lambda s: split.sub(" #" + n + " ", s) if split else s
    numbers = lambda s: {(a or b).lstrip("0") for a, b in PR_NUMBERS_RE.findall(s)}
    only_this = numbers(whole(flat)) == {n}
    sentences = [whole(s) for s in SENTENCE_SPLIT_RE.split(flat)]
    for i, (raw, s) in enumerate(zip(SENTENCE_SPLIT_RE.split(text), sentences)):
        m = LEAN_RE.search(s)
        if (not m or QUESTION_RE.match(LEADING_REFS_RE.sub(" ", s).strip()) or NO_LEAN_BEFORE_RE.search(s[:m.start()]) or NO_LEAN_RE.search(s[m.start():])
                or HOLD_MERGE_RE.search(s)):
            continue
        # The number beside the leaning counts before the ones listed earlier in the sentence.
        named = numbers(m.group(0)) or numbers(s)
        if not (n in named and (named == {n} or re.search(r"\b(?:them|these|those|both|all)\b", m.group(0), re.I)) or only_this and not named):
            continue
        for later in sentences[i + 1:]:
            if numbers(later) - {n}:
                break  # "However, for #12": he has moved on to another PR
            if not (later.rstrip().endswith("?") or QUESTION_RE.match(later)) and TAKEN_BACK_RE.match(later):
                return ""
        return " ".join(raw.split())
    return ""


def asks(text: str) -> bool:
    """The message holds a question of his own."""
    return any(s.rstrip().endswith("?") or QUESTION_RE.match(s) for s in SENTENCE_SPLIT_RE.split(text.translate(APOSTROPHES)) if s.strip())


CONDITIONAL_RE = re.compile(r"\b(?:if|when|whenever|once|after|before|as soon as)\b[^.!?\n]{0,48}?\b(?:ready|green|done"
                            r"|finish\w*|pass\w*|safe|clean|complete\w*|good|works?)\b", re.I)

CONDITION_OPEN_RE = re.compile(r"\b(?:if|when|whenever|once|after|before|as soon as|as long as|so long as|provided|assuming"
                               r"|unless|ensur(?:e|ing)|mak(?:e|ing) sure|wenn|sobald|solange"
                               # English has "the pending PR" and "it falls apart", which are none.
                               r"|pending(?= (?:\w+'s|his|her|their|my|your|the|an?|approval|review)\b)"
                               r"|falls(?=[^.!?\n]*\b(?:der|das|es|nichts|alles|nicht|noch|ist|geht|ja)\b))\b", re.I)

BAR_WORDS = frozenset("""if when whenever once after as soon it its s re ve is are they you we the all ci check checks
checked test tests tested gate ready green done finish finished pass passes passed passing safe clean complete
completed good works work verified reviewed just merge merged auto automerge in this then and ok okay please go ahead
so now their his her""".split())

CONDITION_SPLIT_RE = re.compile(r"\s*,?\s*\band\b\s*|\s*;\s*", re.I)

def _bar_only(text: str) -> bool:
    return set(re.findall(r"[a-z]+", text.lower())) <= BAR_WORDS

def order_conditions(quote: str) -> list:
    """The conditions an order sets beyond the bar, one per clause: [] for "merge #N", "merge if ready <url>" or
    "when you're done, merge this in"; three for "merge #1785 If it makes the interface consistent, and it, was a
    legitimate regression, and it was not intentional"."""
    flat = str(quote or "").translate(APOSTROPHES)
    m = CONDITION_OPEN_RE.search(flat)
    if not m:
        return []
    text = flat[m.start():]
    if _bar_only(re.sub(r"https?://\S+|#\d+|\b\d+\b", " ", text)):
        return []
    return [p.strip(" ,.") for p in CONDITION_SPLIT_RE.split(text) if p.strip(" ,.") and not _bar_only(p)]


# A condition he says in the sentence beside the order: "Make sure it doesn't regress. Then merge #12", "Merge #12. But only if it ...".
_LEAD = r"\A\W*(?:(?:and|so|yes|ok(?:ay)?|also|please|pls|just|first|now|but)\W+)*"
_SURE = r"(?:(?:make sure|ensure)\b(?! (?:that )?(?:to|you) (?:tell|message|ping|let|post|write)\b)|stelle? sicher\b(?=[^.!?\n]*\b(?:nichts|nicht|kein\w*|noch|geht|funktioniert|stimm\w*)\b))"
_CHECK = r"(?:(?:double[- ])?check|verify|confirm|test|see (?:if|whether|that))\b"
OPENS_CONDITION_RE = re.compile(_LEAD + r"(?:only\W+)?(?:" + _SURE + "|" + _CHECK + r"|(?:if|when|once|after|as long as|so long as|provided|unless)\b)", re.I)
SURE_RE = re.compile(_LEAD + _SURE, re.I)
SO_THEN_RE = re.compile(_LEAD + r"(?:(?:if (?:so|yes)|in that case|only then|then|after that)\b\W*)+", re.I)
IF_THAT_RE = re.compile(_LEAD + r"if (?:so|yes|not)\b", re.I)  # it speaks of the sentence before, whatever that is
_ELSE = r"\b(?:other|another|next)\b"
_AFTERWARDS = r"(?![^.!?\n]*\b(?:tell|ping|let me|deploy\w*|live)\b)"  # "wait for the deploy and tell me" speaks of what comes behind the merge
ADDS_CONDITION_RE = re.compile(r"\A\W*(?:(?:and|just|though|but|please)\W+)*(?:(?:only|nur) (?:(?:do|merge) (?:it|this|that) )?(?:if|when|once|after|wenn|falls)\b"
                               r"|as long as\b|so long as\b|provided\b|unless\b|(?:don't|(?:hold|stop|skip) it) (?:if|when|unless)\b"
                               r"|not (?:today|tonight|now|yet|before|until|till|if|when|unless)\b|wait (?:for|until|till)\b" + _AFTERWARDS +
                               r"|" + _CHECK + r"(?![^.!?\n]*" + _ELSE + r")[^.!?\n]*\bfirst\b"
                               r"|i (?:want|need|have) to (?:see|look|try|test|check)\b(?![^.!?\n]*" + _ELSE + r")[^.!?\n]*\bfirst\b"
                               r"|(?:if|when|once|after)\b[^.!?\n]*\b(?:says|say(?= (?:yes|ok|go))|said|gives?|gave|agree[sd]?|approve[sd]?|confirm(?:s|ed)?|green|pass(?:es)?)"
                               r"(?: (?:yes|ok(?:ay)?|go|ahead|so|it|this|that|his|her|their|the|a))*\W*\Z"
                               r"|if\b(?![^.!?\n]*" + _ELSE + r"[^.!?\n]*\bstop it\W*\Z)"
                               r"[^.!?\n]*\b(?:(?:don't|do not)(?: (?:do|merge) (?:it|this|that))?|(?:hold|stop|leave|skip)(?: (?:it|off|this|that))?)\W*\Z)", re.I)
# "Make sure" asks for a proof, unless it names an act ("make sure to send me the link", "make sure Sam knows") or another thing and no word of
# what may go wrong. "Check" behind no "then" asks for one only with such a word. In doubt it waits: that costs a line, a wrong merge more.
STATE_RE = re.compile(r"\b(?:regress\w*|(?:break|broke)\w*|works?(?! on)|working(?! on)|still|safe|pass(?:es)?|fail\w*|crash\w*|intact|charg\w*|twice|los(?:e|es|t|ing)"
                      r"|tested|first(?! thing)|before|right(?! (?:away|now|after))|correct\w*|properly|prices?|payments?)\b", re.I)
ELSEWHERE_RE = re.compile(_ELSE, re.I)
_NO = r"(?:\b(?:no|not|nothing|nobody|none|never)\b|n't\b)"
# The last ones can be true only once it is merged, so nobody could prove them before.
ACT_RE = re.compile(r"\b(?:make sure|ensure) (?:that )?(?:(?:to|you)\b(?! " + _CHECK + r")|(?!.*" + _NO + r")"
                    r".*\b(?:knows?|told|informed|written down|deleted|closed|updated|starts?|gets?|live|deployed|it (?:ships|lands|goes out)|it(?: is|'s) (?:merged|in production)"
                    r"|release goes out|deploy goes through|(?:branch|worktree) is (?:gone|cleaned up))\b)", re.I)
# The same wish in the sentence of the order, up to where a condition could begin: fewer acts, since "and make sure to run the tests" waits.
_PART = r"(?:(?![,;.!?\n]|\b(?:if|but|only|unless|and|then|when|once|after|until|till|provided)\b).){0,120}"
ACT_BEHIND_RE = re.compile(r"\b(?:make sure|ensure) (?:that )?(?:(?:to|you) (?:(?:tell|send|post|keep me)\b|let\b(?=" + _PART + r"\bknow\b)"
                           r"|(?:write|update|close|delete)\b(?=" + _PART + r"\b(?:tickets?|issues?|docs?|notes?|changelog|branch|worktree)\b))|" + _PART + r"\b(?:knows?"
                           r"|(?:branch|ticket)\b" + _PART + r"\b(?:deleted|closed)|(?:deploy|release)\b" + _PART + r"\bstarts?)\b)" + _PART, re.I)
# A check in the sentence of the order: ahead of it ("verify X and then merge") or put before it ("merge, but check X first").
CHECK_AHEAD_RE = re.compile(r"(?:\A\W*|[,;:]\s*|/pull/\d+\S*\s+|#\d+\s+|\b(?:and|then|so|first|now|also|just|please|pls|ok|okay|you|to)\s+)"
                            r"(" + _CHECK + r"\s+\w[^\n]*?)[\s,;]+(?:and\s+)?(then\s+|after that\W+)?(?:(?:please|just|you can|go ahead and)\s+)*(?:auto[- ]?)?merge\b", re.I)
_LOOK = r"(?:let me|i (?:need|want|have) to|try|wanna) ?(?:see|look|try|test|check|the|it|this|that|out)\b"
CHECK_BEHIND_RE = re.compile(r"\bmerge\b[^\n]*?(?:\bbut\W+(?:first\W+|please\W+|just\W+)*((?:" + _CHECK + "|" + _LOOK + r"|wait\b(?! for the (?:other|next)))[^\n]*)|[\s,]((?:" + _CHECK + "|" + _LOOK + r")[^\n]*?\bfirst\b"
                             r"|" + _CHECK + r"[^\n]*?\b(?:regress\w*|nothing|happy path|br(?:eaks?|oken?|oke))\b[^\n]*))", re.I)
IF_SO_RE = re.compile(r"(.*?)[\s,;]*(?:\b(?:and|but)\s+)?\bif (?:(?:so|yes)\b(?=.*\bmerge\b)|(not)\b(?=\W*(?:(?:then|please|just|you can|go ahead and)\W+)*(?:auto[- ]?)?merge\b))", re.I | re.S)
SAID_BEFORE = "what he said before"


# Words of a condition inside such a part: "to tell me as soon as Sam agrees", "to send it for review".
STILL_WAITS_RE = re.compile(r"\b(?:approv\w*|agree\w*|review\w*|ok(?:ay)?|assuming|pending|as soon as|(?:so|as) long as|wenn|falls|beforehand|clean)\b", re.I)


# An act is free only when it is short and the rest of its sentence adds nothing: "and hold it until I reply", "then run the happy path" and "so I
# can sign off" are what the merge waits for. A condition that opens there ("but only if Sam agrees") is read by itself.
FOR_HIM_RE = re.compile(r"\b(?:i|so|sign|plan|preview|happy|hold|wait|word|reply)\b", re.I)
ACT_WORDS = 7
NOTHING_MORE_RE = re.compile(r"(?:[\s,]|\b(?:and|then|too|also|please|pls|thanks?|thank you|thx|cheers|asap|today|now|afterwards?|#?\d+)\b|#\d+|https?://\S+"
                             r"|\b(?:delete|remove|close|clean up|tidy up) (?:the |its )?(?:branch|worktree|ticket)\b)*\Z", re.I)
OPENS_THERE_RE = re.compile(r"[\s,]*(?:(?:but|and|only)\s+)*" + CONDITION_OPEN_RE.pattern, re.I)


def without_acts(text: str) -> str:
    """The words behind the merge without the acts he adds there ("and make sure to tell me"): nothing the merge could wait for."""
    def left(m):
        rest = re.split(r"[.!?](?=\s|$)|\n", re.sub(r"https?://\S+", " ", m.string[m.end():]), maxsplit=1)[0]
        waits = (STATE_RE.search(m[0]) or STILL_WAITS_RE.search(m[0]) or re.search(_NO, m[0], re.I) or FOR_HIM_RE.search(m[0])
                 or len(m[0].split()) > ACT_WORDS + 2 or not (NOTHING_MORE_RE.match(rest) or OPENS_THERE_RE.match(rest)))
        return m[0] if waits else " "
    text, before = text.translate(APOSTROPHES), None
    while text != before:   # the last act first: "to tell me and make sure the deploy starts" are two of them
        text, before = ACT_BEHIND_RE.sub(left, text), text
    return text


def check_beside(quote: str) -> str:
    """The proof the sentence of an order asks for without an "if", or with an "if so" that points back: his words, SAID_BEFORE when
    they stand in an earlier message, "" for none."""
    flat = str(quote or "").translate(APOSTROPHES)
    if m := IF_SO_RE.match(flat):
        own = re.sub(_LEAD, "", m[1] + " ", flags=re.I).strip(" ,.;")
        return (own if re.search(r"[a-z]", LEADING_REFS_RE.sub(" ", own), re.I) else SAID_BEFORE) + (", if not" if m[2] else "")
    if m := CHECK_AHEAD_RE.search(flat):
        return m[1] if STATE_RE.search(m[1]) or m[2] and not ELSEWHERE_RE.search(m[1]) else ""
    m = CHECK_BEHIND_RE.search(flat)
    said = m and (m[1] or m[2]) or ""
    return said.strip(" ,.") if STATE_RE.search(said) or not ELSEWHERE_RE.search(said) else ""


def condition_beside(text: str, number: str, sentence: str) -> str:
    """The sentences beside an order of #N that set its condition, "" for none. An "if" anywhere else in the message is none: only a
    neighbour that opens with the condition counts, and one about other pull requests does not."""
    parts = [" ".join(s.split()) for s in SENTENCE_SPLIT_RE.split(text) if s.strip()]
    plain = [LEADING_REFS_RE.sub(" ", s.translate(APOSTROPHES)).strip() for s in parts]
    at = next((i for i, s in enumerate(parts) if s == " ".join(sentence.split())), None)
    if at is None:
        return ""

    def mine(i):
        named = {(a or b).lstrip("0") for a, b in PR_NUMBERS_RE.findall(parts[i])}
        return not named or number.lstrip("0") in named

    def proof(i, then):
        s = plain[i]
        return (OPENS_CONDITION_RE if then else SURE_RE).match(s) and (STATE_RE.search(s) or not (ELSEWHERE_RE.search(s) or not then and ACT_RE.search(s)))
    found, i = [], at - 1
    if i >= 0 and IF_THAT_RE.match(plain[at]) and mine(i):
        found, i = [parts[i]], i - 1
    while i >= 0 and mine(i) and proof(i, SO_THEN_RE.match(plain[at])) and not EXPLICIT_VERB_RE.search(plain[i]):
        found, i = [parts[i], *found], i - 1
    i = at + 1
    if (i < len(parts) and mine(i) and (ADDS_CONDITION_RE.match(plain[i]) or proof(i, False))
            and not (i + 1 < len(parts) and SO_THEN_RE.match(plain[i + 1]))):
        found.append(parts[i])
    return "; ".join(s.rstrip(" .!;,") for s in found)
