#!/usr/bin/env python3
# mainstream: {"capability":"short-replies","option":"anthropics/claude-code","selected":"anthropics/claude-code","adoption":{"kind":"stars","value":159601,"source":"https://github.com/anthropics/claude-code"},"maintenance":{"at":"2026-12-17","source":"https://github.com/anthropics/claude-code/releases","event":"Claude Code v2.1.352 released 2026-12-17"},"decision":{"kind":"extend"}}
"""Every reply Simon reads: his part first, then only what he needs to act or decide.

rules/communication.md § Answer first owns the rule. Three layers carry it, in this order:
  1. output-styles/tldr.md, the Claude Code output style, sent with every request (before he sees anything);
  2. CONTEXT below, added to every prompt by bin/prompt_hook.py on Claude and Codex (before he sees anything);
  3. verdict below, called from bin/obligations.py's Stop handler, the backstop once such a reply got out.
A Stop check cannot unshow a reply, so a second message is worth it only for a line he is missing: his part.
Length alone goes to the agent as a note with its next prompt, and any doubt about his part stays silent.

Who is covered: every main chat; and a delegated worker's reply when Simon typed the prompt it answers (its
first prompt is its supervisor's brief, and an <hc> relay is another agent's words).

CLI: `reply_shape.py check <file|->` judges a draft; `reply_shape.py replay [--days N] [--since ISO]` prints the
share of replies to his typed prompts over the cap and without his part first, per host.
`reply_shape.py kinds [--days N] [--chat ID]` prints median words and the share over the cap per day, by what woke
the turn (Claude chats).
"""
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbound_message import BULLET, human_lines
from agent_door import reader, human_exception, limited_text

BODY_WORDS = 120  # line 1 plus 5 bullets of 20 words (rules/communication.md § Answer first)
ASK_WORDS = 100   # 5 steps of 20 words
DECISION_WORDS = 40  # a decision with its options, consequences, pick and reply words; no option is cut to fit
ITEMS = 5         # bullets, and steps
SLACK = 1.25      # the block starts here, as outbound_message's 25-for-20 line cap does
SHORT = 60        # a reply this short needs no part line: he reads all of it
MAX_BYTES = 32 * 1024 * 1024

# One line per turn, the one thing to do first. output-styles/tldr.md, sent with every request, owns the rest of the shape.
PICK = ("Before a new pick or step, read its source this turn; before a sign-in or dashboard, resolve its "
        "route. A question names your pick, a visible change its picture. On tests, prices, offers: LTV:CAC and "
        "revenue per user, or why not (KPIS.md 7).")
# 24 to 27 Dec 2026: 21 of 36 answers to him passed the cap, by 25 words in the middle: words are not counted while writing, lines are.
CONTEXT = ("REPLY SHAPE (person or unknown reader only): aim for 60 words, 120 words by default. "
           "Tables, typed-skill lists, requested full text, plans, paste-ready prompts and decision options stay whole, "
           "outside the cap (bin/agent_door.py HUMAN_EXCEPTIONS). Doubt passes; length gets only a quiet note. Line 1 answers him, naming each "
           "order if several; then his part. Keep each workaround, failure, "
           "risk, cost, decision, one line each. " + PICK)
# The turn an agent's or a job's message woke. On 24 Dec these were 86 of 183 closing messages, median 80 words.
AGENT_CONTEXT = CONTEXT  # a main chat's audience stays human, regardless of who woke it
AGENT_OPENER = re.compile(r"\A\s*(?:<(?:hc|task-notification|agent-message|cross-session-message)\b|\[from [^\]\n]{1,40}\]|"
                          r"another claude session sent a message\b|this came from another claude session\b)", re.I)
PASTE_OPEN = re.compile(r"\A\s*<pasted_content\b[^>]*>\s*", re.I)

