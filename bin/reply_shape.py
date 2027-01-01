#!/usr/bin/env python3
"""Every reply the owner reads: the answer first, then his part, as short as lets him act.

rules/communication.md § Answer first owns the rule. Two layers carry it: output-styles/tldr.md, sent with every request, and
CONTEXT or AGENT_CONTEXT below, added by bin/prompt_hook.py on Claude and Codex, by who woke the turn: CONTEXT to every message of
his, AGENT_CONTEXT once per context window. No program judges a reply.
This file also reads who woke a turn and which reply answered him (agent_door.py, kpi.py, noticed.py).

CLI: `reply_shape.py kinds [--days N] [--chat ID]` prints the median words per day, by what woke the turn (Claude chats).
"""
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbound_message import human_lines
from agent_door import reader, human_exception, limited_text

MAX_BYTES = 32 * 1024 * 1024

# One line per turn, the one thing to do first. output-styles/tldr.md, sent with every request, owns the rest of the shape.
PICK = ("Before a new pick or step, read its source this turn; before a sign-in or dashboard, resolve its "
        "route. A question names your pick, a visible change its picture. On tests, prices, offers: LTV:CAC and "
        "revenue per user, or why not (KPIS.md 7). Check PR handbacks with outbound_message.py check-action "
        "before sending (screenshot-review.md).")
CONTEXT = ("REPLY SHAPE (person or unknown reader only): answer first, as short as lets him act. Line 1 answers him, naming each "
           "order if several; then his part. Keep each workaround, failure, risk, cost, decision, one line each. "
           "Tables, typed-skill lists, requested full text, plans, paste-ready prompts and decision options stay whole. " + PICK)
# The turn an agent's or a job's message woke. His own line there asked for a report on every wake: on 30 Dec one chat closed 166
# such turns, about 18,800 words, while he slept. The reader is still him, so every check on the text stays.
# It can land in the middle of his own turn, so it speaks of this message and leaves what he is owed standing.
AGENT_CONTEXT = ("REPLY SHAPE (this message is not his; person or unknown reader only): his unanswered one still gets its answer. Else "
                 "he is not waiting, so send him nothing, or one line naming the new fact. What he needs when he is back goes in the "
                 "plan, and the answer to his next message carries it once. A new failure, block, risk or cost, a step only he can "
                 "take and a promised time that moved get one line each now; a cause, a count or a verdict whose check still runs is "
                 "named as open. A result he still waits for, and full text he asked for, stay whole. " + PICK)
AGENT_HEAD = "REPLY SHAPE (this message is not his"
# His order as an agent hands it on (ask_binding.forward_text's head): still his typed words, so it keeps his line. A report that
# only says "Simon typed ..." is the agent's.
HIS_ORDER = re.compile(r"\[from decision ledger\] Simon(?:'s word| ordered| holds)"
                       r"|(?:^|[>\]])[ \t]*FORWARD from [^\n(]{1,80}\(Simon typed\b", re.M)
# Programs whose notes run over several lines: under these heads no line is his.
PROGRAM_NOTE = re.compile(r"\[from (?:lost-report|role-mail|obligation safety net|supervisor queue audit|the plan check)\]")
ROLE_OPENER = re.compile(r"\A\W*(?:orchestrator|reviewer)\s*[,:](?![^\n]*\bfrom\b[^\n]*\bt\d)", re.I)
AGENT_OPENER = re.compile(r"\A\s*(?:<(?:hc|task-notification|agent-message|cross-session-message)\b|\[from [^\]\n]{1,40}\]|"
                          r"another claude session sent a message\b|this came from another claude session\b)", re.I)
PASTE_OPEN = re.compile(r"\A\s*<pasted_content\b[^>]*>\s*", re.I)

LINK = re.compile(r"\]\([^)\s\]]*\)")
BRIEF = re.compile(r"^(?:read and do the brief\b|worker file operations:|this session is being continued|"
                   r"<artifact-content-authored-by-others/>|post-merge suite |run /sk:|read-only\b|simon \([^)]*typed)", re.I)

CODEX_CONTEXT = re.compile(r"\s*(?:# AGENTS\.md instructions|<(?:environment_context|INSTRUCTIONS|user_instructions|turn_aborted|hook_prompt)\b)")


def words(text, prompt=''):
    """How many words he reads: fenced blocks, quotes, tables and link addresses left out."""
    from pr_status import split_glance_table
    try:
        _, text = split_glance_table(text or '')
    except ValueError:
        pass  # Invalid/repeated headers do not earn an exemption.
    lines = [LINK.sub("]", ln) for ln in human_lines(limited_text(text, prompt)) if ln and not ln.startswith(">")]
    return sum(len(ln.split()) for ln in lines if re.search(r"\w", ln))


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
    if text.startswith("<"):
        return not tm.SYSTEM_BLOCK_RE.sub("", tm.RELAYED_RE.sub("", text)).strip()
    if PROGRAM_NOTE.match(text):
        return True
    # Without a wrapper nothing shows where the sender stops: lines under a "[from …]" head may be his, and so may one line
    # that only opens with a role's name ("Orchestrator: what's waiting on me?").
    one_line = "\n" not in text
    return not (text.startswith("[from ") and not one_line or ROLE_OPENER.match(text) and one_line)


