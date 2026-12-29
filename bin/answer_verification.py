#!/usr/bin/env python3
# mainstream: {"capability":"verify-before-answer","option":"anthropics/claude-code","selected":"anthropics/claude-code","adoption":{"kind":"stars","value":159601,"source":"https://github.com/anthropics/claude-code"},"maintenance":{"at":"2026-12-17","source":"https://github.com/anthropics/claude-code/releases","event":"Claude Code v2.1.352 released 2026-12-17"},"decision":{"kind":"extend"}}
"""Verify before answering: a reply's NEW recommendation, verdict or step for Simon rests on a read.

references/research.md § Verify before answering owns the rule. Replay retains all three checks; Stop saves only A and B as silent notes for the next independently started person-facing turn, never feedback or a wake. It checks only lines
that are new against the previous reply, so a repeated pending ask never re-blocks. Three mechanical checks:

  A. A new recommendation, Yay/Nay verdict or `Your part:` / `Action needed:` step, and this turn ran no read at all
     (a worker's report pasted in is a second-hand summary, not a read).
  B. A new step asking Simon to act in a named vendor (sign in, open its page, check a setting yourself)
     with no read of that vendor's own docs or a connector resolve in the window: the step may be unneeded.
  C. A new recommendation to adopt a repo or package with no refutation read of it in the window (a search
     for its issues, limits or alternatives, or its GitHub issues) or no best-approach verification run.

A line starting `guess:` is exempt (rules/communication.md). Stop retries (stop_hook_active) and delegated
workers pass; the parent verifies a worker's report before relaying it.
WHY: one session's four first answers were corrected after delivery: a relayed worker inference stated as
fact with a "lock in" recommendation (zero reads that turn), a "check the setting yourself" step the vendor's
docs made unnecessary, and a package adoption recommended before its refutation search.

CLI: `answer_verification.py replay <transcript> <line>` prints the verdict for the main-chain reply at that
1-based transcript line, judged only against the entries before it (the acceptance replay).
"""
import json
import os
import re
import sys
from pathlib import Path

WINDOW_S = 6 * 3600          # how far back an owner-docs or refutation read still counts
MAX_BYTES = 32 * 1024 * 1024  # the existing bounded transcript reader budget

DECISION = re.compile(r"\(recommended\)|^\W*(?:Yay|Nay):|^\W*(?:Action needed|Your part[^:\n]{0,30}):(?!\W*(?:none|nothing|no\b|(?:just )?(?:leave|keep|wait|stay)\b))", re.I | re.M)
# "Your part: leave the phone plugged in" keeps things as they are: no new step to verify.
HUMAN = re.compile(r"\byourself\b|\b(?:sign|log)[ -]?(?:in|on)\b|\breconnect\b|"
                   r"\bopen\b.{0,60}\b(?:dashboard|settings|page|console|portal)\b|"
                   r"\bcheck\b.{0,80}\b(?:page|settings?|toggle|dashboard|console)\b", re.I)
# A line that asks Simon to do it, as opposed to a line that reports a step was dropped or done.
ASKS = re.compile(r"^\W*(?:Action needed|Your part[^:\n]{0,30}):|^\W*\d+[.)]\s|\byou(?:'ll)? (?:need|must|should|have) to\b|\bneeds? you to\b|"
                  r"\byourself\b|^\W*(?:open|sign|log|check|go to|visit|reconnect)\b", re.I)
NEGATED = re.compile(r"\b(?:no|not|never|don'?t|without)\b.{0,20}\b(?:sign|log|open|check)", re.I)
ADOPT = re.compile(r"\b(?:build (?:on|off)|switch(?:ing)? to|adopt|move\b.{0,40}\bonto|replace\b.{0,40}\bwith|go with|use)\b", re.I)
GITHUB = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)", re.I)
REFUTE = re.compile(r"\b(?:known issues|problems?|limitations?|downsides?|drawbacks?|criticism|complaints?|bugs?|vs\.?|versus|"
                    r"alternatives?|why not|broken|risks?|cons|fails?|failures?)\b", re.I)