PART = re.compile(
    r"\baction needed\b|\bno action\b|\byour (?:part|move|turn|call|next step|only step|step)\b|"
    r"\bnothing (?:else |more |new |further |here |is |now )*(?:needed|required|for you|to do|needs you|waits? on you|you need)|\bnothing\b[^.]{0,30}\b(?:you\b|your (?:end|side)|else\b)|\byou(?:'re| are) all set\b|"
    r"\b(?:needs?|need) (?:nothing|you\b|your\b)|\byou(?:'ll| will)? (?:(?:don'?t|do not|won'?t) )?(?:need|have) to\b|\byou (?:should|must)\b|"
    r"^\W*you can\b|\bso you can\b|(?:^|[.;:!]\W+)\W*please (?!note)\w+|\bready (?:for you )?to (?:re)?test\b|\b(?:reply|type|say)\s+[`'\"‘“]", re.I)
# His part under its own label counts wherever it stands: he can see it, so no second message.
LABELLED = re.compile(r"^\W*(?:(?:your (?:part|call|move|turn|next step|decision|review|ok)|action (?:needed|required)|"
                      r"(?:next (?:step )?)?for you|over to you|what you do|you)\b[^:\n]{0,30}:|(?:questions|your call|over to you)\W*$)", re.I)
WAITS_ON_HIM = re.compile(r"\b(?:wait(?:s|ing)?|blocked) (?:on|for) (?:you\b|your\b)|\bneeds? your (?:ok|yes|answer|reply|decision|go)\b|"
                          r"\b(?:from|until) you\b", re.I)
YES_NO = re.compile(r"^\W*(?:short answer\W+)?(?:yes|yep|yeah|no|nope|nay|yay|not yet|agreed|correct|right|you're right)(?=\s*(?:[,.:;!*]|$))", re.I)
# A yes/no question; on a phone it often has no question mark.
QUESTION = re.compile(r"^\W*(?:so |and |ok |but |also )*(?:should|shall|do|does|did|can|could|is|are|was|were|will|would|have|has|safe to)\b", re.I)
ANSWER_WORDS = 8  # a first line this short under his question is the answer ("Live since 10:02.")
# A numbered step in words only a person at a screen acts on. Agent work ("Rerun the suite") has none of them first.
HIS_STEP = re.compile(r"^\d{1,2}[.)] \W*(?:(?:then|now|next|please|first|(?:on|in) (?:the |your )?[\w ]{1,20},) )*\W*"
                      r"(?:tap|press|click|swipe|scroll|scan|type|reply|say|tell me|send me|sign (?:in|up|out|on)|log (?:in|out|on)|"
                      r"open|install|uninstall|reinstall|download|buy|subscribe|choose|pick|select|plug|unplug|unlock|enter|paste|"
                      r"allow|approve|accept|go to|visit|turn (?:on|off)|switch (?:on|off)|restart|archive|quit)\b", re.I)
# The same with no number, kept to an act on a thing ("Paste this"), never a status that opens alike ("Scan finished").
TELLS_HIM = re.compile(r"^\W*(?:just |please )?(?:tap|press|click|swipe|scan|paste|reply|sign in|log in|go to|bring|plug|unplug|drag|merge|"
                       r"restart|open|say|approve)\W+(?:the|this|that|these|it|in|to|on|with|your|yes|no|forward|#\d+|\d+)\b", re.I)
IS_STATUS = re.compile(r"\b(?:is|are|was|were|now|fixed|finished|merged)\b", re.I)
SPOKEN_TO = re.compile(r"\b(?:you|your|yours|yourself)\b|\?", re.I)
STEP_BY = 4  # the lines he sees first
MATCH_CHARS = 400  # each line is judged on its start, so a pasted wall of text costs nothing
ASK_BLOCK = re.compile(r"^[#*\s]*(?:questions|your call|needs you|needs your ok|pr status)\b", re.I)
PRIORITY = re.compile(r"^\W*priority:", re.I)
# One line per pending PR or ticket is an inventory he asked for, not prose.
INVENTORY = re.compile(r"^(?:[-*•]|\d{1,2}[.)])\s+\**\[(?:#\d+|[A-Z]{2,6}-\d+)")
INVENTORY_WORDS = 30
LINK = re.compile(r"\]\([^)\s\]]*\)")
# His own words asking for the long text in the chat itself.
FULL_ASK = re.compile(r"\b(?:paste|print|show|write|give|explain|tell)\b.{0,60}\b(?:in full|in chat|full (?:text|detail|version)|in detail)\b|"
                      r"\bverbose\b|\bfull detail\b", re.I | re.S)
