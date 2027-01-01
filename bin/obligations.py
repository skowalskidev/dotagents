#!/usr/bin/env python3
"""Asks that wait on an event, or on a named owner, resurface by themselves (no second ask store).

An ask clause lives in the intent ledger's newest reconcile note as one verdict line. A line still
`-> open:` names who carries it and, when it waits on an event, what fires it:

  - start the Reviewer once its skill lands -> open: start it | owner: t1 | when: landed:meta-reviewer

Events are written by what causes them, into one untracked log (state/obligation-events.jsonl):
  obligations.py event landed  --text "<branch> <sha> <changed paths>"   (bin/config-land-check.py, after a landing)
  obligations.py event ready   --text "<item>"                           (the Orchestrator, on a worker's READY)
  obligations.py event merged  --text "#<N> <title>"                     (whoever merged the PR)
  obligations.py event merged|deployed --pr <N> [--sha <sha>]           (the same, by number; --root is accepted)

  obligations.py due <ledger>   every open line of the newest reconcile whose trigger fired, or that names no
                                owner; exit 1 when any. hooks/intent-ledger.sh shows them on every prompt and
                                blocks hand-back on them (Simon, 2026-12-03: "fix the conflict to do that
                                automatically so that I don't have to ask you all the time about things I've
                                asked for in the past, which you forgot to do").

A trigger `when: <kind>:<token>` fires on an event of that kind whose text contains the token (case-insensitive).
An owned (delegated) clause is due once open longer than `within: <N>h` (default DEFAULT_WITHIN_H), its age
counted from the first reconcile that listed it. A delegated clause closes only on its owner's evidence: a
`-> done` line naming an owner must carry a sha, a #PR, or a link, else it stays due.

  obligations.py stats <ledger>...   the Ask coverage SLIs for delegated clauses (KPIS.md): unowned, fired and
                                     unactioned, open age p90 in hours, done in the last 24 h

  obligations.py open [--root DIR] [--all] [--json]
                                ONE view of every open obligation (Simon, 2026-12-08: "a class fix for not following
                                through with agreed on tasks and sub tasks and checking yourself periodically"):
                                ledger clauses (latest line per #PR thread, else per ask), logged merge orders
                                (bin/decision_ledger.py), promised timed runs (bin/scheduled_tasks.py) and worker
                                hand-offs; each with owner, next action and minutes since its last progress.
                                Groups: OVERDUE (this session's, stale past OVERDUE_MIN), waiting, workers, needs Simon.
  obligations.py status [--root DIR] [--max N] [--json]
                                THE default answer to "status?" (Simon, 2026-12-10): a markdown table, one row per
                                pending task (plan sections not done + every open obligation, one row per #PR), sorted
                                live > high > normal > low then oldest; Priority | Task | Progress bar | State / next
                                step | Owner | Needs Simon?; rows past --max (12) become "+N more".
  obligations.py add "<item>" --next "<action>" [--owner t1] [--root DIR]
                                register an event-based follow-up ("smoke after deploy") the moment it is promised
  obligations.py add "<item>" --next "<action>" --after merged:#N[,#M]|deployed:#N
                                a CONDITIONAL promise ("tell X once #N is live"): waiting until every named PR merged
                                (a `deployed` trigger: merged, or a `deployed` event), then OVERDUE until closed with
                                evidence. Its PR merging never drops it. Conditional wording in the item sets this
                                itself.
                                --after landed waits for the next config landing; --due <ISO time> and --proof "<what>" set
                                the deadline and the proof, else both follow from the kind (shaped)
  obligations.py dropped [--root DIR]
                                each part of a message Simon typed that is over a day old with no living owner or no movement;
                                goal 0. Its parts are written down when he types it (bin/ask_audit.py typed); only a receipt closes one
                                (close <id> --evidence "<receipt>" --shows "<what it shows for this part>"); block --question <row id>
                                counts it as waiting for him while that question to him is open. A block moves it only with a new
                                next step and --owner <living terminal>, and never twice in a row
  obligations.py split <id> "<sentence>"   takes that sentence out of a part the model did not list, as a part of its own
  obligations.py records [--root DIR] [--days N] [--fill [--dry-run]]
                                per store: open without an owner, without a deadline, past it, closed without proof.
                                --fill gives old open rows their missing parts, once; --dry-run only counts
  obligations.py relayed "<Simon's ask as relayed>" [--session SID]
                                a relayed "Simon asked X": matched against his typed messages (this session, its
                                subagents, sibling sessions of the last 48 h); found -> an obligation owned by t1,
                                not found -> the same obligation marked to confirm. Never only a chat question.
  obligations.py close <id|#N> --evidence "<sha|#PR|link>"   |   block <id|#N> "<reason>" [--owner simon]
  obligations.py product-watch <PR> --result pass|fail|not-enough-data --source "<query or log>" --window
                                "<from>/<to>" --evidence "<what it showed>" [--class hard|srm|soft|shared, on a fail]
                                one read of the watch a merged PR starts by itself after its deploy (plan_watch)
  obligations.py product-hold <PR>   what holds a revert of this PR, read now; exit 0 only on "no hold"
  obligations.py told [--days N]   the lines a chat was marked as told against those that stand in it; goal: none lost
  obligations.py hook           UserPromptSubmit (every prompt, worker and hc messages included): a hand-back or
                                READY becomes an item with its next action, then OVERDUE lines are injected.
                                Stop writes its records and holds nothing.
                                Open work and changes are projected at prompt intake.

Practice: Anthropic's long-running agent harness keeps a durable feature list and progress file that every
session re-reads (https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents); Temporal
records each workflow step in an event history so a workflow runs to completion
(https://docs.temporal.io/temporal). Here the ledger is that history and this sweep re-reads it on every prompt.
"""
import argparse
import collections
import contextlib
import contextvars
import functools
import hashlib
import importlib.util
import itertools
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import record_sync  # noqa: E402
import host_platform  # noqa: E402
from data_broker import SIGN_IN, only_sign_in_code, without_sign_in_codes  # noqa: E402

LOG = Path(os.environ.get("AGENT_OBLIGATION_EVENTS",
                          Path(__file__).resolve().parent.parent / "state" / "obligation-events.jsonl"))
KINDS = ("landed", "ready", "merged", "deployed")
MAX_AGE_S = 14 * 86400
DEFAULT_WITHIN_H = 4
REGISTRY = LOG.parent / "obligation-ledgers.txt"
HEADING = re.compile(r"^## (\d{4}-\S+) · (\S+)")
DONE = re.compile(r"->\s*done\s*:", re.I)
EVIDENCE = re.compile(r"\b[0-9a-f]{7,40}\b|#\d+|https?://", re.I)
WITHIN = re.compile(r"\bwithin:\s*(\d+(?:\.\d+)?)\s*h", re.I)
FENCE = re.compile(r"^\s*(```|~~~)")
OPEN = re.compile(r"->\s*open\s*:", re.I)
OWNER = re.compile(r"\bowner:\s*([^|]+?)\s*(?:\||$)", re.I)
WHEN = re.compile(r"\bwhen:\s*(landed|ready|merged|deployed):\s*([^|]+?)\s*(?:\||$)", re.I)


def event(kind, text, path=LOG, now=None, **details):
    if kind not in KINDS:
        raise SystemExit("kind is one of " + ", ".join(KINDS))
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"t": time.time() if now is None else now, "kind": kind, "text": text[:4000], **details}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return row


def events(path=LOG, now=None):
    now = time.time() if now is None else now
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if now - float(row.get("t", 0)) <= MAX_AGE_S:
                out.append(row)
    except OSError:
        pass
    return out


def _stamp(text):
    import datetime as dt
    try:
        return dt.datetime.strptime(text[:20].rstrip("Z") + "Z", "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


def key(line):
    return re.sub(r"\W+", " ", line.split("->")[0]).strip().lower()


def reconciles(ledger_text, with_session=False):
    """[(epoch, [lines])] for every reconcile note, oldest first, outside fenced (quoted) prompt text."""
    fence, cur, out = False, None, []
    for line in ledger_text.splitlines():
        if FENCE.match(line):
            fence = not fence
            continue
        if fence:
            continue
        m = HEADING.match(line)
        if m:
            cur = [_stamp(m.group(1)), [], ""] if m.group(2) == "reconcile" else None
            if cur:
                out.append(cur)
            continue
        tag = re.match(r"^<!-- session: ([\w.-]+) -->$", line)
        if cur is not None and tag:
            cur[2] = tag[1]
        if cur is not None and line.strip().startswith("-"):
            cur[1].append(line.strip())
    return [(r[0], r[1], r[2]) if with_session else (r[0], r[1]) for r in out]


def open_lines(ledger_text):
    """The `-> open:` lines of the newest reconcile note."""
    recs = reconciles(ledger_text)
    return [line for line in recs[-1][1] if OPEN.search(line)] if recs else []


def first_seen(ledger_text):
    seen = {}
    for stamp, lines in reconciles(ledger_text):
        for line in lines:
            seen.setdefault(key(line), stamp)
    return seen


def due(ledger_text, evts, now=None):
    """[(line, why)]: an open line whose trigger fired, that names no owner, or that is owned and older than its
    `within:`; and a delegated `done` line with no evidence."""
    now = time.time() if now is None else now
    recs = reconciles(ledger_text)
    if not recs:
        return []
    seen, out = first_seen(ledger_text), []
    for line in recs[-1][1]:
        owner = OWNER.search(line)
        if DONE.search(line):
            if owner and not EVIDENCE.search(line.split("->", 1)[1]):
                out.append((line, "done without the owner's evidence: add the sha, #PR or link"))
            continue
        if not OPEN.search(line):
            continue
        when = WHEN.search(line)
        if when:
            kind, token = when.group(1).lower(), when.group(2).strip().lower()
            hit = next((e for e in evts if e.get("kind") == kind and token in str(e.get("text", "")).lower()), None)
            if hit:
                out.append((line, f"fired: {kind} {str(hit['text'])[:80]}"))
                continue
        if not owner:
            out.append((line, "no owner: add `| owner: <terminal or session>`"))
            continue
        within = WITHIN.search(line)
        limit_h = float(within.group(1)) if within else DEFAULT_WITHIN_H
        start = seen.get(key(line))
        if start and not when and (now - start) / 3600 > limit_h:
            out.append((line, f"overdue: open {(now - start) / 3600:.1f} h, over {limit_h:g} h; check on its owner"))
    return out


def stats(texts, evts, now=None, overrides=None):
    """KPIS.md Ask coverage SLIs for delegated (owned) clauses across ledgers."""
    now = time.time() if now is None else now
    unowned = fired = done24 = 0
    ages = []
    for text in texts:
        recs = reconciles(text)
        if not recs:
            continue
        for line, why in due(text, evts, now):
            unowned += why.startswith("no owner")
            fired += why.startswith("fired")
        seen = first_seen(text)
        for line in recs[-1][1]:
            if OPEN.search(line) and OWNER.search(line) and seen.get(key(line)):
                ages.append((now - seen[key(line)]) / 3600)
        newest_done = {}
        for stamp, lines in recs:
            for line in lines:
                if DONE.search(line) and OWNER.search(line):
                    newest_done.setdefault(key(line), stamp)
        done24 += sum(1 for stamp in newest_done.values() if stamp and now - stamp <= 86400)
    ages.sort()
    p90 = round(ages[min(len(ages) - 1, int(0.9 * len(ages)))], 1) if ages else None
    return {"delegatedUnowned": unowned, "firedUnactioned": fired, "openDelegated": len(ages),
            "openAgeHoursP90": p90, "delegatedDoneLast24h": done24, **ask_stats(texts, now, overrides)}


def register(ledger, path=None):
    path = REGISTRY if path is None else path
    try:
        known = set(path.read_text().splitlines())
    except OSError:
        known = set()
    if str(ledger) not in known:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(str(ledger) + "\n")


def registered(path=None):
    path = REGISTRY if path is None else path
    try:
        return [p for p in path.read_text().splitlines() if p and Path(p).exists()]
    except OSError:
        return []


# ------------------------------------------------------------------ one open-obligations view (2026-12-08)
# OVERDUE_MIN: a step this session owns, with no event to wait on, that has made no progress for 30 min is overdue.
# Why 30: one merge-queue cycle is about 8 min and a CI run 15-20 min, so a green "ready to queue" is actionable well
# inside it; KPIS.md Ask coverage holds re-asks at <= 0.02 (Simon re-asked merge orders after hours) and the open
# delegated age p90 at <= 8 h, while Speed holds Stop blocks at <= 0.3 per request, so a shorter window would block
# turns still inside one CI run. Waits on a worker, a message or a queue use DEFAULT_WITHIN_H (4 h) instead.
OVERDUE_MIN = 30
ALERT_AGAIN_S = 24 * 3600  # bin/ask_audit.py hands an open ask over again
ALERT_GAP_S = 2 * 3600  # rows fall due one by one all day: at most 12 summaries a day for one project
ALERT_HIS = ('request', 'simon', 'ask-audit')  # rows that hold an ask Simon typed
HIS_ASKS = (*ALERT_HIS, 'ask', 'relayed', 'subagent-typed')  # and the other ways his words get a row
HIS_WORDS_RE = re.compile(r"\bSimon\b[^\n]{0,40}\b(?:verbatim|typed|said|dictated|ordered|asked|wants)\b|\bSimon's (?:words|order)\b", re.I)
LEDGER_NEXT = 'give the ask a verdict and its next actor'  # the same for an ask that only the intent ledger holds
TYPED_NEXT = 'Complete the requested action and verify its outcome'  # the recorder's standard step: nobody has read it yet
SYMPTOM_NEXT = 'Bind the reported live surface and check owner'       # the same for a fault he names in passing
NEXT_PLACEHOLDERS = {''.join(c for c in step.lower() if c.isalpha())
                     for step in ('later', TYPED_NEXT, LEDGER_NEXT, SYMPTOM_NEXT)}
TYPED_DAILY = True  # on since the Orchestrator has been through the backlog of 24 Dec 2026, so that the first list is short
REPORT_MAX = 4000  # retired truncation marker, used only to recover/protect historical cut rows; new reports stay whole
ALERT_OLD_S = 86400  # told for the first time after a day: backlog, not news
ALERT_NAMED = 20  # of his asks and of the rest, in one summary; it says how many more there are and where
WINDOW_H = 48  # ledger threads untouched longer than this are counted, listed with --all
SELF = {"t1", "me", "self", "orchestrator", "claude", "this session"}
SIMON = {"simon", "you"}
STATE_RE = re.compile(r"->\s*(open|blocked|done)\s*:", re.I)
WHEN_ANY = re.compile(r"\bwhen:\s*([a-z]+):\s*([^|]+?)\s*(?:\||$)", re.I)
PR_RE = re.compile(r"#(\d{2,6})\b")
SHA_RE = re.compile(r"(?<!ask-)(?<!outcome-)\b[0-9a-f]{7,40}\b")  # the id of an ask or a result is no commit
LONG_RUNNING = re.compile(r"\b(watch|smoke|re-?read|re-?check|deploy|monitor)\b", re.I)
PR_REF_RE = re.compile(r"(?:#|/pull/)(\d{2,6})\b")
CONDITIONAL_RE = re.compile(r"\b(?:once|when|after|as soon as|the moment)\b[^.?!\n]{0,160}?"
                            r"\b(live|deployed|shipped|released|out|merged|merges|lands?|landed|in main)\b", re.I)


AFTER_PR_RE = re.compile(r"^\W*(?:after|once|when) (?:PR )?#\d{2,6}(?:(?:, | and |, and )#\d{2,6})*(?=[\s:,.])", re.I)  # "After #12: remove the stub"


def parse_after(spec="", text=""):
    """{"kind": "merged"|"deployed", "prs": [...]} from `--after merged:#1,#2`, else from conditional wording in the
    item ("tell Ana once #2425 and #2408 are live" -> deployed on both); None when neither names a PR."""
    if spec:
        kind, _, refs = spec.partition(":")
        kind = kind.strip().lower()
        if kind == "landed":
            return {"kind": kind, "prs": [], "since": _now()}
        if kind not in ("merged", "deployed"):
            raise SystemExit("--after is merged:#N[,#M], deployed:#N[,#M] or landed")
        prs = list(dict.fromkeys(re.findall(r"\d{2,6}", refs)))
        if not prs:
            raise SystemExit("--after names at least one PR: merged:#2425")
        return {"kind": kind, "prs": prs}
    m = CONDITIONAL_RE.search(text or "") or AFTER_PR_RE.search(text or "")
    prs = list(dict.fromkeys(PR_REF_RE.findall(text or ""))) if m and m.re is CONDITIONAL_RE else PR_REF_RE.findall(m[0]) if m else []
    if not m or not prs:
        return None
    word = m.group(1).lower() if m.re is CONDITIONAL_RE else "merged"
    return {"kind": "merged" if word in ("merged", "merges", "land", "lands", "landed", "in main") else "deployed", "prs": prs}


def after_fired(after, prs, evts):
    """(fired, why) for a conditional obligation: every named PR MERGED on GitHub or in a `merged` event; a
    `deployed` trigger also fires on a `deployed` event, and on merge it asks to confirm the deploy first."""
    done, live = [], []
    if after.get("kind") == "landed":
        hit = any(e.get("kind") == "landed" and e.get("t", 0) > after["since"] for e in evts)
        return hit, "FIRED: a config landing; now" if hit else "waits for the next config landing"
    for n in after.get("prs") or []:
        said = [e for e in evts if re.search(r"#%s\b" % re.escape(str(n)), str(e.get("text", "")))]
        if any(e.get("kind") == "deployed" for e in said):
            live.append(n)
        elif prs.get(str(n)) == "MERGED" or any(e.get("kind") == "merged" for e in said):
            done.append(n)
        else:
            return False, "waits for " + ", ".join("#" + str(x) for x in after["prs"]) + " " + after["kind"]
    names = " ".join("#" + str(x) for x in after["prs"])
    if after.get("kind") == "deployed" and done:
        return True, f"FIRED: {names} merged; confirm each is live (deploy run or smoke), then"
    return True, f"FIRED: {names} {after.get('kind')}; now"
STORE = Path(".context") / "obligations.jsonl"
BLOCK_RE = re.compile(r"<(hc|agent-message|cross-session-message|task-notification)\b([^>]*)>([\s\S]*?)</\1>", re.I)
READY_RE = re.compile(r"\bREADY\b|ready (?:to|for) (?:queue|merge|land|review|ship)|queue-ready|\bPASS\b|"
                      r"done, preserved:|REPORT TO ORCHESTRATOR:|DATA REQUEST:|needs? (?:a |your |simon'?s )?(?:decision|merge word)")
FROM_RE = re.compile(r'''\bfrom=["']([^"']+)["']''', re.I)
WORKER_REQUEST = re.compile(r"Action needed\s*\([^)]*\)|DATA REQUEST\s*:|\btickets?\b|"
                            r"\bplease\s+(?:re[- ]?)?dispatch\b|(?:^|\n)\s*(?:[\w.-]+/)?t[0-9][a-z0-9]*\s*:", re.I)
# `t1: ...` only addresses a terminal. It is a request when the words after it ask for something.
ADDRESSED = re.compile(r"(?:^|\n)\s*(?:[-*•●]\s*)?(?:[\w.-]+/)?t[0-9][a-z0-9]*\s*:\s*", re.I)
ASKS = re.compile(r"\?|\bplease\b|\b(?:can|could|would) you\b|\b(?:tell|send|give|show) (?:me|us)\b|"
                  r"\bneeds? (?:a |an |one |his |her |your |you\b|simon)|\bneed from you\b|"
                  r"(?:^|[.;!\n]\s*)(?:[-*•]\s*|\d+[.)]\s*)?(?:run|re-?run|send|review|fix|check|verify|publish|update|deploy|"
                  r"queue|land|provide|confirm|merge|answer|launch|restart|stop|hold|open|pick|choose|decide|approve|"
                  r"grant|add|remove|create|re-?dispatch|assign|reload|archive|rotate|delete|disable|enable|move|copy|upload|notify|"
                  r"ping|post|reply|schedule|switch|turn|roll|revert|close|file|test|look|use|make|get|keep|ask|let|set)\b", re.I)
WAITS = re.compile(r"\?|\bplease\b|\bneed(?:s|ed)?\b(?! nothing)|\bblocked\b|\bstuck\b|\bwait(?:s|ing)? (?:on|for)\b|\bawait(?:s|ing)?\b|"
                   r"\bcan(?:no|')t\b|\bunable\b|\blet me know\b|\bwhich\b|\bwhether\b|\bmust\b|\bshould (?:i|we)\b|"
                   r"\byour (?:decision|call|word|yes|ok|go)\b|\bsimon(?:'s)? (?:asked|asks|wants|said|must)\b|\bfrom simon\b|"
                   r"\(typed\)|\bha(?:s|ve) to\b|\bflag(?:ged|ging)?\b|\bbut\b|\bhowever\b|"
                   r"(?<!\b0 )(?<!\bno )\b(?:fail(?:s|ed|ing|ure)?|crash\w*|broken|missing|errors?)\b", re.I)
STATUS = re.compile(r"\b(?:READY|DONE|LANDED|ADDED|PASS(?:ED)?|ack(?:nowledged)?|noted|pushed|merged|closed|deployed|live|"
                    r"finished|completed?|started|running|recorded|confirmed|idle|has my message|in progress|no change|"
                    r"nothing (?:new|needed|left))\b", re.I)
SUBAGENT = re.compile(r"a[0-9a-f]{16}")   # an Agent-tool subagent id: its hand-back is a final report, no reply exists
SCREEN_REQUEST = re.compile(r"^\s*(?:[-*•●]\s*)?(?:Action needed\s*\([^)]*\)|DATA REQUEST\s*:|"
                            r"(?:[\w.-]+/)?t[0-9][a-z0-9]*\s*:)", re.I | re.M)
# A worker report Simon must hear in the very next reply: ready for his look, or blocked on him (a plain done or a
# data request is absorbed silently, per the orchestrator skill's step 6).
RELAY_RE = re.compile(r"\bREADY\b|ready (?:to|for) (?:queue|merge|land|review|ship|simon|you)|\bBLOCKED\b|"
                      r"needs? (?:a |your |simon'?s )?(?:decision|merge word|login)|walk link|verdict", re.I)
URL_RE = re.compile(r"https?://\S+")
PROMISE_TIME = re.compile(r"\bat \d{1,2}(?::\d{2})?\s*(?:am|pm|utc|z)?\b|\b\d{1,2}:\d{2}\s*(?:utc|z)\b|\btomorrow\b|"
                          r"\btonight\b|\bin \d+\s*(?:min(?:ute)?s?|h|hrs?|hours?)\b|\bafter (?:the )?(?:deploy|release|"
                          r"merge|window)\b|\blater today\b|\bthis (?:evening|afternoon)\b|\bin the morning\b|"
                          r"\bonce (?:it|#\d+|the pr) (?:lands|merges|deploys)\b", re.I)


def _now(now=None):
    if now is not None:
        return now
    fixed = os.environ.get("OBLIGATIONS_NOW")
    return _stamp(fixed) if fixed else time.time()


def _iso(text):
    if text and not _local(text):
        raise SystemExit(f"--due is an ISO time, not {text!r}")
    return _local(text) if text else None


def until_time(text, now):
    """`block --until` as an epoch: a day ahead that the writer chose."""
    at = _local(text.strip())
    if not at or at <= now:
        raise SystemExit(f'block: --until is an ISO time that lies ahead, like 2026-12-26T09:00+07:00, not {text!r}')
    return at


def new_step_until(row, note, why, now):
    """Until when a row waits that is blocked with a new next step while its deadline is over or ends within the usual four hours: the time
    the step names, else a day. None: the block decides nothing about it. 27 Dec 2026: 119 asks of his with a new next step came back at
    once as past the deadline of the first day."""
    words = lambda text: ' '.join(str(text or '').lower().split())  # noqa: E731
    if row.get('source') in ('product', 'symptom') or words(why) == words(row.get('next')):
        return note.get('until') if note.get('by_step') else None  # the same step again is no new one
    if not row.get('due') or row['due'] > now + OVERDUE_MIN * 60:
        return None
    named = said_time(why, now)[0]
    return named if named and now < named else now + 86400


def wait_dates(row, r):
    """Set `quiet_until`, the day this row was put off to: it is overdue again then. Whoever leads it decides how often."""
    row.pop('quiet_until', None)
    if r['t'] != 'close' and r.get('until'):
        row['quiet_until'] = r['until']


def holder(row, now):
    """Who has this row now. One given to him until a date is, once that is over, its last holder's again, so that the lead of that area hears of it."""
    until = row.get('quiet_until')
    return (row.get('held_by') or 'orchestrator') if until and now > until and owner_kind(row.get('owner')) == 'simon' else row.get('owner')


def held_rows(root, now):
    """Every row this machine looks after, with who has it now."""
    return [{**r, 'owner': holder(r, now)} if 'quiet_until' in r else r for r in ours(store_state(root)[0].values())]


def _local(text):
    """Epoch of a naive local or offset ISO stamp (decision_ledger.py and scheduled_tasks.py write local time)."""
    import datetime as dt
    try:
        t = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        return (t if t.tzinfo else t.astimezone()).timestamp()
    except ValueError:
        return None


def owner_kind(owner):
    o = (owner or "").strip().lower()
    me = os.environ.get("HC_TERMINAL_ID", "").lower()
    if not o:
        return "none"
    if o in SIMON or o.startswith("simon"):
        return "simon"
    if o in SELF or (me and o in (me, me.rsplit("/", 1)[-1])):
        return "self"
    return "worker"


def thread(line):
    pre = line.split("->")[0]
    m = PR_RE.search(pre)
    return "#" + m.group(1) if m else key(line)


def session_ledger(ledger_text, session):
    """New notes carry provenance; preserve anonymous history without borrowing explicitly foreign notes."""
    selected = []
    for section in re.split(r"(?=^## \d{4}-)", ledger_text, flags=re.M):
        owner = re.search(r"^<!-- session: ([\w.-]+) -->$", section, re.M)
        if not session or not owner or owner[1] == session:
            selected.append(section)
    return "".join(selected)


def ledger_items(ledger_text, now=None, include_old=False, session=""):
    """Latest line per thread across EVERY reconcile (a newer note need not repeat older clauses), still open or
    blocked. Age is since that exact line first appeared, so a rewritten line counts as progress."""
    now = _now(now)
    latest, first = {}, {}
    for stamp, lines, author in reconciles(ledger_text, with_session=True):
        if session and author and author != session:
            continue
        for line in lines:
            k = thread(line)
            if k in latest and latest[k][1] == line:
                continue
            latest[k], first[k] = (stamp, line, author), stamp
    out, old = [], 0
    for k, (stamp, line, author) in latest.items():
        st = STATE_RE.search(line)
        if not st or st.group(1).lower() == "done" or not stamp:
            continue
        if not include_old and now - stamp > WINDOW_H * 3600:
            old += 1
            continue
        owner = OWNER.search(line)
        when = WHEN_ANY.search(line)
        out.append({"id": k, "source": "ledger", "session": author, "owner": owner.group(1).strip() if owner else "",
                    "item": line.split("->")[0].strip("- ").strip()[:160],
                    "next": line.split("->", 1)[1].split("|")[0].split(":", 1)[-1].strip()[:160],
                    "state": st.group(1).lower(), "when": (when.group(1).lower(), when.group(2).strip()) if when else None,
                    "task_id": when.group(2).strip() if when and when.group(1).lower() in ("task", "cron") else "",
                    "since": first[k], "pr": k[1:] if k.startswith("#") else ""})
    return out, old


def store_rows(root, having=()):
    """The rows of every machine (bin/record_sync.py load), a row of another one with its owner placed()."""
    try:
        return placed(record_sync.load(root, "obligations", strict=False, having=having))
    except (OSError, ValueError):
        cache = _CAPTURE_STATES.get()
        if cache is not None:
            cache.clear()
            cache[None] = True  # never memoize a transient failed read as an empty store
        return []


# What a machine writes down about its own messages. On another one it would hold back a list or an alert there.
OWN_NOTES = ('overdue-alert', 'alert-refused', 'typed-list', 'after-merge-told', 'questions-read', 'outcome-list')


def placed(pairs):
    """The one place that says whose terminal a row means. `t17` of another machine is somebody else here, so it reads `t17@<machine>`, and
    `t17@<this machine>` reads `t17`. `on_machine` names the machine that looks after the row; ours() leaves those out."""
    if not any(machine for machine, _ in pairs):
        return [row for _, row in pairs]
    here, out = record_sync.me(), []
    for machine, row in pairs:
        if not machine:
            out.append(row)
            continue
        if row.get('t') in OWN_NOTES:
            continue
        row['on_machine'] = machine
        if row.get('from'):
            row['from'] = at_machine(row['from'], machine, here)
        for part in (row, row.get('changes'), row.get('parts')):
            if isinstance(part, dict) and str(part.get('owner') or '').strip():
                owner = part['owner'] = at_machine(part['owner'], machine, here)
                part['on_machine'] = machine if owner_kind(owner) == 'simon' or '/' in owner or '@' in owner else ''
        out.append(row)
    return out


def at_machine(name, machine, here):
    """`t17` or `t17 export-page` with the machine it runs on; bare when that is this one. The human, and an address that names its machine, stay."""
    name = str(name).strip()
    bare = re.sub(rf'@{re.escape(here)}(?=\s|$)', '', name)
    if bare != name or owner_kind(name) == 'simon' or '/' in name or re.search(r'@[\w.-]+(?=\s|$)', name):
        return bare
    first = re.match(r't\d\w*(?=\s|$)', name)
    return f'{first[0]}@{machine}{name[first.end():]}' if first else f'{name}@{machine}'


def ours(rows):
    """The rows this machine looks after: its passes alert, close and hand over only these. `open --all` shows every one."""
    return [r for r in rows if not r.get('on_machine')]


STORE_LOCK_TRIES = 5
STORE_LOCK_BACKOFF_S = 0.5


class StoreContention(BlockingIOError):
    """The obligation store exhausted its bounded flock retries."""


class store_lock:
    """The store's flock: store_add appends under it, bin/state_retention.py rewrites under it."""

    def __init__(self, root, blocking=True, attempts=None):
        self.attempts = STORE_LOCK_TRIES if attempts is None else attempts
        self.path = Path(root) / STORE.with_name(STORE.name + ".lock")
        self.blocking = blocking

    def __enter__(self):
        import fcntl
        record_sync.fresh(self.path.parent.parent)  # before the lock: nobody waits for the network behind it
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "a")
        try:
            for attempt in range(1 if self.blocking else self.attempts):
                try:
                    fcntl.flock(self.f, fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB))
                    break
                except BlockingIOError as exc:
                    if self.blocking or attempt + 1 == self.attempts:
                        raise StoreContention(*exc.args) from exc
                    time.sleep(STORE_LOCK_BACKOFF_S)
        except BaseException:
            self.f.close()
            raise
        return self

    def __exit__(self, *exc):
        self.f.close()


# One shape for every open record, whoever writes it: owner, next check (a time, or the event in `after`), deadline and
# what proves it. Hours to the deadline by kind; a kind that is not named here is a free label somebody gave `add --source`.
DUE_H = {'handoff': DEFAULT_WITHIN_H, 'promise': 24, 'request': 24, 'simon': 24, 'ask-audit': 24, 'relayed': 24, 'subagent-typed': 24,
         'symptom': 24, 'machine-health': 24, 'product-inventory': 24, 'real-use': 72, 'his-question': 72, 'pr-question': 72,
         'reply-watch': 72, 'product': 14 * 24}
EVENT_DUE_H = 7 * 24   # it waits for a merge, a deploy or a landing
PROOF = 'a link, a commit, a file, or a command with its result'
SENDS = re.compile(r'(?i)(?:tell|reply|respond|answer|send|message|dm|email|notify|post|announce)\b')
OWN_CLOCK = ('symptom', 'product')   # their own watch times each check


def proof_for(text, other=PROOF):
    return ('the share read back where it is set' if '%' in text else
            'the link of the sent message, read back' if SENDS.match(text) else other)


def shaped(row, owner=''):
    """An open row with every part. What its writer left out is filled by kind; a missing part never loses the record."""
    kind, at = row.get('source') or 'handoff', row.get('ts') or _now()
    row = {**({} if kind in OWN_CLOCK else {'evidence': '', 'next_check_at': at + OVERDUE_MIN * 60}), **row}
    row['owner'] = str(row.get('owner') or '').strip() or owner or (
        CONFIG_CONTACT if row.get('scope') == 'config' else os.environ.get('HC_TERMINAL_ID') or 'orchestrator')
    row['due'] = row.get('due') or max(at, row.get('next_check_at') or 0) + 3600 * (
        EVENT_DUE_H if row.get('after') else DUE_H.get(kind, DUE_H['promise']))
    row['proof'] = row.get('proof') or proof_for(str(row.get('next') or ''))
    return row


def store_add(root, row, blocking=True):
    with store_lock(root, blocking):
        if row.get('report_key'):
            for old in store_rows(root):
                if old.get('source') != 'handoff' or old.get('session') != row.get('session') or old.get('from') != row.get('from'):
                    continue
                if old.get('report_key') == row['report_key'] or (not old.get('report_key') and
                        (old.get('report') == row.get('report') and len(row.get('report', '')) < REPORT_MAX
                         or old.get('item') == row.get('item') and len(row.get('report', '')) < 140)):
                    return None
        return append_locked(root, row)


def symptom_id(sid, report):
    import hashlib
    return 's' + hashlib.sha256((sid + '\0' + report).encode()).hexdigest()[:12]


def reporter_words(prompt):
    """Strip quoted and transport-authored material before attributing a report."""
    text = re.sub(r"<(status[-_]update|teammate-message|subagent_notification)\b[^>]*>[\s\S]*?</\1>",
                  "", prompt or "", flags=re.I)
    text = re.sub(r"(?m)^\s*>[^\n]*$", "", text)
    if re.match(r"^\s*(?:Message Type:|(?:\[status(?: update)?\]|status update:)|REPORT TO ORCHESTRATOR:)", text, re.I):
        return ''
    return own_words(text)


def reported_symptom(prompt):
    """High-confidence first-person failure reports; agents register other reports at intake."""
    report = reporter_words(prompt)
    if not report or len(report) > 1200:
        return ''
    return report if re.search(
        r"\b(?:I (?:still |keep )?(?:see|saw|get|got|hit|encountered)|my (?:chat|session|page|screen))\b"
        r"[^.!?\n]{0,150}\b(?:errors?|crash(?:es|ed)?|broken|stuck|fail(?:ed|s)?|blocks?|blank|duplicates?)\b",
        report, re.I) else ''


def capture_symptom(root, sid, owner, report):
    ident = symptom_id(sid, report)
    with store_lock(root, blocking=False):
        item = store_state(root)[0].get(ident)
        if item:
            diagnosis = item.get('diagnosis') or {}
            offset = None
            if diagnosis:
                try:
                    stat = Path(item['live_log']).stat()
                    if (stat.st_dev, stat.st_ino) == (diagnosis['device'], diagnosis['inode']):
                        offset = max(item['offset'], stat.st_size)
                except OSError:
                    pass
            if item['state'] == 'open' and not item.get('successes') and offset == item.get('offset'):
                return
            row = dict(t='recurrence', id=ident, evidence=report, offset=offset)
        else:
            row = dict(t='open', id=ident, source='symptom', session=sid,
                       item=report, owner=owner or 'orchestrator', required=3, surface='reported surface',
                       next=SYMPTOM_NEXT, pr='')
        append_locked(root, row)


CANCEL_SYMPTOM = re.compile(r"(?:please\s+)?(?:cancel(?: verification(?: for)?)?|stop tracking)\s+(.+?)[.!]?", re.I)


def capture_cancellation(root, sid, path, prompt):
    """An explicit instruction from the current native human input cancels only its named symptom."""
    import typed_messages
    match = CANCEL_SYMPTOM.fullmatch(prompt.strip())
    if not match or not path or typed_messages.headless():
        return
    target = match[1].strip().strip('"')
    ident = target if re.fullmatch(r's[0-9a-f]{12}', target) else symptom_id(sid, target)
    payload = dict(session_id=sid, transcript_path=path)
    receipt = unanswered_input(payload, expected=prompt.strip())
    if not receipt:
        return
    with store_lock(root, blocking=False):
        item = store_state(root)[0].get(ident, {})
        if item.get('source') != 'symptom' or item.get('session') != sid or item['state'] == 'cancelled':
            return
        if any(r.get('t') == 'cancel' and r.get('input') == receipt for r in store_rows(root)):
            return
        return append_locked(root, dict(t='cancel', id=ident, session=sid, input=receipt,
                                         transcript=path, evidence=prompt.strip()))


def append_locked(root, row):
    row = {'ts': _now(), **row}
    if row.get('t') == 'open':
        row = shaped(row)
    row = record_sync.ending(root, row)  # an end that holds a key or names other work would never reach the other machines
    cache = _CAPTURE_STATES.get()
    if cache is not None:
        cache.pop(str(Path(root).resolve()), None)
    record_sync.save(root, 'obligations', [json.dumps(row)])
    return row


def live_event(root, args):
    """Read a fresh record from the bound surface while serializing validation and append."""
    with store_lock(root):
        item = store_state(root)[0].get(args.id, {})
        if item.get('source') != 'symptom':
            raise SystemExit('expected a registered symptom id')
        if item['state'] == 'cancelled':
            raise SystemExit('verification was cancelled by the reporter')
        if not item.get('live_log'):
            raise SystemExit('bind the live log and owner with symptom first')
        log = Path(item['live_log'])
        if args.cmd == 'diagnose':
            evidence = Path(args.evidence_file).resolve()
            with evidence.open('rb') as stream:
                record = next((line for i, line in enumerate(stream, 1) if i == args.line), b'')
            if not record.strip() or not args.cause.strip():
                raise SystemExit('expected a cause chain and a nonempty corroborating record')
            stat = log.stat()
            row = dict(t='diagnose', cause=args.cause, evidence=f'{evidence}:{args.line}',
                       device=stat.st_dev, inode=stat.st_ino, offset=stat.st_size)
        else:
            diagnosis = item.get('diagnosis')
            if not diagnosis:
                raise SystemExit('record the corroborated cause and live baseline first')
            with log.open('rb') as stream:
                stat = os.fstat(stream.fileno())
                if (stat.st_dev, stat.st_ino) != (diagnosis['device'], diagnosis['inode']):
                    raise SystemExit('live log rotated; establish a new diagnosis baseline')
                if args.offset < item['offset']:
                    raise SystemExit('record predates the current baseline or was already observed')
                if args.offset:
                    stream.seek(args.offset - 1)
                    if stream.read(1) != b'\n':
                        raise SystemExit('offset must start a complete record')
                record = stream.readline()
                if not record.endswith(b'\n') or not args.quote.strip() or args.quote.encode() not in record:
                    raise SystemExit('quote must occur in a complete record at the live offset')
                if args.result == 'gone' and re.search(
                        r'\b(?:replay|fixture|pytest|unit tests?|tests? (?:passed|green)|\d+ tests? pass(?:ed)?)\b',
                        record.decode("utf-8", errors="replace"), re.I):
                    raise SystemExit('test and replay receipts do not establish live recovery')
                row = dict(t='observe', result=args.result, evidence=f'{log}@{args.offset}',
                           offset=stream.tell(), quote=args.quote)
        return append_locked(root, dict(row, id=args.id))


def pr_delivery_report(row):
    """Delivery reports share PR work; data requests and post-release checks own separate work."""
    text = row.get('item', '') + ' ' + row.get('next', '')
    return (row.get('source') == 'handoff' and bool(row.get('pr'))
            and 'DATA REQUEST' not in text.upper() and not LONG_RUNNING.search(text))


def product_root(root):
    import feature_criteria
    directory = feature_criteria.common(root)
    if directory.name != '.git':
        raise ValueError('product observations require a repository with a primary checkout')
    return directory.parent.resolve()


def product_base(root):
    import feature_criteria as fc
    branch = fc.git(root,'symbolic-ref','--short','HEAD')
    data = fc.state(root)
    baseline = data['features'].get(data['branches'].get(branch))
    if not baseline:
        raise ValueError('capture the accepted feature criteria on this branch first')
    return branch, baseline


def product_main(root):
    import feature_criteria as fc
    try:
        return fc.git(root,'symbolic-ref','refs/remotes/origin/HEAD')
    except subprocess.CalledProcessError:
        fc.git(root,'rev-parse','--verify','refs/remotes/origin/main')
        return 'refs/remotes/origin/main'


def product_producers(criteria):
    """A plan binds installed home-registered query definitions, without starting or approving a read."""
    import data_broker
    import decision_ledger
    import hmac
    path=Path(data_broker.LOG)
    wanted={v for c in criteria for v in c['producers'].values()}
    definitions={}
    # Registration can be refreshed. Bound the bytes required by a foreground gate.
    if path.is_file():
        with path.open('rb') as stream:
            stream.seek(max(0,path.stat().st_size-8*1024*1024))
            for raw in stream:
                try:
                    row=json.loads(raw)
                    if (row.get('t')!='data-broker-templates' or not row.get('templates')
                            or row.get('template_set_sha256')!=data_broker.digest(row['templates'])
                            or not hmac.compare_digest(row.get('sig',''),decision_ledger._sig(row))):
                        continue
                    for template in row['templates']:
                        digest=data_broker.digest(template.get('query'))
                        if digest in wanted and template.get('cost')=='unmetered':
                            definitions[digest]=template
                except (ValueError,AttributeError,TypeError):
                    continue
    for c in criteria:
        c['templates']={}
        for kind,digest in c['producers'].items():
            t=definitions.get(digest,{})
            cols={'deployment_id','observed_at','environment','signal','sample_count','window_start',c['check']['field']}
            if (not cols.issubset(t.get('columns',[])) or not t.get('id') or not t.get('capability')):
                raise ValueError('missing registered unmetered producer and required measurement columns for '+kind)
            c['templates'][kind]=dict(id=t['id'],adapter=t['adapter'],capability=t['capability'])


def marked_commits(config, shas, path, marker):
    """{commit: True/False whether its file holds the marker, None when the commit is unreadable}; two git calls for all of them."""
    shas=sorted(set(shas))
    def batch(mode, names):
        return subprocess.run(['git','--no-replace-objects','-C',str(config),'cat-file',mode],input='\n'.join(names).encode()+b'\n',
                              capture_output=True,timeout=20,check=True).stdout
    if not shas:
        return {}
    rows=batch('--batch-check',[name for sha in shas for name in (sha+'^{commit}',sha+':'+path)]).decode().splitlines()
    blob={sha:(None if rows[2*i].endswith(' missing') else '' if rows[2*i+1].endswith(' missing') else rows[2*i+1].split()[0])
          for i,sha in enumerate(shas)}
    wanted=sorted({b for b in blob.values() if b}); data=batch('--batch',wanted) if wanted else b''
    held,at={},0
    for name in wanted:
        end=data.index(b'\n',at); size=int(data[at:end].split()[2])
        held[name]=marker.encode() in data[end+1:end+1+size]; at=end+size+2
    return {sha:None if b is None else held.get(b,False) for sha,b in blob.items()}


def product_rollout_epoch(config=None, *, marker, path, allow_fetch=False):
    """Require the native publication transition; an authored date or an environment flag cannot grant migration."""
    import feature_criteria as fc
    config=Path(config or Path.home()/'.agents')
    log=fc.common(config)/'logs/refs/remotes/origin/main'
    server_fetch=False
    if allow_fetch:
        import config_home
        server_fetch=not config_home.is_home()[0]
    with log.open() as stream:
        entries=[re.fullmatch(r'([0-9a-f]{40}) ([0-9a-f]{40}) .+ (\d+) [+-]\d{4}\t(.+)',line.rstrip()) for line in stream]
    moves=[]
    for m in sorted((m for m in entries if m and m[1]!='0'*40), key=lambda m:int(m[3])):
        fetched=server_fetch and re.match(r'^(?:fetch|pull)(?:[ :]|$)',m[4])
        if m[4]=='update by push' or fetched:
            moves.append((m,fetched))
    has=marked_commits(config,{sha for m,_ in moves for sha in (m[1],m[2])},path,marker)
    for m,fetched in moves:
        if None in (has[m[1]],has[m[2]]):
            raise ValueError('publication file could not be read')
        if has[m[1]] or not has[m[2]]: continue
        if allow_fetch and subprocess.run(['git','--no-replace-objects','-C',str(config),'merge-base','--is-ancestor',m[1],m[2]],
                                         capture_output=True,timeout=3).returncode!=0: continue
        if fetched:
            commits=fc.git(config,'log','--reverse','--format=%H','-S'+marker,m[2],'--',path).splitlines()
            marked=marked_commits(config,commits,path,marker)
            times=[int(fc.git(config,'show','-s','--format=%ct',sha)) for sha in commits if marked[sha]]
            if not times or not 0 <= int(m[3])-min(times) <= 24*3600: continue
        return int(m[3])
    raise ValueError('the config publication that brought this in is not on record')


def product_plan(root, spec, session, recovery=None):
    """What success looks like for this branch: what its merge is checked against and what is read after its deploy. Changed in the open, whoever noticed."""
    import data_broker
    import feature_criteria as fc
    import math
    import monitoring_only
    repo = monitoring_only.origin_slug(root)
    if not repo or not session or not isinstance(spec,dict) or not isinstance(spec.get('owner'),str) or not spec['owner'].strip() or spec['owner'].strip().lower()=='simon':
        raise ValueError('an identified repository, session and existing post-deploy smoke owner are required')
    criteria = spec.get('criteria')
    if not isinstance(criteria,list) or not criteria:
        raise ValueError('register acceptance criteria and native measurement producers')
    ids, steps = set(), set()
    for c in criteria:
        if (not isinstance(c,dict) or any(not isinstance(c.get(k),str) or not c[k].strip() for k in
                ('id','criterion','signal','workflow','test','isolation_test','smoke_owner')) or
                not re.fullmatch(r'[\w.-]+',c['id']) or c['id'] in ids):
            raise ValueError('require unique criterion IDs and named workflow, test, isolation test, signal and smoke owner')
        if c['smoke_owner'] != 'deploy-tldr':
            raise ValueError('use the existing deploy-tldr smoke owner')
        if not re.fullmatch(r'\.github/workflows/[\w.-]+\.ya?ml',c['workflow']):
            raise ValueError('bind a repository Actions workflow')
        for key in ('test','isolation_test'):
            job,sep,step=c[key].partition('#')
            case=c.get(key+'_case','')
            if (not sep or not job or not step or c[key].startswith('junit:') or
                    not isinstance(case,str) or len(case)>256 or any(ch in case for ch in '\r\n')):
                raise ValueError('bind an executed job#step, optionally with the exact test case')
            identity=c['workflow'],c[key],case
            if any(identity[:2]==old[:2] and (not case or not old[2] or case==old[2]) for old in steps):
                raise ValueError('shared test steps need distinct attributable test case verdicts')
            steps.add(identity)
        ids.add(c['id'])
        if not all(type(c.get(k)) is int for k in ('cadence_seconds','deadline_seconds')) or not 300<=c['cadence_seconds']<=c['deadline_seconds']:
            raise ValueError('cadence must be at least 300 seconds and no longer than the deadline')
        check = c.get('check')
        if (not isinstance(check,dict) or not re.fullmatch('[a-zA-Z][a-zA-Z0-9_]*',str(check.get('field',''))) or
                check['field'] in ('sample_count','pr','deployment_id','promoted_sha','environment','observed_at') or
                check.get('op') not in ('eq','ge','le') or type(check.get('value')) not in (int,float,bool) or
                (type(check['value']) is bool and check['op']!='eq') or not math.isfinite(check['value'])):
            raise ValueError('require a measurable finite numeric or boolean predicate')
        producers = c.get('producers')
        if (not isinstance(producers,dict) or set(producers)!={'smoke','real-use'} or
                any(not re.fullmatch('[0-9a-f]{64}',str(x)) for x in producers.values()) or
                len(set(producers.values()))!=len(producers)):
            raise ValueError('bind distinct broker query digests for smoke, real use')
        path = Path(data_broker.LOG).resolve()
        if c.get('source','broker')!='broker':
            raise ValueError('product observations require the canonical signed broker result stream')
        stat = path.stat() if path.is_file() else None
        c.update(offset=stat.st_size if stat else 0,inode=stat.st_ino if stat else None,device=stat.st_dev if stat else None)
    product_producers(criteria)
    common = product_root(root)
    if recovery:
        with store_lock(common,blocking=False,attempts=1):
            missing=store_state(common)[0].get(recovery,{})
            if missing.get('repo')!=repo or missing.get('source')!='product' or not missing.get('landed_at') or missing.get('criteria'):
                raise ValueError('expected an outstanding unplanned merge in this repository')
            append_locked(common,dict(t='product-recovery',id=recovery,criteria=criteria,owner=spec['owner']))
            if missing.get('watch'):
                append_locked(common,dict(beside_watch(missing,missing.get('landed_at'),missing.get('merge_sha')),
                                          **({'delivery':missing['delivery']} if missing.get('delivery') else {})))
        return recovery
    branch,baseline = product_base(root)
    head=fc.git(root,'rev-parse','HEAD')
    main=product_main(root)
    base=fc.git(root,'merge-base',head,main)
    late=head!=base  # work came before the plan: it counts apart, never as planned
    if {c['id']:c['text'] for c in baseline['criteria']}!={c['id']:c['criterion'] for c in criteria}:
        raise ValueError('product plan must cover the complete accepted feature baseline')
    for c in criteria:  # the test workflow this plan trusts: the one before the work, or the one proposed when there was none
        known=subprocess.run(['git','-C',str(root),'rev-parse','-q','--verify',base+':'+c['workflow']],capture_output=True,text=True,timeout=3).stdout.strip()
        if (draft:=c.get('workflow_plan')) and not (late and known):
            staged=Path(root)/str(draft)
            if (not (Path(root)/'.context').resolve() in staged.resolve().parents or staged.is_symlink() or staged.suffix not in ('.yml','.yaml')
                    or not staged.is_file() or not 0<staged.stat().st_size<=256*1024):
                raise ValueError('workflow_plan is a YAML file under .context/ with the proposed test workflow')
            known=fc.git(root,'hash-object','--',str(staged))
        if not known:
            raise ValueError('the test workflow '+c['workflow']+' is new: put its proposed text under .context/ and name it as workflow_plan')
        c['workflow_blob']=known
    facts=[{k:v for k,v in c.items() if k not in ('offset','inode','device')} for c in criteria]
    generation = data_broker.digest([repo,branch,base,baseline['feature'],facts])
    ident = 'product-'+generation[:32]
    with store_lock(common,blocking=False,attempts=1):
        if ident not in store_state(common)[0]:
            append_locked(common,dict(t='open',id=ident,source='product',session=session,owner=spec['owner'],
                item='Verify shipped product criteria',next='Run the authorized Deploy TLDR smoke, then verify measured real use',
                repo=repo,branch=branch,feature=baseline['feature'],base=base,criteria=criteria,late=late,pr=''))
    register(common/'.context/intent-ledger.md')
    return ident


def native_case_pass(log,step,case):
    """Recognize a complete native runner verdict within this exact successful Actions step's timestamps."""
    start=_local(step.get('started_at'))
    end=_local(step.get('completed_at'))
    if not start or not end:
        return False
    hits=[]
    case=re.escape(case)
    for line in log.splitlines():
        stamp,_,text=line.partition(' ')
        at=_local(stamp)
        if not at or not start<=at<end+1:
            continue
        text=re.sub(r'\x1b\[[0-9;]*m','',text).strip()
        # pytest verbose, native TAP reporters, and Go's verbose testing output.
        match=re.fullmatch(case+r' (PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)(?:\s+\[\s*\d+%\])?',text)
        if match:
            hits.append(match[1]=='PASSED')
            continue
        match=re.fullmatch(r'(ok|not ok) \d+ - '+case+r'(?:\s+#\s*(SKIP|TODO).*)?',text,re.I)
        if match:
            hits.append(match[1].lower()=='ok' and not match[2])
            continue
        match=re.fullmatch(r'--- (PASS|FAIL|SKIP): '+case+r' \([\d.]+s\)',text)
        if match:
            hits.append(match[1]=='PASS')
    return hits==[True]


def product_ci_receipts(route,repo,head,criteria):
    """Resolve GitHub Actions check runs to the actual successful, completed job steps."""
    prefix='repos/'+repo
    checks=route(['api',prefix+'/commits/'+head+'/check-runs?per_page=100'])
    rows=checks.get('check_runs',[])
    if checks.get('total_count')!=len(rows):
        raise ValueError('incomplete current-head native check inventory')
    needed={(c['workflow'],c[k],c.get(k+'_case','')) for c in criteria for k in ('test','isolation_test')}
    logs={}
    result, runs = {}, {}
    for r in rows:
        if (r.get('head_sha')!=head or r.get('conclusion')!='success' or r.get('status')!='completed'
                or (r.get('app') or {}).get('slug')!='github-actions' or (r.get('app') or {}).get('id')!=15368
                or not any(step.partition('#')[0]==r.get('name') for _,step,_ in needed)):
            continue
        link=re.fullmatch(r'https://github\.com/'+re.escape(repo)+r'/actions/runs/(\d+)/job/(\d+)',r.get('details_url') or '',re.I)
        if not link:
            continue
        run_id,job_id=link.groups()
        if run_id not in runs:
            runs[run_id]=route(['api',prefix+'/actions/runs/'+run_id])
        run=runs[run_id]
        if (run.get('head_sha')!=head or run.get('event') not in ('pull_request','push') or
                (run.get('repository') or {}).get('full_name','').lower()!=repo.lower() or
                (run.get('head_repository') or {}).get('full_name','').lower()!=repo.lower()):
            continue
        job=route(['api',prefix+'/actions/jobs/'+job_id])
        if (str(job.get('run_id'))!=run_id or str(job.get('id'))!=job_id or job.get('head_sha')!=head
                or job.get('name')!=r.get('name') or job.get('conclusion')!='success'):
            continue
        for step in job.get('steps',[]):
            selector=job['name']+'#'+str(step.get('name',''))
            if step.get('conclusion')!='success' or step.get('status')!='completed' or not step.get('completed_at'):
                continue
            for key in sorted(k for k in needed if k[:2]==(run.get('path'),selector)):
                case=key[2]
                if case:
                    if job_id not in logs:
                        logs[job_id]=route.job_log(repo,job_id,time.monotonic()+5)
                    if not native_case_pass(logs[job_id],step,case):
                        continue
                if key in result:
                    raise ValueError('ambiguous native criterion step runs')
                result[key]=dict(job_id=job_id,run_id=run_id,workflow=key[0],step=step.get('number'),case=case,head=head)
    return dict(headRefOid=head,proofs=result)


def product_gate_not_applicable(root, repo, head, body):
    """The reason the acceptance row does not apply, or None. Only a repo whose default branch AND PR head
    hold no GitHub Actions workflow, with no plan cited, qualifies: its proof is the PR's local suite results.
    A repo with CI, a PR adding CI, a cited plan or any unreadable fact keeps the full row (fails closed).
    --full-tree: a plain ls-tree path counts from the folder the gate runs in, so a subfolder showed no workflow."""
    import feature_criteria as fc
    import monitoring_only
    if re.search(r'^Acceptance plan:',body,re.M) or not re.fullmatch('[0-9a-f]{40}',head or ''):
        return None
    try:
        if (monitoring_only.origin_slug(root) or '').lower()!=repo.lower():
            return None
        main=product_main(root)
        for ref in (main,head):
            names=fc.git(root,'ls-tree','--full-tree','-r','--name-only',ref,'--','.github/workflows').splitlines()
            if any(n.endswith(('.yml','.yaml')) for n in names):
                return None
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    return (f'{repo} has no GitHub Actions workflow on {main.rsplit("/",1)[-1]} or the head, so no executed '
            'CI step can prove a criterion; the Test matrix local suite results on this head are the proof')


def product_plan_waiver(body, ordered):
    """Why the plan-ID row reads N/A for a PR that cites no plan, or None: his logged merge order accepts the PR as built. A cited
    plan always keeps the full proof."""
    if re.search(r'^Acceptance plan:', body or '', re.M):
        return None
    if isinstance(ordered, dict) and ordered.get('standard_change'):
        return (f"Simon's standing order {ordered.get('id')} accepts every PR in its scope as built; "
                "no product plan was cited")
    return "Simon's logged merge order accepts the PR as built; no product plan was cited" if ordered else None


def product_unplanned(root, repo, pr, branch):
    """Why the plan-ID row reads N/A when nobody made a plan, or None when a plan or accepted criteria name this PR
    or its branch: then the PR owes the ID. Raises when the store, the criteria or the branch cannot be read, so the row
    fails. store_rows is not used here: it reads a broken store as an empty one."""
    import feature_criteria as fc
    import monitoring_only
    if not branch or (monitoring_only.origin_slug(root) or '').lower() != repo.lower():
        raise ValueError('the PR branch and its repository must be known to tell that it has no plan')
    rows = [row for _, row in record_sync.load(product_root(root), 'obligations')]
    if branch in fc.state(root)['branches'] or any(
            r.get('source') == 'product' and r.get('criteria') and r.get('repo', '').lower() == repo.lower()
            and (str(r.get('pr') or '') == str(pr) or r.get('branch') == branch) for r in rows):
        return None
    return f'no plan was ever made for this PR or its branch {branch}, so there is no ID to cite; its Test matrix is the proof'


def product_gate(root, repo, pr, head, body, fetch_checks):
    import feature_criteria as fc
    import monitoring_only
    match=re.findall(r'^Acceptance plan:\s*(product-[0-9a-f]{32})\s*$',body,re.M)
    if len(match)!=1:
        return ['Acceptance: cite the product plan ID']
    common=product_root(root)
    item=store_state(common)[0].get(match[0],{})
    branch,baseline=product_base(root)
    if (item.get('repo','').lower()!=repo.lower() or (monitoring_only.origin_slug(root) or '').lower()!=repo.lower()
            or item.get('branch')!=branch or baseline['feature']!=item.get('feature') or item.get('pr') not in ('',str(pr))
            or item.get('state')!='open' or {c['id']:c['text'] for c in baseline['criteria']}!={c['id']:c['criterion'] for c in item['criteria']}):
        return ['Acceptance: frozen plan and accepted native feature baseline must match the shipping branch']
    facts=fetch_checks(item['criteria'])
    if facts.get('headRefOid')!=head or fc.git(root,'rev-parse','HEAD')!=head or item['base']==head:
        return ['Acceptance: native test head and checkout must match the changed PR head']
    # A normal rebase can advance the first PR parent along the canonical default branch.
    parent=facts.get('first_parent','')
    def ancestor(a,b):
        return subprocess.run(['git','--no-replace-objects','-C',str(root),'merge-base','--is-ancestor',a,b],
                              capture_output=True,timeout=4).returncode==0
    if (not re.fullmatch('[0-9a-f]{40}',parent) or not ancestor(item['base'],parent)
            or not ancestor(parent,fc.git(root,'rev-parse',product_main(root))) or not ancestor(parent,head)):
        return ['Acceptance: first PR parent must be the frozen base or an authenticated default branch advance']
    proofs={}
    for c in item['criteria']:
        if fc.git(root,'rev-parse',head+':'+c['workflow'])!=c.get('workflow_blob'):
            return ['Acceptance: trusted test workflow changed since the plan was made']
        for key in ('test','isolation_test'):
            p=facts.get('proofs',{}).get((c['workflow'],c[key],c.get(key+'_case','')))
            if not p:
                return ['Acceptance: missing trusted executed '+key+' for '+c['id']]
            proofs[c['id']+'/'+key]=p
    with store_lock(common,blocking=False,attempts=1):
        current=store_state(common)[0][item['id']]
        if current.get('pr') not in ('',str(pr)) or current['state']!='open':
            return ['Acceptance: plan already bound or completed']
        if current.get('head')!=head or current.get('pr')!=str(pr):
            append_locked(common,dict(t='product-arm',id=item['id'],pr=str(pr),head=head,proofs=proofs))
    return []


class ProductEvidencePending(RuntimeError):
    """Transient source or read-route failure. Preserve the candidate offset."""


def product_deployment(route,repo,ident,sha):
    if type(ident) is not int or ident<=0:
        raise ValueError('invalid native deployment identifier')
    prefix=f'repos/{repo}/deployments/{ident}'
    deployment=route(['api',prefix])
    statuses=route(['api',prefix+'/statuses?per_page=1'])
    if (deployment.get('id')!=ident or deployment.get('sha')!=sha or
            str(deployment.get('environment','')).lower()!='production'):
        raise ValueError('native deployment does not identify this production build')
    if not statuses or statuses[0].get('state') in ('queued','pending','in_progress'):
        raise ProductEvidencePending('native deployment has no final status yet')
    if statuses[0].get('state')!='success' or not _local(statuses[0].get('created_at')):
        raise ValueError('production deployment was not successful')
    return _local(statuses[0]['created_at'])


def preceding_smoke(checks, use):
    """Only a same-deployment pass valid throughout the observed real-use interval admits it."""
    start=use.get('window_start')
    if not isinstance(start,(int,float)):
        return None
    smoke=[r for r in checks if r['kind']=='smoke' and r.get('deployment_id')==use.get('deployment_id')
           and r.get('promoted_sha')==use.get('promoted_sha') and r['at']<=use['at']]
    before=max((r for r in smoke if r['at']<=start),key=lambda r:(r['at'],r['result']=='fail'),default=None)
    if before and before['result']=='pass' and not any(r['result']=='fail' and start<r['at']<=use['at'] for r in smoke):
        return before
    return None


def verified_product_use(checks):
    if not checks:
        return None
    # Fail closed when tied source timestamps do not establish which observation came first.
    latest=max(checks,key=lambda r:(r['at'],r['result']=='fail',r['kind']=='smoke'))
    if latest['kind']=='real-use' and latest['result']=='pass':
        smoke=preceding_smoke(checks,latest)
        if smoke:
            return latest,smoke
    return None


def product_observe(root, ident, criterion, offset, *, native=None, background=False, deadline=None, route=None, stream_id=None):
    """Consume only an independently authenticated producer result and confirmed production deployment."""
    import data_broker
    import guarded_rollback
    import math
    import monitoring_only
    import outcome_verification
    common=product_root(root)
    item=store_state(common)[0].get(ident,{})
    repo=monitoring_only.origin_slug(root)
    c=next((c for c in item.get('criteria',[]) if c['id']==criterion),None)
    if not c or not c.get('producers') or not repo or repo!=item.get('repo'):
        raise ValueError('unavailable or legacy product measurement plan')
    source=Path(data_broker.LOG).resolve()
    if not source.is_file():
        raise ProductEvidencePending('native broker source unavailable')
    stat=source.stat()
    generation=[stat.st_dev,stat.st_ino]
    native_generation=[c.get('device'),c.get('inode')]
    if stream_id is not None and stream_id!=generation:
        raise ProductEvidencePending('broker source changed while reading a candidate')
    baseline=c['offset'] if stream_id is None and generation==native_generation and stat.st_size>=c['offset'] else 0
    bound=dict(live_log=str(source),offset=baseline,inode=stat.st_ino,device=stat.st_dev)
    raw,end,stat=outcome_verification.fresh_record(bound,offset)
    fact=json.loads(raw)
    kind=next((k for k,v in c['producers'].items() if v==fact.get('query_sha256')),None) if isinstance(fact,dict) else None
    if (not kind or not data_broker.verify_result_receipt(fact) or
            any(fact['template'].get(k)!=v for k,v in c['templates'][kind].items()) or
            data_broker.digest(fact['template'].get('query'))!=fact['query_sha256'] or
            not fact.get('provider') or not fact.get('route') or outcome_verification.TEST_EVIDENCE.search(raw)):
        raise ValueError('not an authenticated result of the frozen producer query')
    import connector_registry
    try:
        _,manifest,boundary=connector_registry.select(str(root),strict=True)
    except (OSError,ValueError,RuntimeError) as exc:
        raise ProductEvidencePending('product identity unavailable') from exc
    if manifest.get('project')!=fact.get('project') or boundary!=fact.get('boundary'):
        raise ValueError('broker evidence belongs to a different connector project or credential boundary')
    scope=fact.get('scope') or {}
    if scope.get('repo')!=repo or str(scope.get('original_pr',''))!=item.get('pr') or len(fact['result'])!=1:
        raise ValueError('wrong observed repository, PR or measurement cardinality')
    if deadline is None:
        deadline=time.monotonic()+12
    if native is None:
        try:
            route=route or guarded_rollback.github(root,'github.read',deadline=deadline)
            native=route(['api',f"repos/{repo}/pulls/{item['pr']}"])
        except (OSError,RuntimeError,ValueError,subprocess.SubprocessError) as exc:
            raise ProductEvidencePending('native merged PR unavailable') from exc
    row=fact['result'][0]
    merge=native.get('merge_commit_sha')
    sha=(scope.get('production_deployment') or {}).get('sha') or merge
    merged=_local(native.get('merged_at'))
    observed=_local(row.get('observed_at'))
    received=_local(fact.get('at'))
    if (not re.fullmatch('[0-9a-f]{40}',merge or '') or not re.fullmatch('[0-9a-f]{40}',sha)
            or merge!=scope.get('original_merge_sha') or native.get('head',{}).get('sha')!=item.get('head')
            or native.get('base',{}).get('repo',{}).get('full_name')!=repo or str(native.get('number'))!=item['pr']
            or row.get('environment')!='production' or not (merged and observed and received and merged<=observed<=received<=time.time())
            or (sha!=merge and subprocess.run(['git','--no-replace-objects','-C',str(root),'merge-base','--is-ancestor',merge,sha],
                                              capture_output=True,timeout=3).returncode)):
        raise ValueError('production measurement does not bind the merged and promoted commit or time window')
    try:
        route=route or guarded_rollback.github(root,'github.read',deadline=deadline)
        deployed=product_deployment(route,repo,row.get('deployment_id'),sha)
    except (OSError,RuntimeError,subprocess.SubprocessError) as exc:
        raise ProductEvidencePending('verified native production deployment unavailable') from exc
    start=_local(row.get('window_start'))
    if (not start or not merged<=deployed<=start<=observed or row.get('signal')!=c['signal'] or
            type(row.get('sample_count')) is not int or row['sample_count']<=0):
        raise ValueError('measurement requires post-deploy observations of the frozen signal')
    rule=c['check']
    actual=row.get(rule['field'])
    wanted=rule['value']
    if type(actual) not in (int,float,bool) or not math.isfinite(actual) or (type(actual) is bool)!=(type(wanted) is bool):
        raise ValueError('producer did not return the declared finite measurement')
    passed=actual==wanted if rule['op']=='eq' else actual>=wanted if rule['op']=='ge' else actual<=wanted
    result='pass' if passed else 'fail'
    digest=data_broker.digest(fact)
    with store_lock(common,blocking=False,attempts=1):
        current=store_state(common)[0].get(ident,{})
        saved=[r for r in current.get('checks',[]) if r['criterion']==criterion]
        if current.get('head')!=item.get('head') or any(r.get('sha256')==digest for r in saved):
            raise ValueError('superseded head or already consumed evidence')
        use=dict(at=observed,window_start=start,deployment_id=row['deployment_id'],promoted_sha=sha)
        if kind=='real-use' and not preceding_smoke(saved,use):
            raise ProductEvidencePending('waiting for a passing smoke applicable to the real-use window')
        return append_locked(common,dict(t='product-check',id=ident,criterion=criterion,kind=kind,result=result,at=observed,
            detected_at=time.time(),window_start=start,deployed_at=deployed,deployment_id=row.get('deployment_id'),sha256=digest,query_sha256=fact['query_sha256'],
            end=end,inode=stat.st_ino,device=stat.st_dev,promoted_sha=sha,evidence='broker:'+digest))


DELIVERY_FROM = 1797872400  # 2026-12-22T00:00+07:00: older merges without a plan stay `not_observed`, never backfilled
DEPLOY_WAIT_S = 2*3600     # a merge whose deploy has no result by then is reported
SMOKE_WAIT_S = 36*3600     # covers a Smoke line that reads the next day's scheduled run
DELIVERY_READS = 6         # GitHub deploy reads per tick; the rest wait for the next one
WATCH_CHECKS_MIN = (15,60,120,240,480)   # after the deploy: references/git-pr-deploy.md § Guarded rollout
WATCH_LATE_S = 30*60       # a due check nobody read by then is reported; covers the :20-:35 quiet window and one queue pass
WATCH_CLASSES = ('hard','srm','soft','shared')   # the verdicts of § Guarded rollout, steps 1-4; only the first two can lead to a revert
AGENT_CONFIG = re.compile(r'^\.(?:agents|claude|codex|cursor)/')


def tldr_smokes(body):
    """The Smoke lines of a PR's Deploy TLDR, in order; [] when it has none."""
    section=_sibling('pr_landing_gate','pr-landing-gate.py').sections(body or '')[0].get('Deploy TLDR','')
    lines=(re.sub(r'^(?:[\s>*+\-\d.)]|\[[ xX]\])+','',line.replace('`','')).replace('**','').strip() for line in section.splitlines())
    return [line[:300] for line in lines if re.match(r'smoke\b',line,re.I)]


# ---- what is left after a merge (references/git-pr-deploy.md § What is left after a merge)
AFTER_MERGE = 'after-merge'                              # the source of one step row
AFTER_MERGE_AREA = 'after-merge'                         # the Sub-orchestrator area that owns every step and watch
AFTER_MERGE_OWNER = 'sub-orchestrator:' + AFTER_MERGE_AREA  # the role: a terminal number ends with its session
STEP_FROM = 1797872400      # 2026-12-22T00:00+07:00: the oldest merge whose further steps are opened
STEP_DUE_S = DEFAULT_WITHIN_H*3600
CALLED_DONE_S = 3*86400     # the daily check looks at merges of the last three days
AFTER_MERGE_GAP_S = 600     # steps and checks fall due one by one: at most one message in ten minutes
STEP_ITEM = re.compile(r'(?m)^ {0,2}\d{1,2}[.)][ \t]+')
STEP_PROOF = re.compile(r'^[\s*+>`\-]*(?:\[[ xX]\][\s*`]*)?(check|smoke|rollback)\b', re.I)
# A numbered item that only says how to undo the release, however it begins (31 Dec 2026: 3 of 101 step rows were made from one).
STEP_UNDO = re.compile(r'^[\s*_`]*(?:to (?:roll (?:it |this )?back|undo|revert)\b|if\b[^.]*\b(?:revert|roll (?:it |this )?back)\b)', re.I)
MISSING_KEY = re.compile(r'(?i)^missing key:\s*([^|]+)\|([^|]+)\|([^|]+)\|(.+)$')  # references/git-pr-deploy.md § Merge before the key is there
STEP_TICKED = re.compile(r'^[\s*]*(?:\[[xX]\]|✅|~~)')
STEP_VERB = re.compile(r'(?i)^(?:tell|reply|respond|answer|send|message|dm|email|notify|announce|post|publish|submit|paste|update|set|'
                       r'turn|switch|flip|enable|disable|deploy|release|run|backfill|fill|remove|delete|close|watch|check|verify|add|arm|'
                       r'upload|invite|clean)\b')
STEP_LEAD = re.compile(r"(?i)^(?:(?:please|pls|can you|could you|ok|okay|after that|after the merge|after deploy|"
                       r"(?:once|when) (?:it(?:'?s| is) )?(?:done|deployed|live|merged))\b[ ,]*)+")
AFTER_IT = re.compile(r"(?i)\s*\b(?:once|when|after)\b(?:\s+(?:the|this|that|it|it'?s|is))*\s+(?:merg(?:e|ed|ing)?|land(?:ed|ing)?)\b.*$")


def step_words(line):
    return ' '.join(re.sub(r'[`*]|\[[ xX]\]', '', line).split())


def tldr_steps(body):
    """[{'text','proof'}]: the numbered Deploy TLDR steps that are neither the merge itself nor ticked. Smoke lines are
    read by tldr_smokes: the merged PR's own row carries them and its watch."""
    section=_sibling('pr_landing_gate','pr-landing-gate.py').sections(body or '')[0].get('Deploy TLDR','')
    out=[]
    for block in STEP_ITEM.split(re.sub(r'```.*?(?:```|\Z)','',section,flags=re.S))[1:]:
        text,check=[],''
        first=block.split('\n',1)[0]
        if STEP_PROOF.match(first) or STEP_UNDO.match(first):
            continue  # "Smoke ...", "Rollback ...", "To roll back ..." as a numbered item of its own
        for n,line in enumerate(block.splitlines()):
            if n and line and not line[0].isspace():
                break  # prose after the list
            proof=STEP_PROOF.match(line)
            if proof:
                if proof[1].lower()=='check' and not check:
                    check=step_words(line.strip(' -+>'))
            elif line.strip():
                text.append(line)
        if not text or STEP_TICKED.match(text[0]):
            continue
        said=step_words(' '.join(x.strip(' -+>') for x in text))
        if said and not re.match(r'(?i)(?:then )?(?:merge|squash|queue|enqueue)\b',said):
            out.append(dict(text=said[:200],proof=check[:200]))
    for line in section.splitlines():
        named=MISSING_KEY.match(step_words(line.strip(' -+>')))
        if named:
            key,who,where,works=(x.strip(' .') for x in named.groups())
            out.append(dict(text=f'Remind {who} to add the key {key} ({where}), once a day until it is there'[:200],proof=('the key works: '+works)[:200]))
    return out


def further_steps(quote):
    """The parts of his merge sentence that the merge does not do: "merge and tell X", "merge, 25%". A part counts when it
    starts with an act or names a share; a condition on the merge ("but ensure ...", "if ...") is none."""
    text=re.sub(r'https?://\S+|/sk:[\w-]+|(?<!\w)#\d+|[`*"“”]',' ',str(quote or ''))
    out=[]
    for part in re.split(r'(?i)\band\b|\bthen\b|\balso\b|[,;\n]|[.!?](?:\s|$)',text):
        part=AFTER_IT.sub('',STEP_LEAD.sub('',' '.join(part.split()).strip(' .:-'))).strip()  # "tell X once merged" is "tell X"
        if re.search(r'(?i)\b(?:merg\w*|land)\b',part) or re.fullmatch(
                r'(?i)(?:deploy|release|close|check|verify)(?: (?:it|them|this|that|all|now|too))*',part):
            continue
        if STEP_VERB.match(part) or re.search(r'(?<![\w.])\d{1,3} ?%',part):
            out.append(part[:200])
    return out


def expected_steps(quotes, listed):
    """[(text, proof)] of one merged PR, each once: what his sentences hold beside the merge, then its Deploy TLDR."""
    found={}
    for quote in quotes:
        for text in further_steps(quote):
            proof=proof_for(text,'a link or a read that shows this step itself')
            found.setdefault(' '.join(re.findall(r'\w+',text.lower())),(text,proof))
    for step in listed or []:
        found.setdefault(' '.join(re.findall(r'\w+',step['text'].lower())),
                         (step['text'],step.get('proof') or 'a link or a read that shows this step itself'))
    return list(found.values())


def step_id(number, text):
    return f"after-merge-{number}-"+hashlib.sha256(' '.join(re.findall(r'\w+',text.lower())).encode()).hexdigest()[:8]


def merge_orders(root):
    """{PR number: his merge orders that name it} from the project's decision ledger. An unreadable ledger is {}."""
    try:
        import decision_ledger
        orders=decision_ledger.replay(Path(root)).values()
        found={}
        for d in orders:
            if d.get('action')=='merge' and d.get('pr') and d.get('status') not in ('cancelled','superseded'):
                found.setdefault(str(d['pr']),[]).append(d)
        return found
    except Exception:  # noqa: BLE001 - the steps of the Deploy TLDR are still opened
        return {}


def merged_items(items, now, since):
    """One merged-PR row per number, merged since then: the row that carries the delivery read."""
    return [i for i in ours(items.values()) if i.get('source')=='product' and not i.get('criteria') and i.get('landed_at')
            and i['landed_at']>=max(STEP_FROM,now-since)]


def open_after_merge(root, now):
    """Each further step of a merged PR becomes its own row, once: the merge closes his order, never these."""
    orders=merge_orders(root)
    with store_lock(root,blocking=False,attempts=1):
        items=product_state(root)
        for item in merged_items(items,now,MAX_AGE_S):
            quotes=[d.get('quote','') for d in orders.get(item['pr'],[])]
            for text,proof in expected_steps(quotes,(item.get('delivery') or {}).get('steps')):
                ident=step_id(item['pr'],text)
                if ident in items:
                    continue
                items[ident]=append_locked(root,dict(
                    t='open',id=ident,source=AFTER_MERGE,session='',repo=item['repo'],pr=item['pr'],owner=AFTER_MERGE_OWNER,
                    item=f"Step after the merge of #{item['pr']}: {text}",due=item['landed_at']+STEP_DUE_S,ts=item['landed_at'],
                    proof=proof,evidence='',next_check_at=item['landed_at']+STEP_DUE_S,
                    next=(f"Do it or get it from him, then: obligations.py close {ident} --evidence \"...\". Proof: {proof}. "
                          'The merge is no proof. Nothing goes out in his name without its own yes.')))


def open_missing_line(root, repo, pr, what, now=None):
    """A line his merge order let the gate pass without becomes a row of its own, once: add it after the merge."""
    import monitoring_only
    common=product_root(root)
    if (monitoring_only.origin_slug(root) or '').lower()!=repo.lower():
        raise ValueError('this checkout is not '+repo)
    now=time.time() if now is None else now
    ident=step_id(str(pr),'missing line '+what)
    with store_lock(common):
        if ident not in store_state(common)[0]:
            append_locked(common,dict(
                t='open',id=ident,source=AFTER_MERGE,session='',repo=repo,pr=str(pr),owner=AFTER_MERGE_OWNER,
                item=f'Add the missing "{what}" line to the PR text of #{pr}',due=now+STEP_DUE_S,ts=now,proof='the line in the PR body',
                evidence='',next_check_at=now+STEP_DUE_S,
                next=(f'Skill ship-pr, section The Money line: write it in the body of #{pr}, then: obligations.py close {ident} '
                      '--evidence "...". The merge is no proof.')))
    return ident


ON_THE_PR = re.compile(r'/pull/\d+\S*#(?:issuecomment|discussion_r|pullrequestreview)')  # a sent comment, read back


def merge_only(evidence, also=()):
    """Whether a proof says no more than that the PR was merged or deployed."""
    if ON_THE_PR.search(str(evidence or '')):
        return False
    words=re.sub(r'https?://github\.com/\S+/pull/\d+\S*|#\d+|\b[0-9a-f]{7,40}\b',' ',str(evidence or '').lower())
    return not set(re.findall(r'[a-z]{2,}',words))-set(
        'merged merge landed pr sha commit in on to main master ci green at was is it the done closed deployed deploy live queue'.split())-set(also)


DONE_WORDS = ('finished finish completed complete resolved fixed handled shipped works working everything all now already successfully ok okay yes '
              'task ask step this that and has have been be are were we my fully told sent posted did checked verified tested looked them him her with by').split()
WITHDRAWN = re.compile(r'\s*withdrawn\b[\s:,.-]*(.*)', re.I | re.S)
WHEN_SAID = re.compile(r'\b\d{4}-\d\d-\d\d\b|\b\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*(?: \d{4})?\b|\b\d{1,2}:\d{2}\b')
NAMES_FILE = re.compile(r'(?:^|[\s`(])(?:~|\.{1,2})?/[\w.-]+|\b[\w-]+\.(?:md|py|sh|json\w?|tsx?|jsx?|sql|html|csv|txt|log|png|jpe?g|mp4|pdf)\b')


def outlives_merge(row):
    """Whether something of this row is left once its pull request merged: the merge closes only what the merge itself was."""
    text = str(row.get('item') or '') + ' ' + str(row.get('next') or '')
    said = row.get('source') in ('promise', 'request', 'relayed', 'simon', 'subagent-typed') and (
        [row.get('next') or ''] if row.get('said') else []) + further_steps(row.get('item'))
    return bool(row.get('source') == AFTER_MERGE or row.get('after') or row.get('said') and (not MERGES.match(row.get('next') or '') or MORE_ACTS.search(row['next'])) or 'DATA REQUEST' in text.upper() or LONG_RUNNING.search(text)
                or said and any(SENDS.match(x) for x in said)
                or row.get('source') == 'handoff' and OUTLIVES_MERGE.search(f"{row.get('report') or ''} {row.get('item') or ''}"))


PUT_BY_PROGRAM = ('handoff', 'pr-question')  # rows whose pull request is their subject; every other source is somebody's own words
ENDS_AT_MERGE = re.compile(r'\b(?:merg(?:e|es|ed|ing)|lands?|landed|review(?:s|ed|ing)?|ready)\b', re.I)  # work on a pull request that is over once it merged


def merge_ends(row, ended=None):
    """Whether the end of its pull request, at ENDED, is also the end of this row. A report about a pull request ends with it, unless
    somebody put it off to a date or noted its next step after the merge. A row in somebody's own words ends only when those words are
    the merge itself and no older than it: a follow-up that names a merged pull request was hidden the moment it was added (28 Dec 2026)."""
    if outlives_merge(row) or row.get('quiet_until'):
        return False
    noted = bool(ended and (row.get('since') or row.get('ts') or 0) > ended)
    if row.get('source', 'handoff') in PUT_BY_PROGRAM:
        return not (noted and row.get('state') == 'blocked')
    words = f"{row.get('item') or ''} {row.get('next') or ''}"
    return not noted and bool(ENDS_AT_MERGE.search(words)) and not OUTLIVES_MERGE.search(words)


def unproven(evidence, row=None):
    """Why this closes nothing, or ''. A commit, a link, a file, a number that was read or a fact counts; "done" does not, nor
    the same words as the ask."""
    text, row = str(evidence or ''), row or {}
    gone = WITHDRAWN.match(text)
    if gone:
        return '' if len(gone[1].split()) > 1 else 'withdrawn needs its reason: "withdrawn: <why>"'
    if merge_only(WHEN_SAID.sub(' ', text), DONE_WORDS):
        if not EVIDENCE.search(text):
            return 'it only says that it is done'
        return 'the merge or deploy is no proof of what comes after it' if outlives_merge(row) else ''
    if EVIDENCE.search(text) or NAMES_FILE.search(text) or re.search(r'\d', WHEN_SAID.sub(' ', text)):
        return ''
    asked = {w[:4] for w in re.findall(r'[a-z]{2,}', str(row.get('item') or '').lower())}
    left = ' '.join(w for w in re.findall(r'[a-z]{2,}', text.lower()) if w[:4] not in asked)
    return 'it only says that the ask is done' if merge_only(left, DONE_WORDS) else ''


def after_merge_incidents(root, now):
    """The health list's lines: a merge of the last three days with a further step that has no row and no proof (goal 0),
    and a step still open 30 minutes after it was due."""
    orders,items=merge_orders(root),product_state(root)
    missed,late={},{}
    for item in merged_items(items,now,CALLED_DONE_S):
        quotes=[d.get('quote','') for d in orders.get(item['pr'],[])]
        for text,_ in expected_steps(quotes,(item.get('delivery') or {}).get('steps')):
            row=items.get(step_id(item['pr'],text))
            if not row or row['state']=='closed' and merge_only(row.get('evidence')):
                missed.setdefault(item['pr'],item['landed_at'])
    for row in ours(items.values()):
        if row.get('source')==AFTER_MERGE and row['state']=='open' and now>row['due']+WATCH_LATE_S:
            late.setdefault(row['pr'],row['due'])
    return [dict(id=f"{what}:#{number}",why=f"#{number} {what}",failed_at=at,detected_at=now)
            for what,some in (('has a further step without a row or a proof',missed),('step after its merge is past due',late))
            for number,at in sorted(some.items())]


def after_merge_tell(root, send, now):
    """One message to the after-merge Sub-orchestrator for what fell due: each step and each watch check is named once."""
    told,last={k for r in store_rows(root) if r.get('t')=='after-merge-told' for k in r['keys']},0
    for r in store_rows(root):
        if r.get('t')=='after-merge-told':
            last=r['ts']
    if now-last<AFTER_MERGE_GAP_S:
        return 0
    due,rows=[],ours(store_state(root)[0].values())
    carried=still_open(rows)
    for row in rows:
        if row.get('source')==AFTER_MERGE and row['state']=='open' and now>=row['due']:
            due.append((row['id'],f"- {row['id']} | {row['item'][:160]}"))
        elif row.get('source')=='product' and row['state']=='open' and (row.get('delivery') or {}).get('watch'):
            check,_=watch_state(row['delivery'])
            if check and now>=check:
                due.append((f"{row['id']}@{check}",f"- #{row['pr']} | watch check {watch_label(row['delivery'],check)} on production{hang_on(carried.get(row['pr'],[]))}"))
    due=[d for d in due if d[0] not in told]
    if not due:
        return 0
    from shlex import quote
    text='\n'.join([f'[from obligation safety net] {len(due)} steps or checks after a merge are due. They belong to the after-merge '
                    "Sub-orchestrator, not to the Orchestrator's own work. Close a step only with proof of the step itself.",
                    *[line for _,line in due[:20]],*([f'- and {len(due)-20} more'] if len(due)>20 else []),
                    'Each with its brief: python3 ~/.agents/bin/obligations.py open --all --root '+quote(str(root))])
    if send(root,text,AFTER_MERGE_OWNER) is False:
        return 0  # nothing was typed: the next pass tries again
    store_add(root,dict(t='after-merge-told',ts=now,keys=[k for k,_ in due]))
    return len(due)


def local_install(root,sha):
    """The deploy of a repo that no workflow deploys: this computer runs it, and its own check passed at a commit that holds
    the merge (bin/repo_freshness.py `after`)."""
    import repo_freshness
    main=repo_freshness.main_root(Path(root))
    live=repo_freshness.installed(main,sha) if main else {}
    return dict(state='success',run='local install',sha=live['sha'],at=live['at']) if live else None


def merge_deploy(route,repo,sha,merged_at,branch):
    """The deploy of `branch` that carried a merge: its own push, else the first later push that contains it and whose
    deploy runs all succeeded (a merge queue pushes a batch once; a fix-forward replaces a failed deploy).
    {'state': success|failure|pending|none|no-workflow, 'run', 'sha', 'at'}."""
    from urllib.parse import quote
    base=quote(branch,safe='')
    def deploys(query):
        runs=route(['api',f'repos/{repo}/actions/runs?event=push&branch={base}&{query}&per_page=100']).get('workflow_runs',[])
        return [r for r in runs if 'deploy' in (str(r.get('name'))+' '+str(r.get('path'))).lower()]
    def fact(state,run):
        return dict(state=state,run=run['id'],sha=run['head_sha'],at=_local(run.get('updated_at')))
    def verdict(runs):
        bad=next((r for r in runs if r.get('conclusion') in ('failure','timed_out','startup_failure','action_required')),None)
        if bad:
            return fact('failure',bad)
        if any(r.get('status')!='completed' for r in runs):
            return dict(state='pending')
        good=[r for r in runs if r.get('conclusion')=='success']
        return fact('success',good[0]) if good and all(r.get('conclusion') in ('success','skipped','neutral') for r in runs) else dict(state='none')
    own=verdict(deploys('head_sha='+sha))
    if own['state'] in ('success','pending'):
        return own
    since=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(merged_at))
    later={}
    for run in sorted(deploys('created=%3E%3D'+since),key=lambda r:r['created_at']):
        if run['head_sha']!=sha:
            later.setdefault(run['head_sha'],[]).append(run)
    # Prefer pushes that look complete; at most three are confirmed, each against every deploy run of its own commit.
    order=sorted(later,key=lambda head:verdict(later[head])['state']!='success')
    carried=None
    for head in order[:3]:
        if route(['api',f"repos/{repo}/compare/{sha}...{head}?per_page=1"]).get('status')!='ahead':
            continue
        found=verdict(deploys('head_sha='+head))
        if found['state']=='success':
            return found
        carried=carried or (found if found['state']!='none' else None)
    if own['state']=='failure' or carried:
        return own if own['state']=='failure' else carried
    flows=route(['api',f'repos/{repo}/actions/workflows?per_page=100']).get('workflows',[])
    has=any('deploy' in (str(w.get('name'))+' '+str(w.get('path'))).lower() for w in flows)
    return own if has or not flows else dict(state='no-workflow')


def plan_watch(item,pull,deploy,route,now):
    """The post-deploy watch of one merged PR: {'on': False, 'why'}, or its check times counted from the deploy, its
    deadline and the session whose native merge the guarded rollback can bind. Set once, then kept."""
    saved=(item.get('delivery') or {}).get('watch')
    if saved and (not saved['on'] or saved.get('checks')):
        return saved
    if not saved:
        author=str((pull.get('user') or {}).get('login') or '').casefold()
        if not author or author!=str(getattr(route,'login','') or '').casefold():
            return dict(on=False,why='another author')
        files=route(['api',f"repos/{item['repo']}/pulls/{item['pr']}/files?per_page=100"])
        names=[n for f in files for n in (f.get('filename'),f.get('previous_filename')) if n]
        quiet=_sibling('pr_landing_gate','pr-landing-gate.py').CATCH_UP_PATH
        if names and len(files)<100 and all(quiet.search(n) or AGENT_CONFIG.match(n) for n in names):
            return dict(on=False,why='docs, tests, CI or agent config only')
    if deploy.get('state')!='success':
        return dict(on=True)
    import guarded_rollback
    since=int(deploy.get('at') or now)
    checks=[since+60*m for m in WATCH_CHECKS_MIN]
    session=next((r['session_id'] for r in reversed(guarded_rollback.signed_rows(guarded_rollback.MERGES))
                  if str(r.get('repo')).lower()==item['repo'].lower() and str(r.get('pr'))==str(item['pr'])
                  and r.get('head')==item.get('head')),'')
    return dict(on=True,since=since,checks=checks,deadline=checks[-1]+WATCH_LATE_S,session=session)


def same_read(a,b):
    """A retry: the same reader, source, window and verdict as a read on record. It is kept once."""
    return all(str(a.get(k) or '').casefold().split()==str(b.get(k) or '').casefold().split()
               for k in ('reader','source','window','result','kind'))


def standing_fails(delivery):
    """The unbroken run of hard and srm fails at the end of the reads. A pass, or a soft or shared read, ends it: that
    reader looked and disagrees. A thin sample decides nothing."""
    run=[]
    for r in reversed(delivery.get('watched') or []):
        if r['result']=='not-enough-data':
            continue
        if r['result']!='fail' or r.get('kind') not in ('hard','srm'):
            break
        run.insert(0,r)
    return run


def confirmed_fail(run):
    """True when two reads of the run have another reader AND another source. One terminal or session is one reader."""
    words=lambda r,k: str(r.get(k) or '').casefold().split()  # noqa: E731
    return any(words(a,'reader') and words(b,'reader') and not set(words(a,'reader')) & set(words(b,'reader'))
               and words(a,'source') and words(b,'source') and words(a,'source')!=words(b,'source')
               for i,a in enumerate(run) for b in run[i+1:])


SHELL_WORD = re.compile(r"""(?<!\S)\d+(?=[<>])|(?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|[^\s'"\\();<>|&])+|<<|[();<>|&\n]|[^\S\n]+|(.)""",re.S)


def ran_read(command,read,number):
    """True when one simple command of this shell text runs product-watch for this PR with this read's own values. Words
    are taken with their quotes, so a printed, echoed or pasted command is none, nor is an older read of that session."""
    import shlex
    flat=lambda v: ' '.join(str(v or '').split())  # noqa: E731
    runs=[[]]
    for found in SHELL_WORD.finditer(command):
        word=found[0]
        if found[1] or word=='<<':   # an open quote, or a pasted text begins: what follows is no command line
            break
        if word in tuple('();<>|&\n'):
            runs.append([])
        elif word.strip() and command[found.end():found.end()+1] not in tuple('<>'):   # not the 2 of `2>&1`
            runs[-1].append(''.join(shlex.split(word)))
    for run in runs:
        while run and re.fullmatch(r'[A-Za-z_]\w*=.*',run[0],re.S):
            run=run[1:]
        if run and re.fullmatch(r'(?:.*/)?python3?(?:\.\d+)?',run[0]):
            run=run[1:]
        if len(run)<3 or Path(run[0]).name!='obligations.py' or run[1]!='product-watch':
            continue
        given,alone,rest={},[],iter(run[2:])
        for word in rest:
            name,has,value=word.partition('=')
            if word.startswith('--'):
                given[name[2:]]=value if has else next(rest,'')
            else:
                alone.append(word)
        if (alone==[str(number)] and flat(given.get('source'))[:300]==flat(read.get('source'))
                and flat(given.get('window'))[:100]==flat(read.get('window'))
                and given.get('result')==read.get('result') and given.get('class','')==(read.get('kind') or '')):
            return True
    return False


def read_in_transcript(read,number):
    """True when the reader's own native transcript holds the command that recorded this read. The shell's terminal and
    session are plain variables a worker can set; the transcript of another session is not something it writes."""
    import human_record
    for sid in str(read.get('reader') or '').split():
        if not re.fullmatch(r'[A-Za-z0-9-]{8,}',sid):
            continue
        projects=Path.home()/'.claude'/'projects'
        rollout=human_record._codex_rollout(sid)
        for path in [*projects.glob(f'*/{sid}.jsonl'),*projects.glob(f'*/{sid}/subagents/*.jsonl'),*([Path(rollout)] if rollout else [])]:
            with open(path,encoding='utf-8',errors='replace') as lines:
                for line in lines:
                    if 'product-watch' not in line:
                        continue
                    try:
                        row=json.loads(line)
                    except ValueError:
                        continue
                    content=(row.get('message') or {}).get('content')
                    calls=[(c.get('input') or {}).get('command') for c in content if isinstance(c,dict) and c.get('type')=='tool_use'] if isinstance(content,list) else []
                    item=row.get('payload') or {}
                    if item.get('type')=='function_call':
                        try:
                            args=json.loads(item.get('arguments') or '{}')
                            calls.append(args.get('cmd') or args.get('command'))
                        except (ValueError,TypeError,AttributeError):
                            pass
                    for call in calls:
                        if ran_read(str(call or ''),read,number):
                            return True
    return False


def watch_hold_state(delivery,run):
    """What the hold check said after the last fail: '' for no hold, the reason, or None when nobody asked since."""
    hold=delivery.get('hold') or {}
    return hold.get('why') if run and hold.get('at',0)>=run[-1]['at'] else None


def watch_state(delivery):
    """(time of the next check or None, the hard or srm fail still standing or None). One read covers every check due
    before it."""
    last=max((r['at'] for r in delivery.get('watched') or []),default=0)
    run=standing_fails(delivery)
    return (next((c for c in (delivery.get('watch') or {}).get('checks') or [] if c>last),None),run[-1] if run else None)


def watch_failed_text(item):
    """What a standing fail asks for, and of whom. Only two readers, two sources and no hold ever ask for a revert."""
    delivery,number=item['delivery'],item['pr']
    run=standing_fails(delivery)
    hold_cmd=f'python3 ~/.agents/bin/obligations.py product-hold {number}'
    said='; '.join(f"{r['kind']} by {r['reader']} from {r['source'][:80]}: {r['evidence'][:120]}" for r in run[-3:])
    text=f'This watch FAILED. Read so far: {said}. '
    if not confirmed_fail(run):
        return text+('A second reading is still due, by another reader AND from another source. The queue worker takes it and classes it by '
                     'references/git-pr-deploy.md § Guarded rollout, steps 1-3: hard, srm, soft or shared (a provider outage or an equal drop '
                     'in the control is shared). Change nothing on production. ')
    why=watch_hold_state(delivery,run)
    if why is None:
        return text+f'Two readers agree. Change nothing on production before the hold check has answered: {hold_cmd}. '
    if why:
        return text+f'Two readers agree, but it is on hold: {why}. Change nothing on production. Report the failure and what holds it. Ask again with: {hold_cmd}. '
    hold=delivery['hold']
    session=hold.get('session') or (delivery.get('watch') or {}).get('session')
    actor=(f"Session {session}{' on '+hold['machine'] if hold.get('machine') else ''}, which merged the PR by its native record, or the Orchestrator" if session and delivery['hold'].get('owned') else
           (f'A merge record names session {session}, but its native proof is missing' if session else 'No merge record names a session')+
           ', so only the Orchestrator, and only after '
           f'`gh api repos/{item["repo"]}/pulls/{number} --jq .merged_by.login` names our own account,')
    return text+('CONFIRMED by two readers, and nothing holds it. Queue worker: prepare the revert PR by references/git-pr-deploy.md § Guarded '
                 f'rollback authority and stop there, no switch and no merge. {actor} sets the named switch to 0. With no switch, or when it '
                 "still fails at 0, the same one merges that revert at once through the normal queue, under Simon's standing rollback order. "
                 f'Directly before each of the two steps run {hold_cmd}: any answer but "no hold" stops it. Then report what broke, what was '
                 'done and how to bring it back. ')


def watch_label(delivery,check):
    return '+%d min' % ((check-delivery['watch']['since'])//60)


def watch_next(item,check,failed):
    """The due check of a watch as one brief a worker can run without asking."""
    delivery,number=item['delivery'],item['pr']
    watch=delivery['watch']
    record=(f'python3 ~/.agents/bin/obligations.py product-watch {number} --result pass|fail|not-enough-data '
            '--source "<query or log read>" --window "<from>/<to>" --evidence "<counts and baseline>", and on a fail --class hard|srm|soft|shared')
    bad=watch_failed_text(item) if failed else ''
    if check is None:
        return bad+'Record each new reading: '+record
    at=watch['checks'].index(check)+1
    scope=dict(repo=item['repo'],original_pr=int(number),original_merge_sha=item.get('merge_sha'),session_id=watch.get('session') or None,
               exposed_at=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(watch['since'])),mitigation_mode='manual')
    return (f"{bad}Watch check {watch_label(delivery,check)} ({at} of {len(watch['checks'])}) of {item['repo']}#{number}. Read production "
            'read-only, outside :20-:35: references/git-pr-deploy.md § Live request path after every switch flip, steps 1-2, for what the PR '
            'changed, judged by § Guarded rollout against the same hour before the deploy. '
            'Count too, for each button and step on the screens it changed, how many of the people who saw it got past it. '
            'For each rollout template registered for this PR '
            f'send DATA REQUEST query template:<id> with checkpoint-minutes {watch_label(delivery,check)[1:-4]} (references/connectors-setup.md '
            f'§ Remote data requests); its signed result reaches bin/guarded_rollback.py by itself, which alone decides. Scope: {json.dumps(scope)}. '
            f'Then record: {record}')


# What no user ever gets, by place or by the name of a test. A list of what IS quiet: a folder of pages may be called docs or test, and a
# text file may be a page, so whatever is not named here is product and waits for its smoke.
NO_PRODUCT=re.compile(r'^(?:docs?|dev-docs|adr|tests?|\.github|\.circleci)/|^[^/]+\.md$|(?:^|/)(?:README|CLAUDE|AGENTS|ABOUT|CHANGELOG)\.md$'
                      r'|(?:^|/)(?:__tests__|e2e)/|(?:^|/)test_[^/]+\.py$|[._](?:test|spec)\.[a-z]+$')


def observe_delivery(root,item,route,now,read):
    """(state, incident) of one merged PR without a frozen plan, from its deploy, its recorded smoke and its watch.
    States: observed, waiting, open. Only a successful deploy plus a passing smoke and an ended watch is observed."""
    delivery=item.get('delivery') or {}
    if read and (not delivery_settled(item) or unsplit(item)):
        repo=item['repo']
        pull=route(['api',f"repos/{repo}/pulls/{item['pr']}"])
        found=delivery.get('deploy') or {}
        if found.get('state')!='success':
            found=merge_deploy(route,repo,item['merge_sha'],item['landed_at'],pull['base']['ref'])
            if found['state']=='success' and found.get('at'):  # merge to live, for the times we promise
                _sibling('finish_time','finish_time.py').note_step('deploy',item['merge_sha'],found['at']-item['landed_at'],now)
        if found['state'] in ('none','no-workflow'):
            found=local_install(root,item['merge_sha']) or found
        author=str((pull.get('user') or {}).get('login') or '').casefold()
        # Another author's steps are theirs, unless he ordered that merge himself.
        ours=bool(merge_orders(root).get(item['pr'])) or bool(author and author==str(getattr(route,'login','') or '').casefold())
        fresh=dict(deploy=found,smokes=tldr_smokes(pull.get('body')),steps=tldr_steps(pull.get('body')) if ours else [],no_smoke='')
        if not fresh['smokes'] and not item.get('beside'):
            files=route(['api',f"repos/{repo}/pulls/{item['pr']}/files?per_page=100"])
            files=files if isinstance(files,list) and all(isinstance(f,dict) for f in files) else []
            names=[n for f in files for n in (f.get('filename'),f.get('previous_filename')) if n]
            fresh['no_smoke']=('no Smoke line; docs, tests or CI only' if files and len(files)==pull.get('changed_files')
                               and all(f.get('filename') for f in files) and all(NO_PRODUCT.search(n) for n in names) else '')
        if item.get('watch'):
            fresh['watch']=plan_watch(item,pull,found,route,now)
        if fresh!={k:delivery.get(k) for k in fresh}:
            with store_lock(root,blocking=False,attempts=1):
                append_locked(root,dict(t='product-delivery',id=item['id'],**fresh))
        delivery=dict(delivery,**fresh)
    deploy=(delivery.get('deploy') or {}).get('state')
    smoke=delivery.get('smoke') or {}
    age=now-item['landed_at']
    def incident(what,at):
        return dict(id=f"{item['repo']}#{item['pr']}:{what}",why=f"#{item['pr']} {what}",failed_at=at,detected_at=now)
    if deploy=='failure':
        return 'open',incident('deploy failed',delivery['deploy'].get('at') or item['landed_at'])
    if smoke.get('result')=='fail':
        return 'open',incident('smoke failed',smoke['at'])
    check,failed=watch_state(delivery)
    if failed:
        run=standing_fails(delivery)
        why=watch_hold_state(delivery,run)
        return 'open',incident('watch failed, second reading due' if not confirmed_fail(run) else 'watch failed twice, hold check due' if why is None
                               else 'watch failed twice, on hold: '+why if why else 'watch failed twice, revert it',failed['at'])
    if check and now>check+WATCH_LATE_S:
        return 'open',incident(f'watch check {watch_label(delivery,check)} overdue',check)
    # A soft or shared fail is told once (the alert goes by this id) for a day, and asks for nothing.
    latest=next((r for r in reversed(delivery.get('watched') or []) if r['result']!='not-enough-data'),{})
    told=(incident(f"watch read a {latest['kind']} problem, no action",latest['at'])
          if latest.get('kind') in ('soft','shared') and now-latest['at']<86400 else None)
    if delivered(dict(item,delivery=delivery)):
        return 'observed',told
    if deploy=='no-workflow':
        return 'open',incident('no deploy workflow in its repository',item['landed_at'])
    if deploy!='success' and age>DEPLOY_WAIT_S:
        return 'open',incident('has no deploy result',item['landed_at']+DEPLOY_WAIT_S)
    if deploy=='success' and age>SMOKE_WAIT_S and not item.get('beside') and (item.get('quiet_until') or 0)<=now:
        what='smoke not recorded' if delivery.get('smokes') else 'has no Smoke line'
        rest=unread_smokes(delivery) if delivery.get('smoke_lines') else []
        what+=': line '+', '.join(rest) if rest else ''
        return 'open',incident(what,item['landed_at']+SMOKE_WAIT_S)
    return 'waiting',told


def unsplit(item):
    """A merged PR whose Deploy TLDR steps were not read yet."""
    return (item.get('landed_at') or 0)>=STEP_FROM and 'steps' not in (item.get('delivery') or {})


def delivery_settled(item):
    """Nothing left to read on GitHub: the deploy succeeded and the PR names its smoke or a verified nonproduct gap.
    A failure and a product change without a Smoke line are read again."""
    delivery=item.get('delivery') or {}
    return (delivery.get('deploy') or {}).get('state')=='success' and bool(delivery.get('smokes') or delivery.get('no_smoke') or item.get('beside'))


def delivered(item):
    """A merged PR is done only when its deploy succeeded, its latest recorded smoke passed and its watch has ended."""
    delivery=item.get('delivery') or {}
    if delivery.get('no_smoke') and (delivery.get('smoke') or {}).get('result')=='fail':
        return False
    if (item.get('watch') and not delivery.get('watch')) or watch_state(delivery)!=(None,None):
        return False
    # A watch row beside a frozen plan leaves the smoke to that plan.
    return (delivery.get('deploy') or {}).get('state')=='success' and bool(item.get('beside') or delivery.get('no_smoke')
                                                                       or (delivery.get('smoke') or {}).get('result')=='pass')


def watch_reader():
    """Who reads: this shell's own terminal and session. product_hold checks it against the session's transcript."""
    me=' '.join(v for v in (os.environ.get('HC_TERMINAL_ID'),os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('CODEX_THREAD_ID')) if v)
    if not me:
        raise ValueError('no terminal or session is known here: record the read from the agent session that made it')
    return me


def watched_item(common,number):
    item=next((r for r in store_state(common)[0].values() if r.get('source')=='product' and r.get('pr')==str(number)
               and r.get('landed_at') and not r.get('criteria')),None)
    watch=((item or {}).get('delivery') or {}).get('watch') or {}
    if not watch.get('checks'):
        raise ValueError(f"#{number} has no watch: "+(watch.get('why') or 'no successful deploy of it is on record'))
    return item


def product_hold(root,number,now=None):
    """'' when nothing holds a revert of this PR, else what does. A state that cannot be read holds it too. The guarded
    rollback's own checks answer: its manual latch, its proof of who merged and its hold check."""
    import guarded_rollback
    common=product_root(root)
    now=time.time() if now is None else now
    item=watched_item(common,number)
    owned,who=False,{}
    try:
        route=guarded_rollback.github(common,'github.read',deadline=time.monotonic()+30)
        path=f"repos/{item['repo']}/pulls/{number}"
        pull=route(['api',path])
        pull=dict(pull,changedFiles=pull.get('changed_files'),files=[dict(path=f['filename']) for f in route(['api',path+'/files?per_page=100'])])
        scope=dict(repo=item['repo'],original_pr=int(number),original_merge_sha=item.get('merge_sha'),
                   session_id=item['delivery']['watch'].get('session') or None)
        # Any signed manual observation of this merge holds: its scope does not say whether an operator or a source gap set it.
        mine=[r for r in guarded_rollback.signed_rows(guarded_rollback.EVIDENCE) for s in [guarded_rollback.scope_of(r)]
              if str(s.get('repo')).lower()==item['repo'].lower() and (str(s.get('original_pr'))==str(number)
                                                                       or s.get('original_merge_sha')==item.get('merge_sha'))]
        run=standing_fails(item['delivery'])
        traced=[r for r in run if read_in_transcript(r,number)] if confirmed_fail(run) else run
        untraced=sorted({r['reader'] for r in run if r not in traced}) if confirmed_fail(run) and not confirmed_fail(traced) else []
        if any(guarded_rollback.manual_held(r) for r in mine):
            why='its rollout is in manual mode, report it to the Orchestrator'
        elif untraced:
            why='no native transcript shows this read, written out without shell variables, by '+', '.join(untraced)
        else:
            scope['session_id']=scope['session_id'] or guarded_rollback.merge_owner(item['repo'],number,pull,item.get('merge_sha')) or None
            owned=guarded_rollback.owned_merge(dict(scope=scope),common,route)
            who=dict(session=scope['session_id'] or '')
            why=guarded_rollback.rollback_hold({},common,item['repo'],str(number),pull,dict(scope=scope))
            if not owned and not why:   # a worker on another machine may have merged it: its record and its holds are there
                there=guarded_rollback.owner_elsewhere(common,dict(repo=item['repo'],pr=str(number),merge_sha=item.get('merge_sha'),pull=pull))
                if there:
                    owned,who,why=True,dict(session=there['session'],machine=there['machine']),there['hold']
    except Exception as exc:  # noqa: BLE001 - any unread hold state is a hold
        why=f'the hold state could not be read ({type(exc).__name__})'
    with store_lock(common):
        append_locked(common,dict(t='product-hold',id=item['id'],why=why,owned=owned,at=now,**who))
    return why


def product_watch(root,number,result,evidence,source,window,kind='',now=None):
    """Record one read of a merged PR's watch, with who read what. It counts for every check that was due by now."""
    common=product_root(root)
    now=time.time() if now is None else now
    if len(evidence.split())<4:
        raise ValueError('evidence must say what the read on production showed')
    if not str(source or '').strip() or not str(window or '').strip():
        raise ValueError('--source must name the query or log that was read, and --window its time window')
    if (result=='fail')!=(kind in WATCH_CLASSES):
        raise ValueError('a fail, and only a fail, has a --class: '+', '.join(WATCH_CLASSES))
    reader=watch_reader()
    with store_lock(common):
        item=watched_item(common,number)
        first=item['delivery']['watch']['checks'][0]
        if now<first:
            raise ValueError(f"#{number}: the first check is due at "+time.strftime('%H:%M UTC',time.gmtime(first)))
        row=dict(t='product-watch',id=item['id'],result=result,kind=kind,reader=reader,source=source.strip()[:300],
                 window=window.strip()[:100],evidence=evidence[:1000],at=now)
        again=any(same_read(row,r) for r in item['delivery'].get('watched') or [])
        if not again:
            append_locked(common,row)
        delivery=store_state(common)[0][item['id']]['delivery']
    check,_=watch_state(delivery)
    run=standing_fails(delivery)
    if confirmed_fail(run):
        for _ in range(3):   # the host may write this very command to its transcript a moment later
            if read_in_transcript(run[-1],number):
                break
            time.sleep(1)
        why=product_hold(root,number,now)
        said='two readers agree; '+('on hold: '+why if why else 'nothing holds it, the next step is on its row')
    elif run:
        said='a second reading by another reader AND from another source is still due'
    else:
        said='next check '+time.strftime('%d %b %H:%M UTC',time.gmtime(check)) if check else 'the watch has ended'
    return f"#{number} watch {result} {'was already on record, kept once' if again else 'recorded'} by {reader}; {said}"


FAULT_WORD = re.compile(r'(?i)\b(?:real|logging fault|not known yet)\b')


def smoke_of(delivery):
    """What the Smoke lines of a merge showed, as one result: failed when one line failed, passed when each has a pass of its
    own. WHY (23 Dec 2026): one line had passed beside one that waited for a later event, and no single word was true."""
    lines=delivery.get('smoke_lines') or {}
    read=[lines[s] for s in delivery.get('smokes') or [] if s in lines]
    failed=[r for r in read if r['result']=='fail']
    if failed:
        return max(failed,key=lambda r:r['at'])
    return max(read,key=lambda r:r['at']) if read and not unread_smokes(delivery) else None


def unread_smokes(delivery):
    """The Smoke lines nobody read yet, each with its number."""
    lines=delivery.get('smoke_lines') or {}
    return [f'{n} ({s[:60]})' for n,s in enumerate(delivery.get('smokes') or [],1) if s not in lines]


def reread_smokes(common,number):
    """A pass with no successful deploy or no Smoke line on record: look them up once, now, before that is refused. A round of observe_due_products reads a row only while it has time and never one without a merge commit: a line written after the merge
    was still unread 22 hours later (30 Dec 2026), and a row made again after its merge showed no deploy although that was green. Returns why they could not be read, else ''."""
    item=next((r for r in store_state(common)[0].values() if r.get('source')=='product' and r.get('pr')==str(number)
               and r.get('landed_at')),None)
    delivery=(item or {}).get('delivery') or {}
    live=(delivery.get('deploy') or {}).get('state')=='success'
    if not item or live and delivery.get('smokes'):
        return ''
    import guarded_rollback
    try:
        route=guarded_rollback.github(common,'github.read',deadline=time.monotonic()+30)
        path=f"repos/{item['repo']}/pulls/{item['pr']}"
        if not live:   # the round's own reading of this one row: deploy, Smoke lines, steps and watch
            if not item.get('merge_sha'):
                item=dict(item,merge_sha=route(['api',path])['merge_commit_sha'])
            observe_delivery(common,item,route,time.time(),True)
            return ''
        smokes=tldr_smokes(route(['api',path]).get('body'))
    except (OSError,RuntimeError,ValueError,KeyError,TypeError,AttributeError,subprocess.SubprocessError) as error:
        return type(error).__name__
    if smokes:
        with store_lock(common):
            append_locked(common,dict(t='product-delivery',id=item['id'],deploy=delivery['deploy'],smokes=smokes,no_smoke=''))
    return ''


def product_smoke(root,number,result,evidence,now=None,lines=()):
    """Record what a merged PR's Smoke lines showed on production. A pass needs its deploy to have succeeded."""
    common=product_root(root)
    now=time.time() if now is None else now
    if len(evidence.split())<4:
        raise ValueError('evidence must say what was read on production and what it showed')
    if result=='fail' and not FAULT_WORD.search(evidence):
        raise ValueError('a fail says which it is: "real", "logging fault" or "not known yet", from a second signal our own logging does '
                         'not write (references/git-pr-deploy.md, step 5 of the smoke after a deploy)')
    unread=reread_smokes(common,number) if result=='pass' else ''
    with store_lock(common):
        item=next((r for r in store_state(common)[0].values() if r.get('source')=='product' and r.get('pr')==str(number)
                   and r.get('landed_at')),None)
        if not item:
            raise ValueError(f'#{number} is not a recorded merge of this repository: a row is made for our own merged PRs and '
                             "for merges he ordered; another author's PR is checked by its author")
        deploy=(item.get('delivery') or {}).get('deploy') or {}
        if result=='pass' and deploy.get('state')!='success':
            raise ValueError(f'#{number} has no successful deploy on record, so a smoke cannot pass yet'+(f' (it could not be read now: {unread})' if unread else ''))
        nothing=item['delivery'].get('no_smoke')   # nothing of it is in production: what was read, a green run for one, is its proof
        if result=='pass' and not item['delivery'].get('smokes') and not nothing:
            raise ValueError(f'#{number} has no Smoke line on record and its text could not be read now ({unread}): run this again' if unread
                             else f'#{number} has no Smoke line in its Deploy TLDR (its text was read now): add one, then run this again')
        smokes=(item.get('delivery') or {}).get('smokes') or []
        if lines and not set(lines)<=set(range(1,len(smokes)+1)):
            raise ValueError(f'#{number} has {len(smokes)} Smoke lines: --line takes their numbers from 1')
        if result=='pass' and len(smokes)>1 and not lines:
            raise ValueError(f'#{number} has {len(smokes)} Smoke lines: say with --line which of them you read, for example --line 1 2. '
                             +' / '.join(f'{n}: {s[:80]}' for n,s in enumerate(smokes,1)))
        append_locked(common,dict(t='product-smoke',id=item['id'],result=result,evidence=evidence[:1000],at=now,
                                  **({'lines':[smokes[n-1] for n in lines]} if lines else {})))
        rest=unread_smokes(store_state(common)[0][item['id']].get('delivery') or {}) if lines else []
    return (f"#{number} smoke {result} recorded"+(f"; {nothing}: nothing had to be read" if nothing and result=='pass' else '')
            +('; still to read: line '+', '.join(rest) if rest else ''))


def merge_commit(row):
    """What a merged PR's row adds to its text: its id carries the branch's last commit, production runs the merge's."""
    return f" (merge commit {row['merge_sha'][:12]})" if row.get('source')=='product' and row.get('merge_sha') else ''


def beside_watch(item,landed_at,merge_sha):
    """The watch row of a PR whose own row carries a frozen acceptance plan: that plan keeps its row, smoke and closing."""
    return dict(t='open',id='product-watch-'+item['pr']+'-'+item['head'],source='product',session='',repo=item['repo'],pr=item['pr'],
                head=item['head'],owner=AFTER_MERGE_OWNER,criteria=[],checks=[],landed_at=landed_at,merge_sha=merge_sha,watch=True,beside=item['id'],
                item='Watch merged PR #'+item['pr']+' on production',next='Its watch checks are handed out one by one after its deploy succeeds.')


def note_product_merges(root, merged_prs, *, blocking=True):
    """Retain unknown external deliveries as agent-owned evidence work on the same product ledger."""
    import monitoring_only
    repo = monitoring_only.origin_slug(root)
    if not repo or not merged_prs:
        return
    common = product_root(root)
    fresh = []
    with store_lock(common,blocking=blocking,attempts=1):
        items = list(product_state(common).values())
        for pr in merged_prs:
            number = str(pr.get('number',''))
            if (not number.isdigit() or not _local(pr.get('mergedAt')) or not re.fullmatch('[0-9a-f]{40}',pr.get('headRefOid') or '')
                    or pr.get('url','').lower()!=f'https://github.com/{repo}/pull/{number}'.lower()):
                continue
            merge_sha = (pr.get('mergeCommit') or {}).get('oid') or pr.get('merge_sha')
            if not re.fullmatch('[0-9a-f]{40}',merge_sha or ''):
                merge_sha = None
            arm = next((r for r in items if r.get('source')=='product' and r.get('repo')==repo
                        and r.get('pr')==number and r.get('head')==pr['headRefOid']),None)
            if arm:
                if not arm.get('landed_at') or (merge_sha and not arm.get('merge_sha')):
                    first=not arm.get('landed_at')
                    fresh += [number] if first else []
                    for row in [arm]+[r for r in items if r.get('beside')==arm['id']]:
                        row['landed_at']=_local(pr['mergedAt'])
                        row['merge_sha']=merge_sha
                        append_locked(common,dict(t='product-landed',id=row['id'],landed_at=row['landed_at'],merge_sha=merge_sha))
                    if first and arm.get('criteria'):
                        items.append(beside_watch(arm,arm['landed_at'],merge_sha))
                        append_locked(common,items[-1])
                continue
            item = dict(t='open',id='product-missing-'+number+'-'+pr['headRefOid'],source='product',session='',
                        repo=repo,pr=number,head=pr['headRefOid'],owner=AFTER_MERGE_OWNER,criteria=[],checks=[],landed_at=_local(pr['mergedAt']),merge_sha=merge_sha,watch=True,
                        item='Verify merged PR #'+number+' on production',next='After its deploy succeeds, run the Smoke lines of its Deploy TLDR, then: '
                             'obligations.py product-smoke '+number+' --result pass|fail --evidence "<what was read and what it showed>"')
            append_locked(common,item)
            items.append(item)
            fresh.append(number)
    if any(r.get('source')=='product' for r in items):
        register(common/'.context/intent-ledger.md')
    # A worker in another clone or on another machine merged it: this checkout first hears of the merge here.
    if fresh:
        import decision_ledger
        for number in fresh:
            decision_ledger.merge_waits_for_closing(common,number)
        decision_ledger.close_replaced_in_background(common)


def registered_product_roots(deadline=None):
    """Existing obligation registry, restricted to checkout roots containing product obligations."""
    roots=set()
    # Linked checkouts may own the intent markdown while the primary checkout owns the
    # registered obligation store. The markdown itself need not exist in the primary.
    try:
        paths = REGISTRY.read_text().splitlines()
    except FileNotFoundError:
        return []
    for ledger in paths:
        if deadline is not None and time.monotonic()>=deadline:
            break
        root=Path(ledger).parent.parent
        if root not in roots and any(r.get('source')=='product' for r in ours(product_state(root).values())):
            roots.add(root)
    return sorted(roots)


def product_known_merges(root):
    """Return only retained, independently confirmed native merge facts, never an arm or a PR verdict."""
    import datetime as dt
    result = []
    for item in product_state(root).values():
        if (item.get('source')!='product' or not item.get('landed_at') or item.get('beside') or
                not re.fullmatch('[0-9a-f]{40}',item.get('merge_sha') or '') or
                not re.fullmatch('[0-9a-f]{40}',item.get('head') or '')):
            continue
        result.append(dict(number=int(item['pr']),state='MERGED',url=f"https://github.com/{item['repo']}/pull/{item['pr']}",
                           headRefOid=item['head'],mergeCommit={'oid':item['merge_sha']},
                           mergedAt=dt.datetime.fromtimestamp(item['landed_at'],dt.timezone.utc).isoformat()))
    return result


def product_inventories(state):
    """Read bounded windows retained by the reconciled native paginated reader."""
    for path in (Path(state)/'product-merged-inventory').glob('*.json'):
        try:
            obj = json.loads(path.read_text())
            if (obj.get('source')=='github.graphql.paginated-merged-author' and
                    isinstance(obj['root'],str) and obj['viewer'] and obj['repo'] and isinstance(obj['windows'],list)):
                yield obj
        except (OSError,ValueError,KeyError,TypeError):
            continue


def retain_product_scope(root,repo,viewer,numbers=()):
    """Retain the verified scope of an OPEN/single read without asserting any merged interval."""
    import hashlib
    import outcome_verification
    import atomic_file
    principal=product_root(root)
    folder=outcome_verification.state_path().parent/'product-merged-inventory'
    key=hashlib.sha256((repo.casefold()+'\0'+viewer.casefold()).encode()).hexdigest()
    path=folder/(key+'.json')
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    import fcntl
    with open(folder/(key+'.lock'),'a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        existing=json.loads(path.read_text()) if path.is_file() else None
        data=existing or dict(source='github.graphql.paginated-merged-author',root=str(principal),repo=repo,viewer=viewer,windows=[])
        tracked=sorted(set(data.get('tracked',[]))|{n for n in numbers if type(n) is int and n>0})
        if not existing or tracked!=data.get('tracked',[]):
            data['tracked']=tracked
            atomic_file.write_text(path,json.dumps(data),mode=0o600)


def refresh_product_inventories(deadline,now=None):
    """Use live authorized project routes on the background tick. A failed read never extends coverage."""
    import outcome_verification
    import pr_status
    from concurrent.futures import ThreadPoolExecutor
    now=time.time() if now is None else now
    roots=set(registered_product_roots(deadline))
    import monitoring_only
    for ledger in registered():
        path=Path(ledger)
        if time.monotonic()>=deadline:
            break
        if path.name!='intent-ledger.md' or path.parent.name!='.context' or now-path.stat().st_mtime>14*86400:
            continue
        root=path.parent.parent
        if root.resolve()!=(Path.home()/'.agents').resolve() and monitoring_only.origin_slug(root):
            try:
                roots.add(product_root(root))
            except (OSError,ValueError,subprocess.SubprocessError):
                continue
    latest={}
    tracked={}
    for data in product_inventories(outcome_verification.state_path().parent):
        root=Path(data['root'])
        if root.is_dir():
            roots.add(root)
            tracked.setdefault(root,set()).update(data.get('tracked',[]))
            latest[root]=max(latest.get(root,0),max((w['through'] for w in data['windows']),default=0))
    candidates=sorted(r for r in roots if now-latest.get(r,0)>=240)
    summary=dict(roots=len(roots),updated=0,unknown=0)
    if not candidates:
        return summary
    def refresh(root):
        if time.monotonic()>=deadline:
            return False
        try:
            start=max(now-14*86400,min(latest.get(root,0)-600,now-3600))
            rows_=[r for r in product_state(root).values() if r.get('source')=='product' and str(r.get('pr','')).isdigit()]
            extra=set(tracked.get(root,()))|{int(r['pr']) for r in rows_ if not r.get('landed_at')}
            # A merge he ordered is ours to check, whoever wrote the PR: it gets its row once GitHub shows it merged.
            fresh=lambda d:now-(_local(d.get('ts')) or 0)<=14*86400  # an older one never merged
            extra|={int(n) for n,orders in merge_orders(root).items() if n.isdigit() and any(map(fresh,orders))}-{int(r['pr']) for r in rows_ if r.get('landed_at')}
            rows=pr_status.refresh_merged(root,start,now,deadline,sorted(extra))
            if rows:
                note_product_merges(root,rows,blocking=False)
            return True
        except (OSError,RuntimeError,ValueError,KeyError,subprocess.SubprocessError):
            return False
    # Side by side: a slow repository takes no other one's time. With more than four, another one is first each look.
    split=int(now//300)%len(candidates)
    with ThreadPoolExecutor(4) as pool:
        done=list(pool.map(refresh,candidates[split:]+candidates[:split]))
    summary.update(updated=sum(done),unknown=len(done)-sum(done))
    return summary


def retain_product_inventory(root,repo,viewer,start,end,merged,extra=(),state=None):
    """Called after read-side pagination/identity checks. Keep original ranges plus actual immutable merge SHAs."""
    import fcntl
    import hashlib
    import atomic_file
    import monitoring_only
    import outcome_verification
    origin = monitoring_only.origin_slug(root)
    if not viewer or start>=end or not origin or origin.casefold()!=repo.casefold():
        raise ValueError('merge inventory has no matching verified repository context')
    if any((pr.get('author') or {}).get('login','').casefold()!=viewer.casefold() for pr in merged):
        raise ValueError('merged author differs from the verified account')
    records = {}
    for pr in [*merged,*extra]:
        number, sha = pr.get('number'),(pr.get('mergeCommit') or {}).get('oid')
        if (not isinstance(number,int) or pr.get('state')!='MERGED' or not _local(pr.get('mergedAt'))
                or not re.fullmatch('[0-9a-f]{40}',pr.get('headRefOid') or '') or not re.fullmatch('[0-9a-f]{40}',sha or '')
                or (pr.get('url') or '').casefold()!=f'https://github.com/{repo}/pull/{number}'.casefold()):
            raise ValueError('merge inventory has incomplete native merge identity')
        records[number] = {k:pr[k] for k in ('number','url','state','headRefOid','mergedAt','mergeCommit')}
    principal = product_root(root)
    folder = (state or outcome_verification.state_path().parent)/'product-merged-inventory'
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    key = hashlib.sha256((repo.casefold()+'\0'+viewer.casefold()).encode()).hexdigest()
    path = folder/(key+'.json')
    with open(folder/(key+'.lock'),'a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        previous=json.loads(path.read_text()) if path.is_file() else {}
        old=previous.get('windows',[])
        cutoff=max([end]+[w['through'] for w in old])-35*86400
        windows=[]
        for w in sorted([*old,{'from':start,'through':end,'prs':list(records.values())}],key=lambda x:x['from']):
            if w['through']<cutoff:
                continue
            if not windows or w['from']>windows[-1]['through']:
                windows.append({'from':max(w['from'],cutoff),'through':w['through'],'prs':{}})
            last=windows[-1]
            last['through']=max(last['through'],w['through'])
            last['prs'].update({r['number']:r for r in w['prs'] if _local(r['mergedAt'])>=cutoff})
        for window in windows:
            window['prs']=list(window['prs'].values())
        atomic_file.write_text(path,json.dumps(dict(source='github.graphql.paginated-merged-author',root=str(principal),
            repo=repo,viewer=viewer,windows=windows,tracked=previous.get('tracked',[]))),mode=0o600)
    # The periodic product reader reconciles these immutable facts to the obligation store.
    # A held project ledger must never add lock waits to the status request.


def product_inventory_gap(root, covered_through, now):
    """Track a missing daily paginated inventory in the existing owner's private obligation store."""
    ident = 'product-merged-inventory'
    with store_lock(root,blocking=False):
        previous = product_state(root).get(ident,{})
        fresh = covered_through is not None and now-86400<=covered_through<=now
        if fresh and previous.get('state')=='open':
            append_locked(root,dict(t='close',id=ident,evidence='Verified paginated merge inventory through '+str(covered_through)))
        elif not fresh and previous.get('state')!='open':
            append_locked(root,dict(t='open',id=ident,source='product-inventory',owner='t1',session='',pr='',
                                    item='Restore the missing paginated merged PR inventory',
                                    next='On the next authorized repository read, collect the complete merged PR window and reconcile its missing observations.'))


DELIVERY_TURNS = '.context/delivery-turns.json'  # when each waiting merge last had its reading, and which the last round skipped


def delivery_turns(root):
    try:
        kept = json.loads((Path(root)/DELIVERY_TURNS).read_text())
        return kept if isinstance(kept.get('read'), dict) else {'read': {}}
    except (OSError, ValueError, AttributeError):
        return {'read': {}}


def observe_due_products(root, deadline, share=None):
    """Bound each product's native source read. Keep permanent invalid rows behind the durable cursor. After `share` this
    project starts no further merge reading (one is always started), so that the projects behind it get theirs."""
    import data_broker
    import datetime as dt
    import guarded_rollback
    import random
    from functools import lru_cache
    route=None
    errors,tried,done=[],0,0
    @lru_cache(maxsize=32)
    def deployment_read(args):
        nonlocal route
        if route is None:
            route=guarded_rollback.github(root,'github.read',deadline=deadline)
        return route(list(args))
    now=time.time()
    # real_use_verified counts only merges with a frozen plan. `planned` says how many there are: with 0, as since its first day,
    # it can only be 0. `watched` is the merges of 14 days whose deploy, smoke and watch on production all ended well.
    values=dict(due=0,observed=0,missing=0,real_use_verified=0,deferred=0,superseded=0,overflow=0,waiting=0,not_observed=0,planned=0,watched=0)
    deliveries=[]
    incidents=[]
    unknown=False
    due=[]
    for item in ours(product_state(root).values()):
        if item.get('source')!='product' or not item.get('landed_at'):
            continue
        if not item.get('criteria'):
            if item['state']=='not-observed':
                values['not_observed']+=1
            elif item['state']=='open' or now-item['landed_at']<14*86400:
                deliveries.append(item)
            continue
        values['planned']+=1
        if item.get('state')!='open':
            continue
        for c in item.get('criteria',[]):
            history=[r for r in item.get('checks',[]) if r['criterion']==c['id']]
            if item.get('verified',{}).get(c['id']):
                continue
            if now >= min(item['landed_at']+c['deadline_seconds'],max((r['at'] for r in history),default=item['landed_at'])+c['cadence_seconds']):
                due.append((item.get('scanned_at',{}).get(c['id'],0),item,c))
    # Turns: the merge that has waited longest for its reading comes next, unread and read ones in alternation, so a round with
    # little time moves both on and none is passed over for long. A reading that is slow or fails has had its turn too. Turns by
    # the clock skipped the same merges: one with a Smoke line written after the merge was not read for 22 hours (30 Dec 2026).
    had = delivery_turns(root)['read']
    waited = lambda i: had.get(i['id'], 0)  # noqa: E731
    unread=sorted((i for i in deliveries if i.get('merge_sha') and not i.get('delivery')),key=lambda i:i['landed_at'])[::-1]
    again=sorted((i for i in deliveries if i.get('merge_sha') and i.get('delivery') and (not delivery_settled(i) or unsplit(i))),key=lambda i:i['landed_at'])
    unread.sort(key=waited)
    again.sort(key=waited)
    order=sorted((i for pair in itertools.zip_longest(unread,again) for i in pair if i),key=waited)  # a tried one, read or not, goes back
    first=order[:DELIVERY_READS]
    turn={i['id'] for i in first}
    attempted=set()
    for item in first+[i for i in deliveries if i['id'] not in turn]:
        read=(item['id'] in turn and time.monotonic()<deadline-1
              and (not attempted or share is None or time.monotonic()<share))
        if read:
            attempted.add(item['id'])
        tried+=item['id'] in turn
        try:
            if read and route is None:
                route=guarded_rollback.github(root,'github.read',deadline=deadline)
            state,incident=observe_delivery(root,item,route,now,read)
            done+=read
        except (OSError,RuntimeError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as error:
            state,incident,unknown='waiting',None,True
            errors.append(f"#{item['pr']} {type(error).__name__}: {' '.join(str(error).split())[:160]}")
        values['waiting' if state=='waiting' else 'due']+=1
        values['observed']+=state=='observed'
        values['watched']+=state=='observed' and any(r['result']=='pass' for r in (item.get('delivery') or {}).get('watched') or [])
        values['missing']+=state=='open'
        if incident:
            incidents.append(incident)
    try:
        open_after_merge(root,now)
        incidents+=after_merge_incidents(root,now)
    except (OSError,ValueError,KeyError,TypeError):
        unknown=True
    for _,item,c in sorted(due,key=lambda t:(t[0],t[1]['id'],t[2]['id'])):
        values['due']+=1
        hit=False
        if time.monotonic()>=deadline or not c.get('producers'):
            unknown=True
            values['missing']+=1
            continue
        offset=item.get('scan',{}).get(c['id'],c['offset'])
        initial_offset=offset
        discard=item.get('discarding',{}).get(c['id'],False)
        times=item.get('pending_times',{}).get(c['id'],{})
        pending={pos:times.get(str(pos),now) for pos in item.get('pending_offsets',{}).get(c['id'],[])}
        initial_generation=item.get('source_generations',{}).get(c['id'],[c.get('device'),c.get('inode')])
        generation=initial_generation
        lost_before=item.get('lost_before',{}).get(c['id'],0)
        eof=False
        native=dict(number=item['pr'],head=dict(sha=item['head']),base=dict(repo=dict(full_name=item['repo'])),
                    merged_at=dt.datetime.fromtimestamp(item['landed_at'],dt.timezone.utc).isoformat(),merge_commit_sha=item.get('merge_sha'))
        try:
            with Path(data_broker.LOG).open('rb') as stream:
                stat=os.fstat(stream.fileno())
                generation=[stat.st_dev,stat.st_ino]
                if generation!=initial_generation or stat.st_size<offset:
                    # The old source may have unread records even when no retries were queued.
                    lost_before=max(lost_before,time.time(),*pending.values())
                    pending.clear()
                    discard=False
                    offset=0
                queue=list(pending)[:4]
                remaining=4*1024*1024
                for _ in range(256):
                    if time.monotonic()>=deadline or remaining<=0:
                        unknown=True
                        break
                    retry=bool(queue)
                    pos=queue.pop(0) if retry else offset
                    if retry:
                        pending.pop(pos)
                    stream.seek(pos)
                    raw=stream.readline(1024*1024)
                    remaining-=len(raw)
                    if not raw.endswith(b'\n'):
                        if len(raw)==1024*1024 and not retry:
                            discard=True
                            offset=stream.tell()
                            continue
                        if raw or retry:
                            unknown=True
                            if retry:
                                pending[pos]=now
                        else:
                            eof=True
                        break
                    if not retry:
                        offset=stream.tell()
                        if discard:
                            discard=False
                            continue
                    try:
                        candidate=json.loads(raw)
                        if not isinstance(candidate,dict) or candidate.get('query_sha256') not in c['producers'].values():
                            continue
                        record=product_observe(root,item['id'],c['id'],pos,native=native,background=True,deadline=deadline,
                                               route=lambda argv:deployment_read(tuple(argv)),stream_id=generation)
                    except (ProductEvidencePending,StoreContention):
                        evidence_at=_local(candidate.get('at')) if data_broker.verify_result_receipt(candidate) else None
                        pending[pos]=min(now,evidence_at) if evidence_at else now
                        unknown=True
                        continue
                    except (ValueError,KeyError,TypeError):
                        continue
                    hit=True
                    values['observed']+=1
                    if record['result']=='fail':
                        incidents.append(dict(id=record['sha256'],failed_at=record['at'],detected_at=record['detected_at']))
        except (ProductEvidencePending,OSError,subprocess.SubprocessError):
            unknown=True
        finally:
            values['deferred']+=len(pending)
            excess=max(0,len(pending)-128)
            values['overflow']+=excess
            if excess:
                lost_before=max(lost_before,*list(pending.values())[:excess])
                pending=dict(list(pending.items())[excess:])
            try:
                with store_lock(root,blocking=False,attempts=1):
                    current=product_state(root).get(item['id'],{})
                    prev=current.get('scan',{}).get(c['id'],c['offset'])
                    prior_generation=current.get('source_generations',{}).get(c['id'],[c.get('device'),c.get('inode')])
                    if current.get('head')==item.get('head') and prev==initial_offset and prior_generation==initial_generation:
                        current_checks=[r for r in current.get('checks',[]) if r['criterion']==c['id']]
                        proof=verified_product_use(current_checks)
                        verified=None
                        superseded=[]
                        if eof:
                            # A concurrent append or rename after the EOF read belongs to the next
                            # source prefix. Recheck its identity before sealing this disposition.
                            active=Path(data_broker.LOG).stat()
                            eof=generation==[active.st_dev,active.st_ino] and active.st_size==offset
                        if (eof and proof and max(pending.values(),default=0)<proof[1]['at'] and
                                (not lost_before or lost_before<proof[1].get('window_start',0))):
                            verified=proof[0]['sha256']
                            superseded=list(pending)
                            pending.clear()
                            values['superseded']+=len(superseded)
                        if not eof or (lost_before and not verified):
                            unknown=True
                        append_locked(root,dict(t='product-scan',id=item['id'],criterion=c['id'],offset=offset,
                                                generation=generation,pending=list(pending),pending_times=pending,
                                                superseded=superseded,superseding_smoke=proof[1]['sha256'] if verified else None,
                                                lost_before=lost_before,discarding=discard,overflow=excess,verified=verified))
                        if verified and current.get('verified',{}).get(c['id'])!=verified:
                            values['real_use_verified']+=1
            except OSError:
                unknown=True
        if not hit:
            values['missing']+=1
    skipped=[i for i in order if i['id'] not in attempted]
    if order:
        import atomic_file
        kept={i['id']:now if i['id'] in attempted else had[i['id']] for i in order if i['id'] in attempted or i['id'] in had}
        try:
            atomic_file.write_text(Path(root)/DELIVERY_TURNS,json.dumps(dict(at=now,read=kept,skipped=[i['pr'] for i in skipped])),mode=0o600)
        except OSError as error:
            errors.append(f'turns not kept: {type(error).__name__}')
    values['skipped']=len(skipped)
    # A round whose time was up before its first read is no good reading: it says so, and deploy_rows counts it.
    if tried and not done and not errors:
        unknown=True
        errors.append(f'nothing read: the time was up before any of {tried} merges waiting for a reading')
    heartbeat='unknown' if unknown else 'pass'
    values['unread']=max(0,len(unread)-sum(1 for i in product_state(root).values() if i['id'] in {u['id'] for u in unread} and i.get('delivery')))
    return dict(result='fail' if incidents else heartbeat,heartbeat=heartbeat,source='obligations',values=values,incidents=incidents,
                errors=errors[:3],tried=tried,read=done,skipped=['#'+str(i['pr']) for i in skipped],
                failed_at=min((i['failed_at'] for i in incidents),default=None))


DEPLOY_SOURCE = 'deploy-reading'
READ_FAILS, READ_SILENT_S = 3, 45*60


DEPLOY_BAD = ('failure','timed_out','startup_failure','action_required')


def red_deploys(root, deadline, now):
    """The production deploys that are red now, whoever started them: [(sha, workflow, #pr or '')]. Each deploy workflow is asked how its
    newest runs on the main branch ended, so no list of failures can overflow or grow too old. The first failure since the last good run
    names it. Until 27 Dec 2026 only merges by our own login were read, and a teammate's failed deploy told nobody."""
    import guarded_rollback
    import monitoring_only
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import quote
    repo=monitoring_only.origin_slug(root)
    if not repo:
        import feature_criteria
        if 'github.com' in feature_criteria.git(root,'remote','-v'):
            raise ValueError('the GitHub address of this folder could not be read')
        return []  # nothing of it is on GitHub
    route=guarded_rollback.github(root,'github.read',deadline=deadline)
    base=quote(product_main(root).rpartition('refs/remotes/origin/')[2],safe='')
    flows=[w for w in route(['api',f'repos/{repo}/actions/workflows?per_page=100'])['workflows']
           if w.get('state')=='active' and 'deploy' in (str(w.get('name'))+' '+str(w.get('path'))).lower()]
    def first_failure(flow):
        found,newest=None,True
        for run in route(['api',f"repos/{repo}/actions/workflows/{flow['id']}/runs?branch={base}&per_page=50"])['workflow_runs']:  # newest first
            if str(run.get('event')).startswith('pull_request'):
                continue  # a pull request from a branch of the same name deploys nothing
            if run.get('conclusion')=='success':
                break
            if run.get('conclusion') in DEPLOY_BAD or newest and run.get('conclusion')=='cancelled':
                found=run  # a cancelled run that nothing followed stopped half way; one a newer run replaced did not
            newest=False
        return found
    with ThreadPoolExecutor(4) as pool:
        red=[(run,flow) for run,flow in zip(pool.map(first_failure,flows),flows) if run]
    out={}
    for run,flow in red:
        title=str(run.get('display_title') or (run.get('head_commit') or {}).get('message') or '').partition('\n')[0]
        pr=re.search(r'#(\d+)\)?\s*$|^Merge pull request #(\d+)',title)
        name=str(flow.get('name') or 'deploy')+(', cancelled before its end' if run.get('conclusion')=='cancelled' else '')
        out[run['head_sha']]=(run['head_sha'],name,'#'+(pr[1] or pr[2]) if pr else '')
    return sorted(out.values())


def deploy_rows(root, reading, now):
    """A red deploy, and a reading that keeps failing itself, are rows of that project: its own lead hears them, whichever chat's
    observer read. `reading['red']` is None when nobody could look. A row closes by itself on the reading that ends it."""
    import atomic_file
    path=Path(root)/'.context/deploy-reading.json'   # with the project: an error may name its work
    try:
        note=json.loads(path.read_text())
    except (OSError,ValueError):
        note={}
    before,red=dict(note),reading.get('red')
    if red is not None and (reading.get('read') or not reading.get('errors')):
        note={}
    else:
        note=dict(fails=note.get('fails',0)+1,since=note.get('since',now),why=(reading.get('errors') or ['no time was left for it'])[0])
    if note!=before:
        atomic_file.write_text(path,json.dumps(note),mode=0o600)
    want={}
    for sha,flow,pr in red or ():
        change=pr or sha[:9]
        want['deploy-failed-'+sha[:9]]=(f'The production deploy of {change} failed ({flow}, {sha[:9]})',
                                        f'read its failed run, then repair it forward or revert {change}. It closes by itself on the next good deploy')
    if note.get('fails',0)>=READ_FAILS and now-note['since']>=READ_SILENT_S:
        step=('the round had no time left: hand this row to the config (the 15 s in bin/scheduled_tasks.py deployed_reading)'
              if note['why'].startswith('nothing read') else 'run `gh auth status` in this project; when that is good, hand this row to the config')
        want[DEPLOY_SOURCE]=(f"Nobody reads this project's deploys: {note['fails']} rounds in a row failed. Last error: {note['why']}",
                             step+'. It closes by itself on the next good reading')
    items=product_state(root)
    held={i for i,r in items.items() if r.get('source')==DEPLOY_SOURCE and r['state'] in ('open','blocked')}
    done={i for i in held-set(want) if (not note if i==DEPLOY_SOURCE else red is not None)}
    if not done and set(want)<=held:
        return
    with store_lock(root,blocking=False,attempts=1):
        for ident in sorted(set(want)-held):
            text,step=want[ident]
            append_locked(root,dict(t='open',id=ident,source=DEPLOY_SOURCE,session='',owner=AFTER_MERGE_OWNER,item=text,due=now,ts=now,
                                    proof='a later good deploy or reading',evidence='',next_check_at=now,next=step))
        for ident in sorted(done):
            append_locked(root,dict(t='close',id=ident,ts=now,evidence='read again' if ident==DEPLOY_SOURCE else 'a later deploy of the same workflow succeeded'))


def product_units_inputs(root, merged_prs, since, now):
    """Join the independent merged inventory to the criterion plan and its actual source-offset observations."""
    if merged_prs is None:
        return None
    items = store_state(product_root(root))[0].values()
    landings = []
    for pr in merged_prs:
        at = _local(pr.get('mergedAt'))
        if not at or not since<=at<=now:
            continue
        key = pr['url']
        item = next((r for r in items if r.get('source')=='product' and r.get('head')==pr.get('headRefOid')
                     and key.lower()==f"https://github.com/{r['repo']}/pull/{r['pr']}".lower()),{})
        criteria = item.get('criteria',[])
        trusted = bool(criteria and all(c.get('templates') for c in criteria) and not item.get('recovered_at') and not item.get('late'))
        # A passing read earns credit after scanning its complete source prefix.
        for c in criteria or [{}]:
            confirmed=item.get('verified',{}).get(c.get('id'))
            unit=key+'#'+c.get('id','unknown')
            landings.append(dict(key=unit,landed_at=at,registered_at=item.get('armed_at') if trusted else None,
                late_registration=bool(item.get('late') or item.get('recovered_at')),
                due_at=at+c['deadline_seconds'] if c else None,feature_inventory_known=bool(trusted and item.get('armed_at')),
                smoke_checks=[e for e in item.get('checks',[]) if e.get('query_sha256') and e['criterion']==c['id'] and e['kind']=='smoke'],
                checks=[e for e in item.get('checks',[]) if e.get('query_sha256') and e['criterion']==c['id'] and
                        e['kind']=='real-use' and (e['result']=='fail' or e['sha256']==confirmed)]))
    return landings


_CAPTURE_STATES = contextvars.ContextVar('obligation_capture_states', default=None)
_CAPTURE_REPLY = contextvars.ContextVar('obligation_capture_reply_scope', default=False)


@contextlib.contextmanager
def capture_store_reads(*, reply_watch=False):
    """Reuse identical reads only within this capture, never across messages.

    A ContextVar keeps concurrent/nested captures independent. Only reply-watch's
    membership and due readers share these snapshots; they do not mutate them.
    """
    token = _CAPTURE_STATES.set({})
    scope_token = _CAPTURE_REPLY.set(reply_watch)
    try:
        yield
    finally:
        _CAPTURE_STATES.reset(token)
        _CAPTURE_REPLY.reset(scope_token)


def _capture_store_mark(root):
    # load() normally refreshes before reading its buffer. A hit must still do so,
    # then inspect the mark: refresh may have replaced the buffer synchronously.
    record_sync.fresh(root)
    shared = record_sync.is_shared(root)
    paths = [record_sync.path_of(root, 'obligations'), record_sync.db.files() / 'shared',
             record_sync.db.files() / 'machine',
             Path(os.environ.get('AGENT_IDENTITY_FILE') or record_sync.boundaries.IDENTITY)]
    if shared:
        profile, name = record_sync.known(str(root))
        note = record_sync.notes(profile, name)
        paths += [note, note.with_suffix('.load'), note.with_suffix('.trying'),
                  record_sync.buffer_file(profile, name, 'obligations')]
    def stamp(path):
        try:
            st = path.stat()
            return str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
        except FileNotFoundError:
            return str(path), None
    return (record_sync.mark(root, 'obligations'), shared, tuple(map(stamp, paths)),
            tuple(os.environ.get(key) for key in ('CONFIG_DB_HOME', 'CONFIG_DB_STATE', 'CONFIG_DB_MACHINE', 'AGENT_IDENTITY_FILE')))


def store_state(root):
    """id -> open item, after close/block/supersede rows. A close or block may name an id or a #N thread."""
    cache = _CAPTURE_STATES.get()
    if cache is None:
        return state_of(store_rows(root), record_sync.kept_reports(root))
    key = str(Path(root).resolve())
    try:
        before = _capture_store_mark(root)
    except (OSError, ValueError):
        cache.pop(key, None)
        return state_of(store_rows(root), record_sync.kept_reports(root))
    if key in cache and cache[key][0] == before:
        return cache[key][1]
    cache.pop(None, None)
    try:
        # The only callers inside capture_store_reads are reply-watch membership
        # and due readers. Replay fresh source rows, never a persisted verdict.
        result = (state_of(placed(record_sync.reply_watch_rows(root))) if _CAPTURE_REPLY.get() else
                  state_of(store_rows(root), record_sync.kept_reports(root)))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, record_sync.sqlite3.Error):
        # Ambiguous index/buffer evidence takes the original canonical read.
        # Do not memoize a fallback as a complete scoped read.
        cache.pop(key, None)
        return state_of(store_rows(root), record_sync.kept_reports(root))
    # A write or buffer refresh during the fold makes it ineligible for reuse.
    cache.pop(key, None)
    try:
        if not cache.pop(None, False) and _capture_store_mark(root) == before:
            cache[key] = before, result
    except (OSError, ValueError):
        pass
    return result


# Each row of a merge, of its steps or of its deploy has an id that starts so; `"#` is a close or a block of a whole pull request.
PRODUCT_LINES = ('"product-', '"after-merge', '"deploy-', '"#')


def product_state(root):
    """id -> item for the rows of merges, of their steps and of deploys alone; every other row here is incomplete. The five-minute look read
    the whole record ten times: 27,000 lines, of which 6 of 100 were about a merge, took 3 s a read on a busy Mac, and the look was ended
    before a new merge got its row (31 Dec 2026)."""
    return state_of(store_rows(root, PRODUCT_LINES))[0]


def state_of(rows, kept=()):
    """`kept`: ids of reports that stay on this machine (record_sync.kept_reports). Such a row takes no place of one in the database: 27 Dec
    2026, a report held back here had replaced one that the database went on showing as open."""
    items, overrides, report_threads, opened, opener = {}, {}, {}, set(), {}
    rows = list(rows)
    taken_back = {(r.get('id'), r.get('closed_at')) for r in rows if r.get('t') == 'reopen'}  # bin/backlog.py undo: that close only
    for r in rows:
        t = r.get("t")
        if t == 'close' and (r.get('id'), r.get('ts')) in taken_back:
            continue
        if t == "open":
            if pr_delivery_report(r):
                key = (r.get("session", ""), r["pr"])
                held = []  # sent rows that a row kept on this machine leaves open: the next report that goes out ends both
                for previous in (items[i] for i in report_threads.get(key, ()) if i in items and i != r["id"]):
                    if previous["state"] in ("open", "blocked") and pr_delivery_report(previous):
                        if r["id"] in kept and previous["id"] not in kept:
                            held.append(previous["id"])
                        else:
                            previous["state"] = "superseded"
                report_threads[key] = [*held, r["id"]]
            before = items.get(r["id"]) or {}
            opened.add((r.get('on_machine') or '', r["id"]))
            if r.get('on_machine') and before and not before.get('on_machine') and before['state'] in ('open', 'blocked'):
                continue  # another machine opened the same id: ours stays, with its alerts here
            opener[r["id"]] = r.get('on_machine') or ''
            items[r["id"]] = {**r, "state": "open", "since": r["ts"]}
        elif t == 'parts':  # his message has a row for each of its parts now
            if r['id'] in items:
                items[r['id']].update({'state': 'superseded'} if not r.get('stays') else {'listed': True, 'unlisted': not r['parts'], 'unread': ''}
                                      if r['parts'] or r.get('read') else
                                      {'unlisted': True, 'unread': r.get('unread') or NO_ANSWER, 'tried_at': r.get('ts') or 0, 'again': r.get('again', 0)})
        elif t == 'perhaps':  # a reply that perhaps answers this part: no progress, it stays open
            if r['id'] in items:
                items[r['id']]['perhaps'] = r['reply']
        elif t == 'shape':  # parts written down later: no progress, so its age and its alerts stay
            if r['id'] in items:
                items[r['id']].update(r['parts'])
                if r['parts'].get('owner'):
                    take_owner(items[r['id']], r['parts'])
        elif t == 'not-fault' and items.get(r['id'], {}).get('source') == 'symptom':  # not_a_fault(): proposed, then judged by another
            item = items[r['id']]
            asked = item.get('not_fault')
            if not r.get('verdict'):
                item.update(not_fault=r, since=r['ts'], next=f"A reader judges whether it was a fault: obligations.py not-fault {r['id']} --verdict yes|no --why \"...\"")
            elif asked and item['state'] == 'open':
                item.pop('not_fault')
                if r['verdict'] == 'yes':
                    item.update(state='closed', since=r['ts'], closed_at=r['ts'], evidence=f"no fault: he wrote \"{item['item'][:200]}\", "
                                f"answered by {asked['reply']}; {r['by']} judged: {r['why'][:200]}")
                else:
                    item.update(since=r['ts'], next=f"{r['by']} judged it a fault: {r['why'][:200]}")
        elif t in ('recurrence', 'reowner', 'cancel') and items.get(r['id'], {}).get('source') == 'symptom':
            item = items[r['id']]
            if t == 'reowner':
                take_owner(item, r)
            elif t == 'cancel':
                item.update(state='cancelled', cancellation=r, since=r['ts'])
            else:
                item.update(state='open', successes=0, since=r['ts'], recurrence=r['ts'], offset=r.get('offset'), due=r['ts'] + 3600 * DUE_H['symptom'])
                for key in ('not_fault', 'quiet_until', 'next_check_at', 'put_off'):  # he reported it again: no date or doubt holds it
                    item.pop(key, None)
                if r.get('offset') is None:
                    item.pop('diagnosis', None)
        elif t in ('diagnose', 'observe'):
            item = items.get(r['id'], {})
            if item.get('source') != 'symptom':
                continue
            if t == 'diagnose':
                item.update(diagnosis=r, successes=0, state='open')
            else:
                count = item.get('successes', 0) + 1 if r['result'] == 'gone' else 0
                item.update(successes=count, state='closed' if count >= item['required'] else 'open')
                if r['result'] == 'recurred':
                    item['recurrence'] = r['ts']
            item.update(offset=r['offset'], since=r['ts'])
        elif t in ('product-delivery','product-smoke','product-watch','product-hold'):
            item = items.get(r['id'],{})
            if item.get('source')!='product':
                continue
            if t=='product-delivery':
                item.setdefault('delivery',{}).update(deploy=r['deploy'],smokes=r['smokes'],ts=r['ts'],**{k:r[k] for k in ('watch','steps','no_smoke') if k in r})
            elif t=='product-watch':
                watched=item.setdefault('delivery',{}).setdefault('watched',[])
                if not any(same_read(r,old) for old in watched):
                    watched.append({k:r.get(k,'') for k in ('result','kind','reader','source','window','evidence','at')})
            elif t=='product-hold':
                item.setdefault('delivery',{})['hold']=dict(why=r['why'],owned=bool(r.get('owned')),at=r['at'],session=r.get('session') or '',machine=r.get('machine') or '')
            else:
                delivery,read=item.setdefault('delivery',{}),dict(result=r['result'],evidence=r['evidence'],at=r['at'])
                delivery.setdefault('smoke_lines',{}).update({s:read for s in r.get('lines') or delivery.get('smokes') or []})
                delivery['smoke']=smoke_of(delivery) or {} if r.get('lines') else read
        elif t in ('product-arm','product-check','product-recovery','product-landed','product-scan'):
            item = items.get(r['id'],{})
            if item.get('source')!='product':
                continue
            if t=='product-scan':
                item.setdefault('pending_offsets',{})[r['criterion']]=r.get('pending',[])
                item.setdefault('discarding',{})[r['criterion']]=r.get('discarding',False)
                item.setdefault('scanned_at',{})[r['criterion']]=r['ts']
                criterion=r['criterion']
                item.setdefault('scan',{})[criterion]=r['offset']
                if 'generation' in r:
                    item.setdefault('source_generations',{})[criterion]=r['generation']
                item.setdefault('pending_times',{})[criterion]=r.get('pending_times',{})
                item.setdefault('lost_before',{})[criterion]=r.get('lost_before',0)
                item.setdefault('verified',{})[criterion]=r.get('verified')
                item['state']='closed' if all(item['verified'].get(c['id']) for c in item['criteria']) else 'open'
            elif t=='product-landed':
                item.update(landed_at=r['landed_at'],merge_sha=r.get('merge_sha'),due=r['landed_at']+3600*DUE_H['product'])
            elif t=='product-recovery':
                item.update(criteria=r['criteria'],recovered_at=r['ts'])
                take_owner(item, r)
            elif t=='product-arm':
                item.update(pr=r['pr'],head=r['head'],proofs=r['proofs'],armed_at=r['ts'],checks=[],verified={},state='open')
            else:
                item.setdefault('checks',[]).append(r)
                item.setdefault('verified',{}).pop(r['criterion'],None)
                item['state']='open'  # Seal only after checking the source prefix and outstanding evidence.
        elif t == 'overdue-alert':
            for ident,version in r.get('versions',{}).items():
                if ident in items: items[ident]['last_overdue_alert'] = dict(version=version,at=r['ts'],to=r.get('to',''))
        elif t == 'answer':
            prefix = 'answer:' + r['session'] + ':'
            overrides[prefix + r['id']] = r
            if r['evidence'].get('native_ask'):
                overrides['native-' + prefix + r['evidence']['native_ask']] = r
        elif t in ("close", "block", "update"):
            target = str(r.get("id", ""))
            if r.get('on_machine') and (r['on_machine'], target) in opened and opener.get(target, r['on_machine']) != r['on_machine']:
                continue  # that machine opened a row of its own under this id, and the one that stands is another's: its close or block is about its own
            old=overrides.get(target)
            if t=='block' and old and old['t']=='block' and old['ts'] >= items.get(target, {}).get('ts', 0) and all(
                    (old.get(k) or '')==(r.get(k) or '') for k in ('owner','next','reason','session','question','until')):
                continue  # Repeating the same waiting note is no progress or state transition.
            if t != 'update':
                r = dict(r)
                wait_dates(r, r)  # a ledger thread, an order or a scheduled task has no item of its own
            hits = ([o for o in items.values() if target == "#" + str(o.get("pr", ""))]
                    if target.startswith("#") else [items[target]] if target in items else [])
            for o in hits:
                if o.get('source')==AFTER_MERGE and target.startswith('#'):
                    continue  # a note about the whole PR is no proof of one of its steps
                if r.get('merge') and not merge_ends(o):
                    continue  # its merge closes the merge, and leaves this
                if t == 'close' and 'part' in o and not r.get('shows'):
                    continue  # whoever wrote it: a part of his message closes only on purpose, with what shows it
                if o.get('source') in ('symptom','product'):
                    if o['source']=='product' and t=='block':  # its state still follows its deploy, smoke and watch
                        o['read_on'] = (r['until'], r.get('evidence') or r.get('reason')) if r.get('until') else None
                        if r.get('owner'):
                            take_owner(o, r)  # who watches it
                    elif o['source']=='symptom' and t in ('block', 'update') and o['state'] == 'open':
                        fault_wait(o, r)
                    continue
                if t == 'block' and (o['state'] == 'superseded' or o['state'] == 'withdrawn' and 'a program sent it' in str(o.get('reason'))):
                    continue  # A waiting-state note cannot revive an older delivery report, nor a program's prompt that was never his ask.
                if r.get("session"):
                    o["touched_session"] = r["session"]
                if r.get('handed'):  # a new owner, not a new row: it is as old as before, and its lead knows what it was told of
                    o['told_as'] = o.get('told_as') or alert_version(o)
                else:
                    o.pop('told_as', None), o.pop('handed_ts', None)
                still = r.get('handed') or 'part' in o and t == 'block' and (o.get('noted') or not r.get('moves'))
                o['moved'] = o.get('moved', o['since']) if still else r['ts']
                o['noted'] = t == 'block' or bool(r.get('handed') and o.get('noted'))  # a second block in a row moves nothing
                if owner_kind(r.get('owner') or r.get('changes', {}).get('owner')) == 'simon' != owner_kind(o.get('owner')):
                    o['held_by'] = o.get('owner')
                if t == "update":
                    o.update(r.get("changes", {}))
                    if {'item', 'next'} & set(r.get('changes', {})) and 'kind_of' not in r['changes']:
                        o['rewritten'] = True
                    if r.get('changes', {}).get('owner'):
                        take_owner(o, r['changes'])
                    if 'due' in r.get('changes', {}): o.pop('quiet_until', None)  # a new time was named
                    if r.get('handed'):
                        o['handed_ts'] = r['ts']
                    else:
                        o["since"] = r["ts"]
                    if o.get('next_check_at') is not None and 'next_check_at' not in r.get('changes', {}):
                        o['next_check_at'] = r['ts'] + OVERDUE_MIN * 60
                    continue
                if t == 'close' and o.get('state') not in SETTLED:
                    o['pre_close_since'] = o.get('since', 0)
                o["state"] = ("withdrawn" if WITHDRAWN.match(r.get("evidence") or "") else "closed") if t == "close" else "blocked"
                o["since"], o["reason"] = r["ts"], r.get("evidence") or r.get("reason", "")
                o['no_proof'] = t == 'close' and bool(r.get('no_proof'))
                if t == 'close': o['evidence'], o['shows'], o['closed_at'] = r.get('evidence') or '', r.get('shows') or '', r['ts']
                elif o.get('next_check_at') is not None: o['next_check_at'] = r['ts'] + DEFAULT_WITHIN_H * 3600
                wait_dates(o, r)
                if t=='block':
                    o['by_step'] = bool(r.get('by_step'))  # belongs to every affected item, including a #PR block
                    o['next']=o['reason']
                    o['rewritten']=True  # a new step: standing_hold
                    o['question']=r.get('question') or ''
                    o['due']=r.get('due') or o.get('due')
                    if o.get('quiet_until'):  # its own deadline waits as long
                        o['next_check_at'], o['due'] = o['quiet_until'], max(o['due'] or 0, o['quiet_until'])
                if r.get("owner"):
                    take_owner(o, r)
            if t == "update" and target in overrides and overrides[target]["t"] == "update":
                r = {**r, "changes": {**overrides[target].get("changes", {}), **r.get("changes", {})}}
            overrides[target] = r  # also a ledger thread, an order or a scheduled task: applied in collect()
    for item in items.values():
        if item.get('source')=='product' and item.get('landed_at') and not item.get('criteria') and item.get('state')=='open':
            if item['landed_at']<DELIVERY_FROM:
                item['state']='not-observed'  # merged before this reading existed: no work, and never a pass
            elif delivered(item):
                item['state']='closed'
    for item in items.values():
        if isinstance(item.get('item'), str):
            item['item'] = without_sign_in_codes(item['item'])  # a row written before the rule shows none either
        item.setdefault('evidence', None)  # Missing old metadata is unknown, not a completed result.
        item.setdefault('next_check_at', None)
        say_put_off(item)
        say_read_on(item)
    return items, overrides


def fault_wait(o, r):
    """A date, an owner and a next step are no close: a fault row takes them like any other. Its state still follows what is observed."""
    new = r.get('changes', {}) if r['t'] == 'update' else {'next': r.get('evidence') or r.get('reason'), 'due': r.get('due'), 'owner': r.get('owner')}
    if owner_kind(new.get('owner')) == 'simon' != owner_kind(o.get('owner')):
        o['held_by'] = o.get('owner')
    if new.get('owner'):
        take_owner(o, r if r.get('owner') else new)
    o.update({k: new[k] for k in ('next', 'due', 'needs_you') if new.get(k)})
    if new.get('next'):  # a step copied back from a list carries the list's own words about the date
        o['next'] = re.sub(r'^(?:fault, put off until .+? by [^:]+: )+', '', str(o['next']))
    if r['t'] == 'block':
        wait_dates(o, r)
        o['put_off_by'] = r.get('put_off_by') or str(r.get('session') or '')[:8] or 'unknown'
    elif new.get('due'):
        o.pop('quiet_until', None)
    o['since'] = r['ts']
    o['next_check_at'] = o.get('quiet_until') or r['ts'] + 3600 * DEFAULT_WITHIN_H
    if o.get('quiet_until'):
        o['due'] = max(o.get('due') or 0, o['quiet_until'])


def say_put_off(item):
    """A date takes a fault off the overdue list, so the row says it in its next step, which every list prints (30 Dec 2026)."""
    if item.get('source') == 'symptom' and item['state'] == 'open' and item.get('quiet_until'):
        day = time.strftime('%d %b %Y %H:%M', time.localtime(item['quiet_until']))
        item['put_off'] = f"fault, put off until {day} by {item.get('put_off_by') or 'unknown'}"
        item['next'] = f"{item['put_off']}: {item.get('next') or ''}"


def say_read_on(item):
    """A merge's row that its watcher dated (`block --until`) is quiet until then: some Smoke lines can only be read on a certain day, and each
    of those rows was named as unknown again and again (31 Dec 2026). Where a deploy, a smoke or a watch failed, the date holds nothing."""
    held = item.get('read_on')
    delivery = item.get('delivery') or {}
    if (not held or item.get('source') != 'product' or item.get('criteria') or (delivery.get('deploy') or {}).get('state') == 'failure'
            or (delivery.get('smoke') or {}).get('result') == 'fail' or watch_state(delivery)[1]):
        return
    until, why = held
    item.update(quiet_until=until, next_check_at=until, due=max(item.get('due') or 0, until), evidence=item.get('evidence') or '',
                next=f"read on {time.strftime('%d %b %Y %H:%M', time.localtime(until))}, because {why}")


def not_a_fault(root, ident, session, verdict='', why=''):
    """The second honest way a fault row closes: it was never a fault. The one who wants it closed proposes it, and the code reads his
    words and the reply that answered them from the chat, so that neither can be made up. A reader of another session judges."""
    with store_lock(root):
        item = store_state(root)[0].get(ident, {})
        if item.get('source') != 'symptom' or item['state'] != 'open':
            raise SystemExit('not-fault: expected an open fault row')
        if not session:
            raise SystemExit('not-fault: name your session with --session')
        asked = item.get('not_fault')
        chat = os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('CODEX_THREAD_ID')  # --session is typed, this is not
        if not chat:
            raise SystemExit('not-fault: run it from a chat: this shell names none, so nobody could tell the reader from the one who proposed')
        if not verdict:
            import backlog
            reply = backlog.Chats().look(item.get('session') or '', '', item['item'], item.get('recurrence') or item['ts'])[1]
            if not reply:
                raise SystemExit('not-fault: no reply in its chat on this machine answers these words, so it stays a fault')
            link = reply_link(item['session'], reply[0], reply[1])
            append_locked(root, dict(t='not-fault', id=ident, by=session, chat=chat, reply=link))
            return (f"His words: {item['item']}\nThe reply that answered them ({link}):\n{reply[2][:1500]}\n\nNothing is closed. A reader in "
                    f"another session judges: obligations.py not-fault {ident} --verdict yes|no --why \"...\"")
        if not asked:
            raise SystemExit('not-fault: nobody proposed it: run it without --verdict first')
        if not asked.get('chat') or {session, chat} & {asked['by'], asked['chat'], item.get('session')} or item.get('owner') and os.environ.get('HC_TERMINAL_ID') == item['owner']:
            raise SystemExit('not-fault: a reader judges it, not the chat that reported it, proposed it or holds it')
        if not why.strip():
            raise SystemExit('not-fault: --why says what was read')
        append_locked(root, dict(t='not-fault', id=ident, by=session, verdict=verdict, why=why.strip()))
    return f"{ident}: " + ('closed, no fault' if verdict == 'yes' else 'stays a fault')


def take_owner(item, r):
    item['owner'] = r['owner']
    if 'on_machine' in r or 'on_machine' in item:
        item['on_machine'] = r.get('on_machine', '')


SETTLED = ('closed', 'withdrawn', 'superseded', 'cancelled', 'done', 'not-observed')   # the last is no work, never a pass


def settled(root):
    """({id: how it ended}, {id: PR}) from the obligation journal, for bin/work_queue.py settle_rows. The first
    map holds only items a journal row ended; an id the journal does not name is absent, never ended. The second
    holds open delivery reports, which collect() already drops once their PR is merged or closed."""
    items, overrides = store_state(root)
    ended = {i: 'obligation ' + o['state'] for i, o in items.items() if o.get('state') in SETTLED}
    ended.update({i: 'obligation closed' for i, o in overrides.items()
                  if o.get('t') == 'close' and i not in items and not i.startswith('#')})
    reports = {i: str(o['pr']) for i, o in items.items() if i not in ended and o.get('source', 'handoff') == 'handoff'
               and o.get('pr') and not o.get('worker_request') and merge_ends(o)}
    return ended, reports


def pr_ends(root, numbers, facts=None):
    """{"1938": ("MERGED"|"CLOSED", when it ended)} of the PRs that ended; a number that could not be read is absent."""
    facts = _pr_facts(root, numbers) if facts is None else facts
    return {n: (f[0], end) for n, f in facts.items() if f[0] in ("MERGED", "CLOSED")
            and (end := _local(f[1] if len(f) > 1 else ""))}


def pr_states(root, numbers=(), complete=False):
    """{"1938": "OPEN"|"MERGED"|"CLOSED"} for the PRs asked about: one GraphQL call for the uncached ones, each
    answer cached 10 min (state/obligation-pr-states.json), never a call per PR. A partial response answers nothing;
    NOT_FOUND is a complete answer (that number is no PR). complete=True returns {} unless every number was answered,
    for a caller that deletes on the result."""
    out = _pr_facts(root, numbers)
    return {} if complete and {str(x) for x in numbers if x} - out.keys() else {n: f[0] for n, f in out.items() if f[0]}


def pr_authors(root, numbers):
    """{number: who opened it, '' for this account's own and for a bot} of every PR that was answered."""
    return {n: f[2] for n, f in _pr_facts(root, numbers, authors=True).items() if len(f) > 2}


# A pull request named with its repository: a link, owner/repo#12 or repo#12.
OTHER_REPO_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/\d+|(?<![\w./-])([A-Za-z][\w.-]*/[\w.-]+)#\d+|(?<![\w#/.-])([A-Za-z][\w.-]{2,})#\d+")


def origin_repo(root):
    """(owner, name) of the folder's GitHub origin, None when it cannot be read."""
    import subprocess
    try:
        url = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"github\.com[:/]([^/]+)/([^/\s]+?)(?:\.git)?\s*$", url)
    return (m.group(1), m.group(2)) if m else None


PR_READ, PR_READ_EVERY_S = 100, 600  # what one GitHub read of pull requests takes, and how long its answers stand
REVERT_WATCH_S = 14 * 86400  # how long a report that closed on a merge is watched for a revert


def pr_turns(root, numbers, reverts=None):
    """{number: [state, closedAt, author, merge commit, updatedAt]} of the named pull requests a pass can go by, after at most one
    GitHub read in ten minutes, of 100 at most. Merged is final and never read again. The others take turns, half and half: those
    that changed lately (never read, closed, updated within a day, said to be merged since) and those read longest ago. With N of
    them each is read again within ceil(N / 50) reads. Open is taken at any age, closed only as fresh as one read."""
    numbers = {str(n) for n in numbers if n}
    if os.environ.get("OBLIGATIONS_PR_STATES") is not None:
        return _pr_facts(root, numbers)
    path = LOG.parent / "obligation-pr-states.json"

    def cache():
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    now, held, got = time.time(), cache(), {}
    kept = {n: held[f"{root}#{n}"] for n in numbers if f"{root}#{n}" in held}
    _, last, tried = held.get(f"{root}#turn") or ['', 0, {}]
    if now - last >= PR_READ_EVERY_S:
        said = [e for e in events(now=now) if e.get("kind") in ("merged", "deployed")]

        def lately(n):
            f = kept.get(n)
            return (not f or f[0] == "CLOSED" or len(f) > 5 and now - (_local(f[5]) or 0) < 86400
                    or any(e.get("t", 0) > f[1] and re.search(rf"#{n}\b", str(e.get("text"))) for e in said))

        def waited(n):  # a read that failed counts too, or one number GitHub cannot answer would keep its place for ever
            return max(kept[n][1] if n in kept else 0, tried.get(n, 0)), int(n)

        due = [n for n in numbers if n not in kept or kept[n][0] != "MERGED" and now - kept[n][1] >= PR_READ_EVERY_S]
        first = sorted(filter(lately, due), key=waited)
        rest = sorted(set(due) - set(first), key=waited)
        chosen = [n for pair in itertools.zip_longest(first, rest) for n in pair if n][:PR_READ]
        if chosen or reverts is not None:
            got = _pr_facts(root, chosen, reverts=reverts)
            held = cache()
            held[f"{root}#turn"] = ['', now, {**{n: t for n, t in tried.items() if n in numbers}, **{n: now for n in chosen}}]
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(held))
            except OSError:
                pass
    known = {n: [f[0], *f[2:]] for n, f in kept.items() if f[0] in ("MERGED", "OPEN") or now - f[1] < PR_READ_EVERY_S}
    return {**known, **got}


def _pr_facts(root, numbers, authors=False, reverts=None):
    """{number: [state, closedAt, author, merge commit, updatedAt]} of every number that was answered; the state of a number that is
    no PR is ''. A merged one is final: it is read once. An answer cached before the author was kept is read again only for authors.
    `reverts`: a dict to fill from the same call, {number: (the merged pull request that reverted it, when it merged)}."""
    stub = os.environ.get("OBLIGATIONS_PR_STATES")
    if stub is not None:
        return {n: [*(f if isinstance(f, list) else [f]), "", "", "", ""][:5] for n, f in json.loads(stub or "{}").items()}
    cache_path = LOG.parent / "obligation-pr-states.json"
    try:
        cache = json.loads(cache_path.read_text())
    except (OSError, ValueError):
        cache = {}
    now, out, missing = time.time(), {}, []
    asked = {str(x) for x in numbers if x}
    for n in asked:
        hit = cache.get(f"{root}#{n}")
        if hit and (hit[0] == "MERGED" or now - hit[1] < PR_READ_EVERY_S) and (len(hit) > 3 or not authors):
            out[n] = [hit[0], *hit[2:]]
        else:
            missing.append(n)
    if missing or reverts is not None:
        import subprocess
        try:
            url = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"], capture_output=True,
                                 text=True, timeout=3).stdout
            m = re.search(r"github\.com[:/]([^/]+)/([^/\s]+?)(?:\.git)?\s*$", url)
            q = "{viewer{login} repository(owner:%s,name:%s){%s}}" % (json.dumps(m.group(1)), json.dumps(m.group(2)), " ".join(
                [f"p{n}:pullRequest(number:{n}){{state closedAt updatedAt mergeCommit{{oid}} author{{__typename login}}}}" for n in missing[:PR_READ]]
                + (["reverts:pullRequests(states:MERGED,first:30,orderBy:{field:UPDATED_AT,direction:DESC}){nodes{number title body mergedAt}}"]
                   if reverts is not None else [])))
            p = subprocess.run(["gh", "api", "graphql", "-f", f"query={q}"], capture_output=True, text=True, timeout=6)
            body = json.loads(p.stdout or "{}")
            partial = any(e.get("type") != "NOT_FOUND" for e in body.get("errors") or [])
            data = {} if partial else body.get("data") or {}
            repo, me = data.get("repository") or {}, (data.get("viewer") or {}).get("login")
            for n in missing[:100]:
                if f"p{n}" in repo:
                    pr = repo[f"p{n}"] or {}
                    by = pr.get("author") or {}
                    out[n] = [pr.get("state") or "", pr.get("closedAt") or "",
                              "" if by.get("__typename") == "Bot" or by.get("login") == me else by.get("login") or "",
                              (pr.get("mergeCommit") or {}).get("oid") or "", pr.get("updatedAt") or ""]
                    cache[f"{root}#{n}"] = [out[n][0], now, *out[n][1:]]
            for pr in (repo.get("reverts") or {}).get("nodes") or []:  # GitHub's revert button, and our own guarded_rollback.py
                if str(pr.get("title") or "").startswith("Revert"):
                    for where, n in re.findall(r"(?i)\b(?:reverts|guarded rollback of) (?:([\w.-]+/[\w.-]+))?#(\d+)", str(pr.get("body") or "")):
                        if not where or where.casefold() == f"{m.group(1)}/{m.group(2)}".casefold():
                            reverts[n] = str(pr.get("number")), _local(pr.get("mergedAt")) or 0
        except Exception:
            pass
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps({k: v for k, v in cache.items() if v[0] == "MERGED" or now - v[1] < 86400}))
        except OSError:
            pass
    return out


def queued_merge(row, fact):
    """Fresh platform status can own the wait without altering the signed execution authority."""
    if (not row.get('merge_order') or not isinstance(fact, dict) or
            row.get('status') in ('simon', 'blocked') or waits_on_simon(row)):
        return False
    from decision_ledger import platform_queue_wait
    native_head = fact.get('headRefOid')
    return platform_queue_wait(fact, row.get('queue_head') or row.get('order_head') or native_head)


def _decisions(root, session="", *, facts=None, verify=False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import decision_ledger
        # Merge and approve orders both bind work to a PR ("merge #N", "and backfill #N"): each is his order, owed
        # until done (2026-12-09: a backfill he approved with the merge sat unflagged for hours).
        return [d for d in decision_ledger.replay(Path(root)).values() if d["action"] in ("merge", "approve")
                and d["status"] in ("pending", "queued") and not (session and d.get("session") and d["session"] != session)
                and (decision_ledger.current_order(root,d) if verify else
                     decision_ledger.order_at_head(d, ((facts or {}).get(d["pr"]) or {}).get("headRefOid")))]
    except Exception:
        return []


def _scheduled(root):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import scheduled_tasks as st
        at = st.now()
        return [(t, *st.state(t, at)) for t in st.load(Path(root))]
    except Exception:
        return []


AGENT_APPS = ("claude-code", "codex")


class TerminalInventory(list):
    """A cached positive can locate an owner; only a fresh inventory can prove its absence."""
    def __init__(self, rows, fresh=True, away=()):
        super().__init__(rows)
        self.fresh = fresh
        self.away = frozenset(away)  # machines hc cannot reach now: their terminals are missing, not gone


_LIVE_TERMINALS_READ = []  # one native observation, including an unknown result, for this short-lived process


def live_terminals(fresh=False):
    """[{address, agent, state, where}] from one `hc ls --json`, or None when hc cannot answer (then no owner is judged dead). The list is
    cached for 60 s, and a cached one never proves an owner gone: pass fresh for that. OBLIGATIONS_LIVE stubs it in tests."""
    stub = os.environ.get("OBLIGATIONS_LIVE")
    if stub is not None:
        return json.loads(stub) if stub else None
    if _LIVE_TERMINALS_READ:
        return _LIVE_TERMINALS_READ[0]
    cache = LOG.parent / "obligation-hc-ls.json"
    try:
        got = json.loads(cache.read_text())
        if not fresh and time.time() - got["t"] < 60:
            return TerminalInventory(got["terminals"], fresh=False)
    except (OSError, ValueError, KeyError):
        pass
    try:
        import herdr
        p = herdr.run_process(["hc", "ls", "--json"], capture_output=True, text=True, timeout=5)
        got = json.loads(p.stdout) if p.returncode == 0 else {}
        rows, away = got.get("terminals"), [m.get("name") for m in got.get("machines") or [] if m.get("state") != "connected"]
    except Exception:
        rows, away = None, ()
    if rows is not None:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"t": time.time(), "terminals": rows}))
        except OSError:
            pass
    observed = TerminalInventory(rows, away=away) if isinstance(rows, list) else None
    _LIVE_TERMINALS_READ.append(observed)
    return observed


KEPT_RE = re.compile(r'done, preserved:\s*(none\b|[0-9a-f]{7,40}\b)(?=[\s\S]*?\blearned:\s*\S)', re.I)


def nothing_left(root, text):
    """What proves that a closing report leaves nothing to do ('' when something may be left): it kept nothing, or its commit
    is on the remote; it learned; and it asks nothing."""
    kept = KEPT_RE.search(text)
    if not kept or is_request(text) or WAITS.search(URL_RE.sub(' ', text)):
        return ''
    if kept[1].lower() == 'none':
        return 'it kept nothing'
    import subprocess
    try:
        got = subprocess.run(['git', '-C', str(root), 'branch', '-r', '--contains', kept[1]], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return f'{kept[1]} is on the remote' if got.returncode == 0 and got.stdout.strip() else ''


# What a merge does not settle: a promise for after it, a ticket to file, a choice of his, work that was not pushed. Read on
# 24 Dec 2026 over the 78 reports this had closed: 13 of them held such a point, and it names all 13.
OUTLIVES_MERGE = re.compile(
    r"\bfollow-?up\b|\btickets?\b[^.\n]{0,40}\b(?:filed?|send me)\b|\b(?:file|need|own|separate|one more)\b[^.\n]{0,30}\btickets?\b|"
    r"\bsimon(?: to)? (?:decides?|sets?|chooses?|picks?)\b|\bfor simon\b|\b(?:decision|choice) for (?:you|him)\b|\bstill (?:owed|shows?|fails?|open for)\b|"
    r"\bnext pr\b|\bnot pushed\b|\bsay (?:so|if)\b|\btell me when\b|"
    r"\b(?:after|once|when)\b[^.\n]{0,40}\b(?:merges?|merged|lands?|landed|deploy(?:s|ed)?|live)\b", re.I)


# A report that says its pull request is ready, or that it is out: what it waited for is the merge.
READY_REPORT = re.compile(r"^\s*(?:(?:report\s*:|\[from [^\]\n]*\])\s*)*ready\b", re.I)
LANDED_REPORT = re.compile(r"^\s*(?:(?:report\s*:|\[from [^\]\n]*\])\s*)*(?:deployed\b|done\b[^.\n]{0,20}\bmerged\b)", re.I)
MERGE_WORD = r"(?:[^.\n]{0,80}\bwait(?:s|ing)? for\b[^.\n]{0,30}|Simon's words? )?['\"]?merge #?\d+\b(?:,? after merge #?\d+)?['\"]?(?:\s*\([^)]*\)|, deadline [^.;\n]{0,30})?\.?\s*$"
MERGE_WORD_NEXT = re.compile('^' + MERGE_WORD, re.I)  # somebody wrote: the merge word is what is missing
# The next step is the merge and nothing else, as written by a person or by handoff_next.
MERGE_NEXT = re.compile(r"^(?:hand #\d+(?: at [0-9a-f]+)? to the Reviewer for Simon's look, or queue it on his logged word\s*$"
                        r"|queue #\d+(?: at [0-9a-f]+)?: gh pr merge\b[^;\n]*$|" + MERGE_WORD + ')', re.I)
# What a merge settles by itself, as pieces of one sentence: the report's heading, the pull request and its commit, the wait for
# his word, and checks that passed. A sentence made of these alone may close with the merge. One other word keeps it: there is no
# list of danger words, which lost "Rollback needed" and "12 members lost their plan" (outside read, 30 Dec 2026).
ROUTINE = re.compile('(?i)' + '|'.join((
    r"\[from [^\]\n]*\]", r"\breport\s*:", r"\b(?:ready|deployed|merged|done|live)\b",
    r"\b(?:functions|site|hosting|rules)(?:(?:,| and) (?:functions|site|hosting|rules))* deployed\b", r"\brun \d+\b",
    r"(?:\bpr\s*)?#\d+(?: is green\b)?", r"\([A-Z]{2,6}-\d+\)", r"\b(?=[a-f]*\d)[0-9a-f]{7,40}\b", r"\b(?:at|final head|head|as|is|are|and)\b",
    r"['\"]?\bmerge #?\d+\b['\"]?",
    r"\b(?:for|needs|awaits?|wait(?:s|ing)?(?: only)? for) (?:(?:the|simon(?:'s)?|his) )?merge (?:word|yes|look)\b",
    r"\b(?:for|awaits?|wait(?:s|ing)?(?: only)? for) (?:simon(?:'s)?|his) (?:word|yes|look)\b",
    r"\b(?:ci|checks?|tests?|all (?:checks|tests))(?: is| are)? (?:green|pass(?:ed)?)\b", r"\bsmoke pass(?:ed)?\b",
    r"\b(?:no|0) (?:failures|findings)\b", r"\breview(?: is)? clean\b", r"\bboth readers ship(?: on this head)?\b")))


GREEN_MARKS = '✅✔✓☑🟢'


def beyond_merge(text, merged):
    """(the sentences of a report that are known routine, every other one). A question is never routine, nor is "merge 102"
    while 102 is not among the `merged` ones."""
    routine, more = [], []
    for said in filter(None, (x.strip() for x in re.split(r"(?<=[.!?])\s+|[;\n]+", text))):
        other = set(re.findall(r"(?i)\bmerge #?(\d+)", said)) - set(merged)
        left = ROUTINE.sub(' ', said)  # a word left over is news, and so is any sign but a green one
        news = re.search(r"[^\W_]", left) or any(unicodedata.category(c) == 'So' and c not in GREEN_MARKS for c in left)
        (more if other or '?' in said or news else routine).append(said)
    return ' '.join(routine), ' '.join(more)


def settle_reports(root, now=None, terms=None):
    """Close each worker report that its own pull requests settled, with that proof; returns how many. Settled: every PR
    it names ended after it was written, or its sender ended and the PR it is about did. A report written after the end can hold a
    fault found on production, so it stays. Never one of his asks, a promise, a point that outlives the merge, a report that was
    cut, a row somebody gave a next step, or a PR with an open merge order. A closing report ends with its worker when
    nothing_left() proves it.

    A READY or landed report whose next step is only the merge (or a row that waits for the merge word) closes once GitHub
    says merged, also when it is blocked on that word; a landed one also when it was written after the merge. Every sentence of it
    that is not known routine stays, in a row of its own, quiet for a day (four hours when written after the merge). One with no
    routine sentence stays whole, and so does one that names another repository's pull request."""
    now, rows, named, closed = _now(now), [], {}, 0
    watched = {}  # pull request number -> the reports that closed on its merge lately
    merge_only = {}  # id -> (the report, it says the change is out, the older rules alone would leave it)
    for row in ours(store_state(root)[0].values()):
        proof = str(row.get('evidence') or '')
        if (row['state'] == 'closed' and row.get('source') == 'handoff' and proof.startswith('settled by its pull request')
                and not row.get('reverted') and now - (row.get('closed_at') or row.get('since') or 0) < REVERT_WATCH_S):
            for number in re.findall(r'#(\d+) merged', proof):
                watched.setdefault(number, []).append(row)
        if (row['state'] not in ('open', 'blocked') or row.get('source') != 'handoff' or row.get('after') or row.get('beyond')
                or row.get('reverted')):
            continue
        said, step = str(row.get('report') or row.get('item') or ''), str(row.get('next') or '')
        landed = bool(LANDED_REPORT.match(said))
        waits_merge = (bool(landed or READY_REPORT.match(said) or MERGE_WORD_NEXT.match(step)) and (not step or bool(MERGE_NEXT.match(step)))
                       and 'DATA REQUEST' not in said.upper())  # a data request is its own work (pr_delivery_report)
        if owner_kind(row.get('owner')) == 'simon' and not waits_merge:
            continue
        text = str(row.get('report') or '') + ' ' + str(row.get('item') or '')
        if HIS_WORDS_RE.search(text):
            continue  # an ask of his that an agent passed on
        if named_repos := {(a or b or c).casefold() for a, b, c in OTHER_REPO_RE.findall(text)}:
            here = origin_repo(root)  # a number means this repository's pull request only when every name beside one is this one
            if not here or named_repos - {'/'.join(here).casefold(), here[1].casefold()}:
                continue
        if row.get('from') and (left := nothing_left(root, text)):
            terms = live_terminals(fresh=True) if terms is None else terms
            if owner_alive(row['from'], terms) is False:
                store_add(root, dict(t='close', ts=now, id=row['id'], evidence=f"its worker {row['from']} ended and {left}"), blocking=False)
                closed += 1
                continue
        cut = len(str(row.get('report') or '')) in (1000, REPORT_MAX)  # 1000 was the length kept until 24 Dec 2026
        held = row['state'] == 'blocked' or bool(OUTLIVES_MERGE.search(text)) or owner_kind(row.get('owner')) == 'simon'
        if cut or held and not waits_merge:
            continue
        if waits_merge:
            merge_only[row['id']] = said, landed, held
        prs = set(PR_REF_RE.findall(text)) | ({str(row['pr'])} if row.get('pr') else set())
        if prs:
            rows.append(row)
            named[row['id']] = prs
    if not rows and not watched:
        return closed
    numbers, reverts = set().union(set(), *named.values()), {} if watched else None
    facts = pr_turns(root, numbers, reverts)
    for number, (by, at) in (reverts or {}).items():
        for row in watched.get(number, []):
            if at <= row['ts']:
                continue  # merged before the report was written: it speaks of what came after
            store_add(root, dict(t='reopen', ts=now, id=row['id'], closed_at=row.get('closed_at') or row['since']), blocking=False)
            store_add(root, dict(t='update', ts=now, id=row['id'], evidence='', changes=dict(
                reverted=True, next=f'#{by} reverted #{number}, which this report was closed on: say what is open again')), blocking=False)
    ends, ordered = pr_ends(root, numbers, facts), {str(d['pr']) for d in _decisions(root)}
    for row in rows:
        prs, written = named[row['id']], row.get('since') or row.get('ts') or now
        said, landed, held = merge_only.get(row['id'], ('', False, False))
        ended = {n for n in prs if n in ends and (ends[n][1] > written or landed and ends[n][0] == 'MERGED')}
        if prs & ordered or not ended or held and any(ends[n][0] != 'MERGED' for n in ended):
            continue
        before, asked = beyond_merge(said, ended) if row['id'] in merge_only and all(ends[n][0] == 'MERGED' for n in ended) else (said, '')
        if asked and not before:
            continue  # no routine sentence: the report stays as it is
        if ended != prs:
            if str(row.get('pr')) not in ended:
                continue
            terms = live_terminals(fresh=True) if terms is None else terms
            if not row.get('from') or owner_alive(row['from'], terms) is not False:
                continue
            for number in sorted(prs-ended, key=int):
                if any(r.get('pr') == number and r['id'] != row['id'] and r.get('state') in ('open', 'blocked')
                       for r in ours(store_state(root)[0].values())):
                    continue
                ident = 'report-pr-' + hashlib.sha256((row['id']+'\0'+number).encode()).hexdigest()[:12]
                text = f'PR #{number} still waiting; retained from a settled summary'
                store_add(root, dict(t='open', id=ident, ts=row.get('ts') or written, source='handoff', pr=number,
                                     session=row.get('session') or '', owner=row.get('owner') or '', item=text, report=text,
                                     next=row.get('next') or 'Finish this pull request', summary=row['id'],
                                     **{'from': row['from']}), blocking=False)
        commits = {n: facts[n][3][:9] for n in ended if len(facts.get(n) or []) > 3 and facts[n][3]}
        proof = ', '.join(f"#{n} {ends[n][0].lower()} {time.strftime('%d %b %H:%M', time.localtime(ends[n][1]))}"
                          + (f' as {commits[n]}' if n in commits else '') for n in sorted(ended, key=int))
        rest = ''
        if asked:  # written before the report closes, so a break between the two loses nothing
            rest = 'report-after-' + hashlib.sha256(row['id'].encode()).hexdigest()[:12]
            item = f"Merged ({proof}); still open from its report: {asked}"
            # written after the merge it can be a fault on production: it keeps the report's own short deadline
            later = DEFAULT_WITHIN_H * 3600 if any(ends[n][1] <= written for n in ended) else 86400
            store_add(root, dict(t='open', id=rest, ts=now, source='handoff', session=row.get('session') or '', owner=row.get('owner') or '',
                                 item=item, report=item, next='Do what the report still asks beyond the merge', summary=row['id'], beyond=True,
                                 evidence='', next_check_at=now + later, **({'from': row['from']} if row.get('from') else {})), blocking=False)
        store_add(root, dict(t='close', ts=now, id=row['id'], evidence='settled by its pull request: ' + proof
                             + ('' if ended == prs else f"; its sender {row['from']} ended")
                             + (f'; what it asks beyond the merge is {rest}' if rest else '')), blocking=False)
        closed += 1
    return closed


def gone_everywhere(paths, run=None):
    """The proof that a thing he removed by hand is gone: 'absent on all N machines: <paths>'. A path in the home folder is looked
    up on this machine and on every machine that runs work; one that holds it, or cannot be read now, is a SystemExit."""
    import machine_allocator as alloc
    import subprocess
    run, home, rel = run or subprocess.run, Path.home(), []
    for path in paths:
        full = Path(os.path.normpath(Path(path).expanduser()))
        if home not in full.parents:
            raise SystemExit(f'--gone needs a path inside the home folder, not {path}')
        rel.append(str(full.relative_to(home)))
    look = 'for p in "$@"; do if [ -e "$HOME/$p" ] || [ -L "$HOME/$p" ]; then echo "$p"; fi; done; echo looked'
    registry = alloc.read_registry()
    out = alloc.ruled_out(registry)
    machines = [m for m in registry.get('machines', []) if not {m.get('name'), m.get('herdr')} & out]
    for m in machines:
        name = m.get('herdr') or m.get('name')
        if m.get('_quiet_order'):
            raise SystemExit(f'{name} is told to be quiet, so nobody can look there now')
        shell = ['bash', '-c', look, 'look', *rel]
        try:
            got = alloc.run_hc(shell if m.get('local') else ['hc', 'exec', '--on', name, '--timeout', '20', '--', *shell], run,
                               capture_output=True, text=True, timeout=40)
        except (OSError, subprocess.TimeoutExpired):
            raise SystemExit(f'{name} could not be read') from None
        lines = got.stdout.split('\n')
        if got.returncode or 'looked' not in lines:
            raise SystemExit(f'{name} could not be read')
        still = [p for p in rel if p in lines]
        if still:
            raise SystemExit(f"still on {name}: {', '.join(still)}")
    if not machines:
        raise SystemExit('no machine is registered here')
    return f"absent on all {len(machines)} machines: {', '.join('~/' + p for p in rel)}"


CONFIG_CONTACT = 'sub-orchestrator'
CONFIG_LEAD = 'config-lead'  # a list for the live config Sub-orchestrator alone: with none it waits, no Orchestrator hears it
PROGRAM_SOURCES = ('config-check', 'config-repair', 'real-use', 'machine-health')  # rows a program made
ACCESS_CHECKS = ('check-keys-', 'check-logins-', 'check-database-')  # bin/config_checks.py: named, and told an Orchestrator when no lead takes it
LEAD_MISSING, LEAD_WAIT_S = '.context/config-lead-missing.json', 5 * 3600


def lead_missing(root, now, missing):
    """For how long no config lead could be told. `missing` False is a list it took: the clock starts again."""
    path = Path(root) / LEAD_MISSING
    if not missing:
        path.unlink(missing_ok=True)
        return 0
    try:
        since = float(json.loads(path.read_text())['since'])
    except (OSError, ValueError, KeyError, TypeError):
        import atomic_file
        since = now
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_file.write_text(path, json.dumps({'since': now}))
    return now - since


def only_counted(row):
    """Is this one of the rows a program made that a list only counts? A row about a login, a key or a database is named."""
    return row.get('source') in PROGRAM_SOURCES and not str(row.get('id')).startswith(ACCESS_CHECKS)


def lead_alone(row, target):
    """Does this row of the config record stay with the config's lead? Every row a program made does. So does any other that
    would go to an Orchestrator, unless he typed it or it is a promise its owner was told of and left."""
    if row.get('source') in PROGRAM_SOURCES:
        return True
    return (not target.startswith(AREA_TARGET) and row.get('source') not in HIS_ASKS
            and not (row.get('source') == 'promise' and row.get('silent')))


AREA_TARGET = 'area:'  # a summary for a Sub-orchestrator: area:<profile>:<area>


def alert_version(row):
    """What must stay the same for a row to count as already told. A live check's readings count too."""
    seen = [row['id'],row.get('handed_ts') or row.get('since'),row.get('owner'),row.get('next_check_at'),row.get('evidence')]
    if row.get('source') == 'product':
        seen += [row.get('delivery'),len(row.get('checks') or [])]
    return hashlib.sha256(json.dumps(seen,sort_keys=True).encode()).hexdigest()


def rehome(root, rows, live, now):
    """Note the area of each record's owner while that owner lives, and hand the record of an owner that is gone to the lead of
    that area, else to the Orchestrator (agent_roles.home). Returns whether anything was written."""
    import agent_roles
    terms, wrote, mine, everything = None, False, '', {}
    for row in rows:
        address = agent_roles.terminal_of(row.get('owner'))
        if not address or row['state'] not in ('open', 'blocked') or row.get('source') in OWN_CLOCK:
            continue
        lead = live['subs'].get(agent_roles.area_of(address, live)) or {}
        if (live['terms'].get(address) or {}).get('live'):
            if lead.get('area') and lead['area'] != row.get('area'):
                store_add(root, dict(t='shape', ts=now, id=row['id'], parts=dict(area=lead['area'])), blocking=False)
                wrote = True
            continue
        terms = live_terminals(fresh=True) if terms is None else terms
        if owner_alive(row['owner'], terms) is not False:
            continue
        mine = mine or agent_roles.profile_here(str(root))[0]
        lead = live['subs'].get(agent_roles.home(row, live, mine, config_root=config_repo(root))[0])
        owner = 'orchestrator' if not lead else CONFIG_CONTACT if lead['scope'] == 'config' else f"{CONFIG_CONTACT}:{lead['area']}"
        store_add(root, dict(t='update', ts=now, id=row['id'], evidence=f"its owner {row['owner']} is gone", handed=True,
                             changes=dict(owner=owner, next_check_at=now, handed_at=now)), blocking=False)
        with contextlib.suppress(Exception, SystemExit):  # nobody is there to name his messages: what can be found goes along
            import raw_words
            everything = everything or store_state(root)[0]
            link_words(root, row, everything, raw_words.needed(row, everything))
        wrote = True
    return wrote


def his_sleep(root, now):
    """(his sleep order stands, ids of his dropped asks): while he sleeps, a row that only waits for his answer stays off an Orchestrator's
    list. (False, set()) when either cannot be read: a row too many costs less than a lost one."""
    try:
        import machine_allocator
        asleep = machine_allocator.quiet_active(machine_allocator.read_quiet(machine_allocator.quiet_order_path()), now)
        return (True, {r['id'] for r in dropped_parts(root, now)}) if asleep else (False, set())
    except (Exception, SystemExit):  # noqa: BLE001
        return False, set()


# The step itself opens with the wait. A wait named later in it is one part of work somebody has to do, and that row goes out.
HIS_ANSWER = re.compile(r"^\W*(?:(?:waits?|waiting|awaits?|awaiting|pending|blocked)(?: (?:for|on|by))? (?:simon\b|his (?:answer|word|yes|ok|decision|approval|reply)\b)"
                        r"|needs? (?:simon\b|his (?:answer|word|yes|ok|decision|approval|reply)\b)"
                        r"|(?:merge|start|land|deploy)\b[^.,;\n]{0,40}\b(?:after|once|when) (?:simon|he) (?:says?|decides?|answers?|confirms?|approves?|replies)\b"
                        r"|simon\s*:(?!\s*(?:he )?(?:said|answered|approved|confirmed|typed|yes\b(?! or))))", re.I)


def waits_for_his_answer(row):
    """Does the list to an Orchestrator hold this row while he sleeps? Only one that is his, or whose next step opens with the wait for
    his answer; everything else goes out."""
    return owner_kind(row.get('owner')) == 'simon' or bool(HIS_ANSWER.search(row.get('next') or ''))


def receiver_profile(root, target=''):
    """The profile of whoever hears a list for `target`, as alert_overdue names it."""
    if str(target or '').startswith(AREA_TARGET):
        return target[len(AREA_TARGET):].split(':', 1)[0]
    if target and target not in (CONFIG_CONTACT, CONFIG_LEAD, AFTER_MERGE_OWNER):
        return target
    import agent_roles
    return agent_roles.profile_here(str(root))[0]


def _own_steps(root, send, now, out):
    """What a pass does for a ledger of its own profile before it reads the rows. How many steps after a merge it told of."""
    steps = 0
    try:
        take_in(root)
    except OSError:  # its files stay for the next pass
        out['unknown'] += 1
    try:
        out['settled'] = settle_reports(root, now)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):  # the alert still goes out
        out['unknown'] += 1
    try:
        out['typed'] = typed_daily(root, send, now) if TYPED_DAILY else 0
    except (OSError, RuntimeError, ValueError, SystemExit, subprocess.SubprocessError):  # tried again on the next pass
        out['typed'] = 0
    with contextlib.suppress(OSError, ValueError, KeyError, subprocess.SubprocessError):  # side work: the next pass tries it
        read_again_in_background(root, now)
    try:
        steps = after_merge_tell(root, send, now)
        out['sent'] += steps; out['messages'] += bool(steps)
    except (OSError, RuntimeError, ValueError, KeyError, SystemExit, subprocess.SubprocessError):  # tried again on the next pass
        out['unknown'] += 1
    return steps


def alert_overdue(root, send, now=None, mine=None):
    """One summary for each session a project's rows go to: the Sub-orchestrator whose area holds a row, else the
    Orchestrator of the profile of the chat it came from, else the root's own (bin/agent_roles.py home). A row an area
    was told and left unchanged for agent_roles.SILENT_S goes to the Orchestrator. It tells what is new or changed: his asks first, and one of his is receipted only when
    a delivered summary named it, in the same journal. `open --all` keeps every row.
    While he sleeps, what waits for his answer stays off an Orchestrator's list, one of his asks that was dropped excepted. It has no
    receipt, so the next list counts it.
    send(root, text[, profile]) answers True (delivered), False (nothing was typed) or anything else (it may have gone out).
    `mine` names the profiles this pass may write for (bin/supervisor.py overdue_pass), None for all: what another one hears is left as it
    is, with no receipt, for a pass of that profile, and the ledger's own upkeep is left to the profile it belongs to."""
    now = _now(now)
    out = dict(due=0,sent=0,waiting=0,unknown=0,messages=0,attempts=0,held=0,settled=0,typed=0)
    heard = lambda target='': mine is None or receiver_profile(root,target) in mine  # noqa: E731
    selected, steps, own_pass = [], 0, heard()
    if own_pass:
        steps = _own_steps(root, send, now, out)
    rows = held_rows(root, now)
    import agent_roles
    live = agent_roles.area_seats(me='')  # for every area, whichever session's pass this is
    if own_pass and live and rehome(root, rows, live, now):
        rows = held_rows(root, now)
    if own_pass and wake_carried(root, rows, now):
        rows = held_rows(root, now)
    # Results past their date: one list a day for each lead, never a message per row. A row whose lead got no list is told by itself.
    listed, on_list = set(), set()
    if config_repo(root):
        import outcome_verification
        try:
            lists, listed, on_list = outcome_verification.daily_list(root, send, now, live, heard=heard if mine is not None else None)
            out['sent'] += lists; out['messages'] += lists
        except (OSError, RuntimeError, ValueError, KeyError, SystemExit, subprocess.SubprocessError):  # tried again on the next pass
            out['unknown'] += 1
            on_list = outcome_verification.told_rows(now)
            outcome_verification.log_lists(now, 0)
        on_list = {'outcome-' + ident for ident in on_list}
    waits = [r for r in rows if r.get('after') and r['state'] == 'open']
    evts, merged = events(now=now), pr_states(root, {n for r in waits for n in r['after'].get('prs') or []}) if waits else {}
    late = None  # the live checks that are overdue: an area is reminded of them, the Orchestrator sees them in its rows
    seated = bool(live and live['subs'])
    mine_here = agent_roles.profile_here(str(root))[0] if seated else ''
    of_prs = agent_roles.pr_areas(rows, live) if seated else {}
    for row in rows:
        if (row['state'] not in ('open','blocked') or owner_kind(row.get('owner')) == 'simon' or row['id'] in on_list
                or row.get('source') in ('symptom','reply-watch',AFTER_MERGE) or row.get('source') == 'product' and not (live and live['subs'])
                or row.get('source') == 'product' and watch_state(row.get('delivery') or {})[0]  # after_merge_tell names its watch checks
                or TYPED_DAILY and only_typed(row) and now - typed_at(row, now) >= 86400
                and not lead_holds(row, live, mine_here, of_prs, config_repo(root))): continue  # the daily list has it
        if standing_hold(row): continue
        check = row.get('next_check_at')
        known = isinstance(check,(int,float)) and 0 < check < float('inf') and row.get('evidence') is not None
        fired = row.get('after') and row['state'] == 'open' and after_fired(row['after'], merged, evts)[0]
        # A date somebody gave (--until, or the day an untouched promise is due) is its owner's until half an hour after it:
        # the lead's list says nothing before. Earlier only when what it waited for happened, its owner is gone, or a told
        # promise changed. Every other deadline is filled in by shaped() and silences nothing.
        date = row.get('quiet_until') or row['state'] == 'open' and row.get('source') == 'promise' and row.get('due')
        last = row.get('last_overdue_alert') or {}
        if (date and (known or row.get('quiet_until')) and row.get('source') not in OWN_CLOCK and now < date + agent_roles.SILENT_S and not fired
                and (row.get('handed_at') or 0) <= last.get('at', 0)
                and not (last and not row.get('quiet_until') and last.get('version') != alert_version(row))):
            continue
        # Its owner hears of the deadline first, from its own hook; whoever leads it hears once, half an hour later.
        past = bool(row.get('due')) and now >= row['due'] + agent_roles.SILENT_S
        quiet = row.get('quiet_until')
        if not past and not fired and (quiet > now if quiet else known and check > now or row.get('after')): continue
        if row.get('source') == 'product':
            if late is None:
                late = {r['id'] for r in collect(root, '', '', now, include_old=True, complete=True, facts={})[0]
                        if r.get('source') == 'product' and r['status'] == 'overdue'}
            if row['id'] not in late: continue
        ended = WAS_CARRIED.search(row.get('next') or '')
        row['note'] = ended[0] if ended else 'past its deadline' if past else 'what it waited for has happened' if fired else ''
        version = alert_version(row) + row['note']
        if last.get('version') in (version, row.get('told_as', '') + row['note']):
            told_lead = str(last.get('to','')).startswith(AREA_TARGET) or row.get('source') == 'promise' and last.get('to') == CONFIG_LEAD
            if not (told_lead and now - last.get('at',now) >= agent_roles.SILENT_S
                    and not (live and agent_roles.on_it(live, row))): continue
            row['silent'] = True
        selected.append((row,version,known))
    if not selected: return out
    selected.sort(key=lambda item: (item[0].get('source') not in ALERT_HIS,bool(item[0].get('last_overdue_alert')),  # never named, then oldest
        ((item[0].get('source_message') or {}).get('at') or item[0].get('ts') or item[0].get('since') or 0),item[0]['id']))
    groups, own, profiles = {}, None, None
    prs = agent_roles.pr_areas(rows, live) if live else {}
    for item in selected:
        target = ''  # no origin, the service's own faults included: the root's own Orchestrator
        if item[0].get('owner') == CONFIG_CONTACT and item[0].get('scope') == 'config':
            target = CONFIG_CONTACT  # its owner, whoever asked: 37 such rows went to a profile whose Orchestrator never ran
        elif 'reply_to' in item[0]:
            if profiles is None:
                import agent_roles
                own, profiles = agent_roles.profile_here(str(root))[0], agent_roles.boundaries.profiles()
            route = item[0]['reply_to']
            profile = route.get('profile') if isinstance(route,dict) and route.get('role') == 'orchestrator' else None
            if not isinstance(profile,str) or profile not in profiles:
                out['due'] += 1; out['unknown'] += 1  # never sent to a guessed profile
                continue
            # Only this profile's chats read a project's ledger, so its own Orchestrator hears every row there: nobody else ever would.
            target = '' if profile == own or not (config_repo(root) or heard(profile)) else profile
        if live and live['subs']:
            if own is None:
                own = agent_roles.profile_here(str(root))[0]
            profile = own if target in ('',CONFIG_CONTACT) else target
            # a row from another profile's chat is config work only when it says so itself
            area, why = agent_roles.home(item[0], live, profile, prs, config_repo(root) and profile == own)
            if why:
                item[0]['up'] = why
                target = '' if target == CONFIG_CONTACT else target
            elif area:
                seat = live['subs'][area]
                target = CONFIG_CONTACT if seat['scope'] == 'config' else f"{AREA_TARGET}{profile}:{seat['area']}"
            elif item[0].get('source') == 'product':
                continue
        if config_repo(root) and lead_alone(item[0], target):
            target = CONFIG_LEAD
        elif config_repo(root) and item[0].get('source') == 'promise' and item[0].get('silent'):
            target = ''  # its lead was told and left it
        groups.setdefault(target,[]).append(item)
    attempted = {}
    for r in store_rows(root):  # every attempt starts that Orchestrator's gap, confirmed or not
        if r.get('t') == 'overdue-alert':
            attempted[r.get('to','')] = max(attempted.get(r.get('to',''),0),r.get('ts',0))
    told = _confirm_alerts(root,send,now,out,heard)
    # Whoever got a message in this pass gets the rest in the next one.
    busy = {t for t in groups if t in listed or t == '' and out['typed'] or steps and t.endswith(':' + AFTER_MERGE_AREA)}
    groups = {target:kept for target,items in groups.items() if (kept := [i for i in items if told.get(i[0]['id']) != i[1]])}
    asleep, dropped = his_sleep(root, now)
    order = sorted(groups, key=lambda t: (t != CONFIG_LEAD, t))  # first: what it cannot take goes on to '' in the same pass
    if CONFIG_LEAD in groups and '' not in groups: order.append('')
    for target in order:
        items = groups.get(target)
        if not items or not heard(target): continue
        last = attempted.get(target,float('-inf'))
        gap = 0 <= now-last < ALERT_GAP_S
        if asleep and target not in (CONFIG_CONTACT, CONFIG_LEAD) and not target.startswith(AREA_TARGET):
            kept = [i for i in items if i[0]['id'] in dropped or not waits_for_his_answer(i[0])]
            if len(kept) < len(items): out['held'] = 1
            if not kept: continue
            items = kept
        if target in busy or gap:
            out['held'] = 1  # the rows stay due and go into the next summary
        else:
            got = _alert(root,send,now,target,items,out)
            if target == CONFIG_LEAD and got is not None and lead_missing(root, now, got is False) >= LEAD_WAIT_S:
                groups[''] = [i for i in items if not only_counted(i[0])] + groups.get('', [])
    return out


def standing_hold(row):
    """A hold of his, as his words were typed when they were read: it stands until he lifts it, so it is never overdue and stays
    on every open list. One with a date or a wait runs out like any row. One whose text or step was written again is no longer
    known to be a hold."""
    return row.get('kind_of') == 'hold' and not (row.get('quiet_until') or row.get('after') or row.get('rewritten'))


def only_typed(row):
    """Words he typed that nobody has given a next step yet. The chat he typed them in has them, or the Orchestrator once that
    chat ended; a new worker sees neither the message before them nor its answer (24 Dec 2026: "2", "ok i'll wait"; and "done but my
    screen locked on the failed test 19", which was read as a fault report and got a worker)."""
    return (row.get('source'), row.get('next')) in (('request', TYPED_NEXT), ('ask', LEDGER_NEXT), ('symptom', SYMPTOM_NEXT)) and not row.get('merge_order')


def typed_at(row, now):
    """How old it is: since he typed it or somebody wrote it. Not `since`, the last note on it: on 31 Dec 2026 a restart gave each row a new
    owner, and 834 old asks were told as new."""
    return row.get('ts') or row.get('since') or now


def last_sent(rows, kind):
    """{receiver: the newest note of this kind}. A note without its receipt carries the whole text and may stay on this machine for a name in it;
    it is then read after the short one that settled it, of the same time. The settled one counts: on 28 Dec 2026 a list went out seven times."""
    out = {}
    for r in rows:
        old = out.get(r.get('to', ''))
        if r.get('t') == kind and not (old and old['ts'] == r['ts'] and r.get('unconfirmed') and not old.get('unconfirmed')):
            out[r.get('to', '')] = r
    return out


def lead_holds(row, live, profile, prs, config_root):
    """Does the live lead of an area have this row (agent_roles.home, as the hourly alerts ask it)? Then it goes to that lead."""
    if not (live and live['subs']):
        return False
    import agent_roles
    area, why = agent_roles.home(row, live, profile, prs, config_root)
    return bool(area) and not why


def typed_daily(root, send, now=None):
    """Once a day: what its reader does today, and the whole list in a file (bin/daily_list.py). On it are every ask that is still
    only_typed() after 24 hours, what was put off or dropped or closed, and the questions to him. A message the receiver has not
    confirmed is looked up by the same text, never typed twice: without a receipt it counts as told."""
    now, last = _now(now), last_sent(store_rows(root), 'typed-list').get('')
    state = None
    if last and now - last['ts'] < 86400:
        if not last.get('unconfirmed'): return 0
        text, count, at = last['unconfirmed'], last['count'], last['ts']
    else:
        import agent_roles
        import asked_questions
        import daily_list
        from config_events import scrub
        from shlex import quote
        take_in(root)
        settle_parts(root, now=now)
        parts = dropped_parts(root, now, 'groups')
        shut = closed_parts(root, now, last and last['ts'])
        dropped = [r for group in parts.values() for r in group] + shut
        rows = sorted((r for r in ours(store_state(root)[0].values()) if r['state'] == 'open' and only_typed(r) and 'part' not in r and now - typed_at(r, now) >= 86400),
                      key=lambda r: typed_at(r, now), reverse=True)
        asked = asked_questions.daily(root, now)
        import worker_liveness
        nobody = worker_liveness.nobody_kept()
        first = ''.join(f'\n- "{scrub(words, limit=80)}"' for words in nobody)
        bare = [r for r in without_proof(root) if r['id'] not in {d['id'] for d in dropped}]
        dropped += bare
        named = {r['id'] for r in dropped}
        waits = sorted((r for r in held_rows(root, now) if r['state'] == 'blocked' and (r.get('quiet_until') or 0) >= now and r['id'] not in named
                        and (owner_kind(r.get('owner')) == 'simon' or r.get('source') in HIS_ASKS and now - r['ts'] >= 86400)), key=lambda r: r['quiet_until'])
        for_him = [r for r in waits if owner_kind(r.get('owner')) == 'simon']
        faults = [r for r in ours(store_state(root)[0].values()) if r.get('put_off') and r['quiet_until'] >= now]  # all: there are few
        if not rows and not asked and not dropped and not waits and not faults: return 0
        at, count = now, len(rows) + len(asked) + len(dropped) + len(waits) + len(faults)
        live = agent_roles.area_seats(me='')
        if live and live['subs']:
            profile, prs = agent_roles.profile_here(str(root))[0], agent_roles.pr_areas(held_rows(root, now), live)
            his_leads = [r for r in rows if lead_holds(r, live, profile, prs, config_repo(root))]
        else:
            his_leads = []
        doubts = daily_list.doubtful(root, [r for r in shut if r['state'] == 'closed'] + bare)
        replaced = [r for r in store_rows(root) if r.get('t') == 'close' and r.get('replaced_by') and r['ts'] >= (last['ts'] if last else now - DROPPED_S)]
        full = '\n'.join([f'[from obligation safety net] The whole list: {len(rows)} asks he typed are open for over 24 hours and nobody wrote a next step. '
                          f'No worker is started on them. Close each with its proof, or name its owner and next step: '
                          f"python3 ~/.agents/bin/obligations.py close <id> --evidence ... | block <id> \"<next step>\" --owner <terminal>, both with --root {quote(str(root))}"]
                         + [f"- {r['id']} | {time.strftime('%d %b %H:%M', time.localtime(typed_at(r, now)))} | {scrub(' '.join(str(r.get('item') or '').split()), limit=100)}"
                            for r in rows]
                         + ([f'Put off to a date: {len(waits)}, each with its cause. {len(for_him)} of them wait for him; after the date their area has them again.'] if waits else [])
                         + [f"- {r['id']} | {time.strftime('%d %b %H:%M', time.localtime(r['quiet_until']))} | {scrub(' '.join(str(r.get('item') or '').split()), limit=100)} | {scrub(' '.join(str(r.get('next') or '').split()), limit=100)}{' | waits for him' if r in for_him else ''}"
                            for r in waits]
                         + ([f'Faults put off to a date: {len(faults)}'] if faults else [])
                         + [f"- {r['id']} | {r['put_off']} | {scrub(' '.join(str(r.get('item') or '').split()), limit=100)}" for r in faults]
                         + dropped_text(root, now, last and last['ts'], groups=parts)
                         + ([f'Closed with doubtful proof: {len(doubts)}.'] if doubts else [])
                         + [f"- {r['id']} | {why}" for r, why in doubts]
                         + ([f'Messages between agents kept for nobody: {len(nobody)}. hc knows neither end; they stay in {worker_liveness.lost_dir()}. They begin:{first}'] if nobody else [])
                         + ([f'Questions put to him: {len(asked)} to put again, each alone with its reply words, or to close with --evidence "withdrawn: <why>":', *asked] if asked else [])
                         + ([f'Questions closed because a newer one replaced them: {len(replaced)}. A wrong one opens again when it is put again.'] if replaced else [])
                         + [f"- {r['id']} | {r['evidence']}" for r in replaced])
        questions = asked_questions.unlisted(root) if asked else []
        terms = live_terminals(fresh=True) if faults else None
        ownerless = [r for r in faults if (address := agent_roles.terminal_of(r.get('owner'))) and owner_alive(address, terms) is False]
        found = daily_list.items(now, [r for r in rows if r not in his_leads], questions,
                                 [line.split(' | ', 1)[1] for line in asked if line.startswith('- asked together')], ownerless, doubts,
                                 asked_questions.replacements(questions)[1])
        text, state = daily_list.compose(root, now, last['ts'] if last else 0, full, found, len(parts['dropped']), [
            ('put off to a date', len(waits)), ('faults put off', len(faults)), ('asks a live lead has', len(his_leads)),
            ('questions open to him', len(questions)), ('closed since the last list', len(shut)), ('of them doubtful', len(doubts)),
            ('closed as replaced', len(replaced)), ('perhaps answered', len(parts['perhaps'])), ('messages kept for nobody', len(nobody))])
    try:
        got = send(root, text)
    except SystemExit:  # agent_roles.send ends so when it typed and found no receipt: looked up once more, then it counts as told
        got = False if last and text == last.get('unconfirmed') else 'pending'
    if got is False and last and text == last.get('unconfirmed'):  # it was typed and no receipt is found: typing it again gave him three on 28 Dec 2026
        store_add(root, dict(t='typed-list', ts=at, count=count, unproven=True))
        return 0
    if got is not False:
        store_add(root, dict(t='typed-list', ts=at, count=count, **({'unconfirmed': text} if got != True else {})))  # noqa: E712
        if state is not None:
            daily_list.keep(root, state)
    return count if got is True else 0


def _confirm_alerts(root, send, now, out, heard=lambda target: True):
    """{row: version} of the typed but unconfirmed summaries the receiver turned out to have. The same text sent again only
    looks at its native receipt, so nothing is typed twice; one still unconfirmed after the gap counts as not delivered and
    its rows go into the next summary."""
    told = {}
    waits = {to: r for to, r in last_sent(store_rows(root), 'overdue-alert').items() if r.get('unconfirmed')}
    for target,r in waits.items():
        if now-r['ts'] >= ALERT_GAP_S or not heard(target): continue
        try: got = send(root,r['unconfirmed'],*([target] if target else []))
        except (OSError,RuntimeError,ValueError,SystemExit,subprocess.SubprocessError): got = False
        if got == 'pending': continue
        store_add(root,dict(t='overdue-alert',ts=r['ts'],versions=r['waiting'] if got is True else {},**({'to':target} if target else {})))
        if got is not True: continue  # its receipt is gone: a second look would type it again
        _log_alert(now,True,len(r['waiting']),0)
        told.update(r['waiting']); out['sent'] += len(r['waiting']); out['messages'] += 1
    return told


def _log_alert(now, delivered, due, unknown):
    """delivered None: typed, and the receiver has not taken it yet, or not typed and tried again at the next pass; no verdict
    for the acceptance reader. False: a whole gap went by and it still has nothing."""
    try:
        import orchestrator_log
        orchestrator_log._append([dict(t='obligation-alert',at=now,delivered=delivered,due=due,unknown=unknown)],orchestrator_log.log_path())
    except OSError: pass


def _missed_alert(root, now, target):
    """True once per gap in which a summary for this target could not be typed: a dialog or his own text stood in the box. 31
    tries in one hour each read as a lost delivery, and the next try arrived (24 Dec 2026)."""
    first = None
    for r in store_rows(root):
        if r.get('to','') == target and r.get('t') in ('overdue-alert','alert-refused'):
            first = r if r['t'] == 'alert-refused' else None
    if first and now-first['ts'] < ALERT_GAP_S: return False
    store_add(root,dict(t='alert-refused',ts=now,**({'to':target} if target else {})))
    return bool(first)


def _alert(root, send, now, target, items, out):
    """Send one summary of these due rows to the root's own Orchestrator (target '') or that profile's; count into out."""
    from config_events import scrub
    from shlex import quote
    # Every project hands its config asks to the config ledger, so there a row with no route may come from any of them.
    shared = Path(root).resolve() == Path(os.environ.get('AGENT_HOME', Path.home()/'.agents')).resolve()
    lost = {row['id'] for row,_,_ in items if shared and 'reply_to' not in row}
    due, unknown = len(items), sum(not known or row['id'] in lost for row,_,known in items)
    out['due'] += due; out['unknown'] += unknown
    his = [item for item in items if item[0].get('source') in ALERT_HIS]
    rest = items[len(his):]
    programs = [i for i in rest if target == CONFIG_LEAD and only_counted(i[0])]
    shown = his[:ALERT_NAMED] + [i for i in rest if i not in programs][:ALERT_NAMED]
    # The first receipt an Orchestrator ever gives covers its whole backlog: 369 rows were called new at once on 24 Dec 2026.
    old = sum(not row.get('last_overdue_alert') and now-typed_at(row, now) > ALERT_OLD_S for row,_,_ in items)
    lines = [f"[from obligation safety net] {due-old} rows new or changed" + (f", and {old} older ones never confirmed as told before" if old else '')
             + f"; {len(his)} of the {due} are asks he typed; {unknown} with unknown fields."]
    for row,_,known in shown:
        ask = ' '.join(scrub(str(row.get('item') or 'unknown ask'),limit=300).split())
        missing = row['note'] if row.get('note') else 'unknown evidence or next check' if not known else 'no proof yet; check overdue' if not row.get('evidence') else 'check overdue'
        if row['id'] in lost: missing += '; no record of who asked: find out before you answer'
        if row.get('up'): missing += ' | up: ' + row['up']
        lines.append('- '+scrub(str(row['id']),limit=60)+' | owner '+scrub(str(row.get('owner') or 'unknown'),limit=60)+' | '+ask+' | '+missing)
    if programs:  # one line, however many: its owner reads them in the list below
        kinds = collections.Counter(str(i[0]['id']).split('-')[0] for i in programs)
        lines.append(f'- {len(programs)} rows a program made: ' + ', '.join(f'{kind} {n}' for kind, n in kinds.most_common()))
    more = due - len(shown) - len(programs)
    lines.append((f'{more} more are not named here. ' if more else '')+'List every open row: python3 ~/.agents/bin/obligations.py open --all --root '+quote(str(root)))
    text = '\n'.join(lines)
    named = {row['id']:version for row,version,_ in his[:ALERT_NAMED] + rest}  # the rest of his asks wait for the next one
    last = last_sent(store_rows(root), 'overdue-alert').get(target, {})
    if last.get('unconfirmed'): _log_alert(now,False,len(last['waiting']),0)  # typed a whole gap ago, and never taken
    reached = False; out['attempts'] += 1
    try:
        got = None
        try:
            got = send(root,text,*([target] if target else []))
        finally:  # an unconfirmed or failed attempt also starts the gap, so a queued summary is not typed twice
            if got is not False:
                store_add(root,dict(t='overdue-alert',ts=now,versions=named if got is True else {},**({'to':target} if target else {}),
                                    **(dict(unconfirmed=text,waiting=named) if got == 'pending' else {})))
        reached = True if got is True else False if got is False else None
        if reached: out['sent'] += len(named); out['messages'] += 1
        else: out['waiting'] += due
    except (OSError,RuntimeError,ValueError,subprocess.SubprocessError): out['waiting'] += due
    sent = got
    if got is False and not _missed_alert(root,now,target): reached = None
    _log_alert(now,reached,due,unknown)
    return sent


def owner_alive(owner, terminals):
    """True when an agent still runs in the owner's terminal (address, its tail after the machine, or its space name),
    False when the terminal is gone or only a shell is left (the agent exited), None when unknown."""
    owner = re.sub(r'^((?:[\w.-]+/)?t\d\w*)\s.*', r'\1', str(owner or '').strip(), flags=re.S)  # "t4 export-page": how a worker signs
    if terminals is None or owner.split('/')[0] in getattr(terminals, 'away', ()):
        return None
    import worker_liveness
    matches = worker_liveness.matching_terminals(owner, terminals)
    if matches is None or len(matches) > 1:
        return None  # ambiguous short names never prove an owner ended
    t = matches[0] if matches else None
    alive = bool(t and t.get("state") not in ("finished", "exited", "ended", "dead")
                 and t.get("agent") in AGENT_APPS)
    return None if not alive and not getattr(terminals, 'fresh', True) else alive


def collect(root, ledger_text="", session="", now=None, include_old=False, complete=False, facts=None, everywhere=False):
    """Every open obligation as {id, source, owner, kind, item, next, age_min, status} where status is overdue,
    waiting, worker, simon or blocked. `everywhere`: also those another machine looks after; only a list to read asks for them."""
    now = _now(now)
    items, overrides = store_state(root)
    if not everywhere:
        items = {r['id']: r for r in ours(items.values())}
    for o in items.values():
        if 'quiet_until' in o: o['owner'] = holder(o, now)
    rows, old = ledger_items(ledger_text, now, include_old, session) if ledger_text else ([], 0)
    orders = _decisions(root, session, facts=facts, verify=facts is None)
    items = {k: o for k, o in items.items() if o.get('source') in ('product', 'pr-question') or not session or not o.get("session") or o["session"] == session
             or o.get("touched_session") == session}
    read = ({n: [f.get("state"), f.get("mergedAt") or f.get("closedAt")] for n, f in facts.items()} if facts is not None else _pr_facts(root, [d["pr"] for d in rows] + [
        o.get("pr") for o in items.values() if o["state"] in ("open", "blocked")] + [d["pr"] for d in orders] + [
        n for o in items.values() if o["state"] in ("open", "blocked") for n in (o.get("after") or {}).get("prs", [])]))
    prs, ends = {n: f[0] for n, f in read.items() if f[0]}, {n: _local(f[1]) for n, f in read.items() if f[0] and f[1]}
    for item in items.values():
        if item.get('source') == 'pr-question' and item.get('state') in ('open', 'blocked') and prs.get(item.get('pr')) in ('MERGED', 'CLOSED'):
            try:
                store_add(root, dict(t='close', ts=now, id=item['id'], evidence='PR source reads ' + prs[item['pr']]), blocking=False)
                item['state'] = 'closed'
            except (OSError, StoreContention):
                pass  # Terminal PRs are excluded below even if the durable close needs a later retry.
    evts = events(now=now)
    shown = {thread(line) for line, _ in due(ledger_text, events(), now)} if ledger_text else set()
    terms = live_terminals() if facts is None and any(owner_kind(d["owner"]) == "worker" for d in rows) else None
    out = []

    def push(d, status):
        """A close or block naming the row's id or its #PR thread, written after the row's last progress, wins: a
        close drops it, a block lists it as blocked until DEFAULT_WITHIN_H later or its --until, then it is overdue again."""
        o = overrides.get(d["id"]) or (overrides.get("#" + d["pr"]) if d.get("pr") and d.get("source") != AFTER_MERGE else None)
        if d.get("source") not in ("symptom","product") and o and o["t"] != "answer" and o["ts"] >= (d.get("since") or 0):
            if o["t"] == "close":
                return
            if o.get("session"):
                d["touched_session"] = o["session"]
            if o["t"] == "update":
                d.update(o.get("changes", {}))
                if not o.get('handed'):
                    d["since"] = o["ts"]
                d['owner'] = holder(d, now)
                if owner_kind(d.get('owner')) == 'simon':
                    status = 'simon'
            else:
                had = '' if owner_kind(d.get('owner')) == 'simon' else d.get('owner')
                d.update(since=o["ts"], reason=o.get("reason", ""), owner=o.get("owner") or d.get("owner", ""))
                d.update(owner=holder({'held_by': had, **o, **d}, now) or '')
                if o['t']=='block':
                    d['next']=o.get('evidence') or o.get('reason') or d.get('next','')
                status = "simon" if owner_kind(d["owner"]) == "simon" else (
                    "overdue" if now > (d.get('quiet_until') or o.get('quiet_until') or o["ts"] + DEFAULT_WITHIN_H * 3600) else "blocked")
        d["age_min"] = int((now - d["since"]) / 60) if d.get("since") else 0
        d.setdefault('evidence', None)
        d.setdefault('next_check_at', None)
        d['check_state'] = 'unknown' if d['evidence'] is None or d['next_check_at'] is None else 'no proof yet' if not d['evidence'] else 'proof linked'
        if d.get('due') and now >= d['due'] and d['source'] not in (*OWN_CLOCK, 'reply-watch') and owner_kind(d.get('owner')) != 'simon':
            status, d['late'] = 'overdue', 'past its deadline of ' + time.strftime('%d %b %H:%M', time.localtime(d['due']))
        if status == 'overdue' and d.get('on_machine'):
            status = 'worker'  # its own machine follows it up
        if status == 'overdue' and standing_hold(d):
            status, d['late'] = 'waiting', ''
        d["status"], d["kind"] = status, owner_kind(d.get("owner"))
        out.append(d)
        return d

    for d in rows:
        # Reconcile is a view of the existing event, not a new work order. Keep unlinked blockers.
        reference = d["item"] + " " + d.get("next", "")
        candidates = [o for o in items.values() if not session or not o.get('session')
                      or session in (o.get('session'), o.get('touched_session'))]
        direct = [o for o in candidates if _named({'id': o['id']}, reference)]
        # A status-only human blocker can also cite the same immutable head or quoted ask.
        words = re.findall(r"[a-z0-9]+", d['item'].lower())
        aliases = []
        for o in candidates:
            if (o.get('source') == 'handoff' or owner_kind(o.get('owner')) != 'simon'
                    or d.get('state') != 'blocked' or not waits_on_simon(d)):
                continue
            shared_head = (re.match(r'^(?:main|head)\s+[0-9a-f]{7,40}\b', d['item'], re.I)
                           and set(SHA_RE.findall(d['item'])) & set(SHA_RE.findall(o.get('item', '') + ' ' + o.get('next', ''))))
            same_ask = len(words) >= 4 and ' '.join(words) in ' '.join(re.findall(r"[a-z0-9]+", o.get('item', '').lower()))
            if shared_head or same_ask:
                aliases.append(o)
        if direct or len(aliases) == 1:
            continue
        if d.get('owner') and not waits_on_simon(d) and not d.get('when'):
            continue  # Agent reconcile status is a view, never a new work order.
        if not complete and d["pr"] and prs.get(d["pr"]) in ("MERGED", "CLOSED") and not LONG_RUNNING.search(d["item"] + d["next"]) \
                and not (d["when"] and d["when"][0] == "time"):
            continue
        kind, age_s = owner_kind(d["owner"]), now - d["since"]
        if not complete and d["id"] in shown and not (kind == "worker" and owner_alive(d["owner"], terms) is False):
            continue  # the intent-ledger hook already shows it as OBLIGATIONS DUE
        if d["state"] == "blocked" or kind == "simon":
            push(d, "simon" if kind == "simon" else "blocked")
        elif kind == "worker" and d["state"] == "open" and owner_alive(d["owner"], terms) is False:
            d["next"] = (f"owner {d['owner']} is gone (no live agent in hc ls): re-dispatch it this turn "
                         f"(machine_allocator.py place, hc run) and write the new owner: {d['next']}")
            push(d, "overdue")
        elif kind != "self":  # a worker's clause, or an ownerless one: t1 chases it once stale
            if kind == "none" or age_s > DEFAULT_WITHIN_H * 3600:
                d["next"] = f"check on {d['owner'] or 'its owner'} (hc read; ask for a resend or reassign): {d['next']}"
            push(d, "worker" if kind == "worker" and age_s <= DEFAULT_WITHIN_H * 3600 else "overdue")
        elif d["when"] and d["when"][0] == "time":
            due_at = _local(d["when"][1])
            push(d, "overdue" if due_at and now >= due_at else "waiting")
        elif d["when"]:
            push(d, "overdue" if age_s > DEFAULT_WITHIN_H * 3600 else "waiting")
        else:
            push(d, "overdue" if age_s > OVERDUE_MIN * 60 else "waiting")

    carried = still_open(items.values())
    for o in items.values():
        if o["state"] not in ("open", "blocked"):
            continue
        if o.get("source") not in ("symptom","product") and not complete and o.get("pr") and prs.get(o["pr"]) in ("MERGED", "CLOSED") and merge_ends(o, ends.get(o["pr"])):
            continue
        extra = merge_commit(o) + hang_on(carried.get(o["pr"], []) if o.get("source") == "product" and o.get("landed_at") else [])
        d = {**o, "id": o["id"], "source": o.get("source", "handoff"), "owner": o.get("owner", "t1"), "item": o["item"].replace(merge_commit(o), "") + extra, "extra": extra,
             "next": o.get("next", ""), "since": o["since"], "pr": o.get("pr", ""), "reason": o.get("reason", "")}
        kind = owner_kind(d["owner"])
        if o.get("after") and o["state"] == "open":
            # A conditional promise waits on its PRs, then is due at once: a merge FIRES it, never drops it.
            fired, why = after_fired(o["after"], prs, evts)
            d["when"] = why
            if fired:
                d["next"] = f"{why}: {o.get('next', '')}; close it with the evidence (message link, sha)"
            push(d, "overdue" if fired else "waiting")
            continue
        if o.get('source')=='product':
            d['when']='verified production deployment'
            pending = []
            for c in o.get('criteria',[]):
                history = [e for e in o.get('checks',[]) if e['criterion']==c['id']]
                last = history[-1] if history else {}
                if last.get('result')=='pass' and last.get('kind')=='real-use':
                    continue
                start = o.get('landed_at')
                if start:
                    due_at = start if not last else min(start+c['deadline_seconds'],last['at']+c['cadence_seconds'])
                    pending.append((due_at,c))
            if pending:
                due_at,c = min(pending,key=lambda pair:pair[0])
                history=[r for r in o.get('checks',[]) if r['criterion']==c['id']]
                last=history[-1] if history else {}
                action=(f"Read the independent real-use measurement after successful smoke {last.get('sha256','')[:12]}"
                        if last.get('kind')=='smoke' and last.get('result')=='pass' else
                        "Run the authorized read-only Deploy TLDR smoke after verifying production deployment")
                d['next']=(f"{action} for {o['repo']}#{o['pr']}, merge {o.get('merge_sha')}, criterion {c['id']}, "
                           f"signal {c['signal']}. If the deployment provider lacks a verified adapter, recover native "
                           "release evidence with the smoke owner. Preserve write and spend approvals.")
                push(d,'overdue' if now>=due_at else 'waiting')
            elif o.get('landed_at') and not o.get('criteria'):
                delivery=o.get('delivery') or {}
                state=(delivery.get('deploy') or {}).get('state')
                smokes=' / '.join(delivery.get('smokes') or [])
                d['when']='its production deploy' if state!='success' else 'its Smoke line'
                if smokes:
                    d['next']+=' Smoke lines: '+smokes
                late=now-o['landed_at']>(SMOKE_WAIT_S if state=='success' else DEPLOY_WAIT_S)
                check,failed=watch_state(delivery)
                smoked=bool(o.get('beside') or (delivery.get('smoke') or {}).get('result')=='pass')
                ripe=check if check and now>=check else None
                if ripe or failed:
                    smoke='' if smoked else ' Its smoke is open too. '+d['next']
                    # since is the check's own time: a row a day old is triaged, never launched.
                    d.update(when='its watch',watch_due=True,since=ripe or failed['at'],next=watch_next(o,ripe,failed)+smoke)
                    push(d,'overdue')
                    continue
                if check and smoked:
                    d.update(when='its watch check '+watch_label(delivery,check),
                             next='The queue hands out the next watch check at '+time.strftime('%d %b %H:%M UTC',time.gmtime(check)))
                    push(d,'waiting')
                    continue
                d['smoke_failed']=(delivery.get('smoke') or {}).get('result')=='fail'
                push(d,'overdue' if (o.get('quiet_until') or 0)<=now and (late or state in ('success','failure')) else 'waiting')
            else:
                push(d,'overdue' if o.get('landed_at') else 'waiting')
            continue
        if o.get("source") == "reply-watch" and o["state"] == "open":
            import reply_watch  # a sent ask's reply watch: its own cadence, reply and delegation (bin/reply_watch.py)
            status, d["item"], d["next"] = reply_watch.view(o, now)
            push(d, status)
            continue
        if kind == "simon":
            push(d, "simon")
        elif o.get("source") == AFTER_MERGE and o["state"] == "open":
            push(d, "overdue" if now >= o["due"] else "waiting")
        elif o["state"] == "open":
            check = max(o["since"] + OVERDUE_MIN * 60, o.get("next_check_at") or 0)
            push(d, "overdue" if now > check else ("waiting" if kind == "self" else "worker"))
        else:
            push(d, "blocked")  # push() re-dates it from the block and resurfaces it after DEFAULT_WITHIN_H

    if orders:
        import decision_ledger
        waiting = decision_ledger.waiting([d for d in orders if d["action"] == "merge" and d["pr"]], root)
    for dcs in orders:
        if not complete and dcs["pr"] and prs.get(dcs["pr"]) in ("MERGED", "CLOSED"):
            continue
        since = _local(dcs.get("ts")) or now
        kind = "merge order" if dcs["action"] == "merge" else "order"
        d = {"id": "o-" + dcs["id"], "source": "decision", "owner": "t1", "pr": dcs["pr"], "since": since,
             "session": dcs.get("session", ""), "merge_order": dcs["action"] == "merge",
             "order_head": dcs.get("head", ""), "queue_head": dcs.get("queue_head", ""),
             "item": f"Simon's {kind} #{dcs['pr'] or '?'}: \"{dcs['quote'][:70]}\""}
        if dcs["action"] != "merge":
            d["next"] = (f"carry it out ({dcs.get('target_text') or dcs['quote']})"[:160] + "; when a guard or tool "
                         "blocks it, try every other allowed route before asking him")
            push(d, "overdue" if now - since > OVERDUE_MIN * 60 else "waiting")
        elif dcs["status"] == "queued":
            # A run that queued it and then made no progress for OVERDUE_MIN is overdue too (2026-12-09: #2043 was
            # "queued" by refused runs for 5 hours while his order went unmet).
            queued = _local(dcs.get("queued_at")) or since
            d["next"] = (f"follow #{dcs['pr']} in the merge queue; if it is not merging, rerun the "
                         "pinned merge command or hand it to the session holding the order")
            push(d, "overdue" if now - queued > OVERDUE_MIN * 60 else "waiting")
        elif not dcs["pr"]:
            d["next"] = "bind the order to the PR its work became"
            push(d, "overdue" if now - since > OVERDUE_MIN * 60 else "waiting")
        else:
            d["next"] = f"carry out #{dcs['pr']}: {decision_ledger.auto_merge(dcs['pr'])} with its last push"
            if waits := waiting.get(dcs["id"]):
                d.update(conditional=waits, next=f"{waits}. Then {d['next']}")
            push(d, "overdue" if now - since > OVERDUE_MIN * 60 else "waiting")
        # Only this fresh PR snapshot can transfer the wait to the platform. The order stays open.
        if facts and queued_merge(d, facts.get(d['pr'])):
            d.update(platform_wait=True, status='waiting', next=f"Follow #{d['pr']} in GitHub's merge queue")

    for t, kind, when in _scheduled(root):
        if t.get('prompt', '').startswith('SESSION WAKE ['):
            continue  # infrastructure is not a new work item, and cannot keep its own wake alive
        if session and t.get("session") and t["session"] != session and t.get("armed_session") != session:
            continue
        awaiting_result = t.get("last_fired") and not t.get("result")
        if kind not in ("overdue", "pending") and not awaiting_result:
            continue
        nxt = (f"post `Task {t.get('id')} result: PASS|FAIL|DONE|OBSERVED <finding> | evidence: <source>` in the final "
               f"message, or name task-{t.get('id')} with an ETA while its job runs" if awaiting_result else
               f"run its prompt, then scheduled_tasks.py done {t.get('id')}")
        d = {"id": "task-" + str(t.get("id")), "source": "scheduled", "owner": "t1", "pr": "",
             "session": t.get("armed_session") or t.get("session", ""), "item": t["prompt"][:120], "next": nxt,
             "since": when.timestamp() if when else now}
        push(d, "overdue" if kind == "overdue" else "waiting")
    # Include unanswered inputs in the same durable work view as their eventual reply receipts.
    late = late_asks(ledger_text)
    for ask in ask_verdicts(ledger_asks(ledger_text,session,follow_up=True),ledger_text,now,overrides):
        if ask["verdict"] != "none":
            continue
        ident = ask["id"]
        pr = PR_RE.search(ask["ask"][:200])  # a number further down is talk, not what this row waits for
        push({"id": ident, "source": "ask", "session": ask["session"], "late": (ask["ts"], ask["session"]) in late, "dictated": ask["ask"].startswith(DICTATED),
              "owner": ask.get("owner") or "orchestrator", "item": ask["ask"],
              "next": LEDGER_NEXT, "pr": pr[1] if pr else "",
              "since": ask["ts"]}, "waiting")
    canonical = {(r.get('session', ''), r['pr']) for r in out if r.get('pr') and r.get('source') != 'handoff'
                 and not LONG_RUNNING.search(r.get('item', '') + ' ' + r.get('next', ''))}
    # A report whose next step somebody noted is work of its own, beside whatever row names the same pull request.
    out = [r for r in out if r.get('noted') or not (pr_delivery_report(r) and (r.get('session', ''), r.get('pr')) in canonical)]
    return out, old


# One bounded snapshot for reconciliation, intake and the heartbeat.
RECONCILE_BUDGET_S = 6.0  # leaves 4 s for local replay/output inside the installed 10 s hook


class GithubReader:
    """Bounded reads through the checkout's resolved GitHub profile."""
    def __init__(self, root, deadline):
        self.root, self.deadline = Path(root), deadline

    def read(self, command, limit=1.0, env=None):
        left = min(limit, self.deadline - time.monotonic())
        if left <= 0:
            return None
        try:
            run = subprocess.run
            if command[0] == "hc":
                import machine_allocator
                run = machine_allocator.run_hc  # nothing goes to a machine Simon ruled out
            p = run(command, capture_output=True, text=True, timeout=left, stdin=subprocess.DEVNULL, env=env)
            return p.stdout if p.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None

    def github_read(self, query, capability='github', *, variables=None, paginate=False, verify_viewer=False):
        # Resolve the boundary and exact CLI profile before consuming a token. Values stay in memory.
        registry = Path(__file__).resolve().parent / "connector_registry.py"
        raw = self.read([sys.executable, str(registry), "resolve", capability, "--cwd", str(self.root), "--json"])
        try:
            routes = json.loads(raw or "{}").get("routes", [])
        except ValueError:
            return None
        for route in routes:
            if route.get("kind") != "cli" or route.get("blocker"):
                continue
            code = ("import sys; sys.path.insert(0,sys.argv[1]); import connector_registry as c; "
                    "r=c.locate(sys.argv[2],sys.argv[3],sys.argv[4])[1]; "
                    "print((r.get('cli') or {}).get('profile',''))")
            profile = self.read([sys.executable, "-c", code, str(registry.parent), route["provider"], route["route"], str(self.root)])
            if not profile or not profile.strip():
                self.read([sys.executable, str(registry), "record", route["provider"], route["route"],
                           "fail", "--cwd", str(self.root), "--reason", "GitHub route profile unavailable"])
                continue
            clean = {k: v for k, v in os.environ.items()
                     if k not in ("GH_REPO", "GH_HOST", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                                  "GITHUB_ENTERPRISE_TOKEN")}
            clean['GH_HOST'] = 'github.com'
            token = self.read(["gh", "auth", "token", "--hostname", "github.com", "--user", profile.strip()], env=clean)
            answer = None
            if token:
                args = ["gh", "api", "graphql", "-f", f"query={query}"]
                for key, value in (variables or {}).items():
                    args.extend(["-f", f"{key}={value}"])
                if paginate:
                    args.extend(["--paginate", "--slurp"])
                answer = self.read(args, 120 if paginate else 2.0, env=dict(clean, GH_TOKEN=token.strip()))
                if verify_viewer:
                    try:
                        pages = json.loads(answer or "null")
                        if not paginate:
                            pages = [pages]
                        if not pages or not all(not page.get('errors') and
                                page['data']['viewer']['login'].casefold() == profile.strip().casefold()
                                for page in pages):
                            answer = None
                    except (ValueError, TypeError, KeyError, AttributeError):
                        answer = None
            self.read([sys.executable, str(registry), "record", route["provider"], route["route"],
                       "ok" if answer else "fail", "--cwd", str(self.root), "--reason",
                       "bounded obligation PR snapshot" if answer else "PR snapshot unavailable on this profile"])
            if answer:
                return answer
        return None


class ObligationSnapshot(GithubReader):
    def __init__(self, root, sid, terminal="", transcript="", now=None, deadline=None):
        self.root, self.sid, self.terminal, self.transcript = Path(root), sid, terminal, transcript
        self.now, self.deadline = _now(now), deadline if deadline is not None else time.monotonic() + RECONCILE_BUDGET_S
        self.terms, self.screens, self.prs = None, {}, {}
        self.tasks = _scheduled(root)
        self.refresh()

    def refresh(self):
        text = _ledger_text(self.root)
        with store_lock(self.root, blocking=False):
            self.rows, _ = collect(self.root, text, self.sid, self.now, include_old=True, complete=True, facts=self.prs)
        for line, why in due(session_ledger(text, self.sid), events(), self.now):
            if not DONE.search(line):
                continue
            # Preserve the old due gate's evidence requirement when replacing its once-only Stop block.
            owner = OWNER.search(line)
            self.rows.append({"id": thread(line), "source": "ledger", "owner": owner[1].strip() if owner else "",
                              "item": line.split("->")[0].strip("- "), "next": why, "since": self.now,
                              "status": "waiting", "pr": ""})

    def observe(self, inbox=False):
        self.refused = refused_config(self)  # local ownership evidence before any remote probe spends the budget
        stub = os.environ.get("OBLIGATIONS_LIVE")
        raw = stub if stub is not None else self.read(["hc", "ls", "--json"])
        try:
            data = json.loads(raw or "null")
            self.terms = data.get("terminals") if isinstance(data, dict) else data
        except (ValueError, AttributeError):
            self.terms = None
        if inbox:
            scan_worker_requests(self)
        numbers = sorted({str(r["pr"]) for r in self.rows if session_item(r, self.sid) and r.get("pr") and str(r["pr"]).isdigit()}
                         | {str(n) for r in self.rows if session_item(r, self.sid) for n in (r.get("after") or {}).get("prs", [])})
        stub = os.environ.get("OBLIGATIONS_PR_STATES")
        if stub is not None:
            self.prs = {n: v if isinstance(v, dict) else {"state": v} for n, v in json.loads(stub or "{}").items()}
        elif numbers:
            url = self.read(["git", "-C", str(self.root), "remote", "get-url", "origin"])
            m = re.search(r"github\.com[:/]([^/]+)/([^/\s]+?)(?:\.git)?\s*$", url or "")
            if m:
                query = "{repository(owner:%s,name:%s){%s}}" % (json.dumps(m[1]), json.dumps(m[2]), " ".join(
                    f"p{n}:pullRequest(number:{n}){{state headRefOid mergedAt url mergeCommit{{oid}} mergeQueueEntry{{id}} autoMergeRequest{{enabledAt}}}}" for n in numbers[:100]))
                raw = self.github_read(query)
                try:
                    repo = ((json.loads(raw or "{}").get("data") or {}).get("repository") or {})
                    self.prs = {n: repo["p" + n] for n in numbers if repo.get("p" + n)}
                except (ValueError, AttributeError):
                    pass
        return self

    def worker_status(self, owner, eta_seconds=None):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import worker_liveness as wl
        t = wl.find_terminal(owner, self.terms or [])
        if not t:
            return {"verdict": "UNKNOWN", "next": "inspect owner inventory"}
        address = t["address"]
        if address not in self.screens:
            raw = self.read(["hc", "read", address, "--json"], 0.5)
            try:
                self.screens[address] = json.loads(raw or "{}").get("text", "")
            except (ValueError, AttributeError):
                self.screens[address] = ""
        eta = eta_seconds or next((r.get('eta_seconds') for r in self.rows if r.get('owner') == owner and r.get('eta_seconds')), None)
        return wl.terminal_observation(t, self.screens[address], now=self.now, eta_seconds=eta)

    def busy(self, owner):
        return self.worker_status(owner)["verdict"] == "RUNNING"


def reconcile_obligations(snapshot, prompt=""):
    """Append fact-backed updates to the existing event store, never edit a human's ledger."""
    root, sid, now = snapshot.root, snapshot.sid, snapshot.now
    changed = []
    merged = [dict(fact, number=n) for n,fact in snapshot.prs.items() if fact.get('state')=='MERGED' and fact.get('mergedAt')]
    if merged:
        try:
            note_product_merges(root,merged,blocking=False)
        except (OSError,ValueError,subprocess.SubprocessError):
            pass  # Periodic scoped inventory retries this optional evidence write.
    for r in snapshot.rows:
        if r.get('source') in ('symptom','product',AFTER_MERGE):
            continue
        reports = [(sender, body) for sender, body in handoffs(prompt) if "REPORT TO ORCHESTRATOR:" in body and
                   ((re.search(r"\bitem:\s*" + re.escape(r["id"]) + r"\s*(?:\||$)", body, re.I)) or
                    (r.get("pr") and str(r["pr"]) in PR_RE.findall(body)))]
        if not session_item(r, sid) and not reports:
            continue
        changes, evidence = {}, ""
        fact = snapshot.prs.get(str(r.get("pr")), {})
        if fact.get("state") in ("MERGED", "CLOSED"):
            # A merge completes a PR task; it only triggers a post-deploy check, never proves its result.
            if merge_ends(r, _local(fact.get('mergedAt') or fact.get('closedAt') or '')):
                evidence = f"PR #{r['pr']} {fact['state']} {fact.get('url', '')} {fact.get('headRefOid', '')}".strip()
                changed.append(store_add(root, {"t": "close", "id": r["id"], "ts": now,
                                                "session": sid, "evidence": evidence}, blocking=False))
                continue
        if r.get('merge_order') and fact.get('state') == 'OPEN' and 'mergeQueueEntry' in fact and 'autoMergeRequest' in fact:
            if queued_merge(r, fact):
                proof = (fact.get('mergeQueueEntry') or {}).get('id') or (fact.get('autoMergeRequest') or {}).get('enabledAt')
                changes['queue_mark'] = 'queued:' + str(proof)
            elif str(r.get('queue_mark', '')).startswith('queued:'):
                changes['queue_mark'] = 'departed:' + r['queue_mark']
        head = fact.get("headRefOid")
        if head and head != r.get("head"):
            changes["head"] = head
            changes["next"] = SHA_RE.sub(head, r.get("next", ""))
            evidence = f"PR #{r['pr']} head {head}"
        import scheduled_tasks
        task = next((t for t, _, _ in snapshot.tasks if t.get("session") == sid
                     and scheduled_tasks.linked_task(r, t)), None)
        if task and task.get("last_fired") and task.get("result") and (
                (_local(task.get("result_at", "")) or 0) >= (_local(task["last_fired"]) or now)):
            changed.append(store_add(root, {"t": "close", "id": r["id"], "ts": now, "session": sid,
                                            "evidence": f"task {task['id']} fired {task['last_fired']}; {task['result']}"}, blocking=False))
            continue
        owner = r.get("owner", "")
        if owner_kind(owner) == "worker" and not owner.startswith("agent-") and owner_alive(owner, snapshot.terms) is False:
            changes.update(owner=snapshot.terminal or "orchestrator",
                           next=f"re-dispatch {r['item']}: {changes.get('next', r.get('next', ''))}")
            evidence = f"fresh hc ls: {owner} ended or retired"
        for sender, body in handoffs(prompt):
            named = re.search(r"\bitem:\s*([^|\n]+)", body, re.I)
            matches = (named and named[1].strip() == r["id"]) or (r.get("pr") and
                       str(r["pr"]) in PR_RE.findall(body))
            if matches and "REPORT TO ORCHESTRATOR:" in body:
                changes.update(next=next_for(body, sender, {}, request_mode=bool(r.get('worker_request')) or not r.get('pr')),
                               report=body, owner=snapshot.terminal or "orchestrator")
                evidence = f"worker report from {sender}"
        # Replayed reports and unchanged heads produce no extra progress rows.
        if changes and any(r.get(k) != v for k, v in changes.items()):
            changed.append(store_add(root, {"t": "update", "id": r["id"], "ts": now, "session": sid,
                                            "changes": changes, "evidence": evidence}, blocking=False))
    snapshot.refresh()
    return changed


def _named(row, text):
    """An exact item id/title or #PR identifies a single obligation; no global Action needed waiver."""
    if row.get("pr") and re.search(r"(?:#|\b(?:reply\s+)?(?:merge|approve|review|walk)\s+#?)%s\b" % re.escape(str(row["pr"])), text, re.I):
        return True
    return any(token and re.search(r"(?<![\w-])" + re.escape(token) + r"(?![\w-])", text, re.I)
               for token in (row.get("id"), row.get("item")))


def current_report(snapshot, before=None):
    """Consult the bounded transcript tail only for unattributed completion claims."""
    if hasattr(snapshot, 'current_report'):
        return snapshot.current_report
    snapshot.current_report = ''
    try:
        index = _transcript_index()
        for raw in native_tail(getattr(snapshot, 'transcript', '')):
            if b'"user"' not in raw:
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if entry.get('type') != 'user' or entry.get('isMeta') or entry.get('isSidechain'):
                continue
            if (entry.get('sessionId') != snapshot.sid or
                    (entry.get('origin') or {}).get('kind') not in (None, 'human') or
                    entry.get('turnOrigin') not in (None, 'human') or
                    entry.get('promptSource') not in (None, 'typed', 'queued') or
                    before and (_local(entry.get('timestamp')) or float('inf')) > before):
                continue
            content = (entry.get('message') or {}).get('content')
            if isinstance(content, list) and not any(x.get('type') == 'text' for x in content if isinstance(x, dict)):
                continue
            snapshot.current_report = reporter_words(index.content_text(content))
            break
    except OSError:
        pass
    return snapshot.current_report


def symptom_claim(row, said, snapshot, before=None):
    for sentence in re.split(r'[.!?\n]+', said):
        if re.search(r'\b(?:unverified|pending|not|never|if|when|until|once)\b', sentence, re.I):
            continue
        if re.search(r'\b(?:fixed|resolved|verified|done|gone)\b', sentence, re.I):
            if _named(row, sentence) or current_report(snapshot, before) == row['item']:
                return True
    return False


def armed_wake(row, snapshot):
    import scheduled_tasks
    for t, _, _ in snapshot.tasks:
        if scheduled_tasks.task_covers(row, snapshot.sid, t):
            return True
    wake = row.get("wake") or {}
    if wake.get("kind") == "gh-event" and wake.get("expires", 0) > snapshot.now:
        return _listener_identity(wake.get("pid"), snapshot) == wake.get("identity") and bool(wake.get("identity"))
    if wake.get("kind") == "quota":
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import quota_resume as qr
        try:
            timer = json.loads((qr.state() / "timer.json").read_text())
            pending = any(c.get("session") == snapshot.sid and c.get("status") == "pending" for c in qr.checkpoints())
            cmd = (["launchctl", "print", f"gui/{os.getuid()}/{qr.LABEL}"] if sys.platform == "darwin" else
                   ["systemctl", "--user", "is-active", qr.UNIT + ".timer"])
            return pending and timer.get("due", 0) > snapshot.now and snapshot.read(cmd) is not None
        except (OSError, ValueError):
            return False
    return False


def _listener_identity(pid, snapshot):
    """Exact executable, birth, same agent ancestry and repository. Never retain or print argv."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    raw = snapshot.read(["ps", "-p", str(pid), "-o", "comm=,lstart=,args="])
    fields = (raw or "").strip().split(None, 6)
    if len(fields) != 7 or Path(fields[0]).name != "gh":
        return None
    import shlex
    try:
        args = shlex.split(fields[-1])
    except ValueError:
        return None
    if len(args) < 3 or Path(args[0]).name != "gh" or args[1:3] != ["event", "listen"]:
        return None
    origin = snapshot.read(["git", "-C", str(snapshot.root), "remote", "get-url", "origin"])
    repo = re.search(r"github\.com[:/]([^/]+/[^/\s]+?)(?:\.git)?\s*$", origin or "")
    if not repo or not any(a in ("--repo=" + repo[1], "--repo", "-R") and
                           (a.startswith("--repo=") or i + 1 < len(args) and args[i + 1] == repo[1])
                           for i, a in enumerate(args)):
        return None
    table = snapshot.read(["ps", "-A", "-o", "pid=,ppid=,comm="])
    processes = {}
    for line in (table or "").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            processes[int(parts[0])] = (int(parts[1]), Path(parts[2]).name)

    def nearest_agent(start):
        seen = set()
        while start in processes and start not in seen:
            seen.add(start)
            parent, name = processes[start]
            if name in ("claude", "codex"):
                return start
            start = parent
        return None
    mine = nearest_agent(os.getpid())
    if mine is None or nearest_agent(pid) != mine:
        return None
    import hashlib
    return hashlib.sha256(raw.strip().encode()).hexdigest()


def refused_config(snapshot):
    if hasattr(snapshot, "refused"):
        return snapshot.refused
    common = snapshot.read(["git", "-C", str(Path(__file__).resolve().parent), "rev-parse",
                            "--path-format=absolute", "--git-common-dir"])
    if not common:
        return ["config queue ownership unavailable; next: inspect config_land_queue.py status and restore the bounded Git read"]
    common = Path(common.strip())
    snapshot.common = common
    latest = {}
    try:
        for line in (common / "agent-config-land-history.jsonl").read_text().splitlines():
            r = json.loads(line)
            latest[r["branch"]] = r
    except (OSError, ValueError, KeyError):
        pass
    findings = []
    for path in (common / "agent-config-branches").glob("*.json"):
        try:
            r = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        branch = r.get("branch", "")
        last = latest.get(branch, {})
        mine = snapshot.sid and snapshot.sid in (r.get("session"), r.get("queued_by"), last.get("by"))
        if mine and r.get("status") in ("blocked", "refused") and last.get("result") in ("blocked", "refused"):
            findings.append(f"{branch}: {r.get('note') or last.get('reason')}; next: fix its worktree, review --diff and enqueue again")
    return findings


def session_item(row, sid):
    """A legacy row belongs to nobody here until this session explicitly touches or re-owns it."""
    return bool(sid and sid in (row.get("session"), row.get("touched_session")))


def waits_on_simon(row):
    return owner_kind(row.get("owner")) == "simon" or bool(re.search(
        r"(?:\b(?:waiting|wait|awaiting|await|needs?|requires?|blocked)\s+(?:(?:on|for|by|until)\s+)?simon\b|^simon\s*:)",
        row.get("next", ""), re.I))


def session_state_path(sid):
    return LOG.parent / "obligation-gates" / (re.sub(r"[^\w.-]", "", sid or "nosession") + ".continuation")


def session_wake_requirement(snapshot):
    if not _drives(snapshot.terms, snapshot.terminal):
        return ''
    native = next((t for t in snapshot.terms or [] if t.get('address') == snapshot.terminal), {})
    if native.get('agent') == 'codex' or (os.environ.get('AGENT_MODEL_PROVIDER') == 'openai'
                                       and not os.environ.get('CLAUDE_CODE_SESSION_ID')):
        return ''  # Native CronCreate is a Claude session tool, not a Codex capability.
    import scheduled_tasks
    check = [r for r in snapshot.rows if not r.get('platform_wait')]
    if not check and snapshot.rows:
        return ''
    return scheduled_tasks.session_wake(snapshot.root, snapshot.sid, check)


def quiet_session_wake(snapshot, prompt):
    """Drop only a proven infrastructure wake with no changed facts and no uncovered agent work."""
    import hashlib
    import scheduled_tasks
    if getattr(snapshot, 'inbox_missed', None):
        return False
    if not any(t.get('session') == snapshot.sid and t.get('status') == 'pending'
               and t.get('job_id') and t.get('recurring') and t.get('prompt', '').startswith('SESSION WAKE [')
               and scheduled_tasks.norm(t['prompt']) == scheduled_tasks.norm(prompt or '')
               for t, _, _ in snapshot.tasks):
        return False
    owned = [r for r in snapshot.rows if session_item(r, snapshot.sid)]
    if (refused_config(snapshot) or any(not waits_on_simon(r) and not armed_wake(r, snapshot) for r in owned)
            or any(r.get('pr') and str(r['pr']) not in snapshot.prs for r in owned)):
        return False
    rows = [{k:r.get(k) for k in ('id','owner','next','state','status','head','reason','report','since')} for r in owned]
    # Native turn counters and inventory capture unread worker activity without retaining screen text.
    if snapshot.terms is None:
        return False
    workers = [{k:t.get(k) for k in ('address','agent','state','status','turn')} for t in snapshot.terms
               if t.get('address') != snapshot.terminal]
    digest = hashlib.sha256(json.dumps([rows, snapshot.prs, workers], sort_keys=True).encode()).hexdigest()
    path = session_state_path(snapshot.sid).with_suffix('.wake.json')
    try:
        previous = path.read_text()
    except OSError:
        previous = ''
    import atomic_file
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path, digest)
    return previous == digest


def zone_of(text):
    """"UTC", "Z" or "+07:00" as a time zone; None for this machine's own."""
    import datetime as dt
    if not text:
        return None
    if text.upper() in ('UTC','Z'):
        return dt.timezone.utc
    bits=text[1:].replace(':','')
    return dt.timezone((1 if text[0]=='+' else -1)*dt.timedelta(hours=int(bits[:2]),minutes=int(bits[2:] or 0)))


def eta_deadline(text, reference):
    """Interpret a named clock on its recorded day, never roll an expired ETA into tomorrow."""
    import datetime as dt
    iso=re.search(r'\bETA\s*[:=]?\s*~?\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)',str(text or ''),re.I)
    if iso:
        return _local(iso[1])
    hit=re.search(r'\bETA\s*[:=]?\s*~?\s*(\d{1,2}):(\d{2})(?:\s*(UTC|Z|[+-]\d{2}(?::?\d{2})?))?',str(text or ''),re.I)
    if not hit:
        return None
    tz=zone_of(hit[3])
    try:
        base=dt.datetime.fromtimestamp(reference,tz).astimezone() if tz is None else dt.datetime.fromtimestamp(reference,tz)
        return base.replace(hour=int(hit[1]),minute=int(hit[2]),second=0,microsecond=0).timestamp()
    except ValueError:
        return None


def worker_wait_key(snapshot,row):
    import hashlib
    data=[str(Path(snapshot.root).resolve())]+[row.get(k) for k in ('id','item','owner','next','reason','head','state')]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def worker_eta(snapshot,row,said=''):
    path=session_state_path(snapshot.sid).with_suffix('.workers.json')
    try:
        receipts=json.loads(path.read_text())
    except (OSError,ValueError):
        receipts={}
    if not isinstance(receipts,dict):receipts={}
    key=worker_wait_key(snapshot,row);saved=receipts.get(str(row['id']),{})
    deadline=saved.get('until') if saved.get('key')==key else None
    reference=row.get('since') or snapshot.now
    recorded=eta_deadline(row.get('reason'),reference) or eta_deadline(row.get('next'),reference)
    field=row.get('eta')
    if field:
        recorded=_local(field) or eta_deadline('ETA '+str(field),reference) or recorded
    named=next((eta_deadline(line,snapshot.now) for line in _strip_quoted(said).splitlines()
                if _named(row,line) and eta_deadline(line,snapshot.now)),None)
    if named or recorded:
        deadline=named or recorded
        if said:
            import atomic_file
            receipts[str(row['id'])]={'key':key,'until':deadline}
            path.parent.mkdir(parents=True,exist_ok=True)
            atomic_file.write_text(path,json.dumps(receipts))
    return bool(deadline and snapshot.now<deadline)


def worker_waiting(snapshot,row,term,eta=None):
    """A bounded wait is admission to await its owner, not a claim the owner is actively computing."""
    if eta is None:eta=worker_eta(snapshot,row)
    if not eta or not term or term.get('state')!='live' or term.get('agent') not in ('claude-code','codex'):
        return False
    address=str(term.get('address',''))
    child=any(t.get('state')=='live' and t.get('parent') in (address,address.rsplit('/',1)[-1])
              and (t.get('status')=='working' or t.get('agent') not in ('claude-code','codex'))
              for t in snapshot.terms or [])
    return '/' in address or child or term.get('status')=='working' or snapshot.busy(row.get('owner',''))


def settle_report_deliveries(snapshot, said):
    """A final delivery of a report leaves its underlying work and explicit asks open."""
    plain = _strip_quoted(said)
    closed = set()
    for row in snapshot.rows:
        if (not session_item(row, snapshot.sid) or row.get("source") != "handoff" or row.get("pr")
                or row.get('worker_request')
                or not row.get("next", "").startswith("act on ")):
            continue
        if REPORT_ACTION.search(row.get("report") or row.get("item", "")):
            continue
        sender = row.get("from") or ""
        names = {sender, sender.rsplit("/", 1)[-1]} if sender else set()
        named = any(re.search(r"(?<![\w/-])" + re.escape(name) + r"(?![\w/-])", plain, re.I) for name in names)
        if named or _named(row, plain) or row.get("url") and row["url"] in plain:
            store_add(snapshot.root, {"t": "close", "id": row["id"], "session": snapshot.sid,
                                     "evidence": "worker report delivered in the final reply"}, blocking=False)
            closed.add(row["id"])
    if closed:
        snapshot.rows = [row for row in snapshot.rows if row["id"] not in closed]


SUITE_P95_S = float(os.environ.get("AGENT_SUITE_P95_S", 3600))  # full config suite on the loaded Mac: ~1 h (11 Dec)
TASK_FRESH_MIN = 10            # a background task that wrote output this recently is moving
SUBAGENT_WINDOW_H = 2          # subagent transcripts older than this are history, not live work


def _descendants(terms, me):
    """Terminals whose parent chain reaches terminal `me`."""
    kids, frontier = [], {me}
    while frontier:
        nxt = [t for t in terms or [] if t.get("parent") in frontier and t not in kids]
        kids += nxt
        frontier = {t.get("address") for t in nxt}
    return kids


def _drives(terms, me):
    """True for a session that drives others: not in Herdr, or a Herdr terminal with no parent."""
    if not me or terms is None:
        return True
    row = next((t for t in terms if t.get("address") == me), None)
    return row is None or not row.get("parent")


def _subagents(sid, transcript, now):
    """[worker_liveness.inspect rows] for this session's subagents written in the last SUBAGENT_WINDOW_H."""
    stub = os.environ.get("OBLIGATIONS_SUBAGENTS")
    if stub is not None:
        return json.loads(stub or "[]")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import datetime as dt
        import worker_liveness as wl
        d = wl.subagent_dir(sid, transcript)
        if not d:
            return []
        at = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        return [wl.inspect(f, wl.QUIET_MIN, at, checkout=False) for f in d.glob("agent-*.jsonl")
                if now - f.stat().st_mtime < SUBAGENT_WINDOW_H * 3600]
    except Exception:
        return []


def _fresh_tasks(sid, now):
    """This session's background shell tasks that wrote output in the last TASK_FRESH_MIN minutes."""
    stub = os.environ.get("OBLIGATIONS_TASKS")
    if stub is not None:
        return int(stub or 0)
    if not sid:
        return 0
    import tempfile
    roots = {Path("/private/tmp"), Path("/tmp"), Path("/var/tmp"), Path(tempfile.gettempdir())}
    n = 0
    for r in roots:
        for f in r.glob(f"claude-{os.getuid()}/*/{sid}/tasks/*.output"):
            try:
                n += now - f.stat().st_mtime < TASK_FRESH_MIN * 60
            except OSError:
                pass
    return n


def _land_queue(sid, now, snapshot=None):
    """(queued branches this session put in the config land queue, seconds since the last landing) or None."""
    stub = os.environ.get("OBLIGATIONS_LAND")
    if stub is not None:
        return tuple(json.loads(stub)) if stub else None
    if snapshot is not None:
        common = getattr(snapshot, "common", None)
        if common is None:
            return None
    else:
        try:
            common = Path(subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), "rev-parse",
                                          "--path-format=absolute", "--git-common-dir"], capture_output=True, text=True,
                                         timeout=1).stdout.strip())
        except Exception:
            return None
    q = common / "agent-config-land-queue"
    try:
        mine = [json.loads(f.read_text()) for f in q.glob("*.json")]
    except (OSError, ValueError):
        return None
    mine = [r for r in mine if r.get("by") in (sid, "", None)]
    if not mine:
        return None
    try:
        verified = json.loads((common / "agent-config-land.json").read_text()).get("verified", [])
    except (OSError, ValueError):
        verified = []
    return [r.get("branch", "?") for r in mine], _queue_age(mine, verified, now)


def _queue_age(entries, verified, now):
    """Seconds the queue has gone without a landing, counted from the later of the last landing and the oldest
    entry's enqueue: a branch queued after a quiet stretch is not stuck the moment it arrives."""
    last = max((_local(e.get("at", "")) or 0 for e in verified), default=0)
    queued = min((r.get("enqueued_at") or 0 for r in entries), default=0)
    since = max(last, queued)
    return now - since if since else float("inf")


def _draft_rows(root):
    """Rows under a `## Draft queue` heading in the workspace's plans: checks held for Simon's exit word."""
    rows = []
    for plan in (Path(root) / ".context").glob("*-plan.md"):
        try:
            text = plan.read_text(encoding="utf-8")
        except OSError:
            continue
        inside = False
        for line in text.splitlines():
            if line.startswith("## "):
                inside = line.strip().lower().startswith("## draft queue")
            elif inside and re.match(r"\s*(?:[-*]|\d+\.|\|(?!\s*-))\s*\S", line) and "| ---" not in line:
                rows.append(line)
    return rows


def _draft_held(root):
    return len(_draft_rows(root))


def _merge_conditions(root, numbers):
    """What the same line says about those of these orders that wait for his own condition."""
    try:
        import decision_ledger
        import human_record
        said = {}
        for e in human_record._recent(human_record.entries(), human_record.MERGE_WINDOW_H):
            for n in e.get("prs") or [] if e["mode"] == "merge" else []:
                sentence = decision_ledger._typed().explicit_order(e["quote"], n)
                said[n] = decision_ledger.stated(e["quote"], n, sentence).get("condition_text", "")
        for d in decision_ledger.replay(Path(root)).values():
            if d["action"] == "merge" and d["status"] in ("pending", "queued") and d.get("pr"):
                said[d["pr"]] = decision_ledger.unproven(d)
        waits = "; ".join(f"#{n} ({said[n]})" for n in numbers if said.get(n))
        return f". Conditional, prove first, no leave to merge before: {waits}" if waits else ""
    except Exception:
        return ""


def _merge_ordered(root):
    """PR numbers with a live merge order: this project's decision ledger (pending or queued) and every session's
    typed merge orders in the shared record (bin/human_record.py)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    out = set()
    try:
        import decision_ledger
        out |= {str(d["pr"]) for d in decision_ledger.replay(Path(root)).values()
                if d["action"] == "merge" and d["status"] in ("pending", "queued") and d.get("pr") and decision_ledger.current_order(root,d)}
    except Exception:
        pass
    try:
        import human_record
        out |= human_record.merge_prs()
    except Exception:
        pass
    return out


def _draft_release(sid):
    """The shared record's newest exit Simon typed in any session after this session's last draft entry, or None."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import human_record
        return human_record.release_for(sid)
    except Exception:
        return None


def heartbeat(root, sid, terminal="", transcript="", now=None, snapshot=None):
    """{drives, open, moving, findings} for a session. open: its asks and obligations that no verdict closed and
    that do not wait on Simon; moving: what is progressing now; findings: the five stall causes, each with its fix."""
    now = _now(now)
    if snapshot is None:
        snapshot = ObligationSnapshot(root, sid, terminal, transcript, now).observe()
        reconcile_obligations(snapshot)
    terms = snapshot.terms
    out = {"drives": _drives(terms, terminal), "open": [], "moving": [], "findings": []}
    if not out["drives"]:
        return out
    if os.environ.get("AGENT_MACHINE_HEALTH") != "off":
        try:
            import machine_health
            out["machine_health"] = machine_health.start_due(root, terminal, cleanup=True)
        except Exception as exc:
            out["findings"].append("MACHINE HEALTH: trigger failed (" + type(exc).__name__ + "); inspect config")
    text = _ledger_text(root)
    rows = snapshot.rows
    out["open"] = [f"{r['item'][:90]} (owner {r.get('owner') or 'none'}; next: {(r.get('next') or '?')[:80]})"
                   for r in rows if r["status"] in ("overdue", "worker", "waiting")]
    day = now - 86400
    for r in ask_verdicts([a for a in ledger_asks(text, sid, follow_up=True) if a[0] >= day], text, now, store_state(root)[1]):
        if not r["closed"] and r["verdict"] != "blocked":
            out["open"].append(f"ask \"{r['ask'][:90]}\" has no DONE or BLOCKED verdict"
                               + (f" (owner {r['owner']})" if r["owner"] else " and no owner: name one"))
    kids = [t for t in _descendants(terms, terminal) if t.get("agent") in AGENT_APPS] if terminal else []
    observations = [(t, snapshot.worker_status(t['address'])) for t in kids]
    import worker_liveness
    covered=set()
    for t in kids:
        assigned=[r for r in rows if session_item(r,sid) and worker_liveness.find_terminal(r.get('owner'),terms or [])==t]
        if assigned and all(worker_waiting(snapshot,r,t) for r in assigned):
            covered.add(t['address'])
    out["moving"] += [f"worker {t['address']} ({t.get('name') or '?'}) working" for t, status in observations
                      if status['verdict'] == 'RUNNING']
    out['moving'] += ['worker '+address+' waiting with a recorded ETA' for address in covered]
    subs = _subagents(sid, transcript, now)
    out["moving"] += [f"subagent {s['agent'][:8]} running" for s in subs if s.get("verdict") == "RUNNING"]
    tasks = _fresh_tasks(sid, now)
    if tasks:
        out["moving"].append(f"{tasks} background task(s) writing output")
    out["moving"] += [f"scheduled task {t.get('id')}" for t, kind, _ in _scheduled(root)
                      if kind == "pending" and t.get('session') == sid and not t.get('prompt', '').startswith('SESSION WAKE [')]
    f = out["findings"]
    wake = session_wake_requirement(snapshot)
    if wake:
        f.append(wake)
    for t, status in observations:
        if status['verdict'] == 'WEDGED' and t['address'] not in covered:
            f.append(f"WEDGED WORKER {t['address']}: {status['reason']}; next: {status['next']}")
    for t, status in observations:
        if status['verdict'] in ('BLOCKED', 'NO_WORK') and t['address'] not in covered:
            word = 'BLOCKED WORKER' if status['verdict'] == 'BLOCKED' else 'NO WORK WORKER'
            f.append(f"{word} {t['address']} ({t.get('name') or '?'}): {status['reason']}; next: {status['next']}")
    idle = [t for t, observation in observations if observation["verdict"] not in ("RUNNING", "BLOCKED", "NO_WORK")
            and t.get("status") in ("done", "idle") and t['address'] not in covered]
    if idle and out["open"]:
        f.append("IDLE WORKER: " + ", ".join(f"{t['address']} ({t.get('name') or '?'})" for t in idle[:5])
                 + (f" +{len(idle) - 5} more" if len(idle) > 5 else "") + f" at done while {len(out['open'])} "
                 "ask(s) are open: hand each the next open ask (hc send), or close it (hc kill) when none fits")
    for s in subs:
        if s.get("verdict") == "STALLED":
            f.append(f"STALLED SUBAGENT {s['agent'][:8]} \"{s.get('description', '')[:50]}\": silent "
                     f"{s.get('age_min')} min; take it over now (bin/worker_liveness.py check)")
    land = _land_queue(sid, now, snapshot)
    if land and land[1] > 2 * SUITE_P95_S:
        hours = "never" if land[1] == float("inf") else f"{land[1] / 3600:.1f} h ago"
        f.append(f"LAND QUEUE STUCK: {len(land[0])} config branch(es) queued, last landing {hours} (over 2x the "
                 f"{SUITE_P95_S / 3600:g} h suite p95): find the lock holder (lsof on .git/agent-config-*.lock), "
                 "stop a hung one you own, or batch the queue into one train branch and land it once")
    rows = _draft_rows(root)
    if rows:
        # A merge order is the exit for its PR, and an exit typed in any session is the exit here (2026-12-11:
        # orders for four PRs sat behind this line for hours while every reply asked him to type implement).
        ordered = _merge_ordered(root)
        merged = sorted({n for r in rows for n in re.findall(r"#(\d+)", r) if n in ordered}, key=int)
        held = [r for r in rows if not set(re.findall(r"#(\d+)", r)) & set(merged)]
        if merged:
            import decision_ledger
            f.append("MERGE ORDERED: " + ", ".join("#" + n for n in merged) + " have Simon's logged merge order, so "
                     "their draft rows are released: drive each to merged now: "
                     + decision_ledger.merge_step("<N>") + "; never ask him again" + _merge_conditions(root, merged))
        release = _draft_release(sid) if held else None
        if release:
            f.append(f"DRAFT RELEASED: Simon typed \"{release['quote'][:60]}\" in {release.get('host') or 'another'} "
                     f"session {release['session'][:8]} at {release['ts']}: run the {len(held)} queued change(s) "
                     "now, in implementation mode; never ask him to type implement")
        elif held:
            f.append(f"DRAFT HOLD: {len(held)} change(s) wait in `## Draft queue` for Simon's exit word; line 1 of "
                     "your reply: `Action needed: type implement to run the held checks`")
    if out["open"] and not out["moving"]:
        f.append(f"NOTHING MOVING while {len(out['open'])} ask(s) are open: drive one now (start or re-send a "
                 "worker, arm a background wait, do it yourself), or when only Simon can unblock it, make line 1 "
                 "`Action needed: <the exact step>`. Open: " + "; ".join(out["open"][:3]))
    return out


@functools.lru_cache(maxsize=1)
def _quote_guard():
    """bin/reference_links.py, loaded once: a reply is read sentence by sentence."""
    spec = importlib.util.spec_from_file_location("_bare_reference_guard", Path(__file__).resolve().parent.parent / "bin" / "reference_links.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _strip_quoted(text):
    """Quoted tool output, code fences, code spans and blockquoted drafts removed (bin/reference_links.py)."""
    try:
        return _quote_guard().strip_quoted_code(text or "")
    except Exception:
        return re.sub(r"```.*?(?:```|\Z)|^\s*>.*$", " ", text or "", flags=re.S | re.M)


PASTED = re.compile(r"<pasted_content\b[^>]*>(.*?)</pasted_content\b[^>]*>", re.I | re.S)
CHAT_TURN = re.compile(r"^\s*(?:❯|›|You said:|ChatGPT said:)\s+", re.M)


def chat_openers(transcript, limit=4 * 1024 * 1024):
    """Bound the evidence for matching a pasted introduction, newest first."""
    from itertools import islice
    index = _transcript_index()
    for raw in islice(native_tail(transcript, limit), 1000):
        if b'"assistant"' not in raw or b'"end_turn"' not in raw:
            continue
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        message = event.get("message") or {}
        if event.get("type") != "assistant" or event.get("isSidechain") or message.get("stop_reason") != "end_turn":
            continue
        opener = index.content_text(message.get("content")).strip().split("\n", 1)[0][:100]
        if len(opener) >= 40:
            yield _local(event.get("timestamp")), opener


def chat_comment(prompt, transcript='', before=None, openers=None):
    """Recover only words outside copied chat, or a prefix followed by a verified prior reply."""
    pastes = [m for m in PASTED.finditer(prompt) if CHAT_TURN.search(m[1])]
    if not pastes:
        return None
    outside = PASTED.sub('', prompt).strip()
    if outside or not transcript or len(pastes) != 1:
        return outside
    first = pastes[0][1].strip().splitlines()[0]
    for at, opener in chat_openers(transcript) if openers is None else openers:
        if (not before or at and at <= before) and opener in first:
            return first[:first.index(opener)].strip()
    return ''


def report_prompt(prompt):
    """A pasted single transport envelope is native; an envelope inside quoted chat is historical."""
    prompt = prompt or ''
    bare = prompt.strip()
    if BLOCK_RE.fullmatch(bare) and len(list(BLOCK_RE.finditer(bare))) == 1:
        return bare
    pasted = PASTED.fullmatch(bare)
    if pasted and BLOCK_RE.fullmatch(pasted[1].strip()) and len(list(BLOCK_RE.finditer(pasted[1]))) == 1:
        return pasted[1].strip()
    prompt = PASTED.sub('', prompt)
    if CHAT_TURN.search(prompt):
        prompt = prompt[:CHAT_TURN.search(prompt).start()]
    return _strip_quoted(prompt)


# The note that a chat's own background command ended: nobody asks for anything, and its label can hold any word.
OWN_COMMAND = re.compile(r"<summary>\s*(?:Background command|Monitor)\b")


# The daily lists quote open rows, their words and pull requests: news about work that has its row, never a report of its own.
NET_LIST = re.compile(r"(?:\[from [^\]\n]*\]\s*)*\[from obligation safety net\]", re.I)


def handoffs(prompt):
    """[(sender, text)] for each worker or peer report in a prompt that asks the parent for a next step."""
    out = []
    if '<' not in (prompt or ''):
        return out
    for m in BLOCK_RE.finditer(report_prompt(prompt)):
        body = m.group(3).strip()
        if OWN_COMMAND.search(body) and m.group(1).lower() == 'task-notification' or NET_LIST.match(body):
            continue
        if READY_RE.search(body) or WORKER_REQUEST.search(body):
            sender = FROM_RE.search(m.group(2) or "")
            out.append((sender.group(1) if sender else m.group(1).lower(), body))
    return out


REPORT_ACTION = re.compile(
    r"\b(?:merge|blocked|please|requests?|needs?|asks?|must|awaiting|waiting for)\b|\?|"
    r"(?:^|[,:.;!\n])\s*(?:run|send|review|fix|check|verify|publish|update|deploy|queue|land|provide|confirm)\b",
    re.I,
)


def is_request(text):
    """True when a worker's message asks its parent for something. `tNN: <status>` is a report: 2026-12-22,
    `t11p: READY <PR> <sha>` and `- t1: has my message` were stored as requests with no PR, so the merged-PR drop
    never saw them and workers were launched days later to answer them."""
    if not WORKER_REQUEST.search(text):
        return False
    rest = ADDRESSED.sub("\n", text)
    if WORKER_REQUEST.search(rest):
        return True   # Action needed, DATA REQUEST, a ticket or a re-dispatch, whoever it addresses
    words = URL_RE.sub(" ", rest).strip()   # a query string is not a question
    if WAITS.search(words):
        return True
    if ASKS.search(words):
        return True
    if READY_RE.search(rest) and PR_REF_RE.search(rest) and SHA_RE.search(rest):
        return False
    # Status only when every clause reads as status: a missed ask costs Simon more than one extra item, and "merged,
    # now rotate the key" is an ask.
    clauses = [c for c in re.split(r"[.;!]\s|\n|,\s", words) if re.search(r"[a-z]", c, re.I)]
    return not clauses or not all(STATUS.search(c) for c in clauses)


def pr_ref(root, text):
    """The first PR of this checkout's repository the text names, or None. #7 of another repository is not #7 here."""
    import monitoring_only
    here = None
    text = re.sub(r"\[[^\]\n]*\]\((\S+?)\)", r" \1 ", text)   # a Markdown link names its target, not its label
    for m in PR_REF_RE.finditer(text):
        repo = re.search(r"([\w.-]+/[\w.-]+)$", text[:m.start()])
        if repo:
            here = monitoring_only.origin_slug(root).lower() if here is None else here
            if repo[1].lower() != here:     # an unreadable origin proves no match either
                continue
        return m
    return None


ASIDE = re.compile(r"\([^()\n]*\bREADY\b[^()\n]*\)|\"[^\"\n]*\"|“[^”\n]*”|'hand #[^'\n]*'")
REPORT_OPENING = 200        # a report names its pull request here, or in the sentence that says READY


def reported_pr(root, text):
    """The pull request a message reports on, not one it only mentions. 28 Dec 2026: a status message named #2900 in passing and the
    config's own commit above it; it became "hand #2900 at 3ff7e793 to the Reviewer" and took the place of the real report."""
    plain = ASIDE.sub(" ", text)
    opening = plain if len(plain) <= REPORT_OPENING else plain[:REPORT_OPENING].rpartition(" ")[0]  # half a number is another pull request
    for part in [opening, *(p for p in re.split(r"\n|(?<=[.!?;])\s+", plain) if READY_RE.search(p))]:
        found = pr_ref(root, part)
        if found:
            return found
    return None


HEAD_SHA = re.compile(r"(?<!'s )(?<!main )\b(?:head(?: is| at)?|head-commit|sha|READY(?: at| on)?)[:\s`(*]{1,4}(" + SHA_RE.pattern + ")", re.I)


def head_of(text, n):
    """The commit a message gives for #n: the one called its head, first in a sentence that names it, else the one beside the number."""
    named = [(p, m) for p in re.split(r"\n|(?<=[.!?;])\s+", text) for m in PR_REF_RE.finditer(p) if m.group(1) == n]
    for part, m in named:
        head = HEAD_SHA.search(part, m.end()) or HEAD_SHA.search(part)
        if head:
            return head.group(1)
    for part, m in named:
        sha = SHA_RE.search(part, m.end()) or SHA_RE.search(part)
        if sha:
            return sha.group(0)
    head = HEAD_SHA.search(text)
    return head.group(1) if head else ""


def next_for(text, sender, orders, request_mode=True, pr=...):
    if request_mode and "DATA REQUEST:" in text.upper():
        return f"serve {sender}'s data request (references/connectors-setup.md § Remote data requests)"
    if request_mode and is_request(text):
        return f"answer {sender}'s request through its verified hc address, then close this item with the reply receipt"
    pr, sha = PR_REF_RE.search(text) if pr is ... else pr, SHA_RE.search(text)
    if "done, preserved:" in text.lower():
        return f"check {sha.group(0) if sha else 'its sha or PR'} is on the remote and its learning is recorded, then hc kill {sender}"
    if pr:
        n = pr.group(1)
        head = head_of(text, n)
        at = f" at {head}" if head else ""
        if n in orders:
            import decision_ledger
            return f"queue #{n}{at}: {decision_ledger.auto_merge(n, head or '<head sha>')}"
        return f"hand #{n}{at} to the Reviewer for Simon's look, or queue it on his logged word"
    return f"act on {sender}'s report: {text.splitlines()[0][:100]}"


def record_handoffs(root, prompt, session="", reports=None, _request_mode=None):
    if reports is None:
        reports = handoffs(prompt)
    if not reports:return []
    import agent_roles
    orders = None
    made, existing = [], None
    for sender, text in reports:
        if SUBAGENT.fullmatch(sender or '') or text.lstrip().startswith('[Subagent hand-back]'):
            event('ready', f'{sender} subagent hand-back recorded')
            continue
        request = is_request(text) if _request_mode is None else _request_mode
        if request and _request_mode is None and READY_RE.search(text) and PR_RE.search(text):
            # The requested broad ticket inbox must not replace an existing PR/report lifecycle.
            made.extend(record_handoffs(root, '', session, [(sender, text)], _request_mode=False))
        # A ticket/data/re-dispatch request has its own lifecycle, even beside a PR report.
        pr = None if request else reported_pr(root, text)
        if pr and orders is None:
            orders={d['pr'] for d in _decisions(root) if d['status']=='pending' and d['pr']}
        named = re.search(r"\bitem:\s*([^|\n]+)", text, re.I)
        if (named or pr) and 'REPORT TO ORCHESTRATOR:' in text and existing is None:
            existing,_=collect(root,_ledger_text(root),session,include_old=True,complete=True,facts={})
        matched = [r for r in existing or () if (session_item(r, session) or not r.get('session') and named) and (
                   (named and named[1].strip() == r["id"]) or (pr and r.get("pr") == pr[1]))]
        if "REPORT TO ORCHESTRATOR:" in text and matched and not request:
            for row in matched:
                changes = {"next": next_for(text, sender, orders or set(), request_mode=request, pr=pr), "report": text,
                           "owner": os.environ.get("HC_TERMINAL_ID") or "orchestrator"}
                if any(row.get(key) != value for key, value in changes.items()):
                    store_add(root, {"t": "update", "id": row["id"], "changes": changes,
                                     "session": session, "evidence": f"worker report from {sender}"}, blocking=False)
                    row.update(changes)
            event("ready", f"{sender} {text[:400]}")
            continue
        if not request and not REPORT_ACTION.search(text) and not RELAY_RE.search(text):
            event('ready',f'{sender} status recorded')
            continue
        import hashlib
        report_key = hashlib.sha256((('request:' if request else '') + ' '.join(text.split())).encode()).hexdigest()
        url = URL_RE.search(text)
        row = store_add(root, {"t": "open", "id": "h" + uuid.uuid4().hex[:6], "relay": bool(RELAY_RE.search(text)),
                               "url": url.group(0).rstrip(").,>") if url else "",
                               "source": "handoff", "owner": os.environ.get("HC_TERMINAL_ID") or "t1",
                               "worker_request": request, "from": sender, "pr": pr.group(1) if pr else "",
                               "report_key": report_key, "report":text,
                               "item": f"{sender}: {' '.join(text.split())[:140]}",
                               "next": next_for(text, sender, orders or set(), request_mode=request, pr=pr),
                               "session": session}, blocking=False)
        if row is None:
            continue
        event("ready", f"{sender} {text[:400]}")
        made.append(row)
        if existing is not None:
            existing.append(row)
    return made


FINDINGS = Path(".context") / "findings.jsonl"
FINDINGS_SHOWN = 9000  # characters with the rest of the start context: past 10,000 Claude Code hands over 2,000 and a file's name


def agent_messages(prompt):
    """[(sender, text)] of every message another agent wrote into this prompt. The daily lists and a subagent's own hand-back are none."""
    out = []
    for m in BLOCK_RE.finditer(report_prompt(prompt)) if '<' in (prompt or '') else ():
        body, sender = m.group(3).strip(), FROM_RE.search(m.group(2) or "")
        if m.group(1).lower() != 'task-notification' and body and not NET_LIST.match(body) and not body.startswith('[Subagent hand-back]'):
            out.append((sender.group(1) if sender else m.group(1).lower(), body))
    return out


def findings_store(root, change):
    """Run `change` over the kept messages of this root under their lock and write what it returns. They are no rows of the store: nobody is
    reminded of each, and a day with hundreds of them never slows the reading of open work."""
    import fcntl
    path = Path(root) / FINDINGS
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + '.lock'), 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows = []
        for line in path.read_text(encoding='utf-8').splitlines() if path.exists() else ():
            with contextlib.suppress(ValueError):
                rows.append(json.loads(line))
        kept = change(rows)
        if kept is not None:
            import atomic_file
            atomic_file.write_text(path, ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in kept), mode=0o600, encoding='utf-8')
        return rows


def note_findings(root, session, messages):
    """Keep each message whole for the WINDOW_H hours it is news: after a compaction it was gone, whatever it said."""
    if not messages:
        return
    import fcntl
    path = Path(root) / FINDINGS
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [dict(id='f' + uuid.uuid4().hex[:6], ts=_now(), session=session, owner=os.environ.get('HC_TERMINAL_ID') or 'orchestrator',
                 **{'from': sender}, text=text) for sender, text in messages]
    with open(path.with_name(path.name + '.lock'), 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with open(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), 'a', encoding='utf-8') as out:
            out.write(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows))


def told_whole(row):
    return f"[{row['id']}] {row['from']} to {row['owner']}, {time.strftime('%d %b %H:%M %Z', time.localtime(row['ts']))}\n{row['text']}\n"


def recent_findings(root):
    """The messages of the last WINDOW_H hours; an older one drops off here, and nobody has to close any."""
    fresh = lambda rows: [r for r in rows if _now() - r['ts'] < WINDOW_H * 3600]  # noqa: E731
    return fresh(findings_store(root, fresh))


def findings_note(root, session, terminal='', room=FINDINGS_SHOWN):
    """What other agents wrote to this chat in the last WINDOW_H hours, whole, newest first, for a chat that starts again with less memory."""
    if not (Path(root) / FINDINGS).exists():
        return ''
    mine = [r for r in recent_findings(root) if r['session'] == session or terminal and r['owner'] == terminal][::-1]
    if not mine:
        return ''
    import shlex
    shown, size = [], 0
    for text in map(told_whole, mine):
        size += len(text)
        if size > room:
            break
        shown.append(text)
    left = len(mine) - len(shown)
    return '\n'.join([f"WHAT OTHER AGENTS WROTE TO YOU in the last {WINDOW_H} hours: {len(mine)}, newest first. Any may change the plan, the order or a decision."]
                     + ([f"{left} do not fit here; read them whole: `python3 ~/.agents/bin/obligations.py findings {' '.join(r['id'] for r in mine[len(shown):])}"
                         f" --root {shlex.quote(str(root))}`"] if left else []) + shown)


def scan_worker_requests(snapshot):
    """Recover scrolled-past requests at each wake; the existing store keeps explicit acknowledgements."""
    from concurrent.futures import ThreadPoolExecutor
    me = snapshot.terminal
    if not me or snapshot.terms is None:
        return []
    workers = [t for t in snapshot.terms if t.get('parent') == me and t.get('state') == 'live'
               and t.get('agent') in ('claude-code', 'codex')]
    def read(t):
        raw = snapshot.read(['hc', 'read', t['address'], '--lines', '2000', '--json'], 5.0)
        try:
            data = json.loads(raw or '{}')
            return t['address'], data.get('text', ''), bool(raw), data.get('complete', True)
        except (ValueError, AttributeError):
            return t['address'], '', False, False
    missed, made = [], []
    known = [r for r in store_rows(snapshot.root) if r.get('t') == 'open'
             and r.get('source') == 'handoff' and r.get('worker_request') and r.get('session') == snapshot.sid]
    active = store_state(snapshot.root)[0]
    # Parallel bounded native reads prevent a slow first worker starving the remaining inboxes.
    with ThreadPoolExecutor(max_workers=8) as pool:
        for sender, text, available, complete in pool.map(read, workers):
            if not available or not complete:
                missed.append(sender)
            clean = _strip_quoted(text)
            markers = list(SCREEN_REQUEST.finditer(clean))
            result_at = clean.rfind('DATA RESULT')
            answered = max((m.start() for m in markers if m.start() < result_at
                            and clean[m.start():].lstrip().startswith('DATA REQUEST:')), default=-1)
            for number, marker in enumerate(markers):
                end = markers[number + 1].start() if number + 1 < len(markers) else len(clean)
                paragraph = clean[marker.start():end].split('\n\n', 1)[0].strip()
                if paragraph and is_request(paragraph):
                    if marker.start() == answered:
                        # Reuse the broker's own screen acknowledgement rule, so its delivered result
                        # does not become a fresh parent request on every history scan.
                        for row in known:
                            if (row.get('from') == sender and 'DATA REQUEST:' in row.get('report', '')
                                    and broker_request_only(row['report'])
                                    and active.get(row['id'], {}).get('state') == 'open'
                                    and same_screen_request(row['report'], paragraph)):
                                store_add(snapshot.root, dict(t='close', id=row['id'], session=snapshot.sid,
                                    evidence='native worker history: broker DATA RESULT follows this request'), blocking=False)
                                active[row['id']]['state'] = 'done'
                        continue
                    # A screen paragraph gains status lines and changes wrapping. Reuse the complete
                    # recorded request, including closed receipts, rather than hashing the tail.
                    if any(r.get('from') == sender and same_screen_request(r.get('report', ''), paragraph)
                           for r in known):
                        continue
                    added = record_handoffs(snapshot.root, '', snapshot.sid, [(sender, paragraph.strip())])
                    made.extend(added)
                    known.extend(added)
    snapshot.inbox_missed = missed
    if made or known:
        snapshot.refresh()
    return made


def same_screen_request(recorded, current):
    """Match the complete recorded request, allowing wrapping and later lines, never a word prefix."""
    markers = list(SCREEN_REQUEST.finditer(recorded))
    parts = [recorded[m.start():markers[i+1].start() if i+1<len(markers) else len(recorded)].split('\n\n',1)[0]
             for i,m in enumerate(markers)] if markers else [recorded]
    for part in parts:
        tokens = part.split()
        if tokens:
            pattern = r'^\s*' + r'\s+'.join(re.escape(token) for token in tokens) + r'(?=[^\S\n]*\n|[^\S\n]*$)'
            if re.match(pattern, current):
                return True
    return False


def broker_request_only(text):
    """A broker result cannot acknowledge a ticket or other parent ask in the same envelope."""
    markers = list(SCREEN_REQUEST.finditer(text))
    return bool(markers and not WORKER_REQUEST.search(text[:markers[0].start()])
                and all(text[m.start():].lstrip().startswith('DATA REQUEST:') for m in markers))


SHOW_MAX = 8  # OVERDUE lines injected per prompt; the rest are counted and listed by `open`
RANK = {"decision": 0, "handoff": 1, "scheduled": 2, "promise": 3}


def overdue_text(rows):
    due_rows = sorted((r for r in rows if r["status"] == "overdue"),
                      key=lambda r: (RANK.get(r["source"], 4), r["kind"] != "self", -r["age_min"]))
    lines = [f"OVERDUE: {r['item']} [{r['id']}, {r['age_min']} min since progress] — next action {r['next']}"
             for r in due_rows[:SHOW_MAX]]
    if not lines:
        return ""
    if len(due_rows) > SHOW_MAX:
        lines.append(f"OVERDUE: {len(due_rows) - SHOW_MAX} more; list them with `obligations.py open --root <project>`")
    return "\n".join(lines) + ("\nAct on each OVERDUE item before anything else in this turn, or mark it: "
                               "`obligations.py close <id> --evidence <sha|#PR|link>` / `obligations.py block <id> "
                               "\"<reason>\" [--owner simon]` (references/planning-and-tracking.md § Open obligations).")


def _transcript_index():
    """bin/transcript_index.py: reads a multi-day transcript from its end or from the last byte read."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_transcript_index", Path(__file__).resolve().parent / "transcript_index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def turn_window(transcript):
    """(turn start epoch, all assistant text since it) from the transcript tail."""
    start, texts = None, []
    try:
        lines = _transcript_index().tail_lines(transcript, 3000)  # read from the end, not the whole file
    except OSError:
        return None, ""
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("isSidechain"):
            continue
        content = (e.get("message") or {}).get("content")
        if e.get("type") == "user" and (isinstance(content, str) or any(
                isinstance(c, dict) and c.get("type") == "text" for c in (content or []))):
            start, texts = _local(e.get("timestamp", "")), []
        elif e.get("type") == "assistant" and isinstance(content, list):
            texts += [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
    return start, "\n".join(texts)


# "I'll check it once it's live": the speaker, the act, and a time or an event. Read on 25 Dec 2026 over the closing replies of
# three days; every other shape is still asked about.
I_WILL = re.compile(r"\b(?:I|we)(?:['’]ll| will|['’](?:m|re) going to| am going to| are going to)\s+(?:(?:also|then|just|still|now|first|only|both)\s+)*"
                    r"(?!(?:be|avoid|keep|need|have to|know|never|not|stay|get|see|want|like|assume|remember)\b)([a-z][\w-]*\b.*)", re.I)
ON_EVENT = re.compile(r"\b(?:once|when|as soon as|the moment|after)\b[^.?!\n]{0,90}?\b(?:live|deploy(?:s|ed)?|shipp?(?:s|ed)|releas(?:e|es|ed)|merg(?:e|es|ed|ing)|"
                      r"land(?:s|ed|ing)?|done|finish(?:es|ed)?|ends?|ended|back|green|pass(?:es|ed)?|reports?|ready|arrives?|that|this)\b"
                      r"(?:(?:,| and)? #\d+)*", re.I)
HIS_MOVE = re.compile(r"\b(?:when|once|if|after|until|unless|as soon as) you\b|\b(?:reply|say|answer|tell me)\b.*\b(?:and|if) |\byour (?:merge )?(?:word|yes|ok|okay|go|answer|reply|choice|pick)\b", re.I)
DAY_PART = {'tonight': 22, 'this evening': 20, 'this afternoon': 16, 'later today': 18}
VAGUE = {'both', 'again', 'they', 'those', 'these', 'any', 'all', 'one', 'each', 'result', 'results', 'back', 'here', 'too', 'if', 'by', 'from', 'only'}
LOOKS = re.compile(r"(?:re-?)?(?:check|read|look|verify|compare|run|confirm|count|watch)\b", re.I)


def said_time(text, now):
    """(epoch, whether a clock was named) of "at 13:00 UTC", "3:07am", "in 20 min", "tomorrow", "on 26 Dec at 05:41"; (None, False)
    without a time. A clock that has passed today is tomorrow's."""
    import datetime as dt
    soon = re.search(r"\bin (\d+)\s*(min|h)", text, re.I)
    if soon:
        return now + int(soon[1]) * (60 if soon[2].lower() == 'min' else 3600), False
    zoned = r"\s*(am|pm)?\b\s*\(?(UTC\b|Z\b|\+\d{2}(?::?\d{2})?|(?<=[\s(])-\d{2}(?::?\d{2})?)?"  # 13:00-14:00 is a span, not a zone
    clock = re.search(r"\b(\d{1,2}):(\d{2})" + zoned, text, re.I) or re.search(r"\b(\d{1,2})()(?=\s*[ap]m\b)" + zoned, text, re.I)
    date = re.search(r"\b(\d{1,2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)", text)
    day = re.search(r"\b(tomorrow|tonight|this evening|this afternoon|later today|in the morning)\b", text, re.I)
    if not (clock or date or day):
        return None, False
    hour, minute = (int(clock[1]), int(clock[2] or 0)) if clock else (DAY_PART.get(day[1].lower(), 9) if day else 9, 0)
    if clock and clock[3]:
        hour = hour % 12 + (12 if clock[3].lower() == 'pm' else 0)
    try:
        zone = zone_of(clock[4]) if clock else None
        here = dt.datetime.fromtimestamp(now, zone or dt.timezone.utc).astimezone(zone)
        at = here.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if date:
            at = at.replace(month=dt.datetime.strptime(date[2], '%b').month, day=int(date[1]))
            at = at.replace(year=at.year + 1) if at.timestamp() < now - 180 * 86400 else at
        elif day and day[1].lower() in ('tomorrow', 'in the morning') or clock and at.timestamp() <= now:
            at += dt.timedelta(days=1)
        return max(at.timestamp(), now if date else now + 3600 if not clock else 0), bool(clock)
    except ValueError:
        return None, False


FAR_S = 6 * 3600
TO_HIM = re.compile(r"(?:\w+ )?(?:tell|send|ask|show|bring|message|give|let|update|draft|report|confirm)\b(?:.{0,12}\byou|\b[^.]{0,4}$)", re.I)
TO_NAMED = re.compile(r"\b(?i:tell|send|message|reply|respond|post|dm|email|notify|update|report)\b[^.]{0,60}?(?:\b(?!Simon|Orchestrator|Reviewer)[A-Z][a-z]{2,}\b|\b(?:thread|channel)\b)")


def to_another(row):
    """Whether the promised act is a message to somebody else."""
    return bool(TO_NAMED.search(row['next']) or SENDS.match(row['next']) and not TO_HIM.match(row['next']) and re.search(r'\bSlack\b|\bthread\b', row['item']))


def worth_a_record(row, wait):
    """Whether this chat can lose the promise. Three days of replies held 233 of them, 78 a day; most were news for Simon within the
    hour, and a list of those is read by nobody. A time six hours away, a named pull request and a message to a person are worth
    one; another agent's terminal waits for its own report."""
    return (wait or 0) >= FAR_S or not TO_HIM.match(row['next']) and bool(row['pr'] or (row.get('after') or {}).get('prs') or to_another(row))


def _named_repo(text, root):
    """This checkout's repository, read once for a whole reply, and only when the reply holds a link."""
    return _repo_url(root) if 'github.com/' in (text or '') else ''


def read_promises(text, now, root, repo=None):
    """[(sentence, the parts of its record, {} when this chat cannot lose it, None when the act cannot be read)] for each "I'll ..."
    with a time or an event. A quote, a heading, a question and what waits for Simon's own word are no promise."""
    out, before, repo = [], '', _named_repo(text, root) if repo is None else repo
    for line in _strip_quoted(text or '').split('\n'):
        if re.match(r'\s*#+\s', line):
            continue
        for part in line.split('|') if line.lstrip().startswith('|') else [line]:
            for s in re.split(r'(?<=[.!?])\s+', ' '.join(part.strip(' \t-*>').replace('**', '').split())):
                said, prior = re.sub(r'“[^”]*”|"[^"]*"', ' ', s), before
                before = s or before
                act, event = I_WILL.search(said), ON_EVENT.search(said)
                at, clock = said_time(said, now)
                if not act or said.endswith('?') or not (at or event):
                    continue
                happens = event[0] if event else ''
                kind = '' if re.search(r'\b(?:can|could|may|ready to)\b', happens) else (
                    'deployed' if re.search('live|deploy|ship|releas', happens, re.I) else 'merged' if re.search('merg|land', happens, re.I) else '')
                if HIS_MOVE.search(said) and not (kind and user_pr_refs(happens, root, repo)):  # his merge of a named PR is an event
                    continue
                verb, rest = act[1].split()[0], ON_EVENT.sub(' ', act[1])
                object_ = {w for w in _content_words(PROMISE_TIME.sub(' ', rest)) if not re.search(r'\d', w)} - _content_words(verb) - VAGUE
                readable = object_ or user_pr_refs(rest, root, repo) or to_another(dict(next=act[1], item=s))
                item = s if readable else f'{prior[-200:]} {s}' if prior else ''
                if not item:
                    out.append((s, {} if TO_HIM.match(act[1]) else None))
                    continue
                merges = re.match(r'(?:merge|land|queue)\b', verb, re.I)
                refs = sorted(map(str, user_pr_refs(happens, root, repo) or (() if merges else user_pr_refs(item, root, repo))))
                row = dict(item=item[:300], next=act[1][:200], next_check_at=at or now + DEFAULT_WITHIN_H * 3600, clock=clock, pr='')
                if kind and refs and not at:
                    row['after'] = dict(kind=kind, prs=refs)
                elif kind and not at and re.search(r'\bland', happens, re.I):
                    row['after'] = dict(kind='landed', prs=[], since=now)
                else:
                    named = sorted(map(str, user_pr_refs(item, root, repo)))
                    row['pr'] = named[0] if len(named) == 1 else ''
                out.append((s, row if worth_a_record(row, at and at - now) else {}))
    return out


MORE_ACTS = re.compile(r"\bthen\b|[,;] (?:and )?(?=(?:re)?(?:build|check|run|remove|prepare|start|restart|open|turn|fill|file|write|upgrade|do|send|tell|report|merge|test)\b)", re.I)


def target_of(row, said=''):
    """(the PRs, the words) that say what a promise is about: its times, its event and its verb are not it, nor what follows a comma."""
    said = said or re.split(r'[,;:]\s', row['next'])[0]
    words = _content_words(WHEN_SAID.sub(' ', PROMISE_TIME.sub(' ', ON_EVENT.sub(' ', said)))) - _content_words(said.split()[0]) - VAGUE
    return set((row.get('after') or {}).get('prs') or ([row['pr']] if row.get('pr') else [])), {w for w in words if not re.search(r'\d', w)}


def same_promise(new, old, now):
    """Whether an open promise of this chat already is this one: said again in other words, with another time, or added by hand this
    hour."""
    if not old.get('said'):
        a, b = _content_words(new['next']), _content_words(f"{old.get('next')} {old.get('item')}")
        return bool(a and b) and len(a & b) / min(len(a), len(b)) >= (RELAY_MATCH / 2 if now - old['ts'] < 3600 else RELAY_MATCH)
    (prs, a), (others, b) = target_of(new), target_of(old)
    if prs != others:
        return False
    kind = next((k for k in (LOOKS, MERGES) if k.match(new['next']) and k.match(old['next'])), None)
    if kind and (prs and (kind is MERGES or not a and not b) or new['clock'] and old.get('clock') and new['next_check_at'] == old['next_check_at']):
        return True
    return len(a & b) > 1 and len(a & b) / min(len(a), len(b)) >= RELAY_MATCH


# A sentence that says how it went holds none of the words of a plan, an ask, a quote or another's claim.
TO_COME = re.compile(r"n['’]t\b|['’](?:ll|re)\b|\b(?:not|never|yet|still|waits?|waiting|pending|once|when|until|if|unless|should|will|going to|next|planned|scheduled|queued?|"
                     r"running|runs|starts?|puts?|nearly|almost|only|mostly|expect|guess|probably|before|after|blocked|but|except|tonight|tomorrow|recommend(?:ed)?|reply|would|could|says?|"
                     r"according|worker|draft|test|local|so far|GitHub['’]s)\b", re.I)
VERDICT = re.compile(r"\bpass(?:es|ed)?\b|\bno (?:\w+ ){0,2}(?:errors?|regressions?|failures?)\b|\bhealthy\b|\bworks\b(?! out\b)", re.I)
IN_USE = re.compile(r"\b(?:is|are|and|now) (?:now )?live\b|: live\b|\blive (?:site|checks?)\b|\bproduction\b", re.I)
DEPLOYED = re.compile(r"\bdeploy\w*\s+(?:checks?\s+|run\s+)?(?:pass(?:es|ed)|went through|succeeded|works)\b", re.I)
ENDED = re.compile(r"\b(?:is|are|now|and|has|have) (?:both |all |now )?(?:merged|live)\b(?! (?:in|into|with)\b)|:\s*(?:merged|live)\b(?! (?:in|into|with)\b)|\)\s*merged\b(?! (?:in|into|with)\b)", re.I)
MERGES = re.compile(r"(?:merge|land|queue)\b", re.I)


def kept_by(row, sentence, now, root, repo=None):
    """Whether this sentence of a later reply proves the promise: the same target, its time has come, and what it read. A wrong close
    loses the promise, so anything less leaves it open; so do a second act and a message to somebody, which only its link proves."""
    early = now < row['next_check_at'] and (row.get('clock') or row['next_check_at'] - row['ts'] > DEFAULT_WITHIN_H * 3600)
    merges, sentence = MERGES.match(row['next']), re.sub(r'“[^”]*”|"[^"]*"', ' ', sentence)
    if (TO_COME.search(sentence) or sentence.endswith(('?', ':')) or early and not merges or MORE_ACTS.search(row['next'])
            or unproven(sentence, row)):
        return False
    prs, target = target_of(row)
    if not prs or not prs <= user_pr_refs(sentence, root, repo):
        return False  # three of six closes on shared words alone were wrong: without a pull request it closes by hand
    if merges:
        return bool(ENDED.search(sentence))
    about = not target or len(target & _content_words(sentence)) / len(target) >= RELAY_MATCH
    said = sentence if re.search(r'\bdeploy', row['item'], re.I) else DEPLOYED.sub(' ', sentence)
    return bool(about and LOOKS.match(row['next']) and IN_USE.search(sentence) and VERDICT.search(said))


def follow_promises(said, mine, now, root):
    """What this reply does to the promises of its chat: ([new], [(record, its new time, sentence)], [(record, proof)]). A proof that
    fits two records closes neither."""
    repo = _named_repo(said, root)
    found, moves, opens = [(s, p) for s, p in read_promises(said, now, root, repo) if p], [], []
    for sentence, p in found:
        old = next((r for r in mine if same_promise(p, r, now)), None)
        if not old:
            if not any(same_promise(p, r, now) for _, r in opens):
                opens.append((sentence, dict(p, ts=now, said=True)))
        elif p['clock'] and old.get('said') and p['next_check_at'] != old.get('next_check_at') and p['next_check_at'] > now:
            moves.append((old, p, sentence))
    moved = {id(m[0]) for m in moves}
    lines = [s for line in _strip_quoted(said or '').split('\n') for s in re.split(r'(?<=[.!?])\s+', ' '.join(line.strip(' \t-*>').replace('**', '').split())) if s]
    waits, closes = [r for r in mine if r.get('said') and r['ts'] < now and id(r) not in moved], {}
    for sentence in lines:
        fits = [r for r in waits if kept_by(r, sentence, now, root, repo)]
        if len(fits) == 1:
            closes.setdefault(fits[0]['id'], (fits[0], f'"{sentence[:300]}"'))
    return opens, moves, list(closes.values())


def promise_note(root, sid, said, at=None):
    """Write down what this reply promises, once, move what got another time, close what it proves, and return the line that says so.
    A delegated worker's report is its parent's record. One that a pending scheduled task of this chat already covers gets none."""
    if not sid or os.environ.get('AGENT_DELEGATED_WORKER') == '1':
        return ''
    now, notes = _now(at), []
    clock = lambda t: time.strftime('%d %b %H:%M', time.localtime(t))  # noqa: E731
    try:
        # Most replies promise nothing, and their chat has no promise yet: the whole list, a second of processor, is not read for them.
        if not follow_promises(said, [], now, root)[0] and not record_sync.holds(root, 'obligations', sid, 'promise'):
            return ''
        with store_lock(root, blocking=False, attempts=2):
            items = store_state(root)[0]
            mine = [r for r in items.values() if r.get('source') == 'promise' and r.get('session') == sid and r['state'] in ('open', 'blocked')]
            opens, moves, closes = follow_promises(said, mine, now, root)
            armed = [when.timestamp() for t, kind, when in (_scheduled(root) if opens else ()) if kind == 'pending' and when and sid in (t.get('session'), t.get('armed_session'))]
            for _, p in opens:
                day = time.strftime('%Y-%m-%d', time.gmtime(p['next_check_at'])) if p['clock'] else ''
                ident = 'p' + hashlib.sha256(f"{sid}|{key(p['item'])}|{day}".encode()).hexdigest()[:10]
                if ident in items or p['clock'] and any(abs(t - p['next_check_at']) < 600 for t in armed):
                    continue
                row = append_locked(root, dict(p, t='open', id=ident, source='promise', session=sid))
                notes.append(f"written down as open: {ident} ({p['next'][:80]}), due {clock(row['due'])}")
            for old, p, sentence in moves:
                due = p['next_check_at'] + max(0, (old.get('due') or 0) - (old.get('next_check_at') or 0))
                append_locked(root, dict(t='update', ts=now, id=old['id'], session=sid, changes=dict(
                    next_check_at=p['next_check_at'], due=due, clock=True, moved=f"{clock(old['next_check_at'])} -> {clock(p['next_check_at'])}: \"{sentence[:200]}\"")))
                notes.append(f"moved to {clock(p['next_check_at'])}: {old['id']}")
            for old, proof in closes:
                append_locked(root, dict(t='close', ts=now, id=old['id'], session=sid, by='reply', evidence=f"{proof} (reply of {clock(now)})"))
                notes.append(f"closed: {old['id']} by {proof[:120]}")
    except (OSError, ValueError, StoreContention):
        pass  # the next prompt reads the same reply again
    return ('Promises of this chat: ' + '; '.join(notes) + '. An open one closes with: obligations.py close <id> --evidence "<proof>".') if notes else ''


def _root(cwd, *, explicit=False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import scheduled_tasks
    return scheduled_tasks.root_of(cwd, explicit=explicit)


def ledger_path(root):
    path = Path(root) / ".context" / "intent-ledger.md"
    config = Path(os.environ.get("AGENT_HOME", Path.home() / ".agents")).resolve()
    if Path(root).resolve() == config or config in Path(root).resolve().parents:
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", str(Path(root).resolve())).strip("-")
        path = Path.home() / ".agents" / ".intent-ledger" / (slug + ".md")
    return path


def _ledger_text(root, *, strict=False):
    try:
        return ledger_path(root).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except OSError:
        if strict:
            raise
        return ""


SAID_AT_ONCE = 4000  # characters of one sender in one message; what all of them bring together has to fit bin/prompt_hook.py CONTEXT_ROOM


def and_more(count, where, what="rows"):
    """The one line for what a message only counts: how many, and where the rest stands."""
    return f"and {count} more {what}, " + (f"in {where}" if where.startswith("/") else f"`{where}` lists them")


def context_directory(root, sid):
    import hashlib
    scope = json.dumps([str(Path(root).resolve()), sid])
    base = Path(os.environ.get("AGENT_QUIET_CONTEXT_STATE", LOG.parent / "quiet-context"))
    return base / hashlib.sha256(scope.encode()).hexdigest()


def _kept(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def context_update(root, sid, producer, findings, queue=False, rest=""):
    """The changed findings as text, each once. `rest`: the command that lists them all, from a sender whose rows may also come as a
    number; what doesn't fit from any other one comes with the next message."""
    import fcntl
    import hashlib
    import atomic_file
    directory = context_directory(root, sid)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / hashlib.sha256(producer.encode()).hexdigest()
    current = dict((f, f) if isinstance(f, str) else f for f in findings)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = _kept(path)
        if queue:
            pending = path.with_suffix(".pending")
            delta = [text for key, text in current.items() if previous.get(key) != text]
            try:
                delta = list(dict.fromkeys([v for v in json.loads(pending.read_text()) if v in current.values()] + delta))
            except FileNotFoundError:
                pass
            if delta:
                atomic_file.write_text(pending, json.dumps(delta))
            else:
                pending.unlink(missing_ok=True)
            if previous != current:
                atomic_file.write_text(path, json.dumps(current))
            return "\n".join(delta)
        beside = path.with_suffix(".counted")
        counted = _kept(beside)
        lines, said, only = _what_fits(previous, counted, current, rest, time.time())
        writes = {str(file): new for file, old, new in ((path, previous, said), (beside, counted, only)) if new != old}
        if lines and _in_pass(sid):
            _offer(path, lines=lines, writes=writes)
        else:
            _write(writes)
        return "\n".join(lines)


def _what_fits(previous, counted, current, rest, now):
    """(lines, what is said by now, what is only counted). The sender puts first what matters most. Without `rest` a row that doesn't fit
    stays unsaid and comes with the next message. With it, the row is counted and comes when its text changes, not bit by bit with each
    message: one chat had 1,233 (31 Dec 2026). The number comes once a day."""
    lines, said, only, room, known = [], {}, {}, SAID_AT_ONCE, counted.get("rows", {})
    for key, text in current.items():
        if previous.get(key) == text:
            said[key] = text
            continue
        if known.get(key) != text:
            room -= len(text) + 1
            if room >= 0 or not lines:
                said[key] = text
                lines.append(text)
                continue
        if rest:
            only[key] = text
        elif key in previous:
            said[key] = previous[key]
    if not only:
        return lines, said, {}
    again = now - counted.get("at", 0) >= 86400
    return lines + [and_more(len(only), rest)] * again, said, dict(at=now if again else counted["at"], rows=only)


def _write(files):
    import atomic_file
    for path, value in files.items():
        atomic_file.write_text(path, json.dumps(value)) if value else Path(path).unlink(missing_ok=True)


def _in_pass(sid):
    """Whether this runs in a background pass for this very chat (bin/prompt_hook.py): nobody has read its lines yet, so they are only noted
    as given out, and mark_told marks them. A chat that such a pass started inherits the variables and hands its lines over itself."""
    return bool(os.environ.get("AGENT_PROMPT_OFFERED")) and os.environ.get("AGENT_PROMPT_CHAT", "") == str(sid or "")


def _offer(path, **what):
    import atomic_file
    atomic_file.write_text(Path(os.environ["AGENT_PROMPT_OFFERED"]) / (path.name + ".json"), json.dumps(dict(what, path=str(path))))


def offered(folder):
    """What a background pass gave out: [{path, lines, writes: what stands in which file once they are told}]."""
    return [json.loads(note.read_text()) for note in sorted(Path(folder).rglob("*.json"))]


def mark_told(notes):
    """The pass saved its text for the next message: from here on its lines count as told. The mark comes after the hand-over, never before,
    so whatever ends a pass earlier brings a line again and loses none: at-least-once delivery, as a queue's reader confirms a message
    after working on it (https://www.rabbitmq.com/docs/confirms)."""
    import atomic_file
    import prompt_hook
    for note in notes:
        path = Path(note["path"])
        lock = prompt_hook._locked(path.with_suffix(".lock"), patience=prompt_hook.SAVE_PATIENCE)
        if lock is None:
            continue  # held for longer than a write takes: its lines come once more
        try:
            if "writes" in note:
                _write(note["writes"])
                continue
            with contextlib.suppress(FileNotFoundError):
                left = [line for line in json.loads(path.read_text()) if line not in note["lines"]]  # one may have come since
                atomic_file.write_text(path, json.dumps(left)) if left else path.unlink()
        finally:
            os.close(lock)


def told_lines(days, now=None):
    """Lines marked as told in the last `days` against what the hooks brought into their chats: (told, in the chat, waiting for its next
    message, only counted there, {chat: lost lines}). What the host put into a file beside the chat is lost: nobody is asked to read it."""
    import prompt_hook
    since, told, here, waits, only, lost = (now or time.time()) - days * 86400, 0, 0, 0, 0, {}
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    for chat in base.glob("*/*.jsonl"):
        with contextlib.suppress(OSError, ValueError), chat.open("rb") as stream:
            if chat.stat().st_mtime < since or not (cwd := re.search(rb'"cwd":"([^"]+)"', stream.read(1 << 20))):
                continue
            cwd = cwd[1].decode()
            marks = context_directory(_root(cwd), chat.stem)
            lines = [line for mark in marks.glob("*") if not mark.suffix and mark.stat().st_mtime >= since
                     for line in json.loads(mark.read_text()).values()]
            only += sum(len(_kept(beside).get("rows", {})) for beside in marks.glob("*.counted"))
            if not lines:
                continue
            came = set()
            stream.seek(0)
            for row in stream:
                if b'"hook_additional_context"' in row:
                    said = (json.loads(row).get("attachment") or {}).get("content") or ""
                    came.update("\n".join(map(str, said if isinstance(said, list) else [said])).split("\n"))
            saved = [prompt_hook._directory(name, dict(cwd=cwd, session_id=chat.stem), create=False) / "context"
                     for name in ("advisory-bundle", "late")]
            later = "\n".join(kept.read_text() for kept in [*saved, *marks.glob("*.pending")] if kept.is_file())
            left = [line for line in lines if not came.issuperset(line.split("\n"))]
            gone = [line for line in left if json.dumps(line)[1:-1] not in later]
            told, here, waits = told + len(lines), here + len(lines) - len(left), waits + len(left) - len(gone)
            if gone:
                lost[chat.stem[:8]] = len(gone)
    return told, here, waits, only, lost


def queue_context(root, sid, producer, findings):
    """Stage a changed diagnostic for the next intake hook."""
    try:
        context_update(root, sid, producer, findings, queue=True)
    except OSError:
        pass


def quiet_context(root, sid, producer, findings, rest=""):
    """Deliver changed findings once per session. Resolved findings can recur."""
    try:
        return context_update(root, sid, producer, findings, rest=rest)
    except OSError:
        return ""


def said_to(root, sid, producer):
    """The lines of this sender that the chat was told by now. A sender that keeps a mark of its own sets it from here."""
    return set(_kept(context_directory(root, sid) / hashlib.sha256(producer.encode()).hexdigest()).values())


def pending_context(root, sid):
    import fcntl
    lines = []
    for path in context_directory(root, sid).glob("*.pending"):
        try:
            with path.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                waiting = json.loads(path.read_text())
                if _in_pass(sid):
                    _offer(path, lines=waiting)
                else:
                    path.unlink()
                lines.extend(waiting)
        except (OSError, ValueError):
            continue
    return "\n".join(lines)


def native_tail(path, limit=4 * 1024 * 1024):
    if path:
        yield from _transcript_index().reverse_lines(path, max_bytes=limit)


ASK_BLOCK = re.compile(r"(?mi)^[ \t]*(?:#{1,4}[ \t]*)?\**[ \t]*(?:Questions|Your call|Needs you)\b[^\n]*$")


def ask_block(text):
    """The end ask block (`Questions`, `Your call` or `Needs you` to the end), whitespace-normalized, or ''."""
    match = ASK_BLOCK.search(_strip_quoted(text or ''))
    return ' '.join(_strip_quoted(text)[match.start():].split()) if match else ''


def pr_question(text, root):
    """An explicit PR go-or-stop choice with work paused, never an ordinary review or an inferred approval.
    Require a single repository-scoped PR and two literal reply words in a reply instruction."""
    plain = re.sub(r"```.*?(?:```|\Z)|^\s*>[^\n]*$", '', text or '', flags=re.S | re.M)
    if not re.search(r"\b(?:paused|hold work|work stops|work is stopped|until you reply|waiting for your (?:word|answer))\b",
                     plain, re.I):
        return None
    numbers = user_pr_refs(plain, root)
    if len(numbers) != 1:
        return None  # A status inventory needs a separately scoped question, not a guessed PR association.
    for line in plain.splitlines():
        instruction = re.search(r"\b(?:reply|type|say|choose)\b(.+)", line, re.I)
        if not instruction or not re.search(r'\bor\b| / ', instruction[1], re.I):
            continue
        words = re.findall(r"`([^`\n]+)`|[‘“]([^’”\n]+)[’”]", instruction[1])
        choices = list(dict.fromkeys((a or b).strip() for a, b in words))
        if len(choices) == 2 and all(0 < len(c.split()) <= 10 for c in choices):
            return str(next(iter(numbers))), choices, ' '.join(plain.split())
    return None


def capture_pr_question(root, sid, said, at=None):
    """The final reply is the source of a durable human hold; queue discovery already reads this store.
    Repeats dedupe without a new manual obligation, even when a former owner is parked."""
    if not sid or os.environ.get('AGENT_DELEGATED_WORKER') == '1':
        return None
    found = pr_question(said, root)
    if not found:
        return None
    number, choices, question = found
    at = _now(at)
    # The read and append share the existing store lock: two Stop deliveries cannot create two holds.
    with store_lock(root, blocking=False):
        items, _ = store_state(root)
        for row in items.values():
            if (row.get('source') == 'pr-question' and row.get('pr') == number
                    and row.get('reply_words') == choices and row.get('state') in ('open', 'blocked')):
                return row
        ident = 'q' + hashlib.sha256((sid + number + question).encode()).hexdigest()[:12]
        if ident in items:
            return items[ident]  # A delayed duplicate Stop cannot reopen a choice already answered.
        return append_locked(root, dict(t='open', ts=at, id=ident, source='pr-question', session=sid,
                                        owner='simon', pr=number, item=question[:600], reply_words=choices,
                                        next='Hold work on #' + number + ' until Simon answers ' + ' / '.join(choices),
                                        source_final=hashlib.sha256((said or '').encode()).hexdigest()))


def capture_prior_pr_question(root, payload):
    """Retry the newest native PR question on the next existing prompt pass, without another worker or gate."""
    sid, path = payload.get('session_id'), payload.get('transcript_path')
    if not sid or not path or os.environ.get('AGENT_DELEGATED_WORKER') == '1':
        return None
    index = _transcript_index()
    try:
        for raw in native_tail(path, 256 * 1024):
            row = json.loads(raw)
            if not isinstance(row, dict) or row.get('type') != 'assistant' or row.get('sessionId') != sid or row.get('isSidechain'):
                continue
            at = _local(row.get('timestamp', ''))
            boundary = payload.get('question_input_at')
            if boundary is not None and (at is None or at > boundary):
                continue
            msg = row.get('message') or {}
            said = index.content_text(msg.get('content'))
            if msg.get('stop_reason') == 'end_turn' and pr_question(said, root):
                return capture_pr_question(root, sid, said, _local(row.get('timestamp', '')))
    except (OSError, ValueError, StoreContention):
        pass  # Keep the transcript as the retry source; contention never creates an extra Stop hold.
    return None

def settle_pr_question(root, payload, items=None):
    """Release only the queue hold on an exact native human reply. Existing action/spend/merge gates remain.
    Agent relays, a quoted answer, unrelated messages and a bare yes never release this hold."""
    sid, prompt = payload.get('session_id'), str(payload.get('prompt') or '').strip()
    if not sid or not prompt:
        return []
    if items is None:
        items, _ = store_state(root)
    matching = [row for row in items.values() if row.get('source') == 'pr-question'
                and row.get('state') in ('open', 'blocked')
                and any(re.search(r'(?<!\w)' + re.escape(w) + r'(?!\w)', prompt, re.I) for w in row.get('reply_words', []))]
    if len(matching) != 1 or not unanswered_input(payload, expected=prompt,
                                                  at=payload.get('question_input_at', _now()), since=matching[0]['ts']):
        return []  # A reply shared by multiple questions must be scoped by the human, never guessed.
    row = matching[0]
    if prompt.casefold() not in {w.casefold() for w in row.get('reply_words', [])}:
        return [store_add(root, dict(t='update', ts=_now(), id=row['id'], session=sid,
                                    changes={'next': 'Hold work on #' + row['pr'] + '; near reply received. '
                                             'Tell the parent: exact reply words are ' + ' / '.join(row['reply_words'])},
                                    evidence='Native near reply needs explicit matching; hold retained'), blocking=False)]
    if not re.match(r'^(?:fix|continue|resume|proceed|finish|run|start|build)\b', prompt, re.I):
        return [store_add(root, dict(t='update', ts=_now(), id=row['id'], session=sid,
                                    changes={'next': 'Hold work on #' + row['pr'] + '; Simon chose ' + prompt},
                                    evidence='Native human reply retains work hold'), blocking=False)]
    return [store_add(root, dict(t='close', ts=_now(), id=row['id'], session=sid,
                                evidence='Native human reply to PR choice: ' + prompt), blocking=False)]


def latest_final(path, sid):
    """Read the preceding native reply for next-prompt bookkeeping."""
    if not path:
        return None
    index = _transcript_index()
    for raw in native_tail(path):
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("sessionId") != sid or row.get("isSidechain") or row.get("type") != "assistant":
            continue
        msg = row.get("message") or {}
        text = index.content_text(msg.get("content"))
        if msg.get("stop_reason") == "end_turn" and text.strip():
            return _local(row.get("timestamp", "")), text
    return None


def unanswered_input(payload, expected=None, at=None, since=None):
    """Identify the latest native human input only when this turn lacks a final."""
    path = payload.get("transcript_path")
    sid = payload.get("session_id")
    if not sid:
        return ""
    if not path:
        from human_record import transcript_for
        path = transcript_for(sid, "")
    if not path or not Path(path).is_file():
        return ""
    native_session = None
    if at is not None:
        try:
            with open(path, 'rb') as stream:
                first = json.loads(stream.readline(4 * 1024 * 1024))
            if first.get('type') == 'session_meta':
                native_session = (first.get('payload') or {}).get('id')
        except (OSError, ValueError, AttributeError):
            return ""
    index = _transcript_index()
    for raw in native_tail(path):
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if at is not None:
            stamp = _local(row.get('timestamp', ''))
            if stamp is None or stamp > at or since is not None and stamp <= since:
                continue  # Judge the native input at intake, independent of later messages and replies.
        native = row.get("payload") or {}
        codex_input = (row.get('type') == 'event_msg' and native.get('type') == 'user_message' or
                       row.get('type') == 'response_item' and native.get('type') == 'message' and native.get('role') == 'user')
        if row.get('type') in ('event_msg','response_item') and (at is not None or codex_input):
            import typed_messages
            if (at is not None and native_session != sid or not typed_messages.typed_origin(row)
                    or not typed_messages.typed_origin(native)):
                return ""
        if row.get("type") == "event_msg":
            if native.get("type") == "task_complete" and (native.get("last_agent_message") or "").strip():
                return ""
            if native.get("type") == "agent_message" and native.get("phase") == "final_answer" and (native.get("message") or "").strip():
                return ""
            if native.get("type") == "user_message":
                words = NOT_SIMON.sub("", native.get("message") or "").strip()
                if not words or PEER_OPENER.search(words) or words.startswith(("# AGENTS.md", "<environment_context", "<INSTRUCTIONS", "SESSION WAKE [")):
                    return ""
                if expected is not None and words != expected:
                    return ""
                return native.get("turn_id") or row.get("timestamp") or ""
        if row.get("type") == "response_item" and native.get("type") == "message" and native.get("role") == "user":
            content = native.get("content") or []
            words = NOT_SIMON.sub("", "\n".join(p.get("text", "") for p in content if p.get("type") == "input_text")).strip()
            if words and not PEER_OPENER.search(words) and not words.startswith(("# AGENTS.md", "<environment_context", "<INSTRUCTIONS", "SESSION WAKE [")):
                if expected is not None and words != expected:
                    return ""
                return native.get("id") or row.get("timestamp") or ""
            continue
        if row.get("type") == "response_item" and native.get("type") == "message" and native.get("role") == "assistant" and native.get("phase") == "final_answer":
            if any((part.get("text") or "").strip() for part in native.get("content", []) if part.get("type") == "output_text"):
                return ""
        if row.get("sessionId") != sid or row.get("isSidechain") or row.get("isMeta"):
            continue
        msg = row.get("message") or {}
        kind = row.get("type")
        if kind == "assistant":
            parts = msg.get("content") or []
            if (msg.get("stop_reason") == "end_turn" and index.content_text(parts).strip()
                and not any(isinstance(p, dict) and p.get("type") == "tool_use" for p in parts)):
                return ""
            continue
        attachment = row.get("attachment") or {}
        queued = kind == "attachment" and attachment.get("type") == "queued_command"
        if kind != "user" and not queued:
            continue
        parts = attachment.get("prompt") if queued else msg.get("content")
        image = isinstance(parts, list) and any(isinstance(p, dict) and p.get("type") == "image" for p in parts)
        content = index.content_text(parts)
        if not image and not content.strip():
            continue
        origin = attachment.get("origin", row.get("origin")) or {}
        if (attachment.get("isMeta") or attachment.get("isSidechain") or
            attachment.get("commandMode", attachment.get("mode")) not in (None, "prompt") or
            origin.get("kind") not in (None, "human") or row.get("turnOrigin") not in (None, "human") or
            row.get("promptSource") not in (None, "typed", "queued", "queued_command")):
            if at is not None:
                return ""  # This intake was a relay; never borrow an earlier human input with the same text.
            continue
        comment = chat_comment(content, path, before=_local(row.get("timestamp", ""))) if "<pasted_content" in content else None
        words = NOT_SIMON.sub("", content if comment is None else comment).strip()
        if ((not words and not image) or words.startswith("SESSION WAKE [") or
            (PEER_OPENER.search(words) and not (image or re.match(r"^\[Image\s*#?\d+\]", words, re.I)))):
            continue
        if expected is not None and (words != expected or content.strip() != expected):
            return ""
        return row.get("uuid") or ""
    return ""


def capture_prompt(payload):
    """Preserve a distinct native worker handoff before maintenance can coalesce."""
    if os.environ.get("AGENT_DELEGATED_WORKER") == "1" or payload.get("hook_event_name") != "UserPromptSubmit":
        return
    prompt = payload.get("prompt") or ""
    sid = str(payload.get("session_id") or "")
    try:
        import reply_watch  # a worker's report of a sent Slack ask opens the Orchestrator's reply watch
        with capture_store_reads(reply_watch=True):
            reply_watch.capture_prompt(payload)
    except Exception:  # noqa: BLE001 - advisory capture never blocks prompt intake
        pass
    import typed_messages
    program = typed_messages.headless()  # a program's words are no ask, symptom or cancellation of his
    if not program:
        list_in_background(payload)
    reports, heard = handoffs(prompt), [] if program else agent_messages(prompt)
    cancel = sid and not program and CANCEL_SYMPTOM.fullmatch(prompt.strip())
    symptom = reported_symptom(prompt) if sid and not cancel and not program else ""
    if not (reports or heard or symptom or cancel):
        return
    root = _root(payload.get("cwd"))
    if reports:
        record_handoffs(root, prompt, sid, reports)
    try:
        note_findings(root, sid, heard)
    except OSError:
        pass  # the message itself is in the chat; only its copy is missing
    if symptom:
        capture_symptom(root, sid, os.environ.get("HC_TERMINAL_ID"), symptom)
    elif cancel:
        capture_cancellation(root, sid, payload.get("transcript_path"), prompt)


def needs_driver(payload):
    guard = _sibling('needs_role', 'agent_roles.py')
    return guard.is_orchestrator(payload)


def needs_post_tool(payload):
    """A push, a check or a handback can change what waits on him: the next message reads it anew, not from the kept view."""
    sid, cwd = payload.get('session_id'), payload.get('cwd')
    if not sid or not cwd or not needs_driver(payload):
        return ''
    tool = str(payload.get('tool_name') or '').lower()
    args = payload.get('tool_input') or {}
    command = str(args.get('command') or args.get('cmd') or '')
    relevant = (bool(re.search(r'''\b(?:git(?:\s+-C\s+(?:"[^"]+"|'[^']+'|[^\s;|&]+))*\s+push|gh (?:pr|run|checks)|hc send|work_queue\.py (?:report|launch|next|reconcile|started)|worker_launch\.py|'''
                               r'obligations\.py (?:handback|close|block)|decision_ledger\.py|pr-landing-gate)', command))
                or ('github' in tool and any(term in tool for term in ('pull', 'check', 'review', 'comment', 'merge'))))
    if relevant:
        invalidate_needs(sid)
    return ''


def config_branch_heartbeat(payload):
    ev, sid = payload.get("hook_event_name"), payload.get("session_id") or ""
    if ev in {"UserPromptSubmit", "Stop"} and sid and os.environ.get("AGENT_DELEGATED_WORKER") != "1":
        try:
            import config_branches
            config_branches.heartbeat(os.environ.get("AGENT_HOME", str(Path.home() / ".agents")), sid)
        except Exception as error:
            try:
                from config_events import record_hook_error
                record_hook_error('bin/obligations.py',error)
            except Exception:
                pass  # Ownership liveness never costs a session its records.


def config_branch_results(payload):
    """A refused landing is a result for its builder, not a new refusal or instruction."""
    sid=str(payload.get('session_id') or '')
    if not sid:
        return ''
    try:
        import config_branches
        root=os.environ.get('AGENT_HOME',str(Path.home()/'.agents'))
        findings=[(branch,'Landing result for '+branch+': refused. '+note) for branch,note in config_branches.failed_lands(root,sid)]
        return quiet_context(_root(payload.get('cwd')),sid,'config-landing-results',findings) if findings else ''
    except Exception as error:
        from config_events import record_hook_error
        record_hook_error('bin/obligations.py',error)
        return ''

def hook(payload):
    if payload.get('hook_event_name') == 'Stop' and os.environ.get('AGENT_ROLE') == 'judge':
        return ''
    config_branch_heartbeat(payload)
    ev = payload.get("hook_event_name")
    sid = payload.get("session_id") or ""
    if ev == 'UserPromptSubmit':
        payload = dict(payload, question_input_at=_now())
        record_sync.poke(_root(payload.get('cwd')))
    if ev == "PostToolUse":
        return needs_post_tool(payload)
    if ev == "Stop":
        import orchestrator_log
        orchestrator_log.LOCK_WAIT = 0.3  # one shared journal-lock budget for every writer in this invocation
        # A final is already visible. Capture its records silently; nothing holds the end of a turn.
        said = payload.get('last_assistant_message') or ''
        if not said and payload.get('transcript_path'):
            final_entry = latest_final(payload['transcript_path'], sid)
            said = final_entry[1] if final_entry else ''
        root = _root(payload.get('cwd'))
        try:
            import answer_verification
            answer_verification.capture_notes(said, payload)
        except Exception as error:
            try:
                import orchestrator_log
                orchestrator_log.signal('answer-note-error', phase='dispatch', error=type(error).__name__)
            except Exception:
                pass
        try:
            import scenario_preconditions
            scenario_preconditions.record_step(dict(payload, last_assistant_message=said))
        except Exception as error:
            try:
                import orchestrator_log
                orchestrator_log.signal('stop-record-error', producer='walk-step', error=type(error).__name__)
            except Exception:
                pass
        if sid and said and os.environ.get('AGENT_DELEGATED_WORKER') != '1' and a_chat(str(payload.get('transcript_path') or '')):
            with contextlib.suppress(OSError):  # the next turn brings it
                _apart(['overview_live.py', 'replied'], dict({k: payload.get(k) for k in ('session_id', 'transcript_path', 'cwd')}, reply=said))
        try:
            capture_pr_question(root, sid, said)
        except Exception:
            pass  # the native final remains the retry source
        try:
            if sid and said and needs_driver(payload):
                import asked_questions
                asked_questions.note(root, sid, said, _now())
        except Exception:
            pass
        try:
            if sid and said and os.environ.get('AGENT_DELEGATED_WORKER') != '1':
                import asked_questions
                asked_questions.note_acts(root, sid, said, _now())
        except Exception:
            pass  # the daily read finds it
        try:
            promise_note(root, sid, said)
        except Exception:
            pass
        try:
            import outcome_verification
            outcome_verification.completion_problem(root, sid, said, payload.get('transcript_path') or '')
        except Exception:
            pass  # dependency/outcome records remain best effort; their text never continues this turn
        try:
            import pr_status
            pr_status.record_sent(root, said)
        except Exception:
            pass
        return ''
    if ev not in ("UserPromptSubmit", "SessionStart"):
        return ""
    capture_prompt(payload)
    from prompt_hook import deferred_context
    return deferred_context("obligations", payload, [sys.executable, str(Path(__file__).resolve()), "prompt-context"])


RELAY_MATCH = 0.6  # share of the relayed ask's content words his own message must contain
RELAY_WINDOW_S = 48 * 3600
RELAY_STOP = frozenset("the a an to and or of for in on at is are be it its this that these those once when after as "
                       "soon let know tell me my you your he him his she her they them we us our i asked simon "
                       "said wants want please just".split())


def _content_words(text):
    return {w for w in re.findall(r"[a-z0-9]+", PR_REF_RE.sub(lambda m: " pr" + m.group(1) + " ", text.lower()))
            if w not in RELAY_STOP and len(w) > 1}


def session_transcript(sid, root):
    """The native Claude transcript of session `sid` for this checkout, or ""."""
    if not sid:
        return ""
    folder = Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(Path(root).resolve()))
    path = folder / f"{sid}.jsonl"
    return str(path) if path.exists() else ""


def typed_sources(transcript, now=None):
    """[(iso, where, text)]: Simon's typed messages in this session, in its subagents, and in every sibling
    session of the same project touched in the last RELAY_WINDOW_S (bin/typed_messages.py owns what counts)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import typed_messages as tm
    now = _now(now)
    out = []
    if not transcript:
        return out
    here = Path(transcript)
    for path in sorted(here.parent.glob("*.jsonl")):
        try:
            if path != here and now - path.stat().st_mtime > RELAY_WINDOW_S:
                continue
            msgs = tm.typed_messages(str(path))[0]
        except Exception:  # noqa: BLE001 - one unreadable sibling never hides the rest
            continue
        out.extend((msgs.times[i], path.stem, str(m[0])) for i, m in enumerate(msgs))
        out.extend((at, f"{path.stem}/subagent {agent}", text)
                   for at, agent, text in tm.subagent_typed(str(path), now - RELAY_WINDOW_S))
    return out


def verify_relayed(ask, transcript, now=None):
    """(iso, where, his words) of the typed message a relayed ask came from, or None."""
    want = _content_words(ask)
    if not want:
        return None
    best = None
    for at, where, text in typed_sources(transcript, now):
        score = len(want & _content_words(text)) / len(want)
        if score >= RELAY_MATCH and (best is None or score > best[0]):
            best = (score, at, where, text)
    return best[1:] if best else None


def register_relayed(root, sid, ask, transcript, after_spec="", next_action=""):
    """A relayed "Simon asked X" becomes an obligation owned by t1: confirmed from his own typed words, or marked
    to confirm. Never only a chat question that scrolls away (2026-12-17, the "tell a teammate" promise)."""
    found = verify_relayed(ask, transcript)
    words = found[2] if found else ask
    after = parse_after(after_spec, words) or parse_after("", ask)
    row = {"t": "open", "id": "r" + hashlib.sha1(ask.encode()).hexdigest()[:6], "source": "relayed",
           "session": sid, "owner": "t1", "pr": "", "item": words[:300],
           "confirmed": f"Simon typed it {found[0]} in {found[1]}" if found else "",
           "next": next_action or ("carry it out" if found else
                                   "confirm with Simon in the end block (quote it), and carry it out unless he drops it")}
    if after:
        row["after"] = after
    existing = store_state(root)[0].get(row["id"])
    if existing and existing.get("state") in ("open", "blocked"):
        return existing
    return store_add(root, row)


def capture_subagent_asks(root, sid, transcript, now=None):
    """Every message Simon typed that Claude Code routed into one of this session's running subagents becomes an
    obligation of this session (t1) once, with its condition as a trigger. The orchestrator never sees those words
    in its own transcript, only a subagent's paraphrase."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import typed_messages as tm
    now = _now(now)
    cursor = LOG.parent / "subagent-typed-scan" / (re.sub(r"[^\w.-]", "_", sid) or "none")
    try:
        since = max(now - RELAY_WINDOW_S, float(cursor.read_text()) - 120)  # files touched since the last scan
    except (OSError, ValueError):
        since = now - RELAY_WINDOW_S
    found = tm.subagent_typed(transcript, since) if transcript else []
    have = {r.get("id") for r in store_rows(root)}
    out = []
    for at, agent, text in found:
        ident = "sa" + hashlib.sha1(f"{sid}|{at}|{text}".encode()).hexdigest()[:6]
        if ident in have:
            continue
        row = {"t": "open", "id": ident, "source": "subagent-typed", "session": sid, "owner": "t1", "pr": "",
               "item": text[:300], "confirmed": f"Simon typed it {at}, delivered to subagent {agent}",
               "next": "his own words, sent while subagent " + agent + " ran: carry it out"}
        after = parse_after("", text)
        if after:
            row["after"] = after
        out.append(store_add(root, row, blocking=False))
    try:  # advanced only after every capture landed; a contended store rescans next prompt (ids dedupe)
        cursor.parent.mkdir(parents=True, exist_ok=True)
        cursor.write_text(str(now))
    except OSError:
        pass
    return out


def config_repo(root):
    return Path(root).resolve() == Path(os.environ.get('AGENT_HOME', Path.home()/'.agents')).resolve()


def handed_rows(snapshot):
    """The rows this session is handed (bin/agent_roles.py handed, the one owner of that decision). An area session is
    also handed its rows that other sessions recorded."""
    import agent_roles
    live = agent_roles.area_seats(me=snapshot.terminal) if snapshot.terminal else None
    if not live or live['me']['role'] not in ('orchestrator', agent_roles.SUB):
        return snapshot.rows
    if live['me']['role'] == 'orchestrator':
        return agent_roles.handed(snapshot.rows, live, config_repo(snapshot.root))
    own = [r for r in snapshot.rows if session_item(r, snapshot.sid) and r.get('source') != 'product']
    with store_lock(snapshot.root, blocking=False):
        every, _ = collect(snapshot.root, '', '', snapshot.now, include_old=True, complete=True, facts=snapshot.prs)
    theirs = agent_roles.handed(every, live, config_repo(snapshot.root))
    return own + [r for r in theirs if r['id'] not in {o['id'] for o in own}]


def to_tell(snapshot):
    """The rows this session is handed, its own first and the newest of them first: those are said, the rest is counted (_what_fits). A row
    that another terminal has, with a date still to come, is that one's alone."""
    import agent_roles
    here = lambda row: agent_roles.terminal_of(row.get("owner"))  # noqa: E731

    def elsewhere(row):
        date = row.get("quiet_until") or row.get("next_check_at") or row.get("due") or 0
        return bool(snapshot.terminal and here(row)) and here(row) != snapshot.terminal and date > snapshot.now and not row.get("late")

    def order(row):
        own = session_item(row, snapshot.sid) or bool(snapshot.terminal) and here(row) == snapshot.terminal
        return not own, -(row.get("since") or 0)
    return sorted((r for r in handed_rows(snapshot) if not elsewhere(r)), key=order)


def prompt_context(payload):
    """Refresh durable work projections outside the foreground host hook."""
    config_branch_heartbeat(payload)
    ev = payload.get("hook_event_name")
    sid = payload.get("session_id") or ""
    root = _root(payload.get("cwd"))
    import outcome_verification
    outcome_verification.scan()
    ledger = Path(root) / ".context" / "intent-ledger.md"
    if ledger.exists():
        register(ledger.resolve())
    capture_prior_pr_question(root, payload)
    try:
        if sid and needs_driver(payload):
            import asked_questions
            asked_questions.catch_up(root, sid, str(payload.get("transcript_path") or ""))
    except Exception:  # the rest of the context comes without it, and the next prompt reads the same end of the chat again
        pass
    try:
        if sid and os.environ.get("AGENT_DELEGATED_WORKER") != "1":
            import asked_questions
            for m in recent_findings(root) if (Path(root) / FINDINGS).exists() else ():  # the kept ones: two prompts at once run this only for the first
                if m["session"] == sid and _now() - m["ts"] < 3600:  # the first who hears "only Simon can" tries it, before it is passed on
                    asked_questions.note_acts(root, sid, m["text"], m["ts"], "message")
    except Exception:
        pass  # the message stands in the chat; the daily read takes a report in
    reconcile_replies(root, _ledger_text(root), payload)
    try:
        take_in(root, attempts=1)
        settle_parts(root, sid, max_bytes=4 * 1024 * 1024)
    except (OSError, StoreContention):
        pass  # the daily list reads it again
    try:
        capture_subagent_asks(root, sid, str(payload.get("transcript_path") or ""))
    except (OSError, ValueError, StoreContention):
        pass  # the next prompt retries; the capture is idempotent
    waking = str(payload.get("prompt") or "").startswith("SESSION WAKE [")
    # Native history stitching measured >3 seconds on a real remote. This runs only in the
    # existing 30-second deferred dispatcher, never in the foreground hook's 1.5-second budget.
    snapshot = ObligationSnapshot(root, sid, os.environ.get("HC_TERMINAL_ID", ""), str(payload.get("transcript_path") or ""),
                                  deadline=time.monotonic() + 23 if waking else None)
    try:
        if settle_pr_question(root, payload, {row['id']: row for row in snapshot.rows}):
            snapshot.refresh()  # Only an actual answer changes the projection; ordinary intake folds once.
    except (OSError, StoreContention):
        pass  # The existing hold remains binding when its answer cannot be persisted.
    if waking:
        snapshot.observe(inbox=True)
        reconcile_obligations(snapshot)
        quiet_wake = quiet_session_wake(snapshot, payload["prompt"])
    else:
        quiet_wake = False
    prior = latest_final(payload.get("transcript_path"), sid)
    if prior:
        at, said = prior
        import scheduled_tasks
        scheduled_tasks.on_result(root, sid, said, at)
        settle_report_deliveries(snapshot, said)
        if re.search(r"\bETA\b", said, re.I):
            for row in snapshot.rows:
                if _named(row, said):
                    worker_eta(snapshot, row, said)
    rows = [(r["id"], f"[{r['id']}] {r['item']} | {r['owner']} | {r['status']} | {r['next']}"
             + (f" | {r['late']}" if r.get('late') else '') + (f" | up: {r['up']}" if r.get('up') else '')) for r in to_tell(snapshot)]
    findings = []
    inbox_note = ('WORKER INBOX: incomplete native history reads for ' + ', '.join(snapshot.inbox_missed)
                  + '; read their full available history and serve unanswered asks.') if getattr(snapshot, 'inbox_missed', None) else ''
    if stale := record_sync.old(root):
        findings.append(('records:' + hashlib.sha256(stale.encode()).hexdigest()[:10], stale))
    findings.extend(perhaps_note(root, sid))
    findings.extend(outcome_verification.pending_context(sid,os.environ.get("HC_TERMINAL_ID","")))
    if prior:
        missed = promise_note(root, sid, said, at)  # by a busy store at Stop; a second read of the same reply writes nothing
        if missed:
            findings.append(('said:' + hashlib.sha256(missed.encode()).hexdigest()[:10], missed))
        for row in snapshot.rows:
            if row.get("source") == "symptom" and symptom_claim(row, said, snapshot, at):
                findings.append(("proof:" + row["id"], f"{row['id']} landed, unverified. "
                                 f"{row['owner']} checks {row['surface']} ({row.get('successes', 0)}/{row['required']})."))
    footer = ''
    if needs_driver(payload):
        receipt_after_input(root, sid, payload, prior)
        rows, unknown = needs_view(root, sid, refresh=None)
        prompt = str(payload.get('prompt') or '').strip()
        footer = needs_footer(root, sid, needs_text(rows, unknown), human=bool(prompt) and own_words(prompt) == prompt)
        if footer:
            footer = 'What waits on him:\n' + footer
    landing_result = config_branch_results(payload)
    if quiet_wake:
        shown = '\n'.join(filter(None,(landing_result,footer)))
        return json.dumps({'hookSpecificOutput': {'hookEventName': ev, 'additionalContext': shown}}) if shown else ''
    context = quiet_context(root, sid, "obligations", findings + rows, rest=f"python3 ~/.agents/bin/obligations.py open --all --root {root}")
    heard, waiting = '', pending_context(root, sid)
    if ev == "SessionStart":
        with contextlib.suppress(OSError):
            rest = sum(len(part or '') + 1 for part in (context, inbox_note, waiting, footer, landing_result))
            heard = findings_note(root, sid, os.environ.get("HC_TERMINAL_ID", ""), FINDINGS_SHOWN - rest)
    context = "\n".join(filter(None, (context, heard, inbox_note, waiting, footer, landing_result)))
    if context:
        return json.dumps({"hookSpecificOutput": {"hookEventName": ev, "additionalContext": context}})
    return ""


def by_message(rows):
    """The listed rows, those of one message of his together where the first of them stands: [[row, ...], ...]."""
    groups = {}
    for row in rows:
        ident = row['id']
        key = ident.rpartition('-')[0] if row.get('part') else ident
        groups.setdefault(key, []).append(row)
    return list(groups.values())


def said_at(group):
    """When he typed the message these rows belong to; None for rows that are no message of his."""
    return next((r['source_message']['at'] for r in group if r.get('source_message')), None)


TWICE_S = 3  # one message typed into two chats stands in the store twice, this far apart at most
CARRIED = re.compile(r"\bCarried by PR (#\d+(?: #\d+)*)")  # the fixed words of a next step: no field of an ask holds its pull request
WAS_CARRIED = re.compile(r"\bWas carried by PR (#\d+(?: #\d+)*) \([^)]*\)")  # and once those ended (wake_carried)


def typed_times(rows):
    """When he typed the messages these rows come from: the one way to count them."""
    out = []
    for at in sorted((r.get('source_message') or {}).get('at') or r['ts'] for r in rows):
        if not out or at - out[-1] > TWICE_S:
            out.append(at)
    return out


def still_open(rows):
    """{"12": [row, ...]}: what he asked for and nobody finished, by each pull request that carries it."""
    out = {}
    for row in rows:
        if row['state'] in ('open', 'blocked') and row.get('source') == 'request' and not row.get('worker_request'):
            carried = ' '.join(CARRIED.findall(row.get('next') or '') + WAS_CARRIED.findall(row.get('next') or ''))
            for number in {*re.findall(r'\d+', carried), str(row.get('pr') or '')} - {''}:
                out.setdefault(number, []).append(row)
    return out


def hang_on(rows):
    """What the row of a merged pull request says about his asks, so that they are looked at together with production."""
    ids = dict.fromkeys(r['id'].rpartition('-')[0] if r.get('part') else r['id'] for r in rows)
    return f" | {len(typed_times(rows))} of his messages still hang on it: {', '.join(ids)}" if rows else ''


def wake_carried(root, rows, now):
    """An ask put off to a date while a pull request carried it wakes when the last of them ended: at once after a close, after a merge some hours
    later, when production was read. Its next step then says so in other words, so each wakes once and a new date stands. How many woke."""
    asks = {r['id']: (r, set(re.findall(r'\d+', m[1]))) for some in still_open(rows).values() for r in some if (m := CARRIED.search(r.get('next') or ''))}
    ends = pr_ends(root, set().union(*(prs for _, prs in asks.values()))) if asks else {}
    over = [(ident, row, any(ends[n][0] == 'MERGED' for n in prs)) for ident, (row, prs) in asks.items() if prs <= ends.keys()]
    with contextlib.suppress(OSError):  # the next pass writes what this one could not
        for ident, row, merged in over:
            step = re.sub(r' Waits for Simon: reply "merge [^.]*\.', '', CARRIED.sub(rf"Was carried by PR \1 ({'merged' if merged else 'closed without a merge'})", row['next']))
            store_add(root, dict(t='block', id=ident, ts=now, evidence=step, reason=step, by_step=True, due=now + 86400 * merged), blocking=False)
    return len(over)


def messages_line(groups):
    """[how many messages of his hold open work, and the oldest one] as one line, or [] with none."""
    said = typed_times(r for g in groups for r in g if r.get('source_message'))
    return [f"Messages of his with open work: {len(said)}, the oldest of {time.strftime('%d %b %H:%M', time.localtime(min(said)))}."] if said else []


def message_line(group):
    """The one line that stands for a message of his above its open parts."""
    at = said_at(group)
    return f"His message{time.strftime(' of %d %b %H:%M', time.localtime(at)) if at else ''}, {len(group)} open rows of it"


def render(rows, old):
    groups = [("overdue", "OVERDUE (this session's, act first)"), ("waiting", "Waiting on an event (this session)"),
              ("worker", "Workers"), ("blocked", "Blocked"), ("simon", "Needs Simon")]
    urgent = ('overdue', 'simon', 'blocked', 'worker', 'waiting')  # a message stands once, where its most urgent part does
    grouped = by_message(rows)
    placed = [(min((r["status"] for r in g), key=urgent.index), g) for g in grouped]

    def line(r, under):
        return (f"[{r['id']}] {r['item']} | owner: {r['owner'] or '-'} | next: {r['next']} | {r['age_min']} min"
                + (f" | {r['reason']}" if r.get("reason") else "") + (f" | his words: obligations.py words {r['id']}" if r.get("words") and not r.get("no_words") else "")
                + (f" | {r['status']}" if under and r['status'] != under else ""))
    out = messages_line(grouped)
    for key_, title in groups:
        # His messages first, the oldest first; everything else keeps its order.
        got = sorted((g for status_, g in placed if status_ == key_), key=lambda g: (said_at(g) is None, said_at(g) or 0))
        if got:
            out.append(f"{title}:")
            for g in got:
                if len(g) == 1:
                    out.append("  " + line(g[0], None))
                else:
                    out += [f"  {message_line(g)}:"] + ["    " + line(r, key_) for r in g]
    if old:
        out.append(f"({old} older ledger thread(s) untouched over {WINDOW_H} h: `obligations.py open --all`)")
    return "\n".join(out) or "no open obligations"


# ------------------------------------------------------------------ status: the default answer to a progress check
# Practice: Linear groups a list by priority, Urgent first and no-priority last (https://linear.app/docs/project-priority);
# GitHub Projects and Jira show a parent's progress as children done out of total
# (https://docs.github.com/en/enterprise-cloud@latest/issues/planning-and-tracking-with-projects/understanding-fields/about-parent-issue-and-sub-issue-progress-fields,
# https://confluence.atlassian.com/jiraportfolioserver028/tracking-progress-and-status-940115187.html).
STATUS_MAX = 12
BAR_CELLS = 8


def bar(done, total):
    """`▓▓▓▓░░░░ 50%` from stages done out of total; '-' when the item has no stages."""
    if not total:
        return "-"
    filled = round(BAR_CELLS * done / total)
    return "▓" * filled + "░" * (BAR_CELLS - filled) + f" {round(100 * done / total)}%"


def named_roots():
    """Every project whose ledger registered here. The config itself is not in it: a pass that writes names its own home, so a
    test with its own home never reaches the real one."""
    return {Path(p).parent.parent for p in REGISTRY.read_text().splitlines() if p} if REGISTRY.is_file() else set()


def store_roots():
    """The stores of this machine: every registered project and the config itself."""
    return sorted(r for r in named_roots() | {Path(os.environ.get('AGENT_HOME', Path.home()/'.agents'))} if (r / STORE).is_file())


def record_counts(root, days=1, now=None):
    """The goals of 0 for one store: open without an owner, without a deadline, past it (one that waits on Simon is on his
    own lists), dropped (dropped_parts), and closed in the window by a claim instead of a proof."""
    now = _now(now)
    items = store_state(root)[0]
    rows = [r for r in held_rows(root, now) if r['state'] in ('open', 'blocked')]
    shut = [r for r in ours(store_rows(root)) if r.get('t') == 'close' and r['ts'] >= now - days * 86400]
    groups = dropped_parts(root, now, 'groups')
    dropped = {r['id'] for r in groups['dropped']}  # counted once, not as late too
    return {'no owner': sum(not str(r.get('owner') or '').strip() for r in rows), 'no deadline': sum(not r.get('due') for r in rows),
            'past deadline': sum(bool(r.get('due')) and now > r['due'] and owner_kind(r.get('owner')) != 'simon' and r['id'] not in dropped for r in rows),
            'dropped': len(dropped), 'dated': len(groups['dated']), 'closed without proof': sum(bool(unproven(r.get('evidence'), items.get(r.get('id')))) for r in shut), 'records': len(rows) + len(shut)}


def fill_records(root, now=None, dry=False):
    """Once, at the landing of 25 Dec 2026: old open rows get the parts they lack. The deadlines start at the landing and spread
    over a week, the newest first, so they do not all fall due together. A label nobody defined is left and counted."""
    now, out, n = _now(now), {'open': 0, 'owner': 0, 'deadline': 0, 'proof': 0, 'left': 0}, 0
    rows = [r for r in ours(store_state(root)[0].values()) if r['state'] in ('open', 'blocked')]
    for row in sorted(rows, key=lambda r: -r['ts']):
        out['open'] += 1
        kind = row.get('source') or 'handoff'
        kind = kind if kind in DUE_H else 'promise' if str(row['id']).startswith('p') else ''  # `add --source` took any label
        lacks = [k for k in ('owner', 'due', 'proof') if not str(row.get(k) or '').strip()]
        if not kind or not lacks:
            out['left'] += bool(lacks)
            continue
        full = shaped({**row, 'source': kind, 'ts': now, 'next_check_at': now},
                      CONFIG_CONTACT if config_repo(root) or row.get('scope') == 'config' else 'orchestrator')
        if 'due' in lacks:
            full['due'] += 0 if kind == 'product' else n % 7 * 86400
            n += 1
        for k in lacks:
            out['deadline' if k == 'due' else k] += 1
        if not dry:
            store_add(root, dict(t='shape', ts=now, id=row['id'], parts={k: full[k] for k in lacks}))
    return out


def _sibling(name, filename):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _allocator():
    """bin/machine_allocator.py owns the priority model (PRIORITIES, classify_priority); read it, never copy it."""
    global _ALLOC
    if _ALLOC is None:
        _ALLOC = _sibling("_machine_allocator", "machine_allocator.py")
    return _ALLOC


_ALLOC = None


def _priority(explicit, label):
    if explicit in _allocator().PRIORITIES:
        return explicit
    return _allocator().classify_priority(label)[0]


def _repo_url(root):
    import subprocess
    try:
        url = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"], capture_output=True,
                             text=True, timeout=3).stdout
    except Exception:
        return ""
    m = re.search(r"github\.com[:/]([^/]+)/([^/\s]+?)(?:\.git)?\s*$", url)
    return f"https://github.com/{m.group(1)}/{m.group(2)}" if m else ""


def plan_rows(plan_state, terminals=None):
    """One row per plan section not done: priority from the section (else its title's words), bar from criteria."""
    out = []
    for s in plan_state.get("sections", []):
        if s.get("status") == "done" or s.get("id") == "after-run-analysis":
            continue
        crit = s.get("criteria") or []
        link = next((x["path"] for x in s.get("links") or [] if str(x.get("path", "")).startswith("http")),
                    s.get("previewUrl") or "")
        owner, state = s.get("owner", ""), s.get("next") or s.get("status", "")
        if owner and owner_kind(owner) == "worker" and owner_alive(owner, terminals) is False:
            state = f"owner gone, re-dispatch: {state}"
        m = re.search(r"/pull/(\d+)", link)
        out.append({"id": s["id"], "source": "plan", "priority": _priority(s.get("priority"), s.get("title", "")),
                    "item": s.get("title", s["id"]), "link": link, "pr": m.group(1) if m else "",
                    "done": sum(1 for c in crit if c.get("passed")), "total": len(crit), "state": state,
                    "owner": owner or "-", "simon": s.get("status") == "review" or owner_kind(owner) == "simon",
                    "age_min": 0})
    return out


def status_rows(plan_state, obligations, terminals=None, repo=""):
    """Plan sections plus open obligations, deduplicated by #PR, sorted by priority then oldest first."""
    rows = plan_rows(plan_state or {}, terminals)
    prs = {r["pr"]: r for r in rows if r["pr"]}
    for o in obligations:
        twin = prs.get(o.get("pr") or "")
        if twin:  # the plan row already carries this PR; keep its bar, take the fresher next step and Simon flag
            twin["state"] = o.get("next") or twin["state"]
            twin["simon"] = twin["simon"] or o["status"] == "simon"
            twin["age_min"] = max(twin["age_min"], o.get("age_min", 0))
            continue
        pr = o.get("pr") or ""
        rows.append({"id": o["id"], "source": o["source"], "item": o["item"], "pr": pr,
                     "priority": _priority(o.get("priority"), o["item"] + (" blocks merge" if o["source"] == "decision" else "")),
                     "link": f"{repo}/pull/{pr}" if pr and repo else "", "done": 0, "total": 0,
                     "state": (o["status"].upper() + ": " if o["status"] in ("overdue", "blocked") else "") + (o.get("next") or ""),
                     "owner": o.get("owner") or "-", "simon": o["status"] == "simon", "age_min": o.get("age_min", 0),
                     **{k: o[k] for k in ("part", "source_message") if k in o}})
    rank = {p: i for i, p in enumerate(_allocator().PRIORITIES)}
    return sorted(rows, key=lambda r: (rank.get(r["priority"], 2), -r["age_min"]))


def _cell(text, limit=70):
    text = " ".join(str(text).split()).replace("|", "/")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def human_status_step(row):
    """Keep holds and choices intact; turn only a direct merge step into reply words."""
    step=row.get('state','')
    if re.search(r'\bobligations\.py\s+open\b',step):
        return "Agent renders the pending list."
    shell=re.search(r'\bgh\s+pr\s+merge\b',step)
    shell_only=re.fullmatch(r'\s*(?:run\s+)?gh\s+pr\s+merge\s+#?\d+[.!]?\s*',step,re.I)
    direct=re.fullmatch(r'\s*(?:(?:reply|type|say)\s+)?`?merge\s+#?\d+`?[.!]?\s*',step,re.I)
    if row.get('simon') and row.get('pr') and (direct or shell_only):
        return f"Reply merge {row['pr']}."
    if shell:
        if re.search(r'\b(?:for|while)\b.*\bdo\b',step[:shell.start()]):
            return f"Agent handles merge {row.get('pr') or 'workflow'} with the recorded prerequisites."
        end=shell.end()
        argument=re.match(r'\s+#?\d+\b',step[end:])
        if argument:
            end+=argument.end()
        return step[:shell.start()]+"agent handles the merge command"+step[end:]
    return step


def render_status(rows, limit=STATUS_MAX):
    if not rows:
        return "No pending tasks."
    groups = by_message(rows)  # the limit counts his messages, never cuts one in half
    out = messages_line(groups) + ([""] if messages_line(groups) else [])
    out += ["| Priority | Task | Progress | State / next step | Owner | Needs Simon? |", "|---|---|---|---|---|---|"]
    for group in groups[:limit]:
        if len(group) > 1:
            out.append(f"| {group[0]['priority']} | {message_line(group)} |  |  |  | {'yes' if any(r['simon'] for r in group) else 'no'} |")
        for r in group:
            task = f"[{_cell(r['item'], 50)}]({r['link']})" if r["link"] else _cell(r["item"], 50)
            out.append(f"| {r['priority'] if len(group) == 1 else ''} | {'↳ ' if len(group) > 1 else ''}{task} | {bar(r['done'], r['total'])} | "
                       f"{_cell(human_status_step(r))} | {_cell(r['owner'], 24)} | {'yes' if r['simon'] else 'no'} |")
    if len(groups) > limit:
        out.append(f"\n+{len(groups) - limit} more pending tasks.")
    return "\n".join(out)


def audit_down(root):
    """'' or the one line that says the check of his asks fails here (bin/auditor.py down_line)."""
    import auditor
    return auditor.down_line(root)


def _supervisor_line():
    """The supervisor's day line (bin/supervisor.py summary) under the status table; one that fails says so."""
    try:
        return _sibling("_supervisor", "supervisor.py").summary()
    except Exception as error:  # noqa: BLE001 - the status table never fails on the supervisor
        return f"Supervisor (24 h): not readable ({type(error).__name__})."


def status(root, plan=None, session="", limit=STATUS_MAX):
    wd = _sibling("_workflow_dashboard", "workflow-dashboard.py")
    state = {}
    try:
        state = wd.read_plan(plan or wd.discover_plan(root))[2]
    except (ValueError, OSError, KeyError, TypeError):
        pass
    obl, _ = collect(root, _ledger_text(root), session, everywhere=True)
    owners = [s.get("owner", "") for s in state.get("sections", [])]
    terms = live_terminals() if any(owner_kind(o) == "worker" for o in owners) else None
    return status_rows(state, obl, terms, _repo_url(root))


# ------------------------------------------------------------------ ledger of ledgers: one row per typed ask (2026-12-08)
# Practice: a single intake where every request becomes a ticket with an SLA timer that starts on create, pauses while
# waiting on the requester and stops on resolution (Jira Service Management "Setting up SLAs",
# https://confluence.atlassian.com/servicemanagementserver102/setting-up-slas-1473873888.html); capture everything
# into one collection tool (GTD, https://gettingthingsdone.com/what-is-gtd/); a durable history replayed so work runs
# "to completion" (Temporal, https://docs.temporal.io/temporal); a feature list agents may only flip from failing to
# passing, never remove (Anthropic, https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents).
ASK_SLA_H = DEFAULT_WITHIN_H  # an ask open this long with no stated blocker breaches; blocked pauses it (JSM pause)
ASK_WINDOW_D = 14             # KPIS.md window
CLOSING = ("done", "dropped", "superseded")
VERDICT_RE = re.compile(r"->\s*(open|blocked|done|dropped|superseded)\s*:", re.I)
NOTE_HEAD = re.compile(r"^## (\d{4}-\S+) · ")
ASK_HEAD = re.compile(r"^## (\d{4}-\S+) · ask · session (\S+)")
NOT_SIMON = re.compile(r"<(hc|task-notification|system-reminder|system_instruction|agent-message|cross-session-message|"
                       r"command-name|command-message|command-args|local-command-std(?:out|err)|bash-input|"
                       r"bash-std(?:out|err)|pasted_content)\b[^>]*>[\s\S]*?</\1\b[^>]*>", re.I)
PEER_OPENER = re.compile(r"\A\W*(another claude session|(from|relayed from|forwarded from|message from)\s+(the\s+)?"
                         r"[A-Za-z0-9._-]+\s+session\b|\[?(peer|agent) message\b|stop hook feedback|"
                         r"\[(request interrupted|image(?!\s*#?\d+\]))|\[from [\w.:/ -]+\]|this session is being continued|caveat: the messages below|"
                         r"<artifact-content-authored-by-others|post-merge suite (passed|failed|on \w{7,}))", re.I)
ACK = re.compile(r"\A\W*(ok(ay)?|yes|yep|yeah|y|k|thanks?( you)?|ty|cool|great|nice|sure|good|perfect|done|go|"
                 r"continue|proceed|test|just fyi|fyi|which is fine|got it)\W*\Z", re.I)
LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.+)$", re.M)
WORD = re.compile(r"[a-z0-9#]{3,}")
STOP = set("the and for that this with you your are was but not have has had its from they them then what when "
           "will can all any just also into out our get got let lets make need want should would could does did "
           "there their here about which been being than only some more very".split())


def own_words(text):
    """The part of a prompt Simon typed: harness blocks, relays and pasted blocks removed; '' when nothing is his."""
    from typed_messages import AGENT_NAME_RE, CUT_RELAY_RE, WORKER_REPORT_RE
    s = re.sub(r"(?m)^\s*>[^\n]*$", "", CUT_RELAY_RE.sub("", NOT_SIMON.sub("", text or ""))).strip()
    if not s or s.startswith("SESSION WAKE [") or PEER_OPENER.search(s) or AGENT_NAME_RE.match(s) or WORKER_REPORT_RE.match(s) or ACK.match(s):
        return ""
    import agent_sends  # an agent's send that lost its label is never his ask
    return "" if agent_sends.noted(s) else s


def his_typing(text):
    """Whether these are his words, a bare "go" or "continue" too: a list of words says who wrote it, never that it asks for nothing."""
    return bool(own_words(text) or ACK.match((text or "").strip()))


DICTATED = "[dictated or pasted] "  # opens the row of an ask that arrived whole inside a paste block
ONE_PASTE = re.compile(r"\s*<pasted_content\b[^>]*>((?:(?!</?pasted_content\b)[\s\S])*)</pasted_content\b[^>]*>\s*(?:\[Image #\d+\]\s*)*", re.I)


def dictated(text):
    """The words of a message that is one paste and nothing else, marked; '' for an agent's report, a copied chat or a mix.
    WHY (24 Dec 2026): his dictation tool pastes, so every dictated order was in no list of open asks. The mark says what it is:
    an ask to follow up, never his typed word. It starts no worker, and no merge, hold or approval reads it."""
    if text.startswith(DICTATED):
        return text
    whole = ONE_PASTE.fullmatch(re.sub(r"\A(?:\s*\[Image #\d+\])+", "", text or ""))
    if not whole or CHAT_TURN.search(whole[1]) or only_sign_in_code(whole[1]) or not own_words(whole[1]) or _sibling("intent_intake", "intent_intake.py").peer_transport_only(text):
        return ""
    return DICTATED + " ".join(without_sign_in_codes(whole[1]).split())[:1200]


LATE_S = 600  # a prompt is written down within seconds; one this much later comes from a recovered line


def late_asks(ledger_text):
    """{(epoch, session)} of asks written down long after they were typed: something newer already stood above them.
    WHY (23 Dec 2026): 1,200 recovered messages came in at once, most of them long done or answered. They wait for a
    verdict; none may start a worker by itself."""
    out, newest = set(), 0
    for line in ledger_text.splitlines():
        head = NOTE_HEAD.match(line)
        at = _stamp(head.group(1)) if head else None
        if not at:
            continue
        ask = ASK_HEAD.match(line)
        if ask and at < newest - LATE_S:
            out.add((at, ask.group(2)))
        newest = max(newest, at)
    return out


LIST_MAX = 1200  # a longer prompt with a list is a pasted document (a handoff, a report), one row


def split_asks(text):
    """One row per ask: each list item of a bundled prompt, else the prompt. A sign-in code is no ask, and none shows in one."""
    text = without_sign_in_codes(text)
    if only_sign_in_code(text):
        return []
    items = [m.group(1).strip() for m in LIST_ITEM.finditer(text)] if len(text) <= LIST_MAX else []
    return [a for a in (items if len(items) >= 2 else [text]) if a != SIGN_IN]


def ledger_asks(ledger_text, session="", follow_up=False):
    """[(epoch, session, ask)] from the intent ledger's recorded `ask` sections. follow_up: for the lists of what is still open,
    dictated messages too, each marked (dictated())."""
    out, cur, buf, fence = [], None, [], False
    for line in ledger_text.splitlines() + ["## end"]:
        if line.startswith("## "):
            if cur and buf:
                said = "\n".join(buf)
                for a in split_asks(own_words(said)) if own_words(said) or not follow_up else [dictated(said)]:
                    out.append((cur[0], cur[1], a)) if a else None
            m = ASK_HEAD.match(line)
            cur = (_stamp(m.group(1)), m.group(2)) if m and (not session or m.group(2) == session) else None
            buf, fence = [], False
            continue
        if cur is not None:
            if FENCE.match(line):
                fence = not fence
                continue
            if fence:
                buf.append(line)
    return [r for r in out if r[2]]


def transcript_asks(path):
    """[(epoch, session, ask)] Simon typed into one transcript: prompts and the messages queued mid-turn."""
    out = []
    try:
        handle = open(path, encoding="utf-8")
    except OSError:
        return out
    with handle:
        for line in handle:
            if '"user"' not in line and "queued_command" not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            text = ""
            if e.get("type") == "user" and not e.get("isMeta") and not e.get("isSidechain"):
                c = (e.get("message") or {}).get("content")
                text = _transcript_index().content_text(c)
            elif e.get("type") == "attachment" and (e.get("attachment") or {}).get("type") == "queued_command":
                text = _transcript_index().content_text(e["attachment"].get("prompt") or "")
            for a in split_asks(own_words(text)):
                if a:
                    out.append((_local(e.get("timestamp", "")) or 0, e.get("sessionId", ""), a))
    return out


def _tokens(text):
    return {w for w in WORD.findall(text.lower()) if w not in STOP}


def ask_id(ts, ask):
    import hashlib
    return "ask-" + hashlib.sha256((str(ts) + " ".join(ask.split())[:200]).encode()).hexdigest()[:12]


def numbered_asks(asks, counts=None):
    """The ledger timestamps to seconds; preserve each occurrence even for identical input."""
    counts = {} if counts is None else counts
    for t, sid, ask in asks:
        base = ask_id(t, ask)
        key = (sid, base)
        count = counts[key] = counts.get(key, 0) + 1
        yield t, sid, ask, base if count == 1 else f"{base}-{count}"


def question_only(text):
    """A final reply addresses an information request. A request to act keeps its work verdict."""
    plain = re.sub(r"^(?:(?:ok(?:ay)?|so|hey|please)[, ]+|https?://\S+\s+|\[image #\d+\]\s*)+", "", text.strip(), flags=re.I)
    if re.search(r"(?:[.!?;]\s+|\n|\b(?:and|then|also)\s+)(?:please\s+)?(?:merge|fix|build|deploy|"
                 r"implement|update|create|send|push|close|open|delete|remove|run|ship|check)\b", plain, re.I):
        return False
    return bool(re.match(r"(?:what|which|where|why|who|when|how|is|are|was|were|has|have|does|did|"
                         r"do (?:I|we)|(?:can|could|would) you (?:explain|tell|show|summarize)|"
                         r"tell me|show me|give me|explain|describe|list|summarize|(?:more|another) examples?(?: of| from)?|for context)\b", plain, re.I)
                or re.search(r"\bright(?:\?|\s+because\b|$)", plain, re.I))


def pending_reply_asks(ledger, sid):
    """Only complete, current-session ask sections since reconciliation; a new plan or pivot stays pending."""
    rows, section, fence, body, eligible = [], None, '', [], True
    counts, captured = {}, False
    for line in ledger.splitlines():
        if fence:
            if line.strip() == fence:
                if section:
                    words = own_words("\n".join(body))
                    captured = True
                    rows.extend(numbered_asks(((section[0], section[1], q) for q in split_asks(words) if q), counts))
                fence, body = '', []
            else:
                body.append(line)
            continue
        marker = re.fullmatch(r'\s*(`{3,}|~{3,})\s*', line)
        if marker:
            fence = marker[1]
            continue
        head = HEADING.match(line)
        if not head:
            continue
        section = None
        if head[2] == 'reconcile':
            rows, eligible, captured = [], True, False
        elif head[2] in ('plan', 'pivot'):
            eligible = False
        elif head[2] == 'ask':
            ask = ASK_HEAD.match(line)
            if ask and ask[2] == sid:
                section = (_stamp(ask[1]), sid)
            else:
                eligible = False
    return rows, captured and eligible and not fence


def transcript_answers(path, sid, asks, since, prior, *, max_bytes=None):
    """Read backward from the latest native final to its matching typed and queued inputs."""
    import hashlib
    index = _transcript_index()
    remaining, replies, final = {}, {}, None
    for ask in asks:
        remaining.setdefault(ask[2], []).append(ask)
    openers = None
    inputs, wanted = [], {q for _, _, q, _ in asks}
    for raw in index.reverse_lines(path, max_bytes=max_bytes):
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get('sessionId') != sid or e.get('isSidechain') or e.get('isMeta'):
            continue
        ts = _local(e.get('timestamp', ''))
        if not ts:
            continue
        if ts < since - 5:
            break
        msg, attachment = e.get('message') or {}, e.get('attachment') or {}
        if e.get('type') == 'assistant':
            if msg.get('stop_reason') == 'end_turn' and e.get('uuid'):
                parts = msg.get('content') or []
                text = index.content_text(parts)
                if text.strip() and not any(isinstance(x, dict) and x.get('type') == 'tool_use' for x in parts):
                    final = (ts, e['uuid'], hashlib.sha256(text.encode()).hexdigest())
            continue
        queued = e.get('type') == 'attachment' and attachment.get('type') == 'queued_command'
        if e.get('type') != 'user' and not queued:
            continue
        content = index.content_text(attachment.get('prompt') if queued else msg.get('content'))
        if not content:
            continue  # tool results do not start a user turn
        origin = attachment.get('origin', e.get('origin')) or {}
        human = (not attachment.get('isMeta') and not attachment.get('isSidechain') and
                 isinstance(origin, dict) and origin.get('kind') in (None, 'human') and
                 e.get('turnOrigin') in (None, 'human') and
                 e.get('promptSource') in (None, 'typed', 'queued', 'queued_command'))
        comment = None
        if human and '<pasted_content' in content:
            if openers is None:
                openers = list(chat_openers(path, max_bytes or 4 * 1024 * 1024))
            comment = chat_comment(content, path, before=ts, openers=openers)
        words = own_words(comment if comment is not None else content) if human else ''
        for part in split_asks(words):
            if part in wanted and e.get('uuid'):
                inputs.append((ts, part, e['uuid'], final))
        if not queued or not words:
            final = None  # A different user/peer turn cannot borrow this final.
    # Pair in source order, including unanswered occurrences. A repeated question must not
    # reuse a prior final while its own transcript record is still being flushed.
    for ts, part, input_uuid, reply in reversed(inputs):
        occurrences = remaining.get(part, [])
        candidates = [(abs(ts-t), i) for i, (t, _, _, ident) in enumerate(occurrences)
                      if abs(ts-t) <= 5 and (input_uuid not in prior or ident in prior[input_uuid])]
        if candidates:
            _, pos = min(candidates)
            t, _, _, ident = occurrences.pop(pos)
            if reply and reply[0] >= t:
                replies[ident] = dict(transcript=str(path), input=input_uuid, native_ask=ask_id(ts, part),
                                     reply=reply[1], sha256=reply[2])
    return replies


def reconcile_replies(root, ledger, payload):
    """Store exact reply receipts for intake, dashboard, ask and status projections."""
    sid, path = payload.get('session_id'), payload.get('transcript_path')
    if not sid or not path:
        return False
    pending, eligible = pending_reply_asks(ledger, sid)
    if not pending:
        return eligible
    asks = [x for x in pending if x[0] is not None]
    if not asks:
        return False
    _, overrides = store_state(root)
    prefix = 'answer:' + sid + ':'
    questions = {ident: q for _, _, q, ident in asks}
    missing = [x for x in asks if prefix + x[3] not in overrides]
    if missing:
        prior = {}
        for key, row in overrides.items():
            if key.startswith(prefix):
                prior.setdefault(row['evidence']['input'], set()).add(row['id'])
        limit = 256 * 1024 if payload.get('hook_event_name') in ('UserPromptSubmit', 'SessionStart') else None
        evidence = transcript_answers(path, sid, asks, min(x[0] for x in missing), prior, max_bytes=limit)
        if evidence:
            # Decisions and scheduled tasks already represent real work; a reply must not clone it.
            actions = [questions[i] for i in evidence if not question_only(questions[i])]
            decisions = _decisions(root, sid) if actions else []
            tasks = [t for t, _, _ in (_scheduled(root) if actions else []) if t.get('status') == 'pending' and sid == t.get('session')]
            repo_url = _repo_url(root) if any('/pull/' in q for q in actions) else ''
            decision_work = [dict(id='o-' + d['id'], item=d['quote'], pr=d['pr']) for d in decisions]
            scheduled_work = [dict(id='task-' + str(t['id']), item=t.get('prompt', '')) for t in tasks]
            typed_at = {ident: t for t, _, _, ident in asks}
            with store_lock(root, blocking=False):
                items, overrides = store_state(root)
                ledger_work = ledger_items(ledger, session=sid, include_old=True)[0]
                work = [r for r in items.values() if r.get('session') == sid and r['state'] in ('open','blocked')]
                work += ledger_work + decision_work + scheduled_work
                new = []
                for ident, proof in evidence.items():
                    if prefix + ident in overrides:
                        continue
                    ask = questions[ident]
                    named_ask = (re.sub(re.escape(repo_url) + r'/pull/(\d+)\b', r'#\1', ask, flags=re.I)
                                 if repo_url else ask)
                    if not question_only(ask) and not listed_when_typed(items, sid, typed_at[ident], ask) and not any(
                            row.get('item') == ask or _named(row, named_ask) for row in work):
                        # A conversational answer is never a completion receipt for an untracked action.
                        action_id = 'work-' + ident
                        if action_id not in items:
                            pr = PR_RE.search(ask)
                            action = dict(t='open', ts=_now(), id=action_id, source='request', session=sid,
                                          owner='orchestrator', item=ask, next=TYPED_NEXT,
                                          pr=pr[1] if pr else '')
                            new.append(json.dumps(shaped(action)))
                    row = record_sync.ending(root, dict(t='answer', ts=_now(), id=ident, session=sid, evidence=proof))
                    new.append(json.dumps(row))
                    overrides[prefix + ident] = row
                record_sync.save(root, 'obligations', new)
    return eligible and all(prefix + x[3] in overrides for x in pending)


# ------------------------------------------------------------------ his message, part by part, when he types it (2026-12-25)
# The record starts when the request comes in, as above. Looking back days later was wrong on 28 of 40 marks (bin/ask_audit.py).
DROPPED_S = 86400
PASTE_MARK = re.compile(r"</?pasted_content\b[^>]*>", re.I)
PARAGRAPH = re.compile(r"\n\s*\n|\n(?=\s*(?:[-*|]|\d+[.)])\s)")


def _apart(command, data, whose=None):
    """Start one program of this folder apart from the caller, `data` on its stdin. `whose`: the folder, terminal and login of the chat the
    message was typed in, in place of the caller's."""
    import tempfile
    env = {k: v for k, v in os.environ.items() if k != 'AGENT_PROMPT_FILE' and (whose is None or k not in (*whose, 'AGENT_DELEGATED_WORKER', 'CLAUDE_CODE_ENTRYPOINT'))}
    with tempfile.TemporaryFile() as given:  # never a pipe: a long message would wait for its reader
        given.write(json.dumps(data).encode())
        given.seek(0)
        subprocess.Popen(host_platform.apart(['nice', '-n', '10', sys.executable, str(Path(__file__).resolve().parent / command[0]), *command[1:]]), stdin=given,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=dict(env, **{k: v for k, v in (whose or {}).items() if v}))


def a_chat(path):
    """Whether what happens in this chat is started for real: only by the installed config, never for a chat in a temporary folder, a test's."""
    import tempfile
    return config_repo(Path(__file__).resolve().parent.parent) and not (path and Path(path).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))


def list_in_background(payload, kept='', whose=None, at=None):
    """Start the listing of a message he typed (bin/ask_audit.py typed) and its raw fact (bin/overview_live.py), and return at once. They get his
    text from here: the file of a new chat is not there yet. Only for a_chat(): a test starts no model. `kept`: the file
    hooks/prompt-intake.sh wrote, held until the row stands, so nothing that dies on the way loses the message, and the time in its name makes
    a second start write the same row. `whose`: see _apart. `at`: when he typed it, for a message no hook saved."""
    try:
        prompt = payload.get('prompt') or ''
        kept = str(kept or os.environ.get('AGENT_PROMPT_FILE') or '')
        if not (payload.get('session_id') and a_chat(str(payload.get('transcript_path') or '')) and his_typing(PASTE_MARK.sub(' ', prompt))):
            for reader in ('ask', 'fact') if kept else ():
                took(kept, reader)  # none of his asks: they have nothing to take from it
            return False
        given = dict({k: payload.get(k) for k in ('session_id', 'transcript_path', 'cwd', 'prompt')}, at=float(Path(kept).name.split('-')[0]) if kept else at or _now(), kept=kept)
        for reader, command in (('ask', ['ask_audit.py', 'typed']), ('fact', ['overview_live.py', 'said'])):
            if not (kept and Path(kept).with_suffix('.' + reader).exists()):
                _apart(command, given, whose)
        return True
    except Exception:  # noqa: BLE001 - his prompt goes on; the next prompt, or the next read of his chats, brings the message
        return False


SAVED_READERS = ('ask', 'ledger', 'fact')  # who has to have a message before its saved file goes: the ask list, the order ledger, the overview
SAVED_LATE_S = 300  # Simon, 30 Dec 2026: "you should not be missing anything"; one recorded later than this is told


def took(kept, reader):
    """One reader has the message saved in `kept` (hooks/prompt-intake.sh). The file goes only when all have it; one that took over five
    minutes stays as `.late` until bin/ask_audit.py watch has told it. The fact may take longer: it waits for the chat's own row."""
    kept = Path(kept)
    if not kept.is_file():
        return
    kept.with_suffix('.' + reader).touch(mode=0o600)
    if not all(kept.with_suffix('.' + r).exists() for r in SAVED_READERS):
        return
    typed_at = kept.name.split('-')[0]
    with contextlib.suppress(FileNotFoundError):  # another reader finished in the same moment
        if reader != 'fact' and typed_at.isdigit() and _now() - int(typed_at) > SAVED_LATE_S:
            kept.replace(kept.with_suffix('.late'))
        else:
            kept.unlink()
    for r in SAVED_READERS:
        kept.with_suffix('.' + r).unlink(missing_ok=True)


def left_prompts(folder=None, now=None):
    """Give each message whose hook, or whose reader, was ended before it was done to the reader that lacks it. Returns how many messages."""
    folder, now, count = Path(folder or Path(__file__).resolve().parent.parent / 'state' / 'prompts'), _now(now), 0
    from prompt_hook import saved_file
    for path in folder.glob('new-*.json'):  # its program never started
        with contextlib.suppress(FileNotFoundError):
            if now - path.stat().st_mtime >= 60:
                saved_file(path)
    for path in sorted(folder.glob('*.json')):
        try:
            idle = now - path.stat().st_mtime
            if idle < 60 or idle < 86400 and now - float(path.name.split('-')[0]) > 2 * 86400:
                continue  # a reader is at work; a file nobody could take in two days is tried once a day, and never deleted
            folder_of, terminal, login, payload = path.read_text(encoding='utf-8', errors='replace').split('\n', 3)
            payload, whose = json.loads(payload), dict(CLAUDE_PROJECT_DIR=folder_of, HC_TERMINAL_ID=terminal, CLAUDE_CONFIG_DIR=login)
            os.utime(path, (now, now))  # only a file that reads: an empty or half-written one keeps its age, so the watch tells it
            started = False
            if not all(path.with_suffix(end).exists() for end in ('.ask', '.fact')):
                started = list_in_background(payload, path, whose)
            if not path.with_suffix('.ledger').exists() and config_repo(Path(__file__).resolve().parent.parent):
                _apart(['decision_ledger.py', 'left'], dict(payload, kept=str(path)), whose)
                started = True
            count += started
        except (OSError, ValueError):
            continue
    return count


def message_key(sid, text):
    return hashlib.sha256((sid + '\0' + ' '.join(text.split())).encode()).hexdigest()


def listed_messages(root):
    """{message key: [when typed]} of every message of his that has a row."""
    out = {}
    for r in store_rows(root):
        if r.get('t') == 'open' and r.get('part') == 0:
            out.setdefault(r['source_message']['key'], []).append(r['source_message']['at'])
    return out


def listed_when_typed(items, sid, at, ask):
    ask = ' '.join(ask.split())
    return any(r.get('part') == 0 and r.get('session') == sid and abs(r['source_message']['at'] - at) <= LATE_S
               and ask in ' '.join(r['item'].split()) for r in items.values())


def write_message(root, sid, at, text, owner='', transcript='', pasted=False):
    """One row for his whole message, before anybody knows its parts: when they cannot be listed, this row stays. It is a small file beside the
    store first, so a store that is busy, or a process that dies, loses nothing: the next prompt or pass takes it in."""
    from config_events import scrub
    key = message_key(sid, text)
    ident = 'work-ask-' + hashlib.sha256(f'{key} {at}'.encode()).hexdigest()[:12]
    row = shaped(dict(t='open', ts=at, id=ident, source='request', session=sid, owner=owner, item=scrub(text, limit=len(text)), next=TYPED_NEXT, pr='', part=0, **({'pasted': True} if pasted else {}),
                         source_message=dict(session=sid, at=at, key=key, transcript=transcript, written=_now()),
                         next_check_at=at + DROPPED_S, due=at + DROPPED_S, proof=PROOF))
    set_down(root, row)
    return ident


def set_down(root, row, attempts=None):
    """One open row, in a small file beside the store first and then in the store. A store that stays busy takes it in on the next pass."""
    path = (Path(root) / STORE).parent / f"{WAITING}{row['id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    half = path.with_suffix('.half')
    half.write_text(json.dumps(row), encoding='utf-8')
    os.replace(half, path)
    take_in(root, attempts)


WAITING = 'obligations.waiting-'


def take_in(root, attempts=None):
    """Move the messages that wait beside the store into it, each once. Returns how many; a busy store leaves them for the next time."""
    if any((Path(root) / STORE).parent.glob(WAITING + '*.json')):
        with contextlib.suppress(StoreContention), store_lock(root, blocking=False, attempts=attempts):
            return take_in_locked(root)
    return 0


def take_in_locked(root):
    waiting, count = sorted((Path(root) / STORE).parent.glob(WAITING + '*.json')), 0
    have = {r.get('id') for r in store_rows(root) if r.get('t') == 'open'} if waiting else ()
    for path in waiting:
        try:
            row = json.loads(path.read_text(encoding='utf-8'))
        except ValueError:
            continue  # never delete what cannot be read
        if row['id'] not in have:
            append_locked(root, row)
            count += 1
        path.unlink()
    return count


NO_ANSWER, NEVER_ASKED, READ_AGAIN = 'the model gave no answer', 'the model was never asked', 3
READER_GONE_S = 1800  # ten minutes for the model (bin/auditor.py), ten for the store: then its first reader has ended without a word
SORTED_BY_HAND = 1798686000  # 31 Dec 2026 10:00 in Bangkok: what stood unread then is sorted by hand, each against what came after it


def unread(row):
    """Why nobody read this whole message for its asks, '' when the model answered for it. Such a message is no "not listed by the model"."""
    return '' if row.get('part') != 0 or row.get('listed') else row.get('unread') or NEVER_ASKED


def date_over(row, now):
    """Whether nothing holds this row back: open, or blocked and past its --until, else past the four hours of a block."""
    return row.get('state') == 'open' or row.get('state') == 'blocked' and now > (row.get('quiet_until') or row['since'] + DEFAULT_WITHIN_H * 3600)


def to_read_again(root, now=None):
    """The messages to put to the model again: a day after the last try, at most three times, and one whose first reader ended without a word
    at once: 60 stood unread until 31 Dec 2026, and 16 of the 21 read a day later held asks. One that is too long never gets shorter, and
    one that is blocked comes back when its date is over."""
    now = _now(now)
    return [r for r in ours(store_state(root)[0].values()) if date_over(r, now) and unread(r) and r['source_message']['at'] >= SORTED_BY_HAND
            and not str(r.get('unread')).startswith('longer') and r.get('again', 0) < READ_AGAIN
            and now - max(r.get('tried_at', 0), r['source_message']['at']) >= (DROPPED_S if r.get('unread') else READER_GONE_S)]


def read_again(root, now=None, model=None):
    """Ask the smallest model once more for the parts of each such message. Returns how many it answered for."""
    import ask_audit
    import quota_resume
    if quota_resume.soft_stop('claude'):
        return 0
    count = 0
    for row in to_read_again(root, now):
        parts, stays, nothing = ask_audit.list_parts(row['item'], model or ask_audit.auditor.model, row['source_message']['at'], '' if row.get('pasted') else None)
        write_parts(root, row['id'], parts, stays, nothing, again=row.get('again', 0) + 1, now=now)
        count += bool(parts) or nothing
    return count


def read_again_in_background(root, now=None):
    """Start read_again() when a message is due for it; nobody waits for the model. Only the installed config does it, never for a temporary
    folder: a test starts no model."""
    import tempfile
    if not config_repo(Path(__file__).resolve().parent.parent) or Path(root).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()) or not to_read_again(root, now):
        return False
    subprocess.Popen(host_platform.apart(['nice', '-n', '10', sys.executable, str(Path(__file__).resolve()), 'reread', '--root', str(root)]), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True


def by_a_program(source):
    """True when the chat's own file says that a program sent this message: a timer the agent set, or the note after a limit (28 Dec 2026: such
    a note stood as three asks of his). The hook saves a message before the file names its sender, so this is asked when its parts are written.
    The same words from him within that time, typed, queued or pasted, make it his."""
    from ask_audit import text_of
    if not source.get('transcript') or not Path(source['transcript']).is_file():
        return False
    found = False
    for raw in native_tail(source['transcript']):
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        at = _local(row.get('timestamp') or '') if isinstance(row, dict) else None
        if at is None or at > source['at'] + LATE_S:
            continue
        if at < source['at'] - LATE_S:
            break
        sent = row if row.get('type') == 'user' else row.get('attachment') if row.get('type') == 'attachment' else None
        if not isinstance(sent, dict) or sent is not row and sent.get('type') != 'queued_command':
            continue
        message = row.get('message')
        words = text_of(message.get('content') if isinstance(message, dict) else sent.get('prompt'))
        if not words or message_key(source['session'], words) != source['key']:
            continue
        origin = sent.get('origin') or row.get('origin')
        kind = origin.get('kind') if isinstance(origin, dict) else origin
        if kind == 'human' or not (kind or sent.get('isMeta') or row.get('isMeta') or row.get('promptSource') == 'system'):
            return False
        found = True
    return found


def write_parts(root, ident, parts, stays=False, read=False, again=0, now=None):
    """The parts of a message take the place of its one row, in one step, or stand beside it (`stays`). `pr` stands only on a bare merge
    order: anywhere else the merge of the pull request he names is not what he asked for. No parts: the message is unread, unless the
    model answered that it asks for nothing (`read`)."""
    from ask_audit import BATCH_CHARS, MOVES_ALONE
    from config_events import scrub
    with store_lock(root, blocking=False, attempts=1200):  # ten minutes: nobody waits for it, and what it can't write here nobody has read
        take_in_locked(root)  # its row can still wait beside a store that was busy: 33 of 59 answers found no row and were lost, until 31 Dec 2026
        whole, stays = store_state(root)[0].get(ident) or {}, stays or not parts
        if not date_over(whole, _now(now)) or whole.get('listed'):
            return 0
        if by_a_program(whole['source_message']):
            append_locked(root, dict(t='close', id=ident, ts=_now(now), evidence='withdrawn: a program sent it, not Simon',
                                     shows='the file of the chat marks this message as the prompt of a program'))
            return 0
        kept = {k: whole[k] for k in ('source', 'session', 'owner', 'next', 'source_message', 'next_check_at', 'due', 'proof')}
        if whole['state'] == 'blocked':  # what the whole message waited for is over, and is no next step of a part
            kept.update(owner=holder(whole, _now(now)), next=TYPED_NEXT)
        for n, p in enumerate(parts, 1):
            said = p.get('said') or p['quote']
            merge = p['type'] == 'do' and p['prs'] and MERGES.match(said.strip()) and not further_steps(said)  # has a list of its own (bin/decision_ledger.py)
            bare, does, brings = merge and len(p['prs']) == 1, p['type'] == 'do' and not (merge or p.get('tells') or p.get('unlisted')), p.get('does') or []
            task = does and brings == ['work']  # on the one list, and only then
            moves = p.get('first') and set(brings) <= {'unclear', 'work'} and (not p['prs'] or MOVES_ALONE.fullmatch(said))  # "this first": bin/priorities.py moves what it means, or tells its lead
            hears = not moves if does else 'work' in brings and p['type'] in ('do', 'question') and not merge  # what the reading took for a question can still be work
            append_locked(root, dict(kept, t='open', ts=whole['ts'], id=f'{ident}-{n}', part=n, item=scrub(said, limit=len(said)), kind_of=p['type'],
                                     tells=p['type'] == 'question' or bool(p.get('tells')), pr=str(p['prs'][0]) if bare else '',
                                     **({'unlisted': True} if p.get('unlisted') else {}), **({'first': True} if p.get('first') else {}), **({'names': p['prs'][:5]} if task or p.get('first') else {}),
                                     **({'task': scrub(p.get('ask') or said, limit=200)} if task else {'judge': scrub(p.get('ask') or said, limit=200), 'brings': [b for b in brings if b != 'work']} if hears and does
                                        else {'unsure': True} if hears else {})))
        why = {'read': True} if read else {'unread': 'longer than the model reads at once' if len(whole['item']) > BATCH_CHARS else NO_ANSWER}
        append_locked(root, dict(t='parts', id=ident, parts=len(parts), ts=_now(now), **({'stays': True} if stays else {}), **({} if parts else why),
                                 **({'again': again} if again else {})))
    return len(parts)


def typed_words(ident, judged=False):
    """His words of this open part, when it was read as plain work (write_parts), from whichever list of this machine holds it; None for all else.
    `judged`: somebody read it since and wrote the brief, so any part counts but one that brings money, a message, access, a deletion, a merge or production, or that waits for him."""
    def free(row):
        return row.get('task') or judged and not (row.get('brings') or row.get('merge_order') or row.get('pr') or waits_on_simon(row))
    return next((row['item'] for root in store_roots() if (row := store_state(root)[0].get(ident)) and row['state'] in ('open', 'blocked') and free(row)), None)


def split_part(root, ident, sentence):
    """Take one sentence out of a part the model did not list and make it a part of its own, an ask from now on: it closes only on a
    receipt. The other sentences stay where they are."""
    from ask_audit import flat
    with store_lock(root):
        items = store_state(root)[0]
        part = items.get(ident) or {}
        lines = str(part.get('item') or '').split('\n')
        at = next((n for n, line in enumerate(lines) if flat(line) == flat(sentence)), None)
        if not part.get('unlisted') or not part.get('part') or part['state'] not in ('open', 'blocked') or len(lines) < 2 or at is None:
            raise SystemExit(f'split: give one whole sentence of an open part of several that the model did not list: {ident}')
        whole = ident.rpartition('-')[0]
        number = 1 + max(r['part'] for i, r in items.items() if 'part' in r and i.startswith(whole + '-'))
        kept = {k: part[k] for k in ('source', 'session', 'owner', 'source_message', 'next_check_at', 'due', 'proof', 'kind_of', 'tells', 'pr')}
        row = append_locked(root, dict(kept, t='open', ts=part['ts'], id=f'{whole}-{number}', part=number, item=lines.pop(at), next=TYPED_NEXT))
        append_locked(root, dict(t='shape', id=ident, parts=dict(item='\n'.join(lines))))
    return row


def final_replies(path, since, max_bytes=None):
    """[(when, id, text)] of the replies that ended a turn in this chat after `since`, oldest first."""
    out, index = [], _transcript_index()
    for raw in index.reverse_lines(path, max_bytes=max_bytes) if Path(path).is_file() else ():
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        at = _local(e.get('timestamp', '')) if isinstance(e, dict) else None
        if at and at <= since:
            break
        if at and e.get('type') == 'assistant' and not e.get('isSidechain') and (e.get('message') or {}).get('stop_reason') == 'end_turn':
            out.append((at, e.get('uuid') or '', index.content_text(e['message'].get('content'))))
    return out[::-1]


def answers(text, part):
    """Whether one paragraph of this reply holds at least half of the words of what he wanted to know. It points at a reply and closes
    nothing: on 25 Dec 2026 it would have closed 4 of 8 questions that nobody had answered."""
    stems = lambda t: {w[:6] for w in _tokens(t)}  # noqa: E731
    want = stems(part['item'])
    return bool(want) and any(len(want & stems(p)) >= max(min(2, len(want)), (len(want) + 1) // 2) for p in PARAGRAPH.split(text))


def settle_parts(root, sid='', now=None, max_bytes=None):
    """Close a bare merge order by its merge, and mark a question whose words stand in a later reply as perhaps answered: it stays open,
    and its owner is shown that reply. Returns how many it closed."""
    if sid and not any(r.get('tells') and r['session'] == sid for r in store_rows(root)):
        return 0  # most prompts: no second fold of the store
    parts = [r for r in ours(store_state(root)[0].values()) if 'part' in r and r['state'] in ('open', 'blocked') and (not sid or r['session'] == sid)]
    ends, chats, done, rows = pr_ends(root, {r['pr'] for r in parts if r['pr']}) if not sid else {}, {}, 0, []
    for r in parts:
        state, ended = ends.get(r['pr'], ('', 0))
        if state == 'MERGED' and ended > r['source_message']['at']:
            rows.append(dict(t='close', id=r['id'], ts=_now(now), evidence=f"#{r['pr']} merged", shows='the pull request he ordered merged is merged'))
            done += 1
        elif r.get('tells') and not r.get('perhaps') and r['source_message'].get('transcript'):
            chats.setdefault(r['source_message']['transcript'], []).append(r)
    for path, asked in chats.items():
        replies = final_replies(path, min(r['source_message']['at'] for r in asked), max_bytes)
        for r in asked:
            hit = next(((at, i) for at, i, text in replies if at > r['source_message']['at'] and answers(text, r)), None)
            if hit:
                rows.append(dict(t='perhaps', id=r['id'], ts=_now(now), reply=reply_link(r['session'], *hit)))
    for row in rows:
        store_add(root, row, blocking=False)
    return done


def reply_link(sid, at, uuid):
    return f"reply {sid[:8]} {time.strftime('%H:%M', time.localtime(at))} ({uuid})"


def perhaps_note(root, sid):
    """[(key, line)] for the chat he asked: the questions a reply of its own perhaps answered, with the one command that closes them, and the
    steps named as his that nobody tried."""
    import asked_questions
    lines = store_rows(root)
    untried = asked_questions.untried(root, sid, lines)
    if not any(r.get('t') == 'perhaps' for r in lines):
        return untried  # most prompts: no second fold of the store
    rows = [r for r in store_state(root)[0].values() if r.get('perhaps') and r['state'] in ('open', 'blocked') and r['session'] == sid]
    his = [r for r in rows if r.get('source') == 'his-question']  # his own words about a question put to him, not a reply of ours
    rows = [r for r in rows if r not in his]
    return [('perhaps:' + r['id'] + r['perhaps'][:40], f"[{r['id']}] he wrote something about this question, not read as an answer: \"{r['perhaps']}\" | {' '.join(r['item'].split())[:100]}. Did he decide? "
             f"obligations.py close {r['id']} --evidence \"he typed: <his words>, so <the reply word they mean>\". If not, ask it again by itself") for r in his[:5]] + [
            ('perhaps:' + r['id'], f"[{r['id']}] perhaps answered, still open: \"{' '.join(r['item'].split())[:100]}\" | {r['perhaps']}. Read that reply. Did it answer? "
             f"obligations.py close {r['id']} --evidence \"{r['perhaps']}: <what it answers>\". If not, answer him now") for r in rows[:5]] + untried


def dropped_parts(root, now=None, kind='dropped'):
    """The parts of his messages older than a day with no owner that lives, or that nobody moved for a day. Goal 0. What waits for a named
    event stands on its own list. Counted apart: 'perhaps', what a reply perhaps answered, and 'waits', what waits for him: only while the
    question put to him that the part names is open. "later --owner simon" moves nothing (25 Dec 2026).
    'dated' keeps a given hold visible apart: a date ahead, a concrete next step and a confirmed live agent."""
    now, (items, notes) = _now(now), store_state(root)
    rows = [r for r in held_rows(root, now) if 'part' in r and r['state'] in ('open', 'blocked') and not r.get('after')]
    terms = live_terminals(fresh=True) if any(owner_kind(r['owner']) in ('worker', 'self') for r in rows) else None

    def kind_of(r):
        his, old = owner_kind(r['owner']) == 'simon', now - r['source_message']['at'] >= DROPPED_S
        if his and asks_him(items, r):
            return 'waits'
        alive = owner_alive(r['owner'], terms) if not his else False
        ended = owner_kind(r['owner']) == 'worker' and alive is False
        still = his or now - r.get('moved', r['since']) >= DROPPED_S or ended
        if not (old and still):
            return ''
        if r.get('perhaps') and not his:
            return 'perhaps'
        dates = (r.get('due'), r.get('quiet_until'))
        step = ' '.join(str(r.get('next') or '').lower().split())
        automatic = r.get('by_step')
        letters = ''.join(c for c in step if c.isalpha())
        if (alive is True and not automatic and letters and letters not in NEXT_PLACEHOLDERS and not only_typed(r)
                and all(type(at) in (int, float) and now < at for at in dates)):
            return 'dated'
        return 'dropped'
    groups = {k: [] for k in ('dropped', 'dated', 'perhaps', 'waits')}
    for row in sorted(rows, key=lambda r: r['source_message']['at']):
        if group := kind_of(row):
            groups[group].append(row)
    return groups if kind == 'groups' else groups.get(kind, [])


def asks_him(items, part, question=''):
    """The open question to him that this part waits for, put to him after he typed the part; {} without one."""
    row = items.get(question or part.get('question') or '') or {}
    followed = set()
    while row and row['state'] not in ('open', 'blocked') and (newer := re.match(r'withdrawn: replaced by (\w+)', str(row.get('evidence') or ''))) and newer[1] not in followed:
        followed.add(newer[1])
        row = items.get(newer[1]) or {}
    return row if row.get('source') in ('his-question', 'pr-question') and row['state'] in ('open', 'blocked') and row['ts'] > part['source_message']['at'] else {}


def closed_parts(root, now=None, since=0):
    """The parts closed since the last list, else in the last day, those called no ask first: each is read beside his words, so that a wrong
    close shows the same day."""
    since = since or _now(now) - DROPPED_S
    ends = {r['id']: r['ts'] for r in store_rows(root)  # the one pass over old rows has its own list (bin/backlog.py)
            if r.get('t') == 'close' and r.get('shows') and r.get('by') != 'backlog'}
    return sorted((r for r in ours(store_state(root)[0].values()) if 'part' in r and r['state'] in ('closed', 'withdrawn') and ends.get(r['id'], 0) >= since),
                  key=lambda r: (r['shows'] != NO_ASK, r['source_message']['at']))


def without_proof(root):
    """The asks of his that somebody closed with a bare "done". They stay on the daily list until a close shows what was done, or a block opens them."""
    items, notes = store_state(root)
    rows = [r for r in ours(items.values()) if r.get('no_proof') and r['state'] == 'closed']
    if left := {i: r for i, r in notes.items() if i not in items and r.get('no_proof') and r['t'] == 'close' and not r.get('on_machine')}:  # an ask that stands in the ledger only
        said = {a[3]: a[2] for a in numbered_asks(ledger_asks(_ledger_text(root)))}
        rows += [dict(id=i, item=said.get(i, ''), evidence=r.get('evidence') or '', since=r['ts'], state='closed') for i, r in left.items()]
    return sorted(rows, key=lambda r: r['since'])


def older_asks(root):
    """How many asks he typed before the first message that was written down part by part are still open: the dropped number starts with
    that message, and these are read by hand."""
    rows = ours(store_state(root)[0].values())
    start = min((r['source_message']['at'] for r in rows if 'part' in r), default=0)
    return sum(r['state'] in ('open', 'blocked') and 'part' not in r and only_typed(r) and r['ts'] < start for r in rows)


def dropped_text(root, now=None, since=0, counts=None, groups=None):
    """The number, then what is counted apart from it, each by name."""
    groups = dropped_parts(root, now, 'groups') if groups is None else groups
    dropped, dated, perhaps, waits = (groups[k] for k in ('dropped', 'dated', 'perhaps', 'waits'))
    if counts is not None:
        counts.update(dropped=len(dropped), dated=len(dated))
    shut, older, bare = closed_parts(root, now, since), older_asks(root), without_proof(root)
    soonest = min((min(r['due'], r['quiet_until']) for r in dated), default=None)
    date = time.strftime('%d %b %H:%M', time.localtime(soonest)) if soonest is not None else 'none'
    items = store_state(root)[0] if waits else {}
    blind = [r for r in dropped if unread(r)]
    unlisted = sum(bool(r.get('unlisted')) for r in dropped) - sum(bool(r.get('unlisted')) for r in blind)
    return ([f'Dropped: {len(dropped)} parts of his messages are over 24 hours old with no living owner or no movement (goal 0).'
             + f' Dated: {len(dated)}, soonest {date}.'
             + (f' {unlisted} of them the model did not list: one that asks for nothing closes with --evidence "{NO_ASK}"; an ask between others comes out with split <id> "<sentence>".' if unlisted else '')
             + (f' Close each with what shows it is done: close <id> --evidence "<link, commit, file or his words>". Or name its living owner and a new next step: block <id> "<next>" --owner <terminal>.' if dropped else '')] + dropped_lines([r for r in dropped if r not in blind])
            + ([f'Not read for his asks: {len(blind)} of them. The model is asked again once a day, {READ_AGAIN} times at most; after that read it yourself. "{NO_ASK}" closes none of them.'] if blind else [])
            + [f"{line} | {unread(r)}, asked again {r.get('again', 0)} of {READ_AGAIN} times" for r, line in zip(blind, dropped_lines(blind))]
            + ([f'Perhaps answered, still open: {len(perhaps)}. Read the reply; close it with that link, or answer him.'] if perhaps else [])
            + [f"{line} | {r['perhaps']}" for r, line in zip(perhaps, dropped_lines(perhaps))]
            + ([f'Waits for him: {len(waits)}, each with the open question to him it names.'] if waits else [])
            + [f"{line} | {r['question']}: {' '.join(items[r['question']]['item'].split())[:100]}" for r, line in zip(waits, dropped_lines(waits))]
            + [f"{line} | dated until {time.strftime('%d %b %H:%M', time.localtime(min(r['due'], r['quiet_until'])))}" for r, line in zip(dated, dropped_lines(dated))]
            + ([f'Closed since the last list: {len(shut)}. Read each beside his words; a wrong one opens again with block <id> "<next step>".'] if shut else [])
            + [f"- {r['id']} | {one_line(r) if r['shows'] == NO_ASK else one_line(r)[:300]} | " + (NO_ASK if r['shows'] == NO_ASK else f"{r['evidence'][:120]} | {r['shows'][:200]}") for r in shut]
            + ([f'Closed without proof: {len(bare)} asks of his. Look at each, then close it again with {PROOF}, or open it with block <id> "<next step>".'] if bare else [])
            + [f"- {r['id']} | closed without proof: \"{' '.join(r['evidence'].split())[:60]}\" | {one_line(r)[:200]}" for r in bare]
            + ([f'Older, being read by hand: {older}'] if older else []))


def one_line(row):
    """His words of this row on one line, its sentences apart."""
    return ' / '.join(' '.join(line.split()) for line in row['item'].split('\n'))


def dropped_lines(rows):
    return [f"- {r['id']} | {time.strftime('%d %b %H:%M', time.localtime(r['source_message']['at']))} | {r['owner']} | {one_line(r)[:None if r.get('unlisted') and r['part'] else 100]}" for r in rows]


NO_ASK = 'no ask'


def ask_verdicts(asks, ledger_text, now=None, overrides=None):
    """Each ask with its newest matching reconcile verdict. A reconcile line matches when it was written after the ask
    and shares 40% of the ask's first 12 content words (min 2), or quotes the ask's opening words."""
    now = _now(now)
    lines = [(stamp, line) for stamp, ls in reconciles(ledger_text) for line in ls if VERDICT_RE.search(line)]
    idx = [(stamp, line, _tokens(line.split("->")[0]), line.split("->")[0].lower()) for stamp, line in lines]
    rows = []
    for t, sid, ask, ident in numbered_asks(asks):
        said = ask.removeprefix(DICTATED).lower()
        words = [w for w in WORD.findall(said) if w not in STOP][:12]
        want, head = set(words), " ".join(said.split())[:40]
        best = None
        first_closed_at = None
        for stamp, line, toks, pre in idx:
            if stamp is None or stamp < t - 60:
                continue
            hit = (len(want) >= 2 and len(want & toks) >= max(2, round(len(want) * 0.4))) or (len(head) > 12 and head in pre)
            if hit:
                best = (stamp, line)
                if first_closed_at is None and VERDICT_RE.search(line).group(1).lower()=='done':
                    first_closed_at=stamp
        verdict = VERDICT_RE.search(best[1]).group(1).lower() if best else "none"
        key = 'answer:' + sid + ':' + ident
        receipt = (overrides or {}).get(key) or (overrides or {}).get('native-' + key, {})
        if verdict == 'none' and receipt.get('t') == 'answer' and receipt.get('session') == sid:
            verdict = 'answered'
        closed = verdict in CLOSING or verdict == 'answered'
        who = OWNER.search(best[1]) if best else None
        rows.append({"id": ident, "ts": t, "session": sid, "ask": " ".join(ask.split()), "verdict": verdict,
                     "owner": who.group(1).strip() if who else "",
                     "line": best[1][:200] if best else "", "closed": bool(closed),
                     "closed_at": best[0] if best and closed else None, "first_closed_at": first_closed_at,
                     **({"evidence": receipt["evidence"]} if verdict == "answered" else {}),
                     "breach": not closed and verdict != "blocked" and now - t > ASK_SLA_H * 3600})
    return rows


def ask_stats(texts, now=None, overrides=None):
    """KPIS.md: asks closed with a verdict / asks typed, and asks open past the SLA with no stated blocker."""
    now = _now(now)
    typed = closed = breach = 0
    for text in texts:
        asks = [a for a in ledger_asks(text, follow_up=True) if now - a[0] <= ASK_WINDOW_D * 86400]
        rows = ask_verdicts(asks, text, now, overrides)
        typed += len(rows)
        closed += sum(r["closed"] for r in rows)
        breach += sum(r["breach"] for r in rows)
    return {"asksTyped": typed, "asksClosed": closed, "askClosedRatio": round(closed / typed, 3) if typed else None,
            "asksOpenPastSla": breach}


def ask_rows(verdicts, terminals, now, root=""):
    """Open asks as obligation rows. Every open ask names a live owner: none named past OVERDUE_MIN, or an owner with
    no live agent (hc ls), is OVERDUE at once with a re-dispatch next action (2026-12-08: the server worker holding
    about 12 merge orders died unnoticed and five PRs sat ownerless for hours)."""
    out = []
    for r in verdicts:
        if r["closed"] or r["verdict"] == "blocked":
            continue
        age, kind = now - r["ts"], owner_kind(r.get("owner"))
        row = {"id": "ask", "source": "ask", "owner": r.get("owner", ""), "item": r["ask"], "root": root,
               "age_min": int(age / 60), "kind": kind, "next": "give it a verdict and a live owner", "status": "waiting"}
        if kind == "worker" and owner_alive(r["owner"], terminals) is False:
            row.update(status="overdue", next=f"owner {r['owner']} is gone: re-dispatch it this turn and write the new owner")
        elif kind == "simon":
            row["status"] = "simon"
        elif r["breach"] or (kind == "none" and age > OVERDUE_MIN * 60):
            row["status"] = "overdue"
        out.append(row)
    return out


def index(remote=(), now=None):
    """The ledger of ledgers: every registered ledger on this machine (each session's hooks register theirs), and each
    remote machine's own index through `hc exec`, as one list of open obligations and unclosed asks."""
    now = _now(now)
    out = []
    for ledger in registered():
        root = Path(ledger).resolve().parent.parent
        text = Path(ledger).read_text(encoding="utf-8")
        rows, _ = collect(root, text, now=now)
        out += [{**r, "root": str(root)} for r in rows]
        out += ask_rows([a for a in ask_verdicts([a for a in ledger_asks(text, follow_up=True) if now - a[0] <= ASK_WINDOW_D * 86400], text, now, store_state(root)[1])
                         if a['verdict'] != 'none'],
                        live_terminals(), now, str(root))
    import subprocess
    for machine in remote:
        try:
            import machine_allocator
            if machine in machine_allocator.left_alone():
                continue
            p = machine_allocator.run_hc(["hc", "exec", "--on", machine, "python3", "~/.agents/bin/obligations.py", "index",
                                          "--json"], capture_output=True, text=True, timeout=30)
            out += [{**r, "root": f"{machine}:{r.get('root', '')}"} for r in json.loads(p.stdout or "[]")]
        except Exception:
            out.append({"id": "remote", "source": "remote", "owner": "t1", "item": f"{machine} index unreadable",
                        "next": f"hc read the {machine} sessions by hand", "status": "overdue", "age_min": 0,
                        "root": machine})
    return out


NEEDS_OBSERVATION_S = 300


def needs_candidates(root, sid, *, historical=False):
    """Join handbacks to typed ask IDs before reading any external PR."""
    import ship_evidence
    ledger = _ledger_text(root)
    asks = list(numbered_asks(ledger_asks(ledger)))
    items, overrides = store_state(root)
    gates = ship_evidence._gate_records(ledger) or []
    rows = []
    for item in items.values():
        frozen_feedback = historical and item.get('state')=='closed' and (item.get('needs_you') or {}).get('kind')=='feedback'
        if ((item.get('state') not in ('open', 'blocked') and not frozen_feedback) or
                (item.get('session') and sid and sid not in (item['session'], item.get('touched_session')))):
            continue
        proof = dict(item.get('needs_you') or {})
        number = str(item.get('pr') or '')
        generation = item.get('pre_close_since') if frozen_feedback else item.get('since',0)
        if not proof or generation is None or generation > proof.get('ready_at',0):
            continue
        if frozen_feedback and not re.fullmatch(r'[0-9a-f]{40}',proof.get('head') or ''):
            continue
        ask = next((a for a in asks if a[3] == proof.get('ask_id') and a[1] == item.get('session')), None)
        if (not ask or ask[0] > proof['ready_at'] or not needs_source_matches(item, ask, root)
                or (proof.get('comment_url') and not mentions_feedback_url(ask[2], proof['comment_url']))):
            continue
        if proof.get('kind') in ('merge', 'close') and proof.get('head'):  # without a head the list says that nothing was checked
            verified, _ = ship_evidence.verdict(gates, proof.get('head', ''), ship_evidence.TIER_RANK) if gates and re.fullmatch(r'[0-9a-f]{40}', proof.get('head') or '') else (False, '')
            if not verified:
                continue
        rows.append(dict(item, root=str(root), needs_you=proof))
    return rows, asks


def mentions_feedback_url(text, url):
    return bool(re.search(re.escape(url) + r'(?![\w#/?-])', _strip_quoted(text)))


def needs_source_matches(row, ask, root):
    _, session, text, ask_id_ = ask
    if row.get('pr'):
        return str(row['pr']) in user_pr_refs(text, root)
    work_id = 'work-' + ask_id_
    native_work = (row.get('id') == work_id and row.get('source') == 'request' and
                   row.get('session') == session and row.get('item') == text)
    listed = 'part' in row and row.get('session') == session and ' '.join(row['item'].split()) in ' '.join(text.split())
    return (native_work or listed or ask_id_ == row['id'] or
            bool(re.search(r'(?<![\w-])' + re.escape(row['id']) + r'(?![\w-])', _strip_quoted(text), re.I)))


def user_pr_refs(text, root, repo=None):
    """`repo` is this checkout's owner/name when the caller read it already: asked per message, Git took most of a long read."""
    text = _strip_quoted(text)
    url_re = r'https?://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)'
    urls = re.findall(url_re, text, re.I)
    repo = (_repo_url(root) if repo is None else repo).lower().removeprefix('https://github.com/') if urls else ''
    local = re.sub(r'https?://\S+|[\w.-]+/[\w.-]+#\d+', ' ', text)
    return {n for slug, n in urls if slug.lower() == repo} | {
        a or b for a, b in re.findall(r'(?<!\w)#(\d+)\b|\bPR\s+(\d+)\b', local, re.I)}


FEEDBACK_PAGE = 'pageInfo{hasPreviousPage startCursor}'
FEEDBACK_COMMENT = 'url createdAt updatedAt'
FEEDBACK_REVIEW = ('id url submittedAt updatedAt comments(last:50){' + FEEDBACK_PAGE +
                   ' nodes{' + FEEDBACK_COMMENT + '}}')


def complete_feedback_pages(snapshot, facts):
    """Fill truncated feedback connections in batches against their original PR generation."""
    seen = set()
    while True:
        pending = []
        for pr in facts.values():
            reviews = (pr.get('reviews') or {}).get('nodes') or []
            owners = [(pr, 'PullRequest', 'comments'), (pr, 'PullRequest', 'reviews')]
            owners.extend((review, 'PullRequestReview', 'comments') for review in reviews)
            for owner, typename, field in owners:
                connection = owner.get(field) or {}
                info = connection.get('pageInfo') or {}
                cursor = info.get('startCursor')
                key = (owner.get('id'), field, cursor)
                if info.get('hasPreviousPage') and all(key) and key not in seen:
                    pending.append((key, typename, connection, pr))
                    if len(pending) == 12:
                        break
            if len(pending) == 12:
                break
        if not pending or time.monotonic() >= snapshot.deadline:
            return
        queries = []
        for i, ((node, field, cursor), typename, _, _) in enumerate(pending):
            seen.add((node, field, cursor))
            generation = 'headRefOid updatedAt' if typename == 'PullRequest' else 'pullRequest{headRefOid updatedAt}'
            fields = FEEDBACK_REVIEW if field == 'reviews' else FEEDBACK_COMMENT
            queries.append('p%d:node(id:%s){... on %s{%s page:%s(last:50,before:%s){%s nodes{%s}}}}' %
                           (i, json.dumps(node), typename, generation, field, json.dumps(cursor), FEEDBACK_PAGE, fields))
        raw = snapshot.github_read('{' + ' '.join(queries) + '}', capability='github.read')
        try:
            reply = json.loads(raw or '{}')
            if not reply.get('data') or reply.get('errors'):
                return
            for i, (_, typename, connection, pr) in enumerate(pending):
                node = reply['data']['p' + str(i)] or {}
                anchor = node if typename == 'PullRequest' else node.get('pullRequest') or {}
                if any(not pr.get(k) or pr[k] != anchor.get(k) for k in ('headRefOid', 'updatedAt')):
                    pr['feedback_generation_unknown'] = True
                    continue
                page = node['page']
                if isinstance(page.get('nodes'), list) and isinstance(page.get('pageInfo'), dict):
                    connection['nodes'].extend(page['nodes'])
                    connection['pageInfo'] = page['pageInfo']
        except (ValueError, TypeError, KeyError, AttributeError):
            return


def worker_project(term, assignments):
    """Use native repository labels, a bound queue assignment, or a verified local checkout."""
    import hashlib
    import work_queue
    import worker_launch
    labels = term.get('labels') or {}
    address = str(term.get('address') or '')
    keys = set(assignments.get(address, ()))
    slug = str(labels.get('queue.repo') or '').casefold()
    if re.fullmatch(r'[a-z0-9_.-]+/[a-z0-9_.-]+', slug):
        keys.add(hashlib.sha256(slug.encode()).hexdigest())
    if labels.get('queue.project_key'):
        keys.add(labels['queue.project_key'])
    machine = term.get('machine') or (address.split('/', 1)[0] if '/' in address else '')
    if term.get('cwd') and address and (not machine or (worker_launch.registry_machine(machine) or {}).get('local')):
        key = work_queue.project_key(term['cwd'])
        if key:
            keys.add(key)
    return keys.pop() if len(keys) == 1 else None


def policy_files(reader, pr, viewer):
    """Continue a truncated file connection only on the same authenticated PR generation."""
    connection = pr.get('files') or {}
    files = list(connection.get('nodes') or [])
    page = connection.get('pageInfo') or {}
    seen = set()
    while page.get('hasNextPage') and len(files) < (pr.get('changedFiles') or 0):
        cursor = page.get('endCursor')
        if not cursor or cursor in seen or not pr.get('id') or not pr.get('headRefOid'):
            break
        seen.add(cursor)
        query = ('{viewer{login} node(id:%s){... on PullRequest{headRefOid updatedAt changedFiles '
                 'files(first:100,after:%s){pageInfo{hasNextPage endCursor} nodes{path changeType}}}}}' %
                 (json.dumps(pr['id']), json.dumps(cursor)))
        raw = reader.github_read(query, capability='github.read')
        try:
            reply = json.loads(raw or '{}')
            node = reply['data']['node']
            if (reply.get('errors') or reply['data']['viewer']['login'].casefold() != viewer or
                    any(node.get(k) != pr.get(k) for k in ('headRefOid','updatedAt','changedFiles'))):
                break
            connection = node['files']
            if not connection['nodes']:
                break
            files.extend(connection['nodes'])
            page = connection['pageInfo']
        except (ValueError, KeyError, AttributeError, TypeError):
            break
    if page.get('hasNextPage') or len({f.get('path') for f in files}) != len(files):
        return []
    return files


def needs_observations(root, sid, rows, inventory=None):
    """Refresh only candidate PRs. Persist observations, not a second task inventory."""
    import decision_ledger
    import work_queue
    import atomic_file
    now = _now()
    candidates = {str(r['pr']) for r in rows if str(r.get('pr', '')).isdigit()}
    repo_url = _repo_url(root)
    repo = repo_url.removeprefix('https://github.com/')
    facts = {}
    snapshot = ObligationSnapshot(root, sid, deadline=time.monotonic() + 20)
    try:
        policy = decision_ledger.policy_states(root, repo) if (candidates or inventory) and repo else {}
    except (RuntimeError, OSError, ValueError):
        policy = None
    active_policy = policy is not None and any(d.get('kind') == 'standing' and d.get('status') == 'active'
                                                for d in policy.values())
    policy_prs = {str(n) for n in inventory or ()} if active_policy else set()
    numbers = sorted(candidates | policy_prs)
    if numbers and repo:
        owner, name = repo.split('/', 1)
        import pr_status
        base_fields = pr_status.FIELDS + ' id headRefName author{__typename} isCrossRepository changedFiles files(first:100){pageInfo{hasNextPage endCursor} nodes{path changeType}}'
        fields = (base_fields + ' comments(last:50){' + FEEDBACK_PAGE +
                  ' nodes{' + FEEDBACK_COMMENT + '}} reviews(last:30){' + FEEDBACK_PAGE +
                  ' nodes{' + FEEDBACK_REVIEW + '}}')
        for offset in range(0, len(numbers), 20):
            batch = numbers[offset:offset + 20]
            query = '{viewer{login} repository(owner:%s,name:%s){%s}}' % (
                json.dumps(owner), json.dumps(name), ' '.join(f'p{n}:pullRequest(number:{n}){{{fields if n in candidates else base_fields}}}' for n in batch))
            raw = snapshot.github_read(query, capability='github.read')
            try:
                reply = json.loads(raw or '{}')
                data = reply.get('data') or {}
                viewer = data['viewer']['login'].casefold()
                if not reply.get('errors'):
                    page_facts = {n: data['repository']['p' + n] for n in batch if data['repository'].get('p' + n)}
                    sources = {str(r['pr']) for r in rows if r.get('pr') and r['needs_you'].get('comment_url')}
                    complete_feedback_pages(snapshot, {n: page_facts[n] for n in sources if n in page_facts})
                    import monitoring_only
                    spec, error = monitoring_only.spec_for(repo)
                    for n, f in page_facts.items():
                        f['viewer'] = viewer
                        f['files'] = policy_files(snapshot, f, viewer) if active_policy else (f.get('files') or {}).get('nodes') or []
                        order = decision_ledger._class_lookup(policy or {}, n, f, repo, f.get('headRefOid'),
                                          spec if not error else None, viewer)
                        f['standing'] = bool(order)
                        f['standing_action'] = order.get('action') if order else None
                        if policy is None or (active_policy and (error or not spec or len(f['files']) != f.get('changedFiles'))):
                            f['policy_unknown'] = True
                    facts.update(page_facts)
            except (ValueError, KeyError, TypeError, OSError, RuntimeError):
                continue
    raw = snapshot.read(['hc', 'ls', '--json'], 3)
    try:
        inventory = json.loads(raw or '{}')['terminals']
        if not isinstance(inventory, list):
            raise ValueError()
        terms = work_queue.agent_terminals(inventory=inventory, verify_bindings=True)
        workers = []
        assignments = {}
        try:
            parked = json.loads(work_queue.alloc.parked_path().read_text())
        except FileNotFoundError:
            parked = []
        for row in parked:
            if row.get('state') in ('starting', 'running', 'paused') and row.get('project_key') and row.get('worker'):
                assignments.setdefault(row['worker'], set()).add(row['project_key'])
        project = work_queue.project_key(root)
        for t in terms:
            if t.get('status') in ('done', 'idle'):
                continue
            labels = t.get('labels')
            if not isinstance(labels, dict):
                raise ValueError()
            key = worker_project(t, assignments)
            if key and key != project:
                continue
            workers.append({'scope': 'project' if key else 'unknown', 'pr': str(labels.get('queue.pr') or ''), 'address': t.get('address'),
                            'name': t.get('name') or '', 'numbers': work_queue.PR_IN_NAME.findall(t.get('name') or '')})
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        workers = None
    cache = dict(at=now, repo=repo_url, prs=facts, workers=workers,
                 policy_prs=sorted(policy_prs), policy_unknown=policy is None or any(
                     n not in facts or facts[n].get('policy_unknown') for n in policy_prs))
    if inventory is not None:
        return cache
    import pr_status
    cache['pr_context'] = pr_status.pr_context([root],candidates,sid,handbacks=rows)
    for number, context in cache['pr_context'].items():
        context['change'] = pr_status.commit_summary(facts.get(number,{}),root)
    path = context_directory(root, sid) / 'needs-you-observations.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps(cache), mode=0o600)
    return cache


def worker_pr_numbers(worker):
    number = str(worker.get('pr') or '')
    if number:
        return {number} if number.isdigit() else set()
    numbers = set(worker.get('numbers') or [])
    return numbers if len(numbers) == 1 else set()


def eligible_needs(rows, asks, cache, decisions, now, *, include_head=False, unverified=None):
    import pr_status
    from decision_ledger import order_at_head
    result, unknown = [], False
    unverified = unverified if unverified is not None else set()
    for row in rows:
        p, n = row['needs_you'], str(row.get('pr') or '')
        kind = p['kind']
        if kind == 'decision' and owner_kind(row.get('owner')) != 'simon':
            continue
        if n and any(str(d.get('pr') or '') == n and d.get('action') in ('merge', 'close') and
                     d.get('status') in ('pending', 'queued') and order_at_head(d,
                     (cache.get('prs', {}).get(n) or {}).get('headRefOid') if
                     p['ready_at'] <= cache.get('at',0) and 0 <= now-cache['at'] <= NEEDS_OBSERVATION_S else None)
                     for d in decisions):
            continue
        if n and any(ts > p['ready_at'] and n in user_pr_refs(text, row.get('root') or '.') and
               not question_only(text) and re.search(
                   r'\b(?:please|can you|could you|change|fix|revise|remove|add|instead|feedback|wrong|broken|still|update|needs?|should|prefer|must)\b'
                   r'|#(?:issuecomment-|discussion_r|pullrequestreview-)\d+', _strip_quoted(text), re.I)
               for ts, _, text, _ in asks):
            continue
        if (cache.get('at', 0) < p['ready_at'] or not 0 <= now - cache.get('at', 0) <= NEEDS_OBSERVATION_S
                or cache.get('workers') is None):
            unknown = True
            unverified.add(n)
            continue
        matching = [w for w in cache['workers']
                    if (n and n in worker_pr_numbers(w))
                    or (row.get('from') and w.get('address') == row['from'] and
                        (not n or not w.get('pr') or w['pr'] == n))]
        if matching:
            if not any(w.get('scope') == 'project' for w in matching):
                unknown = True
                unverified.add(n)
            continue
        if n:
            f = cache.get('prs', {}).get(n)
            if not f or f.get('policy_unknown') or f.get('feedback_generation_unknown'):
                unknown = True
                unverified.add(n)
                continue
            if f.get('state') in ('CLOSED', 'MERGED') or f.get('mergeQueueEntry') or f.get('autoMergeRequest') or f.get('standing'):
                continue
            if not f.get('state') or pr_status.ci_state(f).startswith('unknown'):
                unknown = True
                unverified.add(n)
                continue
            joins = kind == 'merge' and pr_status.waits_only_on_main(f)  # tested on its own base; main is joined after his word
            if (f.get('state') != 'OPEN' or f.get('headRefOid') != (p.get('head') or f.get('headRefOid')) or
                    not joins and (f.get('isDraft') or pr_status.ci_state(f) != 'pass')):
                continue
            if kind in ('merge', 'close') and not joins and (f.get('mergeable') != 'MERGEABLE' or
                    f.get('mergeStateStatus') not in ('CLEAN', 'HAS_HOOKS') or
                    f.get('reviewDecision') in ('CHANGES_REQUESTED', 'REVIEW_REQUIRED')):
                continue
            source_url = p.get('comment_url')
            if source_url:
                groups = [f.get('comments'), f.get('reviews')]
                reviews = (f.get('reviews') or {}).get('nodes') or []
                groups.extend(review.get('comments') for review in reviews)
                stamps = [_stamp(note.get('updatedAt') or note.get('createdAt') or note.get('submittedAt') or '')
                          for group in groups if isinstance(group, dict) for note in (group.get('nodes') or [])
                          if note.get('url') == source_url]
                if not stamps or any(not ts or ts > p['ready_at'] for ts in stamps):
                    unknown = True
                    unverified.add(n)
                    continue
        link = p.get('link') or (cache['prs'][n].get('url') if n else None)
        if not link:
            continue
        target = '#' + n if n else row['id']
        if kind == 'decision':
            choices = p['options']
            words = list(choices)
            what = ((p.get('question') or row['item']) + ' · ' +
                    ' / '.join(f'‘{key}’: {description}' for key, description in choices.items()))
            what += ' · Recommend ' + p['recommend']
        elif kind == 'feedback':
            what = p['changed'] + ' · Look at ' + p['inspect']
            words = ['reviewed ' + target]
        else:
            what = 'Green and ready for your ' + kind + ' word' if p.get('head') else 'Not ready for your ' + kind + ' word yet: nobody can say which head was checked'
            if n and p.get('head') and kind == 'merge' and pr_status.waits_only_on_main(cache['prs'][n]):
                what = 'Ready, tested here, joins on your word'
            words = [kind + ' ' + target]
        if n and not p.get('head'):
            what += ' · head unknown'
        if any(ts > p['ready_at'] and
               text.strip().casefold() in {w.casefold() for w in words} for ts, session, text, _ in asks):
            continue
        result.append(dict(id=row['id'], pr=n, kind=kind, target=target, at=p['ready_at'], link=link,
                           detail=what, replies=words, **({'head':p.get('head')} if include_head else {})))
    urls = {str(number): fact['url'] for number,fact in cache.get('prs',{}).items() if fact.get('url')}
    for row in result:
        row['pr_urls'] = urls
    # Each PR appears once. A concrete decision/feedback takes precedence over a generic merge-word handback.
    unique = {}
    for r in sorted(result, key=lambda x: (x['kind'] in ('feedback','decision'), x['at'], x['id'])):
        unique[r['pr'] or r['id']] = r
    return sorted(unique.values(), key=lambda x: (-x['at'], x['id'])), unknown


def invalidate_needs(sid):
    marker = context_directory('/', sid) / 'needs-you-invalidated'
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()


def current_claims(root, uncertain=None):
    import work_queue
    try:
        rows = json.loads(work_queue.alloc.parked_path().read_text())
    except FileNotFoundError:
        return set()
    except (ValueError, OSError):
        return None
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        return None
    active = [r for r in rows if r.get('state') in ('running', 'paused', 'starting')]
    if not active:
        return set()
    project = work_queue.project_key(root)
    common = work_queue.project_checkout(root)
    claimed = set()
    for row in active:
        project_id = row.get('project_key')
        source = str(row.get('source_id') or '')
        if not project_id and re.match(r'^[a-f0-9]{64}/(?:pr|ob)/', source):
            project_id = source.split('/')[0]
        target = claimed
        if project_id:
            if project_id != project:
                continue
        else:
            import worker_launch
            worker = str(row.get('worker') or '')
            machine = row.get('machine') or (worker.split('/', 1)[0] if '/' in worker else '')
            if machine and not (worker_launch.registry_machine(machine) or {}).get('local'):
                if uncertain is None:
                    continue
                target = uncertain
            elif (row.get('project_root') or row.get('cwd')) not in (str(root), common):
                continue
        bound = source.split('/')[-1] if project and source.startswith(project + '/pr/') else row.get('pr')
        target.update(worker_pr_numbers({'pr': bound, 'numbers': re.findall(r'#(\d+)\b', row.get('label') or '')}))
        if project and source.startswith(project + '/ob/'):
            target.add('ob/' + source.split('/')[-1])
        if project and source.startswith(project + '/pr/'):
            target.add(source.split('/')[-1])
    return claimed


def needs_projection(root, sid, refresh=False, *, roots=None, inventory=None):
    import decision_ledger
    sources = roots if roots is not None else [root]
    rows, asks = [], []
    for source in sources:
        source_rows, source_asks = needs_candidates(source, sid)
        rows.extend(source_rows)
        asks.extend(source_asks)
    if not rows and sid:
        return [], False, {}, set(), []
    decisions = (decision_ledger.status_decisions(sources) if inventory is not None else
                 list(decision_ledger.replay(Path(root)).values()))
    if inventory is not None:
        heads = {str(pr['number']): pr.get('headRefOid') for pr in inventory['prs']}
        decisions = [d for d in decisions if not (d.get('consolidation_head') or d.get('carried_from'))
                     or (hasattr(decision_ledger, 'order_at_head') and
                         decision_ledger.order_at_head(d, heads.get(str(d.get('pr')))))]
    try:
        cache = json.loads((context_directory(root, sid) / 'needs-you-observations.json').read_text())
    except (OSError, ValueError):
        cache = {}
    marker = context_directory('/', sid) / 'needs-you-invalidated'
    def invalidated():
        try:
            return marker.stat().st_mtime > cache.get('at', 0)
        except FileNotFoundError:
            return False
    if invalidated() or (cache and cache.get('repo') != _repo_url(root)):
        cache = {}
    if refresh or (refresh is None and (_now() - cache.get('at', 0) >= NEEDS_OBSERVATION_S or
            any(r['needs_you']['ready_at'] > cache.get('at', 0) for r in rows))):
        cache = (needs_observations(root, sid, rows) if inventory is None else
                 needs_observations(root, sid, rows, inventory=inventory['authored_open']))
    if invalidated():
        cache = {}
    uncertain = set()
    unverified = set()
    claims = set()
    for source in sources:
        source_claims = current_claims(source, uncertain)
        if source_claims is None:
            return [], True, dict(cache, unverified_prs=sorted({str(row.get('pr') or '') for row in rows})), set(), decisions
        claims.update(source_claims)
    unverified.update(uncertain)
    safe_rows = []
    unknown = cache.get('workers') is None
    for row in rows:
        if str(row.get('pr') or '') in uncertain or 'ob/' + row['id'] in uncertain:
            unknown = True
            unverified.add(str(row.get('pr') or ''))
            continue
        if str(row.get('pr') or '') in claims or 'ob/' + row['id'] in claims:
            continue
        source_marker = context_directory('/', row.get('session', sid)) / 'needs-you-invalidated'
        try:
            if source_marker.stat().st_mtime > cache.get('at', 0):
                unknown = True
                unverified.add(str(row.get('pr') or ''))
                continue
        except FileNotFoundError:
            pass
        safe_rows.append(row)
    ready, incomplete = eligible_needs(safe_rows, asks, cache, decisions, _now(), include_head=True, unverified=unverified)
    cache = dict(cache, unverified_prs=sorted(unverified))
    return ready, unknown or incomplete or bool(cache.get('policy_unknown')), cache, claims, decisions


def needs_view(root, sid, refresh=False):
    ready, unknown, cache, _, _ = needs_projection(root, sid, refresh)
    for row in ready:
        if row.get('pr'):
            row['context'] = (cache.get('pr_context') or {}).get(row['pr'], {})
    import pr_status
    return [r for r in ready if not pr_status.pending_findings(r.get('context',{}),r.get('head'),r)], unknown


def needs_text(rows, unknown=False):
    import pr_status
    lines = ['Needs you']
    for row in rows:
        urls = dict(row.get('pr_urls',{}))
        if row.get('pr') and re.search(r'/pull/'+re.escape(str(row['pr']))+r'(?:$|[?#/])',row['link']):
            urls.setdefault(str(row['pr']),row['link'])
        detail = pr_status.link_pr_mentions(row['detail'],urls)
        replies = pr_status.reply_links(row['replies'],urls)
        target_url = urls.get(str(row.get('pr')), row['link'])
        if target_url != row['link']:
            detail += f" [Inspect]({row['link']})"
        lines.append(f"- [{row['target']}]({target_url}) {detail} · Reply {replies}")
        if row.get('pr'):
            reason = {'merge':'Current-head handback and required checks pass', 'feedback':'Your review is pending',
                      'decision':'Your decision is pending', 'close':'Your close decision is pending'}[row['kind']]
            for line in pr_status.context_lines(row.get('context',{}),row['kind']=='merge',reason,row.get('head')):
                lines.append('  - '+pr_status.link_pr_mentions(line,urls))
    if unknown:
        lines.append('Current readiness is unverified for some items.')
    elif not rows:
        lines.append('Nothing needs your action.')
    return '\n'.join(lines)


def receipt_after_input(root, sid, payload, prior):
    """An offered footer is delivered only after a later, matching native human turn."""
    path = payload.get('transcript_path')
    prompt = str(payload.get('prompt') or '').strip()
    if not (context_directory(root, sid) / 'needs-you-offered').is_file():
        return
    if not path or payload.get('hook_event_name') != 'UserPromptSubmit':
        return
    if not prompt or own_words(prompt) != prompt or not unanswered_input(payload, expected=prompt):
        # A wake or other non-human input: the previous final was still shown. Record it as shown so an
        # unchanged list stays quiet on the next wake; only Simon's own turn proves he read it.
        if prior and 'Needs you' in prior[1] and not corrected_after(path, sid, prior[1]):
            acknowledge_needs_footer(root, sid, prior[1], 'needs-you-shown')
        return
    if prior:
        if 'Needs you' not in prior[1]:
            return
        # A sibling Stop hook can append a correction after a rejected final. Do not
        # cross that frame or an intervening user turn to acknowledge the rejected text.
        saw_input = False
        for raw in native_tail(path):
            try:
                row = json.loads(raw)
            except ValueError:
                return
            if row.get('sessionId') != sid or row.get('isSidechain'):
                continue
            message = row.get('message') or {}
            if row.get('type') == 'assistant' and message.get('stop_reason') == 'end_turn':
                if saw_input and _transcript_index().content_text(message.get('content')) == prior[1]:
                    acknowledge_needs_footer(root, sid, prior[1])
                return
            if row.get('type') in ('attachment', 'user', 'system'):
                if saw_input:
                    return
                saw_input = True
        return
    # Codex final-answer frames use a session-bound rollout rather than Claude's sessionId.
    try:
        with open(path, encoding='utf-8') as stream:
            meta = json.loads(stream.readline())
        if meta.get('type') != 'session_meta' or meta['payload'].get('id') != sid:
            return
        inputs = set()
        for raw in native_tail(path):
            row = json.loads(raw)
            frame = row.get('payload') or {}
            if ((frame.get('type') == 'message' and frame.get('role') == 'user') or
                    frame.get('type') == 'user_message'):
                content = frame.get('message') or _transcript_index().content_text(frame.get('content'))
                if content.strip() != prompt or frame['type'] in inputs:
                    return
                inputs.add(frame['type'])
                continue
            if row.get('type') == 'event_msg' and frame.get('type') == 'task_complete':
                if inputs:
                    acknowledge_needs_footer(root, sid, frame.get('last_agent_message') or '')
                return
            # Only a native completion proves delivery. Other message, correction, abort or tool
            # frames separate this input from the candidate completion. Turn metadata may intervene.
            if row.get('type') != 'turn_context' and not (
                    row.get('type') == 'event_msg' and frame.get('type') in ('task_started', 'token_count')):
                return
    except (OSError, ValueError, TypeError, KeyError):
        return


def corrected_after(path, sid, final):
    """True unless `final` is the newest native end_turn reply with no hook correction after it."""
    index = _transcript_index()
    for raw in native_tail(path):
        try:
            row = json.loads(raw)
        except ValueError:
            return True
        if row.get('sessionId') != sid or row.get('isSidechain'):
            continue
        message = row.get('message') or {}
        if row.get('type') == 'assistant' and message.get('stop_reason') == 'end_turn':
            return index.content_text(message.get('content')) != final
        held = row.get('attachment') or {}
        if held.get('type') == 'hook_additional_context' and held.get('hookEvent') == 'Stop':
            return True
        if row.get('type') == 'user' and ((row.get('origin') or {}).get('kind') == 'hook'
                                          or 'Stop hook feedback' in index.content_text(message.get('content'))):
            return True
    return True


def acknowledge_needs_footer(root, sid, delivered, receipt='needs-you-delivered'):
    """A native final may acknowledge the exact offered footer, without refreshing any facts."""
    import atomic_file
    import hashlib
    match = re.search(r'(?m)^(?:#{1,4} )?Needs you[ \t]*$', delivered)
    if not match:
        return
    path = context_directory(root, sid) / 'needs-you-offered'
    try:
        offered = path.read_text().strip()
        shown = 'Needs you' + delivered[match.end():].rstrip()
        if hashlib.sha256(shown.encode()).hexdigest() == offered:
            atomic_file.write_text(path.with_name(receipt), offered, mode=0o600)
    except OSError:
        pass


def needs_footer(root, sid, rendered, human=True):
    """Delivery receipts contain presentation fingerprints only. A list already shown in a final stays quiet
    on a non-human turn (a wake) until it changes or Simon writes (references/planning-and-tracking.md
    § Decide within standing authority: the fix for one ask block repeated on ~40 overnight wakes)."""
    import atomic_file
    import hashlib
    path = context_directory(root, sid) / 'needs-you-delivered'
    digest = hashlib.sha256(rendered.encode()).hexdigest()
    def receipt(name):
        try:
            return path.with_name(name).read_text().strip()
        except FileNotFoundError:
            return ''
    previous = receipt('needs-you-delivered')
    if previous == digest or (not previous and rendered == needs_text([])):
        return ''
    if not human and receipt('needs-you-shown') == digest:
        return ''
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path.with_name('needs-you-offered'), digest, mode=0o600)
    return rendered


def refresh_needs_in_background(root, sid):
    from prompt_hook import deferred_context
    invalidate_needs(sid)
    deferred_context('needs-you-post', dict(cwd=str(root), session_id=sid, hook_event_name='UserPromptSubmit'),
                     [sys.executable, str(Path(__file__).resolve()), 'needs-you', '--refresh', '--observe-only',
                      '--root', str(root), '--session', sid], budget=25)


def live_head(root, number):
    """The full head commit of this pull request now, or '' when it can't be read."""
    slug = _repo_url(root).removeprefix('https://github.com/')
    try:
        got = subprocess.run(['gh', 'api', f'repos/{slug}/pulls/{number}', '--jq', '.head.sha'], capture_output=True, text=True, timeout=10).stdout.strip() if slug else ''
    except (OSError, subprocess.SubprocessError):
        return ''
    return got if re.fullmatch('[0-9a-f]{40}', got) else ''


def add_needs_handback(root, args):
    items, _ = store_state(root)
    row = items.get(args.id)
    if not row or row.get('state') not in ('open', 'blocked') or row.get('session') != args.session:
        raise ValueError('handback requires an existing open item in this session')
    n = str(row.get('pr') or '')
    now = _now()
    asks = list(numbered_asks(ledger_asks(_ledger_text(root), args.session)))
    if args.comment_url and (not n or not re.fullmatch(re.escape(_repo_url(root)) + r'/pull/' + re.escape(n) +
                                   r'#(?:issuecomment-|discussion_r|pullrequestreview-)\d+', args.comment_url)):
        raise ValueError('comment URL must identify feedback on this exact project PR')
    matches = [a for a in asks if needs_source_matches(row, a, root) and
               (a[3] == args.ask_id if args.ask_id else mentions_feedback_url(a[2], args.comment_url))]
    if not matches:
        raise ValueError('handback requires a typed request referencing this item or feedback URL')
    source_id = matches[-1][3]
    if not re.fullmatch(r'https://[^\s()<>]+', args.link):
        raise ValueError('provide a direct HTTPS inspection link')
    head = args.head or ''
    if n and not re.fullmatch('[0-9a-f]{40}', head):  # filled in here; what nobody can read is shown as unknown, never left out
        now_at = live_head(root, n)
        head = now_at if now_at.startswith(head) else ''
        if not head:
            print(f'handback: saved, but the head of #{n} is unknown, and the list says so', file=sys.stderr)
    p = dict(kind=args.kind, ask_id=source_id, comment_url=args.comment_url, head=head, link=args.link)
    if args.kind == 'feedback':
        if not n or not args.changed or not args.inspect:
            raise ValueError('feedback handback needs a PR, --changed and --inspect')
        p.update(changed=' '.join(args.changed.split()), inspect=' '.join(args.inspect.split()))
    elif args.kind == 'decision':
        # Ask once: the choice, your pick, the reply word.
        options = dict(option.split('=', 1) for option in args.option if '=' in option)
        question = ' '.join((args.question or '').split())
        if owner_kind(row.get('owner')) != 'simon' or not question or not options:
            raise ValueError('a decision is his row, with --question and its answers as --option "<reply word>=<what it means>"')
        p.update(options=options, recommend=args.recommend or next(iter(options)), question=question)
    elif not n:
        raise ValueError('merge and close handbacks require a PR')
    old = row.get('needs_you') or {}
    if p == {k:v for k,v in old.items() if k != 'ready_at'}:
        return
    p['ready_at'] = now
    store_add(root, dict(t='update', ts=now, id=args.id, session=args.session, changes={'needs_you':p},
                         evidence='source-linked human handback'))


WORDS_HELP = "his messages behind a row that is put off or handed over: ids of work-ask-..., with commas; \"none: <why>\" when it carries out no ask of his"


def another_agent(owner):
    """Whether a row with this new owner leaves the agent that writes it. A name with another machine on it is somebody else: t7 runs on each."""
    owner, me = (owner or "").strip().lower(), os.environ.get("HC_TERMINAL_ID", "").lower()
    here, tab = record_sync.me().lower(), me.rsplit("/", 1)[-1]
    return bool(owner) and owner not in (me, tab, f"{here}/{tab}", f"{tab}@{here}", "me", "self", "this session") and owner_kind(owner) != "simon"


def link_words(root, row, items, ids, why=""):
    """The row names his messages, or why it needs none, and the file with them whole is written. Says where, what is missing and what else is near. It only
    adds to a link; a reason why it needs none takes a wrong link off. A file that can't be written costs no row and no crash: the row keeps the link."""
    import raw_words
    new = (dict(words=[], no_words=why) if row.get("words") or why != row.get("no_words") else {}) if why else dict(words=ids, no_words="") if set(ids) - set(row.get("words") or ()) else {}
    if new:
        store_add(root, dict(t='shape', id=row['id'], parts=new))
    if ids:
        path, missing = None, []
        try:
            path, missing = raw_words.write(root, row, items, ids)
            print(f"{row['id']}: his {len(ids)} message(s) whole: {path}" if not missing else
                  f"{row['id']}: not on this machine: {len(missing)} of his {len(ids)} messages ({', '.join(missing)}). The row keeps the link; the rest, whole: {path}", file=sys.stderr)
        except (OSError, ValueError) as err:
            print(f"{row['id']}: saved, with the link to his {len(ids)} message(s), but their file is not written ({getattr(err, 'strerror', '') or type(err).__name__}). "
                  f"Don't add it again; when the folder can be written: obligations.py words {row['id']}", file=sys.stderr)
        import orchestrator_log
        orchestrator_log.signal('raw-words', id=row['id'], messages=len(ids), written=bool(path) and not missing)
    if not why and not row.get("no_words") and (close := raw_words.near(row, items, ids)):
        print("\n".join([f"{row['id']}: near and not linked; add what belongs to it with obligations.py words {row['id']} --words <id>:"] + ["  " + c for c in close]), file=sys.stderr)
    elif items and not (ids or why or row.get("no_words")) and row.get("source") in raw_words.BY_HAND and owner_kind(row.get("owner")) != "simon":  # other words, or another language: no shared word finds it
        print(f"{row['id']}: no message of his is linked. Is it an ask of his? obligations.py words {row['id']} --words <id>, or --words \"none: <why>\"", file=sys.stderr)


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("event")
    e.add_argument("kind", choices=KINDS)
    e.add_argument("--text", default="")
    e.add_argument("--pr", default="", help="the PR number; the text becomes '#<N> <kind> <sha>'")
    e.add_argument("--sha", default="")
    e.add_argument("--root", help="accepted for symmetry; events are machine-wide")
    d = sub.add_parser("due")
    d.add_argument("ledger")
    o = sub.add_parser("open")
    o.add_argument("--root")
    o.add_argument("--all", action="store_true")
    o.add_argument("--json", action="store_true")
    o.add_argument("--session", default="")
    heard = sub.add_parser("findings", help="what other agents wrote to a chat here in the last 48 hours, whole")
    heard.add_argument("ids", nargs="*")
    heard.add_argument("--root")
    ad = sub.add_parser("add")
    ad.add_argument("item")
    ad.add_argument("--next", required=True)
    ad.add_argument("--owner", default="", help="default: this terminal")
    ad.add_argument("--source", default="promise")
    ad.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID", ""))
    ad.add_argument("--task", default="", help="the scheduled task id that resumes this item")
    ad.add_argument("--eta-seconds", type=float, help="expected worker progress interval; silence past twice this is WEDGED")
    ad.add_argument("--after", default="", help="merged:#N[,#M], deployed:#N or landed (the next config landing): wait for it, then due at once")
    ad.add_argument("--due", default="", help="ISO time of the deadline; default: by kind")
    ad.add_argument("--proof", default="", help="what will prove it")
    ad.add_argument("--words", default="", help=WORDS_HELP)
    ad.add_argument("--root")
    rl = sub.add_parser("relayed", help="register a relayed 'Simon asked X', verified against his typed messages")
    rl.add_argument("ask")
    rl.add_argument("--after", default="")
    rl.add_argument("--next", default="")
    rl.add_argument("--transcript", default="", help="default: this session's transcript")
    rl.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID", ""))
    rl.add_argument("--root")
    product = sub.add_parser("product-plan", help="register upfront criterion, telemetry and postdeploy contracts from JSON")
    product.add_argument("--file", required=True)
    product.add_argument("--root")
    product.add_argument('--recover',help='bind postdeploy checks to an externally merged unknown item; never claims upfront coverage')
    product.add_argument("--session", required=True)
    live = sub.add_parser("product-observe", help="verify a criterion against a real promoted-sha production observation")
    live.add_argument("id")
    live.add_argument("--criterion",required=True)
    live.add_argument("--offset",required=True,type=int)
    live.add_argument("--root")
    smoke = sub.add_parser("product-smoke", help="record what a merged PR's Deploy TLDR Smoke lines showed on production")
    smoke.add_argument("pr",type=int)
    smoke.add_argument("--result",required=True,choices=('pass','fail'))
    smoke.add_argument("--evidence",required=True)
    smoke.add_argument("--line",type=int,nargs='+',default=[],help="the numbers of the Smoke lines this reading covers; needed for a pass when there are several")
    smoke.add_argument("--root")
    watch = sub.add_parser("product-watch", help="record one read of the watch a merged PR starts after its deploy")
    watch.add_argument("pr",type=int)
    watch.add_argument("--result",required=True,choices=('pass','fail','not-enough-data'))
    watch.add_argument("--evidence",required=True)
    watch.add_argument("--source",required=True,help="the query or log that was read")
    watch.add_argument("--window",required=True,help="the time window that was read, <from>/<to>")
    watch.add_argument("--class",dest="kind",default="",choices=WATCH_CLASSES,help="required on a fail")
    watch.add_argument("--root")
    held = sub.add_parser("product-hold", help="what holds a revert of this merged PR, read now")
    held.add_argument("pr",type=int)
    held.add_argument("--root")
    nf = sub.add_parser("not-fault", help="a fault row that was no fault: propose it, then a reader in another session judges")
    nf.add_argument("id")
    nf.add_argument("--verdict", choices=("yes", "no"), default="")
    nf.add_argument("--why", default="")
    nf.add_argument("--root")
    nf.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID", ""))
    symptom = sub.add_parser("symptom", help="register the reporter's symptom and the live evidence source")
    symptom.add_argument("item")
    symptom.add_argument("--surface", required=True)
    symptom.add_argument("--live-log", required=True)
    symptom.add_argument("--owner", required=True)
    symptom.add_argument("--required", type=int, help="default: preserve the existing count, or 3 for a new report")
    symptom.add_argument("--root")
    symptom.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID", ""))
    diagnosis = sub.add_parser("diagnose")
    diagnosis.add_argument("id")
    diagnosis.add_argument("--cause", required=True)
    diagnosis.add_argument("--evidence-file", required=True)
    diagnosis.add_argument("--line", type=int, required=True)
    diagnosis.add_argument("--root")
    observation = sub.add_parser("observe")
    observation.add_argument("id")
    observation.add_argument("result", choices=("gone", "recurred"))
    observation.add_argument("--offset", type=int, required=True)
    observation.add_argument("--quote", required=True)
    observation.add_argument("--root")
    wk = sub.add_parser("wake", help="bind an existing obligation to a verified event listener or quota timer")
    wk.add_argument("id")
    wk.add_argument("--kind", choices=("gh-event", "quota"), required=True)
    wk.add_argument("--pid", type=int)
    wk.add_argument("--until", help="ISO expiry for a background gh event listen")
    wk.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID", ""))
    wk.add_argument("--root")
    for name in ("close", "block"):
        c = sub.add_parser(name, description=None if name == "close" else "Say what a row waits for and its next step. It is overdue again after "
                           f"{DEFAULT_WITHIN_H} hours, or with --until at that time. A new next step on a row whose deadline is over sets a "
                           "new one: the time it names, else a day. \"Carried by PR #12.\" in the reason ties an ask of his to that pull request: "
                           "its line on the one list counts it, and the ask wakes when the pull request ends.")
        c.add_argument("ids", nargs="+", help="ids or #N threads; for block, the last word is the reason")
        c.add_argument("--evidence", default="")
        if name == "block":
            c.add_argument("--due", default="", help="ISO time of the new deadline")
            c.add_argument("--until", default="", help="ISO time ahead: quiet until then, overdue one minute later. An ask he typed stays on the daily list, and "
                           "so does what waits for him (--owner simon); after the date that is overdue for the lead of its area. On a merge's row it is the day its "
                           "Smoke line can be read: at most 14 days ahead, and a failed deploy, smoke or watch is told all the same")
            c.add_argument("--question", default="", help="the open question to Simon (its row id) that a part of his message waits for")
            c.add_argument("--words", default="", help=WORDS_HELP)
        if name == "close":
            c.add_argument("--shows", action="append", help="for a part of his message: what the evidence shows for it, in the order of the ids; else the evidence itself")
            c.add_argument("--gone", action="append", metavar="PATH", help="what he removed by hand: looked up on every machine, the result is the proof")
        c.add_argument("--owner", default="")
        c.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID", ""))
        c.add_argument("--root")
    cx = sub.add_parser("context")
    for option in ("root", "session", "producer"):
        cx.add_argument("--" + option, required=True)
    tl = sub.add_parser("told", help="lines a chat was marked as told against those that stand in it; goal: none lost")
    tl.add_argument("--days", type=float, default=1)
    sub.add_parser("hook")
    sub.add_parser("prompt-context")
    sub.add_parser("chat-comment")
    replies = sub.add_parser("answered-input")
    replies.add_argument("ledger")
    hb = sub.add_parser("heartbeat", help="the five stall checks for a driving session; exit 1 on any finding")
    hb.add_argument("--root")
    hb.add_argument("--session", default="")
    hb.add_argument("--terminal", default=os.environ.get("HC_TERMINAL_ID", ""))
    hb.add_argument("--json", action="store_true")
    ak = sub.add_parser("asks", help="one row per typed ask with its verdict; --open lists those with no closing verdict")
    ak.add_argument("--root")
    ak.add_argument("--transcript", help="read the asks from a session transcript (backfill), not the ledger")
    ak.add_argument("--since", help="ISO time; asks before it are skipped")
    ak.add_argument("--open", action="store_true")
    ak.add_argument("--json", action="store_true")
    ix = sub.add_parser("index", help="the ledger of ledgers: every registered ledger, plus --remote machines")
    ix.add_argument("--remote", default="", help="comma-separated hc machine names")
    ix.add_argument("--json", action="store_true")
    ny = sub.add_parser('needs-you')
    ny.add_argument('--root')
    ny.add_argument('--session', required=True)
    ny.add_argument('--changed', action='store_true')
    ny.add_argument('--refresh', action='store_true')
    ny.add_argument('--json', action='store_true')
    ny.add_argument('--observe-only', action='store_true', help=argparse.SUPPRESS)
    hand = sub.add_parser('handback', help='annotate an existing obligation with its human action')
    hand.add_argument('id')
    hand.add_argument('--root')
    hand.add_argument('--session', required=True)
    hand.add_argument('--kind', required=True, choices=('feedback','merge','close','decision'))
    source = hand.add_mutually_exclusive_group(required=True)
    source.add_argument('--ask-id')
    source.add_argument('--comment-url')
    hand.add_argument('--head')
    hand.add_argument('--link', required=True)
    hand.add_argument('--changed')
    hand.add_argument('--inspect')
    hand.add_argument('--option', action='append', default=[], metavar='REPLY=MEANING')
    hand.add_argument('--recommend')
    hand.add_argument('--question', help='decision: the self-contained question, with one line of context')
    rc = sub.add_parser("records", help="open records without an owner, a deadline or in time, and closes without proof")
    rc.add_argument("--root", help="default: every registered store")
    rc.add_argument("--days", type=float, default=1, help="how far back closes are read")
    rc.add_argument("--fill", action="store_true", help="once: write the missing parts of old open rows, deadlines from today on")
    rc.add_argument("--dry-run", action="store_true", help="with --fill: only count")
    dp = sub.add_parser("dropped", help="each part of his messages over a day old with no living owner or no movement")
    dp.add_argument("--root")
    sp = sub.add_parser("split", help="take one sentence out of a part the model did not list, as a part of its own")
    sp.add_argument("id")
    sp.add_argument("sentence")
    sp.add_argument("--root")
    wd = sub.add_parser("words", help="his messages behind a row, whole, in one private file: written on this machine now, its path printed")
    wd.add_argument("id")
    wd.add_argument("--words", default="", help=WORDS_HELP)
    wd.add_argument("--root")
    rr = sub.add_parser("reread", help="put the messages the model never answered for to it again: once a day, three times at most; one it was never asked about after half an hour")
    rr.add_argument("--root")
    ss = sub.add_parser("status", help="the explicit full inventory check: one markdown row per pending task by priority")
    ss.add_argument("--root")
    ss.add_argument("--plan", help="default: the workspace's active dashboard plan")
    ss.add_argument("--session", default="")
    ss.add_argument("--max", type=int, default=STATUS_MAX)
    ss.add_argument("--json", action="store_true")
    st = sub.add_parser("stats")
    st.add_argument("ledgers", nargs="*", help="default: every ledger the hooks registered")
    a = ap.parse_args(argv)
    record_sync.WAIT = a.cmd not in ('hook', 'prompt-context', 'context', 'event', 'chat-comment', 'answered-input')
    if a.cmd in ('product-plan','product-observe','product-smoke','product-watch','product-hold'):
        try:
            root = Path(a.root).resolve() if a.root else _root(None)
            if a.cmd=='product-plan':
                print(product_plan(root,json.loads(Path(a.file).read_text()),a.session,a.recover))
            elif a.cmd=='product-smoke':
                print(product_smoke(root,a.pr,a.result,a.evidence,lines=a.line))
            elif a.cmd=='product-watch':
                print(product_watch(root,a.pr,a.result,a.evidence,a.source,a.window,a.kind))
            elif a.cmd=='product-hold':
                why = product_hold(root,a.pr)
                print('on hold: '+why if why else 'no hold')
                return 1 if why else 0
            else:
                print(json.dumps(product_observe(root,a.id,a.criterion,a.offset)))
            return 0
        except (OSError,KeyError,ValueError,RuntimeError,subprocess.SubprocessError) as exc:
            ap.error(str(exc))

    if a.cmd == "told":
        told, here, waits, only, lost = told_lines(a.days)
        print(f"told {told}, in the chat {here}, waiting for its next message {waits}, only counted {only}, lost {sum(lost.values())}"
              + "".join(f"\n  {chat}: {count}" for chat, count in sorted(lost.items(), key=lambda kv: -kv[1])))
        return 0
    if a.cmd == "context":
        print(quiet_context(a.root, a.session, a.producer, [v for v in sys.stdin.read().splitlines() if v.strip()]))
        return 0
    if a.cmd == "event":
        if a.pr:
            a.text = (f"#{a.pr.lstrip('#')} {a.kind} {a.sha} " + a.text).strip()
        if not a.text:
            ap.error("event needs --text or --pr")
        print(json.dumps(event(a.kind, a.text)))
        if a.kind == "merged":  # the merge is the moment its worktree, refs and worker become removable
            m = re.search(r"#([0-9]+)", a.text)
            if m:
                import decision_ledger
                decision_ledger.close_replaced_in_background(Path(_root(os.getcwd())), m.group(1))
            try:
                subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "session-reaper.py"), "kick",
                                "--repo", str(_root(os.getcwd())), "--pr", m.group(1) if m else "0"],
                               capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
            except Exception:  # noqa: BLE001 - cleanup never fails the event
                pass
        return 0
    if a.cmd == 'chat-comment':
        payload = json.load(sys.stdin)
        comment = chat_comment(payload.get('prompt') or '', payload.get('transcript_path') or '')
        if comment is None:
            return 1
        print(comment)
        return 0
    if a.cmd == "answered-input":
        payload = json.load(sys.stdin)
        try:
            clear = reconcile_replies(_root(payload.get('cwd')), Path(a.ledger).read_text(), payload)
        except StoreContention:
            print("receipt store busy", file=sys.stderr)
            return 0
        except (OSError, ValueError):
            clear = False
        return 0 if clear else 1
    if a.cmd in ("hook", "prompt-context"):
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            return 0
        if not isinstance(payload, dict):
            return 0
        if os.environ.get("AGENT_DELEGATED_WORKER") == "1" and payload.get("hook_event_name") != "Stop":
            return 0
        try:
            out = prompt_context(payload) if a.cmd == "prompt-context" else hook(payload)
        except Exception as exc:
            print("obligations hook deferred:", type(exc).__name__, file=sys.stderr)
            return 0
        if out:
            print(out)
        return 0
    if a.cmd == 'symptom':
        if (a.required is not None and a.required < 1) or not all(x.strip() for x in (a.item, a.owner, a.surface)):
            raise SystemExit('a symptom, owner, surface and positive observation count are required')
        root = _root(a.root, explicit=True)
        ident = symptom_id(a.session, a.item)
        with store_lock(root):
            old = store_state(root)[0].get(ident, {})
            required = a.required if a.required is not None else old.get('required', 3)
            if (old.get('surface'), old.get('live_log'), old.get('required')) == (
                    a.surface, str(Path(a.live_log).resolve()), required):
                if old['owner'] != a.owner:
                    append_locked(root, dict(t='reowner', id=ident, owner=a.owner))
                    old['owner'] = a.owner
                print(json.dumps(old))
                return 0
            row = dict(t='open', id=ident, source='symptom', session=a.session, item=a.item,
                       surface=a.surface, owner=a.owner, live_log=str(Path(a.live_log).resolve()),
                       required=required, pr='', next='Verify consecutive live observations on '+a.surface)
            print(json.dumps(append_locked(root, row)))
        return 0
    if a.cmd == 'not-fault':
        print(not_a_fault(_root(a.root, explicit=True), a.id, a.session, a.verdict, a.why))
        return 0
    if a.cmd in ('diagnose', 'observe'):
        print(json.dumps(live_event(_root(a.root, explicit=True), a)))
        return 0
    if a.cmd == "heartbeat":
        out = heartbeat(_root(a.root, explicit=True), a.session, a.terminal)
        print(json.dumps(out) if a.json else "\n".join(out["findings"]) or
              f"heartbeat: {len(out['open'])} open, {len(out['moving'])} moving, no stall")
        return 1 if out["findings"] else 0
    if a.cmd == "wake":
        root = _root(a.root, explicit=True)
        snap = ObligationSnapshot(root, a.session)
        wake = {"kind": a.kind}
        if a.kind == "gh-event":
            wake.update(pid=a.pid, identity=_listener_identity(a.pid, snap), expires=_local(a.until or "") or 0)
            if not wake["identity"] or wake["expires"] <= snap.now:
                raise SystemExit("wake: needs a live gh event listen pid and a future --until")
        elif not armed_wake({"id": a.id, "wake": wake}, snap):
            raise SystemExit("wake: this session has no pending checkpoint behind a live quota timer")
        store_add(root, {"t": "update", "id": a.id, "session": a.session, "changes": {"wake": wake},
                         "evidence": "verified " + a.kind})
        print("wake bound: " + a.id)
        return 0
    if a.cmd == "asks":
        root = _root(a.root, explicit=True)
        text = _ledger_text(root)
        asks = transcript_asks(a.transcript) if a.transcript else ledger_asks(text, follow_up=True)
        since = _local(a.since) if a.since else 0
        rows = [r for r in ask_verdicts([x for x in asks if x[0] >= since], text, overrides=store_state(root)[1]) if not a.open or not r["closed"]]
        if a.json:
            print(json.dumps(rows))
        else:
            import datetime as dt
            for r in rows:
                print(f"- {dt.datetime.fromtimestamp(r['ts']).strftime('%d %b %H:%M')} [{r['verdict']}] {r['ask'][:200]}")
            print(f"{len(rows)} ask(s)" + (" with no closing verdict" if a.open else ""))
        return 1 if a.open and rows else 0
    if a.cmd == "split":
        print(json.dumps(split_part(_root(a.root, explicit=True), a.id, a.sentence)))
        return 0
    if a.cmd == "words":
        import raw_words
        root = _root(a.root, explicit=True)
        items = store_state(root)[0]
        if a.id not in items:
            items = raw_words.record(root)
        if a.id not in items:
            raise SystemExit(f"words: no row {a.id}")
        said = raw_words.named(a.words)
        words = raw_words.needed(items[a.id], items, said)
        link_words(root, items[a.id], items, words, said[1] if raw_words.NOT_HIS in said and not words else "")
        return 0
    if a.cmd == "reread":
        import fcntl
        root = _root(a.root, explicit=True)
        with (Path(root) / '.context/obligations.reread.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0  # one is running
            print(read_again(root))
        return 0
    if a.cmd == "dropped":
        counts = {}
        lines = dropped_text(_root(a.root, explicit=True), counts=counts)
        print("\n".join([*lines, f"parts without an owner or movement: {counts['dropped']}",
                         f"parts dated by a living owner: {counts['dated']}"]))
        return 0
    if a.cmd == "records":
        for root in [_root(a.root, explicit=True)] if a.root else store_roots():
            if a.fill:
                print(root, json.dumps(fill_records(root, dry=a.dry_run)))
            else:
                print(root, json.dumps(record_counts(root, a.days)))
        return 0
    if a.cmd == 'handback':
        try:
            root = _root(a.root, explicit=True)
            add_needs_handback(root, a)
            refresh_needs_in_background(root, a.session)
        except ValueError as exc:
            ap.error(str(exc))
        return 0
    if a.cmd == 'needs-you':
        root = _root(a.root, explicit=True)
        rows, unknown = needs_view(root, a.session, refresh=a.refresh)
        if a.observe_only:  # a background refresh: the kept view is its whole result
            return 0
        rendered = needs_text(rows, unknown)
        offered = needs_footer(root, a.session, rendered, human=not a.changed)
        if not a.changed or offered:
            print(json.dumps(dict(rows=rows, incomplete=unknown)) if a.json else rendered)
        return 0
    if a.cmd == "status":
        root = _root(a.root, explicit=True)
        rows = status(root, a.plan, a.session, a.max)
        if not a.json and (down := audit_down(root)):
            print(down)
        print(json.dumps(rows, default=str) if a.json else render_status(rows, a.max))
        if not a.json:
            sup = _supervisor_line()
            if sup:
                print(sup)
        return 0
    if a.cmd == "index":
        rows = index([m for m in a.remote.split(",") if m])
        print(json.dumps(rows, default=str) if a.json else render(rows, 0))
        return 0
    if a.cmd == "relayed":
        root = _root(a.root, explicit=True)
        transcript = a.transcript or session_transcript(a.session, root)
        print(json.dumps(register_relayed(root, a.session, a.ask, transcript, a.after, a.next)))
        return 0
    if a.cmd == "findings":
        for r in recent_findings(_root(a.root, explicit=True)):
            if not a.ids or r['id'] in a.ids:
                print(told_whole(r))
        return 0
    if a.cmd in ("open", "add", "close", "block"):
        root = _root(a.root, explicit=True)
        if a.cmd == "open":
            rows, old = collect(root, _ledger_text(root), a.session, include_old=a.all, everywhere=True)
            if not a.json and (down := audit_down(root)):
                print(down)
            print(json.dumps(rows, default=str) if a.json else render(rows, old))
            return 1 if any(r["status"] == "overdue" for r in rows) else 0
        if a.cmd == "add":
            if a.source == "symptom":
                raise SystemExit("use symptom to bind the live surface and owner")
            after = parse_after(a.after, a.item)
            named = PR_RE.search(a.item)
            facts = _pr_facts(root, (after or {}).get("prs") or ([named.group(1)] if named else []))
            never = [n for n in (after or {}).get("prs") or [] if facts.get(n, [""])[0] == "CLOSED"]
            if never:
                raise SystemExit(f"add: #{never[0]} was closed without a merge, so what waits for it never comes due: name the pull request that replaced it, or a --due")
            if not after and named and facts.get(named.group(1), [""])[0] in ("MERGED", "CLOSED"):
                print(f"add: #{named.group(1)} has ended already; this row stays open until it is closed", file=sys.stderr)
            row = {"t": "open", "id": "p" + uuid.uuid4().hex[:6], "source": a.source,
                   "session": a.session, "task_id": a.task, "eta_seconds": a.eta_seconds,
                   "owner": a.owner, "item": a.item, "next": a.next, "pr": (
                       "" if after else PR_RE.search(a.item).group(1) if PR_RE.search(a.item) else "")}
            row.update({k: v for k, v in (("due", _iso(a.due)), ("proof", a.proof)) if v})
            if row.get("due", 0) > _now():
                row["next_check_at"] = row["due"]  # a day was named, so nobody is asked for proof before it
            if after:
                row["after"] = after  # its PR merging fires it; a pr field would drop it on that merge
            import raw_words
            said, words, items = raw_words.named(a.words), [], {}
            if passed_on := a.due or a.after or a.words or another_agent(a.owner):
                try:
                    items = store_state(root)[0]
                except Exception as err:  # noqa: BLE001 - a record that can't be read never stops ordinary work
                    print(f"add: his messages can't be read here ({type(err).__name__}), so none is looked up", file=sys.stderr)
                words = raw_words.needed(row, items, said)
            row.update({k: v for k, v in (("words", words), ("no_words", said[1] if raw_words.NOT_HIS in said else "")) if v})
            written = store_add(root, row)
            print(json.dumps(written))
            if passed_on:
                link_words(root, row, items, words)
            return 0
        ids, why = (a.ids[:-1], a.ids[-1]) if a.cmd == "block" and len(a.ids) > 1 else (a.ids, a.evidence)
        if a.cmd == "close" and a.gone:
            why = '. '.join(x for x in (gone_everywhere(a.gone), why) if x)
        if not why:
            raise SystemExit(f"{a.cmd} needs " + ("--evidence <sha|#PR|link|what proves it>" if a.cmd == "close"
                                                   else "a reason after the ids"))
        items, notes = store_state(root)
        weak = next((w for i in ids if a.cmd == 'close' and why.strip().lower() != NO_ASK and (w := unproven(why, items.get(i)))), '')
        if weak:
            print(f'close: saved, but {weak}. Say what shows it: {PROOF}', file=sys.stderr)
        parts = [o for i in ids for o in items.values() if 'part' in o and i in (o['id'], '#' + (o['pr'] or '-'))]
        said_of = NO_ASK if why.strip().lower() == NO_ASK else why
        if a.cmd == 'close' and said_of == NO_ASK:
            for p in parts:
                if unread(p):
                    raise SystemExit(f'close: "{NO_ASK}" closes no message that was never read for its asks, and {p["id"]} was not ({unread(p)}). Read it and say what you found')
                if not p.get('unlisted'):
                    raise SystemExit(f'close: "{NO_ASK}" closes only what the model did not list, not {p["id"]}: close it with {PROOF}')
        shows = {p['id']: (a.shows or [])[n] if n < len(a.shows or []) else said_of for n, p in enumerate(parts)} if a.cmd == 'close' else {}
        if a.cmd == 'block' and a.question and not all(asks_him(items, p, a.question) for p in parts):
            print(f'block: saved, but {a.question} is no open question to him that was asked after this part, so it counts as dropped', file=sys.stderr)
        if a.cmd == 'close' and any(items.get(i, {}).get('source') == 'symptom' for i in ids):
            raise SystemExit('symptom closure requires consecutive live observations via observe; a report that was no fault: obligations.py not-fault <id>')
        if a.cmd == 'close' and any(items.get(i, {}).get('source') == 'product' for i in ids):
            # The journal ignores such a row, so it printed as closed and the check stayed open (2026-12-22).
            raise SystemExit('a PR check closes on its deploy, smoke and watch: product-smoke or product-watch <PR> --result pass|fail --evidence "..."')
        named = lambda i: [o for o in items.values() if i == '#' + str(o.get('pr', ''))] if i.startswith('#') else [items.get(i, {})]
        if a.cmd == 'block' and not a.owner and any(
                (hits := named(i)) and all(o.get('source') == 'product' for o in hits) for i in ids):
            raise SystemExit('a PR check is held only by who watches it: add --owner <terminal>')
        until = until_time(a.until, _now()) if a.cmd == 'block' and a.until else None
        if until and any((hits := named(i)) and all(o.get('source') == 'product' and o.get('criteria') for o in hits) for i in ids):
            raise SystemExit('block: a PR check with a frozen plan follows the times of its criteria, so --until holds nothing there')
        if until and any(o.get('source') == 'product' for i in ids for o in named(i)):
            longest = _sibling('ask_audit', 'ask_audit.py').UNSEEN_MAX_S
            if until - _now() > longest:
                raise SystemExit(f'block: a PR check is dated at most {longest // 86400} days ahead, not {a.until!r}: read it then and date it again')
        import raw_words
        behind, said = {}, raw_words.named(a.words) if a.cmd == 'block' else []
        for o in {o['id']: o for i in ids for o in named(i) if o.get('state') in ('open', 'blocked')}.values() if a.cmd == 'block' else ():
            if a.words or a.until or a.due or a.owner and a.owner != o.get('owner') and owner_kind(a.owner) != 'simon':  # put off, or handed over
                behind[o['id']] = (o, raw_words.needed(o, items, said))
        for i in ids if a.cmd == 'block' else ():
            if items.get(i, {}).get('source') == 'product' and items[i].get('state') == 'closed':  # its state follows its release: a note changes nothing
                print(f'block: saved, but {i} is closed already: nothing waits on it', file=sys.stderr)
        for i in ids + [p for p in shows if p not in ids]:  # "#N" closes its other rows, and each part of his by its own id
            row = {"t": a.cmd, "id": i, "evidence": why, "reason": why, "session": a.session}
            if a.cmd == "block" and items.get(i, {}).get("source") == "symptom":  # the list names who put a fault off
                row["put_off_by"] = os.environ.get("HC_TERMINAL_ID") or (os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or "")[:8]
            if a.owner or a.cmd == "block" and a.question:
                row["owner"] = a.owner or "simon"
            if a.cmd == "close" and i.startswith("#") and merge_only(why):
                row["merge"] = True  # a merge closes what the merge was: its promises and follow-ups stay
            if a.cmd == "block" and a.question:
                row["question"] = a.question
            if i in shows:
                row["shows"] = shows[i]
            if a.cmd == "close" and why.strip().lower() != NO_ASK and any(unproven(f'{why} {shows.get(i, "")}', o) for o in named(i) if 'part' in o or o.get('source') in HIS_ASKS or not o and i.startswith('ask-')):
                row["no_proof"] = True
            if a.cmd == "block" and a.owner and parts and owner_alive(a.owner, live_terminals()) is True and all(
                    ' '.join(why.lower().split()) != ' '.join(str(p.get('next') or '').lower().split()) for p in parts if i in (p['id'], '#' + (p['pr'] or '-'))):
                row["moves"] = True  # only a named owner that lives and a new next step move a part of his message
            if a.cmd == "block" and a.due:
                row["due"] = _iso(a.due)
            quiet = until or a.cmd == "block" and not a.due and next((t for o in named(i) if (t := new_step_until(o, notes.get(i, {}), why, _now()))), None)
            if quiet:
                row["until"] = quiet
                if not until:
                    row["by_step"] = True
            print(json.dumps(store_add(root, row)))
        for o, words in behind.values():
            link_words(root, o, items, words, said[1] if raw_words.NOT_HIS in said and not words else '')
        return 0
    if a.cmd == "stats":
        paths = [Path(p) for p in (a.ledgers or registered()) if Path(p).exists()]
        receipts = {}
        for path in paths:
            receipts.update({k:v for k,v in store_state(path.parent.parent)[1].items() if v.get('t') == 'answer'})
        print(json.dumps(stats([p.read_text(encoding='utf-8') for p in paths], events(), overrides=receipts)))
        return 0
    try:
        text = Path(a.ledger).read_text(encoding="utf-8")
    except OSError:
        return 0
    register(Path(a.ledger).resolve())
    rows = due(text, events())
    for line, why in rows:
        print(f"{line}   [{why}]")
    return 1 if rows else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