VERIFY_SKILL = "meta-verify-best-most-popular-approaches-online"
# Bash programs that act or message but read nothing a claim could rest on.
NON_READ = re.compile(r"^(?:timeout\s+\d+\s+)?(?:hc\s+(?:send|kill|run|spawn|focus|rename)|sleep|echo|printf|true|"
                      r"cat\s*>|tee\b|mkdir|touch|python3\s+\S*(?:skill_event|obligations|workflow-dashboard|"
                      r"scheduled_tasks|decision_ledger|work_queue|worker_launch|config_branches)\.py|\S*intent-ledger\.sh)")
VENDORS = {"github", "slack", "stripe", "supabase", "linear", "hostinger", "firebase", "revenuecat", "apple",
           "app store connect", "google play", "google cloud", "gcloud", "aws", "vercel", "cloudflare", "twilio",
           "sendgrid", "posthog", "sentry", "mixpanel", "amplitude", "hubspot", "intercom", "shopify", "paypal",
           "notion", "figma", "openai", "anthropic", "gmail", "tailscale", "docker", "netlify", "heroku"}


# "Your part: still Q3 to Q7", "same as before: ...", "two merges still need a yes or no": words that point back.
POINTS_BACK = re.compile(r"^\W*(?:action needed|your part)\b.*?\b(?:still|unchanged|(?:the )?same as|as before|above|earlier|again|remains?|left|open (?:questions?|asks?|items?))\b|"
                         r"\bQ\d+(?:\s*(?:to|-|–|,|and)\s*Q?\d+)+", re.I)
HIS = 0.5  # the same for his own words, which name the act loosely ("i can just send ...")
STEP = re.compile(r"^\W*(?:Action needed|Your part)\b", re.I)
HE_DOES = re.compile(r"\b(?:i(?:['’]?ll| will)(?! not)|i(?:['’]?m| am) going to|i can(?!['’]?t|not| not)|let me(?! know))\b", re.I)
FILLER = frozenset("the a an to and or of for in on at is are be it its this that these those your you part action needed "
                   "then now with from as before same still when once after reply say yes no need needs my i me so".split())
# A pointer back may hold these and words of earlier asks, nothing else: anything more is a new act.
POINTER = re.compile(r"q\d+|\d|one|two|three|four|five|six|both|all|merges?|questions?|answers?|asks?|decisions?|items?|calls?|approvals?|"
                     r"open|wait(?:s|ing)?|left|quick|unchanged|above|earlier|works?|same|here|pending|just|only|see|since|today|remains?|morning")
SAME = 0.6  # share of a line's content words an earlier ask must hold to be the same step
LINK_URL = re.compile(r"\]\([^)\s\]]*\)|https?://\S+")
ITEM_URL = re.compile(r"https?://github\.com/[^)\s\]]+/(?:pull|issues|commit|blob|actions)/[^)\s\]]*")  # names an item, not a site to act on
AGENT_ACT = re.compile(r"^\W*(?:\d+[.)]\s*)?\W*I(?:['’](?:ll|m)| will| am)\b")