BRIEF = re.compile(r"^(?:read and do the brief\b|worker file operations:|this session is being continued|"
                   r"<artifact-content-authored-by-others/>|post-merge suite |run /sk:|read-only\b|simon \([^)]*typed)", re.I)

CODEX_CONTEXT = re.compile(r"\s*(?:# AGENTS\.md instructions|<(?:environment_context|INSTRUCTIONS|user_instructions|turn_aborted|hook_prompt)\b)")


def names_his_part(lines, brief=True):
    """Whether these lines say, or might say, what he does. Doubt counts as yes: a false stop costs him a message.
    No phrase list holds every way to say it, so a BRIEF reply that speaks to him at all near its top passes."""
    lines = [ln[:MATCH_CHARS] for ln in lines]
    if any(PART.search(ln) for ln in lines[:2]) or any(LABELLED.match(ln) or WAITS_ON_HIM.search(ln) for ln in lines):
        return True
    if any(TELLS_HIM.match(ln) for ln in lines[:2]):
        return True
    if any(re.match(r"\W*step \d+ of \d+\b", ln, re.I) for ln in lines[:STEP_BY]):
        return True
    if brief and any(SPOKEN_TO.search(ln) for ln in lines[:STEP_BY]):
        return True
    first = next((ln for ln in lines[:STEP_BY] if re.match(r"\d{1,2}[.)]\s", ln)), "")
    return bool(HIS_STEP.match(first) and not IS_STATUS.search(first[:60]))


def measure(text, prompt=''):
    """Counts over what he reads: fenced blocks, quotes, tables, link URLs and one-line PR inventory left out."""
    from pr_status import split_glance_table
    try:
        _, text = split_glance_table(text or '')
    except ValueError:
        pass  # Invalid/repeated headers do not earn an exemption.
    lines = [" ".join(LINK.sub("]", ln).split()) for ln in human_lines(limited_text(text, prompt)) if ln and not ln.startswith(">")]
    lines = [ln for ln in lines if re.search(r"\w", ln)]
    if lines and PRIORITY.match(lines[0]):
        lines = lines[1:]
    end = next((i for i, ln in enumerate(lines) if ASK_BLOCK.match(ln)), len(lines))
    prose = [ln for ln in lines[:end] if not (INVENTORY.match(ln) and len(ln.split()) <= INVENTORY_WORDS)]
    ask = [ln for ln in lines[end:] if not (INVENTORY.match(ln) and len(ln.split()) <= INVENTORY_WORDS)]
    items = [ln for ln in prose if BULLET.match(ln)]
    steps = sum(ln[0].isdigit() for ln in items)
    return {"words": sum(len(ln.split()) for ln in prose), "bullets": len(items) - steps, "steps": steps,
            "ask_words": sum(len(ln.split()) for ln in ask),
            "ask_steps": sum(bool(re.match(r"\d", ln)) for ln in ask),
            "part": names_his_part(lines, sum(len(ln.split()) for ln in prose) <= BODY_WORDS * SLACK),
            "yes_no": any(YES_NO.match(ln) for ln in lines[:2]), "first": len(lines[0].split()) if lines else 0}