def in_window(path):
    """Whether this context window already holds AGENT_CONTEXT, read from the chat's own record: a hook's text after the last
    compaction. 31 Dec 2026: the same text at each agent's message was 38 % of all hint text, and each copy stays in the window."""
    from transcript_index import reverse_lines
    head = AGENT_HEAD.encode()
    for raw in reverse_lines(path, max_bytes=MAX_BYTES):
        if head not in raw and b'compact' not in raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if row.get('type') == 'compacted' or row.get('subtype') == 'compact_boundary':  # Codex, Claude
            return False
        held, said = row.get('attachment') or {}, row.get('payload') or {}
        # Only a hook's own text counts: a chat that read this file holds the words too.
        text = held.get('content') if held.get('type') == 'hook_additional_context' else \
            said.get('content') if said.get('role') == 'developer' else None
        if AGENT_HEAD in str(text):
            return True
    return False


def context_for(prompt, payload=None):
    """The line this turn gets. A delegated worker reports to its supervisor, so nothing shortens that report here."""
    # Words alone never establish that a supervisor's brief was typed by a person.
    if reader(payload=payload) == 'agent':
        return ''
    if not from_agent(prompt) or HIS_ORDER.search(prompt):
        return CONTEXT
    path = (payload or {}).get('transcript_path')
    return '' if path and in_window(path) else AGENT_CONTEXT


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


def closings(stream, idents=None):
    """[(iso, kind, words, taken back)] for every closing message in one Claude transcript, kind by what woke its turn:
    'answer' (to him), 'asked in full' (he asked for the long text), 'agent or job', 'other' (a check or a restart);
    taken back: it corrects an earlier answer (kpi.py SELF_CORRECTION).
    idents: a list to fill with each one's message id, which a forked chat copies along."""
    from kpi import SELF_CORRECTION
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
                out[-1] = out[-1][:2] + (words(ids[-1][1], prompt) if audience != 'agent' else 0,
                                         bool(SELF_CORRECTION.search(ids[-1][1])))
                continue
            his = [prompt for kind, prompt in woke if kind == "his"]
            kind = (("asked in full" if any(human_exception(p) for p in his) else "answer") if his else
                    "agent or job" if woke else "other")
            audience = reader(delegated=launched, human=bool(his), first=not out)
            ids.append((message.get("id"), text, audience, his[-1] if his else ''))
            out.append((str(e.get("timestamp", "")), kind, words(text, his[-1] if his else '') if audience != 'agent' else 0,
                        bool(SELF_CORRECTION.search(text))))
            woke = []
            continue
        got = _woke(e)
        if got and launched and not out and not woke:
            got = "agent"
        if got:
            prompt = (e.get("attachment") or {}).get("prompt") or message.get("content")
            woke.append((got, content_text(prompt)))
    if idents is not None:
        idents.extend(ident for ident, *_ in ids)
    return out


def per_day(rows):
    """{(local day, kind): (messages, median words, how many take an earlier answer back)}."""
    from datetime import datetime
    groups = {}
    for iso, kind, count, back in rows:
        try:
            day = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().date().isoformat()
        except ValueError:
            continue
        groups.setdefault((day, kind), []).append((count, back))
    return {key: (len(w), sorted(w)[len(w) // 2][0], sum(back for _, back in w)) for key, w in sorted(groups.items())}


def recent_closings(days, now=None, chat="", his_chats=False):
    """(chats read, their closing messages of the last `days`), Claude chats on this machine, each message once.
    his_chats: only of chats that ever answered him, so a worker's chat nobody opens adds nothing."""
    cut = (now or time.time()) - days * 86400
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(cut))
    files = [p for p in (Path.home() / ".claude/projects").glob("*/" + chat + "*.jsonl") if p.stat().st_mtime >= cut]
    rows, seen = [], set()
    for path in files:
        idents = []
        try:
            with open(path, encoding="utf-8", errors="replace") as stream:
                found = closings(stream, idents)
        except OSError:
            continue
        if his_chats and not any(row[1] in ("answer", "asked in full") for row in found):
            continue
        for ident, row in zip(idents, found):
            if row[0] >= since and not (ident and ident in seen):
                seen.add(ident)
                rows.append(row)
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
    """{host: [(iso, reply, prompt, chat)]}: the replies to prompts he typed."""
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
    return rows


def main(argv):
    if not argv or argv[0] != "kinds":
        print(__doc__.split("CLI:")[1], file=sys.stderr)
        return 2
    opts = dict(zip(argv[1::2], argv[2::2]))  # a delegated worker's chats count too
    chats, rows = recent_closings(float(opts.get("--days", 2)), chat=opts.get("--chat", ""))
    for (day, kind), (n, median, back) in per_day(rows).items():
        print(f"{day} {kind}: {n} messages, median {median} words, {back} take an earlier answer back")
    print(f"{chats} chats")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