def _squash(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


def route_known(vendor, commands, cwd="", now=None):
    """Whether any agent looked for a route to VENDOR in the window: this session resolved it, or a worker recorded an
    outcome in the registry's shared health file (connector_registry.py record)."""
    want = _squash(vendor)
    if any(_squash(cap.split(".")[0]) == want for cap in re.findall(r"connector_registry\.py resolve ([\w.-]+)", commands)):
        return True
    try:
        import time
        import connector_registry as registry
        boundary = registry.session_boundary(registry.origin(cwd or os.getcwd()), registry.read_identity(), cwd or os.getcwd())
        for kind, root in registry.configured_roots():
            if not registry.in_session({"boundary": kind}, boundary):
                continue
            health = json.loads((root / registry.HEALTH).read_text())
            for route, seen in health.items():
                if _squash(route.split("/")[0]) == want and any(
                        (now or time.time()) - (_ts({"timestamp": (seen.get(k) or {}).get("at", "")}) or 0) < WINDOW_S
                        for k in ("lastSuccess", "lastFailure")):
                    return True
    except Exception:  # noqa: BLE001 - no registry means no evidence, never a failed Stop
        pass
    return False


def _vendors():
    names = set(VENDORS)
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from connector_fallback import SERVICE_NAMES
        names |= set(SERVICE_NAMES)
    except Exception:  # the catalog is optional context, never a reason to fail Stop
        pass
    return names


def _ts(entry):
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(entry.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _content(entry):
    return (entry.get("message") or {}).get("content")


def _is_input(entry):
    """A typed prompt or a pasted report: the start of a turn (tool results and meta entries are not)."""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return False
    origin = entry.get("origin")
    if origin and not (isinstance(origin, dict) and origin.get("kind") == "human"):
        return False
    content = _content(entry)
    return isinstance(content, str) or (isinstance(content, list) and not any(
        isinstance(c, dict) and c.get("type") == "tool_result" for c in content))


def _text(entry):
    content = _content(entry)
    if isinstance(content, str):
        return content
    return "\n".join(c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text")


def _tools(entry):
    content = _content(entry)
    return [c for c in content or [] if isinstance(c, dict) and c.get("type") == "tool_use"] if isinstance(content, list) else []


def is_read(tool):
    name, args = str(tool.get("name", "")), tool.get("input") or {}
    if name in ("Read", "Grep", "Glob", "WebFetch", "WebSearch", "NotebookRead") or name.startswith("mcp__"):
        return not re.search(r"(?:send|post|create|update|delete|reply|draft)", name.split("__")[-1], re.I)
    if name in ("Bash", "exec_command"):
        cmd = str(args.get("command") or args.get("cmd") or "").strip()
        segments = [s.strip() for s in re.split(r"&&|\|\||;|\n", cmd) if s.strip()]
        return any(not NON_READ.match(s) for s in segments)
    return False


def _tool_text(tool):
    args = tool.get("input") or {}
    keys = ("command", "cmd", "url", "query", "prompt", "skill", "pattern")
    return " ".join(str(args.get(k, "")) for k in keys) + " " + str(tool.get("name", ""))


def context(entries):
    """(reads this turn, tools in the window, previous reply text) from parsed entries, oldest first."""
    turn_reads, window, previous, in_turn, newest = 0, [], "", True, None
    for e in reversed(entries):
        if e.get("isSidechain"):
            continue
        stamp = _ts(e)
        newest = newest or stamp
        if newest and stamp and newest - stamp > WINDOW_S:
            break
        if in_turn and _is_input(e):
            in_turn = False
            continue
        if e.get("type") != "assistant":
            continue
        tools = _tools(e)
        window += tools
        if in_turn:
            turn_reads += sum(is_read(t) for t in tools)
        elif not previous and _text(e).strip():
            previous = _text(e)
    return turn_reads, window, previous


def _norm(line):
    return re.sub(r"[^a-z0-9]+", " ", line.lower()).strip()


def _prose(text):
    """Lines outside fenced code blocks: a brief or command shown to Simon is not a claim to him."""
    out, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced:
            out.append(line)
    return out


def new_lines(reply, previous):
    seen = {_norm(x) for x in previous.splitlines()}
    return [x for x in _prose(reply) if x.strip() and _norm(x) not in seen
            and not re.match(r"^\W*guess:", x, re.I)]


def _words(text):
    return {w for w in re.findall(r"#?\w+", LINK_URL.sub("]", text).lower()) if w not in FILLER and (len(w) > 1 or w.isdigit())}


def earlier(entries):
    """(asks, his): the ask lines of each reply before this turn, and what Simon said he does himself."""
    asks, his, before = [], [], False
    for e in reversed(entries):
        if e.get("isSidechain"):
            continue
        if _is_input(e):
            before = True
            text = _text(e)
            if len(his) < 3 and not text.lstrip().startswith("<") and HE_DOES.search(text):
                his.append(_words(text))
        elif before and e.get("type") == "assistant":
            pool = {w for ln in _prose(_text(e)) if (DECISION.search(ln) or ASKS.search(ln)) and not AGENT_ACT.search(ln) for w in _words(ln)}
            if pool:
                asks.append(pool)
    return asks, his


def repeated(line, asks, his):
    """Whether LINE puts nothing new to him: an earlier reply asked it, or he said he does it himself. Its first
    sentence is the act; a later one counts when it adds an act ("Then ..."). Each joined act is judged alone."""
    sentences = re.split(r"(?<=[\w`*)])[.;!]\s+", line)
    if STEP.search(line):
        act = _words(sentences[0])
        if act and any(len(act & said) >= HIS * len(act) for said in his):
            return True
    if not asks:
        return False
    every = set().union(*asks)
    if not {w for w in _words(line) if re.fullmatch(r"#\d+|\d{3,}", w)} <= every:
        return False  # another PR or ticket is another step
    acts = [sentences[0]] + [x for x in sentences[1:] if re.match(r"\W*(?:also|then|and|next|plus)\b", x, re.I)]
    for act in (part for x in acts for part in re.split(r",?\s+(?:and|then)\s+", x)):
        order = [w for w in re.findall(r"#?\w+", LINK_URL.sub("]", act).lower()) if w in _words(act)]
        if not order:
            continue
        want = set(order)
        same = order[0] in every and any(len(want & pool) >= SAME * len(want) for pool in asks)
        if not same and not all(POINTER.fullmatch(w) for w in want - every):
            return False
    return bool(_words(line)) or bool(POINTS_BACK.search(line))


def findings(reply, entries, cwd=""):
    """Find unverified new lines against earlier entries. Existing steps, vendor reads and route receipts remain exempt.
    The caller selects manual replay or the two silent next-turn notes; this finder never continues a turn."""
    turn_reads, window, previous = context(entries)
    asks, his = earlier(entries)
    lines = [x for x in new_lines(reply, previous) if not repeated(x, asks, his)]
    out, known = [], {}  # one route lookup per vendor
    decisions = [x for x in lines if DECISION.search(x)]
    human = [x for x in lines if HUMAN.search(x) and ASKS.search(x) and not NEGATED.search(x)]
    if (decisions or human) and not turn_reads:
        first = (decisions or human)[0].strip()[:160]
        out.append("Verify before answering: this reply makes a new call or step for Simon (" + first + ") but this "
                   "turn ran no read. Re-read the claim it rests on at its primary source (code, prod data, connector, "
                   "owner docs) and check a decision-driving claim a second way; a worker's report is second-hand. "
                   "Or mark the line `guess:` (references/research.md § Verify before answering).")
    text_window = " ".join(_tool_text(t) for t in window).lower()
    for line in human:
        low = ITEM_URL.sub("", line).lower()
        for vendor in sorted(v for v in _vendors() if re.search(r"(?<![\w-])" + re.escape(v) + r"(?![\w-])", low)):
            docs = [t for t in window if t.get("name") in ("WebFetch", "WebSearch") and vendor in _tool_text(t).lower()]
            if vendor not in known:
                known[vendor] = bool(docs) or route_known(vendor, text_window, cwd)
            if not known[vendor]:
                out.append(f"Verify before answering: the step asks Simon to act in {vendor} ({line.strip()[:120]}) with no "
                           f"read of {vendor}'s own docs and no connector resolve in the last 6 h. Read its docs for whether "
                           "the step is needed at all and for an API route, then ask only what no agent route can do.")
                break
    verified = VERIFY_SKILL in text_window
    for line in decisions:
        if not ADOPT.search(line):
            continue
        for owner, repo in sorted({(o, r.rstrip(".)")) for o, r in GITHUB.findall(line)}):
            name = repo.lower()
            refuted = any(name in _tool_text(t).lower() and (REFUTE.search(_tool_text(t)) or "/issues" in _tool_text(t))
                          for t in window)
            if not (refuted and verified):
                missing = [m for m, ok in (("a refutation read (its issues, limits or alternatives)", refuted),
                                           ("/sk:" + VERIFY_SKILL, verified)) if not ok]
                out.append(f"Verify before answering: the reply recommends adopting {owner}/{repo} without "
                           + " and ".join(missing) + " in the last 6 h. Run them, plus the reuse-first gate, before the pick.")
    return list(dict.fromkeys(out))


def _entries_tail(path):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import transcript_index
    rows, newest = [], None
    for raw in transcript_index.reverse_lines(str(path), max_bytes=MAX_BYTES):
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        rows.append(e)
        stamp = _ts(e)
        newest = newest or stamp
        if newest and stamp and newest - stamp > WINDOW_S:
            break
    return rows[::-1]


def verdict(said, payload):
    """The manual replay finding for a finished reply, or '' (fails open on any read error)."""
    if payload.get("stop_hook_active") or os.environ.get("AGENT_DELEGATED_WORKER") == "1" or not said:
        return ""
    path = payload.get("transcript_path")
    if not path or not os.access(path, os.R_OK):  # reverse_lines yields nothing for a missing file
        return ""
    try:
        entries = _entries_tail(path)
        # Judge the final reply against what came before it: drop its own trailing text-only entries.
        while entries and entries[-1].get("type") == "assistant" and not _tools(entries[-1]):
            entries.pop()
        return " ".join(findings(said, entries, str(payload.get("cwd") or "")))
    except Exception:  # noqa: BLE001 - Stop never fails on a backstop read error
        return ""


NOTE_END = 'Read it up before you rely on it. Write to him about it only if it was wrong, inside a reply you owe him anyway.'


def _notes_allowed(payload):
    from agent_door import reader
    import typed_messages
    if (os.environ.get('AGENT_DELEGATED_WORKER') == '1' or os.environ.get('AGENT_ROLE') == 'judge'
            or typed_messages.headless()):
        return False
    path = payload.get('transcript_path')
    if path:
        with open(path, 'rb') as source:
            try:
                first = json.loads(source.readline(4 * 1024 * 1024))
            except (ValueError, UnicodeError):
                first = {}
        if isinstance(first, dict) and first.get('type') == 'session_meta':
            return False
    return reader(payload=payload) == 'person'


def _note_error(phase, error):
    try:
        import orchestrator_log
        orchestrator_log.signal('answer-note-error', phase=phase, error=type(error).__name__)
    except Exception:
        pass


def capture_notes(said, payload):
    """Store only the two retained findings silently; never print, hold or wake a turn. Notes read Claude transcripts only."""
    try:
        if not _notes_allowed(payload) or payload.get('stop_hook_active') or not said:
            return
        path = payload.get('transcript_path')
        if not path or not os.access(path, os.R_OK):
            raise OSError('transcript unavailable')
        entries = _entries_tail(path)
        import hashlib
        import time
        turn = hashlib.sha256(json.dumps([said, [(e.get('uuid'), e.get('timestamp')) for e in entries if _is_input(e)][-1:]]).encode()).hexdigest()
        while entries and entries[-1].get('type') == 'assistant' and not _tools(entries[-1]):
            entries.pop()
        found = findings(said, entries, str(payload.get('cwd') or ''))
        rows = {}
        for finding in found:
            if finding.startswith('Verify before answering: this reply makes a new call or step for Simon ('):
                kind, vendor = 'read', ''
                step = finding.partition('(')[2].rsplit(') but this turn ran no read.', 1)[0]
            elif finding.startswith('Verify before answering: the step asks Simon to act in '):
                kind = 'vendor-docs'
                vendor = finding.split('act in ', 1)[1].partition(' (')[0]
                step = finding.partition('(')[2].rsplit(') with no read of ', 1)[0]
            else:
                continue
            import config_events
            whole = next((line.strip() for line in _prose(said) if line.strip().startswith(step)), step)
            rows.setdefault(kind, dict(kind=kind, vendor=vendor, step=config_events.scrub(' '.join(whole.split()), limit=160)))
        if not rows:
            return
        if 'read' in rows and 'vendor-docs' in rows and rows['read']['step'] == rows['vendor-docs']['step']:
            rows['read']['vendor'] = rows['vendor-docs']['vendor']
        from prompt_hook import _directory, _locked
        folder = _directory('answer-notes', payload)
        fd = _locked(folder/'notes.lock')
        if fd is None:
            raise OSError('note store busy')
        try:
            store = folder/'notes.json'
            previous = json.loads(store.read_text()) if store.exists() else {}
            if previous.get('turn') == turn:
                return
            import atomic_file
            atomic_file.write_text(store, json.dumps(dict(turn=turn, at=time.time(), offset=Path(path).stat().st_size,
                                                         rows=list(rows.values())))+'\n', mode=0o600)
        finally:
            os.close(fd)
    except Exception as error:
        _note_error('capture', error)


def take_notes(payload):
    """Spend a note with the next independently started turn, once; never start one. Notes read Claude transcripts only."""
    try:
        if payload.get('hook_event_name') != 'UserPromptSubmit' or not _notes_allowed(payload):
            return ''
        from prompt_hook import _directory, _locked
        folder = _directory('answer-notes', payload, create=False)
        store = folder/'notes.json'
        if not store.is_file():
            return ''
        fd = _locked(folder/'notes.lock')
        if fd is None:
            raise OSError('note store busy')
        try:
            state = json.loads(store.read_text())
            rows = state.get('rows') or []
            if not rows:
                return ''
            import time
            import atomic_file
            import orchestrator_log
            now = time.time()
            reads = []
            if 0 <= now - state['at'] <= 86400:
                with open(payload['transcript_path'], 'rb') as source:
                    source.seek(state['offset'])
                    raw = source.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise OSError('new transcript window exceeds the existing reader budget')
                for line in raw.splitlines():
                    entry = json.loads(line)
                    if not entry.get('isSidechain'):
                        reads += [t for t in _tools(entry) if is_read(t)]
            lines, events = [], []
            for row in rows:
                kind, vendor = row['kind'], row['vendor']
                stale = not 0 <= now - state['at'] <= 86400
                if kind == 'vendor-docs':
                    read_up = any(t.get('name') in ('WebFetch', 'WebSearch') and vendor in _tool_text(t).lower() for t in reads)
                    read_up = read_up or bool(reads) and route_known(vendor, ' '.join(_tool_text(t) for t in reads), str(payload.get('cwd') or ''), now)
                else:
                    words = _words(row['step'])
                    read_up = any(len(words & _words(_tool_text(t)+' '+str((t.get('input') or {}).get('file_path') or ''))) >= max(1, SAME*len(words))
                                  or vendor and vendor in _tool_text(t).lower() for t in reads)
                action = 'expired' if stale else 'read-up' if read_up else 'delivered'
                events.append(dict(action=action, note_kind=kind, lines=int(action == 'delivered'),
                                   session=str(payload.get('session_id') or ''), turn=state['turn']))
                if action == 'delivered':
                    missing = 'no read stood behind it' if kind == 'read' else "no read of the vendor's own docs stood behind it"
                    lines.append('Previous reply: '+row['step']+'; '+missing+'. '+NOTE_END)
            atomic_file.write_text(store, json.dumps(dict(state, rows=[]))+'\n', mode=0o600)
            for event in events:
                try:
                    orchestrator_log.signal('answer-note', **event)
                except Exception:
                    pass  # a lost delivery count never loses the note text already taken for this input
            return '\n'.join(lines)
        finally:
            os.close(fd)
    except Exception as error:
        _note_error('take', error)
        return ''


def replay(path, line_no):
    entries, reply = [], ""
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, raw in enumerate(f, 1):
            if n < line_no - 20000:
                continue
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if n == line_no:
                reply = _text(e)
                break
            entries.append(e)
    return findings(reply, entries)


def main(argv):
    if len(argv) == 3 and argv[0] == "replay":
        found = replay(argv[1], int(argv[2]))
        print("CAUGHT" if found else "PASS")
        for p in found:
            print("-", p)
        return 0
    print("usage: answer_verification.py replay <transcript> <line>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