def problems(text, prompt="", audience='unknown'):
    """{'long': why, 'part': why}: over the cap, and his part missing from the first two lines."""
    if reader(audience=audience) == 'agent':
        return {}
    m, out = measure(text, prompt), {}
    part = measure(text) if human_exception(prompt) else m
    over = []
    if m["words"] > BODY_WORDS * SLACK:
        over.append(f"{m['words']} words (cap {BODY_WORDS})")
    # A sixth short bullet in a small reply is not worth a second message.
    if m["words"] > BODY_WORDS and max(m["bullets"], m["steps"]) > ITEMS:
        over.append(f"{m['bullets']} bullets and {m['steps']} steps (cap {ITEMS} each)")
    room = max(ASK_WORDS, DECISION_WORDS * min(m["ask_steps"], ITEMS))
    if m["ask_words"] > room * SLACK or m["ask_steps"] > ITEMS:
        over.append(f"an ask block of {m['ask_words']} words and {m['ask_steps']} steps (cap {room} and {ITEMS})")
    if over:
        out["long"] = "; ".join(over)
    # His own prompt, answered: "should I buy it?" "Yes, buy it now."; "is it live?" "Live since 10:02."
    answered = (prompt or "").strip() and (m["yes_no"] or m["first"] <= ANSWER_WORDS and QUESTION.search(prompt))
    if not part["part"] and not answered and part["words"] + part["ask_words"] > SHORT:
        out["part"] = "neither of the first two lines says what Simon has to do, or that nothing is needed"
    return out


def is_launch_brief(text):
    """Reuse recorded launch provenance without fleet subprocesses during transcript replay."""
    import human_record
    return bool(BRIEF.match(text)) or human_record.is_brief(text, native=False)


def from_agent(prompt):
    """Another agent's or a job's message with none of his words around it. Doubt is his, so his line is the default.
    A dictation arrives as pasted text like a relay does: only the sender's own opener tells them apart."""
    import typed_messages as tm
    text = (prompt or "").strip()
    inner = PASTE_OPEN.sub("", text)
    if not (AGENT_OPENER.match(inner) or tm.AGENT_NAME_RE.match(inner)):
        return False
    # A wrapped message with words after its closing tag carries something he wrote.
    return not text.startswith("<") or not tm.SYSTEM_BLOCK_RE.sub("", tm.RELAYED_RE.sub("", text)).strip()


def context_for(prompt, payload=None):
    """The line this turn gets. A delegated worker reports to its supervisor, so nothing shortens that report here."""
    # Words alone never establish that a supervisor's brief was typed by a person.
    if reader(payload=payload) == 'agent':
        return ''
    return CONTEXT


def _woke(entry):
    """'his', 'agent', or None for a transcript entry that starts or joins a turn."""
    import typed_messages as tm
    from transcript_index import content_text
    if entry.get("isSidechain"):
        return None
    if entry.get("type") == "attachment":  # a message delivered while the turn was running
        queued = entry.get("attachment") or {}
        if queued.get("type") != "queued_command":
            return None
        if queued.get("commandMode") == "task-notification":
            return "agent"
        origin, content = queued, queued.get("prompt")
    elif entry.get("type") == "user":
        origin, content = entry, (entry.get("message") or {}).get("content")
        if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            return None
    else:
        return None
    text = content_text(content).strip()
    kind = (origin.get("origin") or {}).get("kind") if isinstance(origin.get("origin"), dict) else None
    if not text:
        return None
    if str(entry.get("entrypoint") or "").startswith("sdk"):
        return "agent"
    if kind in ("task-notification", "peer") or from_agent(text) or is_launch_brief(text):
        return "agent"
    if entry.get("isMeta") or entry.get("isCompactSummary") or text.startswith(("Stop hook", "<local-command", "[Request interrupted")):
        return None
    return "his" if tm.typed_origin(origin) else "agent"


def closings(stream):
    """[(iso, kind, words)] for every closing message in one Claude transcript, kind by what woke its turn:
    'answer' (to him), 'asked in full' (he asked for the long text), 'agent or job', 'other' (a check or a restart)."""
    from transcript_index import content_text
    out, woke, ids, launched = [], [], [], False
    for raw in stream:
        if not ('"user' in raw or '"end_turn"' in raw or '"queued_command"' in raw or '"derived-from"' in raw):
            continue
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if e.get("type") == "derived-from":  # another chat started this one, so it wrote the first prompt
            launched = any(s.get("via") == "subprocess" for s in e.get("sessions") or [])
            continue
        message = e.get("message") or {}
        if e.get("type") == "assistant":
            text = content_text(message.get("content")).strip()
            if e.get("isSidechain") or message.get("stop_reason") != "end_turn" or not text:
                continue
            if ids and ids[-1][0] == message.get("id") and not woke:  # one message written as two entries
                ident, previous, audience, prompt = ids[-1]
                ids[-1] = (ident, previous + "\n" + text, audience, prompt)
                out[-1] = out[-1][:2] + (_read_words(ids[-1][1], prompt) if audience != 'agent' else 0,)
                continue
            his = [prompt for kind, prompt in woke if kind == "his"]
            kind = (("asked in full" if any(human_exception(p) for p in his) else "answer") if his else
                    "agent or job" if woke else "other")
            audience = reader(delegated=launched, human=bool(his), first=not out)
            ids.append((message.get("id"), text, audience, his[-1] if his else ''))
            out.append((str(e.get("timestamp", "")), kind, _read_words(text, his[-1] if his else '') if audience != 'agent' else 0))
            woke = []
            continue
        got = _woke(e)
        if got and launched and not out and not woke:
            got = "agent"
        if got:
            prompt = (e.get("attachment") or {}).get("prompt") or message.get("content")
            woke.append((got, content_text(prompt)))
    return out


def _read_words(text, prompt=''):
    m = measure(text, prompt)
    return m["words"] + m["ask_words"]


def per_day(rows):
    """{(local day, kind): (messages, median words, how many over the cap)}."""
    from datetime import datetime
    groups = {}
    for iso, kind, words in rows:
        try:
            day = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().date().isoformat()
        except ValueError:
            continue
        groups.setdefault((day, kind), []).append(words)
    return {key: (len(w), sorted(w)[len(w) // 2], sum(n > BODY_WORDS for n in w)) for key, w in sorted(groups.items())}


def recent_closings(days, now=None, chat="*"):
    """(chats read, their closing messages of the last `days`), Claude chats on this machine."""
    cut = (now or time.time()) - days * 86400
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(cut))
    files = [p for p in (Path.home() / ".claude/projects").glob("*/" + chat + "*.jsonl") if p.stat().st_mtime >= cut]
    rows = []
    for path in files:
        try:
            with open(path, encoding="utf-8", errors="replace") as stream:
                rows += [row for row in closings(stream) if row[0] >= since]
        except OSError:
            continue
    return len(files), rows


def _entry_prompt(entry):
    """(text, his) for a user prompt in a Claude or Codex transcript entry, else None."""
    import typed_messages as tm
    from transcript_index import content_text
    payload = entry.get("payload")
    if isinstance(payload, dict):  # Codex rollout: host context rides in the same user message as separate parts
        if entry.get("type") != "response_item" or payload.get("type") != "message" or payload.get("role") != "user":
            return None
        parts = [str(c.get("text") or "") for c in payload.get("content") or [] if isinstance(c, dict)]
        text = "\n".join(t for t in parts if not CODEX_CONTEXT.match(t)).strip()
        return (text, bool(tm.own_text(text).strip() or tm.TYPED_SKILL_RE.match(text)) and not is_launch_brief(text)) if text else None
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return None
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
        return None
    text = content_text(content).strip()
    if not text or text.startswith("Stop hook feedback"):
        return None
    if str(entry.get("entrypoint") or "").startswith("sdk"):
        return text, False  # a headless run (`claude -p`): a judge or reviewer, its prompt is an agent's
    return text, tm.typed_origin(entry) and bool(tm.own_text(text).strip() or tm.TYPED_SKILL_RE.match(text)) and not is_launch_brief(text)


def nobody_typed(meta):
    """True for a Codex chat an agent runs, by its session_meta: a headless run or another chat's helper."""
    return meta.get("originator") == "codex_exec" or meta.get("source") == "exec" or isinstance(meta.get("source"), dict)


def headless_codex(path):
    """nobody_typed for the chat at PATH. Codex marks no prompt as typed, so a resumed judge's second one read as his."""
    if not os.access(path or "", os.R_OK):
        return False
    with open(path, encoding="utf-8", errors="replace") as f:
        try:
            meta = json.loads(f.readline())
        except ValueError:
            return False
    return isinstance(meta, dict) and meta.get("type") == "session_meta" and nobody_typed(meta.get("payload") or {})


def latest_prompt(path):
    """(text, his, first): the prompt this reply answers, and whether it opened the chat (a worker's brief)."""
    import transcript_index
    found = None
    for raw in transcript_index.reverse_lines(str(path), max_bytes=MAX_BYTES):
        if b'"user' not in raw:  # reverse_lines yields bytes
            continue
        try:
            got = _entry_prompt(json.loads(raw))
        except (ValueError, AttributeError):
            continue
        if got and found:
            return found + (False,)
        found = found or got
    return (found or ("", False)) + (True,)


def unmeasured_time(said, payload, items=None, leads=None, now=None):
    """The hold for a time he is about to be promised for the first item that nobody added up from its steps, else ''. 24 and
    25 Dec 2026: "ready about" went 09:30, 12:30, 10:00, 13:00 for work whose tests take 8 minutes. Only the Orchestrator's chat."""
    if not re.search(r"\d:[0-5]\d", said):
        return ""
    import datetime
    import finish_time
    import pr_status
    now = datetime.datetime.now(datetime.timezone.utc) if now is None else now
    times = pr_status.promised_times(said, now.isoformat())
    if not times:
        return ""
    if items is None:
        import work_queue
        items = work_queue.first_items(now.timestamp())
    first = str(items[0]["pr"]) if items else ""
    due = next((due for number, _, due in times if str(number) == first), None)
    if due is None or finish_time.promised(first, due, now.timestamp()):
        return ""
    if leads is None:
        import kpi
        leads = kpi._leads
    if not leads(payload):
        return ""
    return (f"The time for #{first}, the first item, has no measured sum. Run `python3 ~/.agents/bin/finish_time.py timetable <steps> --pr {first} "
            f"--at {time.strftime('%H:%M', time.localtime(due))}` (steps such as ci+review=20 deploy). If it refuses, promise the time it names, or name "
            "the step that holds it. Then send only the line that changes.")


def verdict(said, payload):
    """(stop, note): his part is missing, so hold the turn for that one line; the reply was too long, so tell the
    agent quietly. Either is '' when it does not apply (fails open: a backstop)."""
    if payload.get("stop_hook_active") or not (said or "").strip():
        return "", ""
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk") or said.lstrip().startswith("{"):
        return "", ""  # a headless judge's or reviewer's structured answer
    path = payload.get("transcript_path") or ""
    try:
        text, his, first = latest_prompt(path) if os.access(path, os.R_OK) else ("", False, True)
        if reader(human=his, first=first, headless=headless_codex(path)) == 'agent':
            return '', ''
    except Exception:
        return '', ''
    try:
        guess = unmeasured_time(said, payload)
        if guess:
            return guess, ""
    except Exception:  # noqa: BLE001 - an unreadable order or log never holds a reply
        pass
    try:
        if not problems(said):
            return "", ""  # the common path reads no transcript
        found = problems(said, text if his else "")
    except Exception:  # noqa: BLE001 - a read error never holds a reply
        return "", ""
    stop = ("Missing: what you need to do. Send that one line only, `Your part: <exact step>` or `Nothing needed from "
            "you.` He has read the rest; repeat none of it." if "part" in found else "")
    note = ("It was too long: " + found["long"] + ". Put your next reply inside the cap and keep every failure, risk, "
            "cost and decision, one line each (rules/communication.md § Answer first)." if "long" in found else "")
    return stop, note


def stop_reason(said, payload):
    """The part of the verdict that holds the turn."""
    return verdict(said, payload)[0]


def finals(path, since):
    """[(iso, reply, prompt)] for replies to prompts Simon typed, from one Claude or Codex transcript."""
    from transcript_index import content_text
    out, prompt, last, opened = [], None, None, 0
    worker = launched = False
    with open(path, encoding="utf-8", errors="replace") as stream:
        for raw in stream:
            if not ('"user' in raw or '"end_turn"' in raw or '"task_complete"' in raw or '"session_meta"' in raw or '"derived-from"' in raw):
                continue
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            p = e.get("payload") if isinstance(e.get("payload"), dict) else {}
            if e.get("type") == "session_meta":
                worker = nobody_typed(p)
                continue
            if e.get("type") == "derived-from":  # Claude Code's own mark: another chat started this one, so it wrote the first prompt
                launched = any(s.get("via") == "subprocess" for s in e.get("sessions") or [])
                continue
            got = _entry_prompt(e)
            if got and launched and not opened:
                got = (got[0], False)  # what he types later in that chat is still his
            if got:
                if last:
                    out.append(last)
                prompt, last, opened = got, None, opened + 1
                continue
            text = ""
            if e.get("type") == "assistant" and not e.get("isSidechain") and (e.get("message") or {}).get("stop_reason") == "end_turn":
                text = content_text(e["message"].get("content")).strip()
            elif p.get("type") == "task_complete":
                text = str(p.get("last_agent_message") or "").strip()
            if text and prompt and prompt[1] and not worker and str(e.get("timestamp", "")) >= since:
                last = last or (e["timestamp"], text, prompt[0])  # the first final: what he was shown
    return out + ([last] if last else [])


def _scan(job):
    host, path, since = job
    try:
        return host, finals(path, since), Path(path).stem
    except OSError:
        return host, [], ""


def replay(days, since=""):
    """Per host: replies to his typed prompts, share over the cap, share without his part first."""
    from multiprocessing import Pool
    cut = time.time() - days * 86400
    since = since or time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(cut))
    home = Path.home()
    jobs = [(host, str(p), since) for host, files in (("claude", (home / ".claude/projects").glob("*/*.jsonl")),
                                                       ("codex", (home / ".codex/sessions").glob("*/*/*/*.jsonl")))
            for p in files if p.stat().st_mtime >= cut]
    rows = {"claude": [], "codex": []}
    with Pool(min(4, os.cpu_count() or 1)) as pool:
        for host, found, chat in pool.imap_unordered(_scan, jobs):
            rows[host] += [(*row, chat) for row in found]
    out = {}
    for host, found in rows.items():
        judged = [problems(reply, prompt) for _, reply, prompt, _ in found]
        words = sorted(measure(reply, prompt)["words"] for _, reply, prompt, _ in found)
        n = len(judged)
        out[host] = {"replies": n, "over_cap": sum("long" in j for j in judged), "no_part": sum("part" in j for j in judged),
                     "median_words": words[n // 2] if n else 0}
    return since, out, rows


def main(argv):
    if len(argv) == 2 and argv[0] == "check":
        text = sys.stdin.read() if argv[1] == "-" else Path(argv[1]).read_text(encoding="utf-8")
        found = problems(text)
        print("\n".join(f"{k}: {v}" for k, v in found.items()) or "ok")
        return 1 if found else 0
    if argv and argv[0] == "kinds":  # words per day by what woke the turn; a delegated worker's chats count too
        opts = dict(zip(argv[1::2], argv[2::2]))
        chats, rows = recent_closings(float(opts.get("--days", 2)), chat=opts.get("--chat", "*"))
        for (day, kind), (n, median, over) in per_day(rows).items():
            print(f"{day} {kind}: {n} messages, median {median} words, {over} over {BODY_WORDS} ({100 * over / n:.0f}%)")
        print(f"{chats} chats. Target for answers: median at most 60 words, at most 10% over {BODY_WORDS}.")
        return 0
    if argv and argv[0] == "replay":
        opts = dict(zip(argv[1::2], argv[2::2]))
        since, out, _ = replay(float(opts.get("--days", 7)), opts.get("--since", ""))
        for host, r in out.items():
            n = r["replies"] or 1
            print(f"{host}: {r['replies']} replies since {since}, over cap {r['over_cap']} ({100 * r['over_cap'] / n:.0f}%), "
                  f"his part missing {r['no_part']} ({100 * r['no_part'] / n:.0f}%), median {r['median_words']} words")
        return 0
    print(__doc__.split("CLI:")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
