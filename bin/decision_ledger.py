#!/usr/bin/env python3
"""
A durable ledger of the decisions Simon types ("merge it when you're done", "not 1528, the one you're
working on now", "hold"), so a merge order that describes work instead of naming a PR number still binds to
the PR that work becomes, and a logged order is carried out without being told twice.

WHY: on 28 Nov 2026 "ok when you're done auto merge", "no not <A>, the one you're working on now" and "ie the
new rule after the split" were typed while a PR did not exist yet. The merge guard saw only a number and the
messages, so it could not connect the order to the PR that opened later, and Simon had to repeat it.

WHAT IT DOES (one engine, hook events, no daemon):
  UserPromptSubmit  a cheap prefilter (merge, land, ship, push, deploy, hold, wait, stop, cancel, go, ok, yes,
                    don't, or an order still waiting for its PR) gates ONE Haiku step (bin/haiku_judge.py kind decision-extract) that reads the
                    message, the agent's last reply and the open PRs and extracts decisions: action, target
                    (a PR number, else the described work verbatim), exclusions, condition, quote. They are
                    appended to <project>/.context/decisions.jsonl. A later hold or cancel supersedes. Then it
                    surfaces every logged merge decision that is ready to carry out.
                    An explicit typed order naming a PR ("merge #1877 and #1735", "merge if ready <url>",
                    bin/typed_messages.py explicit_order) is logged with no model step, one decision per PR,
                    with the head the PR had then; the Haiku step adds only what that rule cannot read.
  Prompt / start    binds descriptive decisions to PRs that now exist (kind decision-bind), supplies changed
                    instructions as quiet context, and follows each queued
                    merge: MERGED marks it executed; a PR the merge queue ejected (open, no queue entry) puts
                    the order back to pending for the next prompt; CLOSED moves the order to the PR
                    GitHub reports replacing it (carry: same repo, author and title tickets, body "Replaces #N"),
                    else cancels it.
  Re-affirm         "merge the ones that I've asked you to merge" (typed, no numbers) re-arms this session's open
                    or carried orders (reaffirm); it creates no order and binds to no PR.
  PostToolUse Bash  `gh pr merge N` marks the decisions for N queued, never executed: only a PR GitHub
                    reports MERGED is executed (2026-12-07: orders for #1877 and #1778, given three times each,
                    were spent by queue runs the queue then ejected). That starts `close-replaced` apart from the
                    hook: the older PRs it replaced close through `supersede`, or stay open with one note.

TRUST: only this engine, from a typed prompt, writes decisions; bin/reply_watch.py adds one kind, a
delegated-choice decision, only when a harness-observed teammate reply equals an option Simon typed for that
teammate (references/planning-and-tracking.md § Reply watches). Every line carries an HMAC (a key under
state/, mode 600) and a line that fails it is ignored. A determined agent can read the key, so this blocks a mistake or a copied line, not an attacker.

RELAY (a decision Simon typed in the Orchestrator reaching the worker it dispatched, on any machine): the
Orchestrator runs `forward <id> --repo <owner/name>` on a decision in ITS ledger (so only one the hook logged
from his typed prompt), which prints a token signed with the relay key (state/decision-relay.key, mode 600,
the same file on each of his registered machines: `relay-key-sync`). On the worker's machine `receive` reads
the token on stdin, verifies it and appends it to state/decision-relays.jsonl; the receiving journal
exposes relayed_for(#N, repo): the newest valid, unexpired relay for that PR and repo is a merge. A relayed
hold supersedes it. Relayed TEXT (an <hc> quote of his words) is never an order; only a verified token is
(2026-12-03: Simon repeated a merge order 4 times because a worker's guard refused the relayed quote).

Fails open on extraction errors (prints nothing, exits 0); the guard's use of it fails closed as before.
In a delegated worker's chat (AGENT_DELEGATED_WORKER=1) his typed words reach its parent and a hold in them holds; they order nothing (worker_words).
CLI: list | cancel <id> [--reason "..."] | quote <id>
[--root DIR]. `quote` prints a live merge
order's words (order_quote), the waiver text intent-ledger.sh gate accepts as "[order <id>]".
Env: DECISION_LEDGER_HOME (key dir, default ~/.agents/state), DECISION_LEDGER_NOW (ISO clock, tests).
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import fcntl
import hashlib
import heapq
import hmac
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

STORE = Path(".context") / "decisions.jsonl"
BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import atomic_file  # noqa: E402
import record_sync  # noqa: E402

DECISION_WORDS = re.compile(
    r"\b(?:merg\w*|land\w*|ship\w*|push\w*|deploy\w*|hold|wait|stop|cancel\w*|go|ok(?:ay)?|yes|approve\w*"
    r"|don'?t|do not|auto|(?:keep|leave) (?:it|this|that) (?:off|disabled))\b", re.I)
ACTIONS = {"merge", "hold", "cancel", "approve"}
HAIKU_S = 8.0

SRE_CLASS = re.compile(r'\bsre[- ](?:(?:bot|agent)(?:[- ]fix(?:es)?)?|fix(?:es)?)\b', re.I)
PATH_GLOB = re.compile(r'(?<![\w/])(?:\.[\w-]+|[\w-]+)/(?:[\w.*?/-]+)')
FINITE = re.compile(r'#\d+|/pull/\d+|\bpr\s*\d+|\b(?:merge|land)\s+\d{3,6}\b|\b(?:these|those|(?:this|the current) (?:release|incident|batch|pr|pull request)|all (?:\d+|two|three|four|five))\b', re.I)
CONTROL = re.compile(r'(?:please\s+)?(?:hold|cancel)\s+(?:the\s+)?(all standing orders|s-[0-9a-f]{12})[.!]?$', re.I)


def sensitive(text):
    from config_events import SCRUB
    return any('[secret]' in mask and pattern.search(text) for pattern, mask in SCRUB) or bool(
        re.search(r'\b(?:password|api[_-]?key|access[_-]?token|secret)\s*[:=]\s*\S+', text, re.I))


def clauses(message):
    parts = re.split(r'(?<=[.!?])\s+|[;\n]+|\s+and\s+(?=(?:always|never|hold|cancel)\b|merge\s+(?:#?\d+\b|https?://))',message,flags=re.I)
    out = []
    for part in (part.strip() for part in parts if part.strip()):
        if out and re.match(r'^(?:after|once|when|if|before|except|excluding|unless|only|until|expires?|for (?:this|the next)|ask me before|with my approval)\b',part,re.I):
            out[-1] = out[-1].rstrip('.!') + ' ' + part
        else:
            out.append(part)
    return out


def directive_clauses(message):
    """Return complete typed directives for native standing and numbered controls."""
    if not message or sensitive(message):
        return []
    # Preserve event provenance without interpreting examples, quoted dialogue or code as directives.
    message = re.sub(r"(`{3,}|~{3,}).*?(?:\1|\Z)|^[ \t]*>.*?$", " ", message, flags=re.S|re.M)
    message = re.sub(r'“[^”]*”|"[^"]*"', " ", message)
    if re.search(r"\b(?:for example|example(?:s)?|hypothetical)\s*:", message, re.I):
        message = re.split(r"\b(?:for example|example(?:s)?|hypothetical)\s*:", message, maxsplit=1, flags=re.I)[0]
    return [part for part in clauses(message) if not part.endswith('?')]


def standing_policy(text):
    """Match one complete directive. Unrecognized constraints never widen a merge grant."""
    if sensitive(text) or len(clauses(text)) != 1:
        return None
    flat = ' '.join(typed_only(text).lower().replace('’', "'").split()).rstrip('.!')
    if (not flat or flat.endswith('?') or FINITE.search(flat)
            or re.match(r"(?:never|do not|don't)\s+(?:hold|cancel|stop)\b", flat)):
        return None
    if re.search(r'\b(?:example|hypothetically|suppose|i said|you said)\b', flat):
        return None
    # A subsequent approval or timing condition has no automatic attestation here.
    qualified = re.split(r'\s+(?:after|once|when|if|before)\b', text, maxsplit=1, flags=re.I)
    if len(qualified)==2:
        base = standing_policy(qualified[0].rstrip('.!'))
        if base and base['action'] in ('merge','hold'):
            return {**base,'action':'hold'}
    # Recognize restricted paths before interpreting the subject or verb.
    original = ' '.join(typed_only(text).split()).rstrip('.!')
    parts = re.split(r'\s+(except|excluding)\s+', original, maxsplit=1, flags=re.I)
    include, sep, exclude = parts if len(parts)==3 else (original,'','')
    import monitoring_only
    def paths(part):
        return [m[0].rstrip('.') for m in PATH_GLOB.finditer(part)]
    allowed, denied = paths(include), paths(exclude)
    if (allowed and monitoring_only.validate_globs(allowed,'paths') or
        sep and (not denied or monitoring_only.validate_globs(denied,'exclude') or
                 re.sub(r'\band\b|[\s,`]+', '', PATH_GLOB.sub('', exclude)))):
        return None
    # Replace recognized nouns with tokens and require the entire directive to match.
    subject = PATH_GLOB.sub('PATH', SRE_CLASS.sub('SRE', include.lower())).replace('`', '')
    scope_re = r'(?:SRE(?: fixes)?(?: (?:in|under|within) PATH(?: (?:and )?PATH)*)?|(?:changes? (?:in|under|within) )?PATH(?: (?:and )?PATH)*)'
    prefix = r'(?:(?:please|remember that|from now on) )*'
    positive = (r'(?:(?:always|automatically) (?:auto[- ]?)?merge (?:only |all |every )?|(?:auto[- ]?)?merge (?:all |every ))'+scope_re+
                r'|(?:all |every )'+scope_re+r' (?:are|should|must|will) (?:be )?(?:automatically )?(?:auto[- ]?)?merged?')
    negative = r'(?:never |do not |don\x27t |hold |cancel |stop |always ask me before )'
    if (SRE_CLASS.search(flat) or allowed) and (
            re.fullmatch(prefix+'(?:'+positive+')', subject) or
            re.match(prefix+negative,subject) and re.search(r'\b(?:merg\w*|automerge|hold|cancel)\b',subject)):
        hold = bool(re.match(prefix+negative, subject))
        scope = {'class': 'sre-bot-fixes' if SRE_CLASS.search(flat) else 'path-scoped changes'}
        if allowed:
            scope['paths'] = allowed
        if denied:
            scope['exclude'] = denied
        return dict(action='hold' if hold else 'merge',scope=scope,enforcement='project monitoring validation bar')

    if (SRE_CLASS.search(flat) or allowed) and re.search(r'\bask me before merg|\bwith my approval\b',flat):
        scope = {'class':'sre-bot-fixes' if SRE_CLASS.search(flat) else 'path-scoped changes'}
        if allowed:
            scope['paths']=allowed
        if denied:
            scope['exclude']=denied
        return dict(action='hold',scope=scope,enforcement='project monitoring validation bar')

    # Generic standing instructions are display-only. A finite instruction with a
    # universal condition ("when every check passes") must still reach extraction.
    if re.fullmatch(r"i (?:do not|don'?t) want to be asked to .+", flat):
        if re.search(r"\b(?:this|that|these|those|today|tonight|tomorrow|now|once|until|unless|when|while|if|before|after)\b", flat):
            return None
        return dict(action='policy', scope={'class': 'human hand-back'}, enforcement='shared rule + prompt hook')
    directive, remembered = re.subn(r'^remember\s+(?:that\s+)?', '', flat, count=1)
    if remembered:
        # An ambiguous reminder supplies no lasting instruction. A directive can
        # state its recurrence, or describe a standing priority, route or obligation.
        recurring = re.match(r'^(?:to )?(?:always|never|every|whenever|from now on|as a rule|by default)\b', directive)
        noun = r"[a-z][\w'-]*(?: [a-z][\w'-]*){0,5}"
        relation = re.fullmatch(r"(?P<subject>" + noun + r") (?:first|via .+|(?:go|belong) (?:in|into|to) .+|(?:must|should) .+)", directive)
        if not recurring:
            if not relation:
                return None
            subject = relation["subject"]
            if (re.match(r"^(?:about|how|whether|he|she|they)\b", subject)
                    or re.search(r"\b(?:said|told|asked|reported|used to)\b", subject)):
                return None
        deadline = (r"\b(?:until|through|expires?(?: on)?)\s+(?:\d{4}-\d{2}-\d{2}|"
                    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2})\b")
        if re.search(r"\b(?:today|tomorrow|tonight|just once)\b", directive) or re.search(deadline, directive):
            return None
        flat = directive
    elif not re.match(r'^(?:always|never(?!\s+mind\b)|from now on|stop asking me)\b',flat) and not re.fullmatch(r'(?:use )?remotes? first', flat):
        return None
    kind = ('human hand-back' if re.search(r'\b(commands?|shell)\b|stop asking me.*\brun\b', flat) else
            'machine placement' if 'remote' in flat and 'first' in flat else
            'setup learnings' if 'setup' in flat and 'learning' in flat else
            'secret hand-off' if re.search(r'\b(secret|clipboard|paste)\b', flat) else flat[:160])
    return dict(action='policy',scope={'class':kind},enforcement='shared rule + prompt hook')


def standing_clause(text):
    """Keep scoped open-ended wording off the finite-order path even if its limits are unsupported."""
    if FINITE.search(text):
        return False
    return (standing_policy(text) is not None or CONTROL.fullmatch(text) is not None
            or bool(re.search(r'\b(?:cancel|hold)\b.*(?:all standing orders|s-[0-9a-f]{12})', text, re.I))
            or bool((SRE_CLASS.search(text) or PATH_GLOB.search(text))
                    and re.search(r'\b(?:all|every|always|never|from now on)\b', text,re.I)
                    and re.search(r'\b(?:auto[- ]?)?merg\w*\b', text,re.I)))


# He dictates on without a stop: "merge <link> and <link> the sre bot needs a fix ..." is an order, then a second sentence.
RUN_ON = re.compile(r'\s+(?=(?:also\s+)?the\s+sre[- ](?:bot|agent)\s+(?:needs|should|must|has to)\b)', re.I)
# A second sentence that points back, names a PR, sets a time or holds anything may restrict the order before it: the whole
# clause drops, as it did before. "only hold off on ..." states what the bot should do.
TIED_BACK = re.compile(r"\b(?:it|this|that|them|these|those|first|before|after|until|unless|once|when|if|wait|then|not|yet|never|stop|cancel)\b"
                       r"|\b(?:do|does|is|should|can|wo)n['\u2019]?t\b|\bdo not\b|(?<!only )\bhold\b|/pull/|#\d|\b\d{3,}\b", re.I)


def finite_merge_text(text):
    """Keep independent finite clauses and vetoes; scoped merge prose cannot authorize an ordinary PR."""
    if not (SRE_CLASS.search(text) or PATH_GLOB.search(text)):
        return text
    parts = clauses(text)
    keep = []
    for clause in parts:
        merge = re.search(r'\b(?:auto[- ]?)?merg\w*\b', clause, re.I)
        veto = re.match(r"^(?:please\s+)?(?:hold|cancel|stop merging|never merge|do not merge|don't merge)\b", clause, re.I)
        if not merge or veto or not (SRE_CLASS.search(clause) or standing_clause(clause)):
            keep.append(clause)
            continue
        head, *tail = RUN_ON.split(clause, maxsplit=1)
        if tail and FINITE.search(head) and not SRE_CLASS.search(head) and not standing_clause(head) and not TIED_BACK.search(tail[0]):
            keep.append(head)
    return text if keep == parts else ' '.join(keep)


def class_merge_quote(quote):
    """A stored positive receipt must itself be an ordinary permission to authorize a finite merge."""
    return standing_clause(quote) or finite_merge_text(quote) != quote


def policy_rows(event):
    message = event.get('message', '')
    if not message or sensitive(message):
        return []
    rows = []
    for index, quote in enumerate(directive_clauses(message)):
        control = CONTROL.fullmatch(quote)
        if control:
            target = control[1].lower()
            rows.append(dict(t='standing-end', id=target, quote=quote, ordinal=index))
        else:
            policy = standing_policy(quote)
            if policy:
                words = ' '.join(quote.split())
                parts = re.split('('+PATH_GLOB.pattern+')',words)
                identity = ''.join(part if i%2 else part.lower() for i,part in enumerate(parts))
                ident = 's-'+hashlib.sha256(identity.encode()).hexdigest()[:12]
                rows.append(dict(t='standing', id=ident, kind='standing', quote=quote, ordinal=index, **policy))
    return rows


# Only native hook invocations share read snapshots; direct guard lookups always verify again.
_HOOK_READS = None


def standing_verified(entry, root):
    import human_record
    key = (str(root), entry.get('sig'))
    if entry.get('sig') and _HOOK_READS is not None and key in _HOOK_READS:
        return _HOOK_READS[key]
    restrictive = entry.get('t')=='standing-end' or entry.get('action')=='hold'
    native = (human_record.verify_standing_event(entry,root,allow_first=True) if restrictive
              else human_record.verify_standing_event(entry,root))
    verified = (native and
                any(all(entry.get(k) == v for k, v in row.items()) for row in policy_rows(entry)))
    if entry.get('sig') and _HOOK_READS is not None:
        _HOOK_READS[key] = verified
    return verified


def numbered_vetoes(event, root):
    if sensitive(event.get('message','')):
        return []
    rows=[]
    token=r'(?:(?:https://github\.com/([\w.-]+/[\w.-]+)/pull/)|#)([1-9]\d*)'
    for index, clause in enumerate(directive_clauses(event.get('message',''))):
        match=re.fullmatch(r"(?:please\s+)?(hold|cancel|do not merge|do not land|don['’]t merge|never merge)\s+"
                           r"(?:prs?\s+)?(.+?)(?:\s+for now)?[.!]?",clause,re.I)
        if not match:
            continue
        targets=match[2]
        remainder=re.sub(token,'',targets,flags=re.I)
        if not re.fullmatch(r'(?:\s|,|\band\b)*',remainder,re.I):
            continue
        for hit in re.finditer(token,targets,re.I):
            where = {}  # a link to another repository holds it there
            if hit[1]:
                import monitoring_only
                where = {'repo':hit[1].lower(),**({} if monitoring_only.origin_slug(root).lower()==hit[1].lower() else {'elsewhere':True})}
            action='cancel' if match[1].lower()=='cancel' else 'hold'
            ident=f"v-{event['event_id']}-{index}-{hit[2]}"
            rows.append(dict(t='decision',id=ident,action=action,kind='native-veto',
                             target=hit[2],target_text='',quote=clause,ordinal=index,**where))
    return rows


def source_cursor(root, session):
    return root/'.context'/'standing-sources'/(hashlib.sha256(session.encode()).hexdigest()[:20]+'.json')


def source_complete(root, entry):
    """The signed forward cursor covers its native source; the independent event verifier proves the grant."""
    try:
        evidence = json.loads(source_cursor(Path(root),entry['session']).read_text())
        if not hmac.compare_digest(str(evidence.get('sig','')), _sig(evidence)):
            return False
        path = Path(entry['transcript'])
        stat = path.stat()
        import human_record
        if (evidence.get('schema')!=human_record.STANDING_SCHEMA or evidence.get('transcript')!=str(path) or evidence.get('identity')!=[stat.st_dev,stat.st_ino]
                or evidence['offset']!=evidence['size'] or evidence['size']>stat.st_size
                or evidence['offset']<entry['source_offset']+entry['source_length']):
            return False
        tail = stat.st_size-evidence['offset']
        if tail > 4<<20:
            return False
        # Tool output often follows a completed scan. A new human frame requires another capture.
        with path.open('rb') as f:
            f.seek(evidence['offset'])
            return not human_record.source_tail_pending(f.read(tail))
    except (OSError,OverflowError,KeyError,TypeError,ValueError):
        return False


def capture_standing(root,payload):
    """Capture only complete native human frames that yield a new directive."""
    import human_record
    session = str(payload.get('session_id') or '')
    path = human_record.transcript_for(session, str(payload.get('transcript_path') or ''))
    if not path:
        return []
    cursor_path = source_cursor(root,session)
    try:
        cursor = json.loads(cursor_path.read_text())
        if cursor.get('transcript')!=path or not hmac.compare_digest(str(cursor.get('sig','')), _sig(cursor)):
            cursor = {}
    except (OSError,AttributeError,ValueError):
        cursor = {}
    terminal = os.environ.get('HC_TERMINAL_ID','')
    deadline = time.monotonic() + 0.250
    events = []
    progress = cursor if isinstance(cursor,dict) else {}
    while True:
        batch, next_page = human_record.standing_page(path,session,root,terminal,progress)
        events.extend(batch)
        if not next_page:
            progress = {}
            break
        previous_offset = progress.get('offset', 0)
        progress = next_page
        if (progress['offset'] >= progress['size'] or progress['offset'] == previous_offset
                or time.monotonic() >= deadline):
            break
    if progress and progress['offset'] < progress['size']:
        recent, _ = human_record.standing_page(path,session,root,terminal,progress,tail=True)
        events.extend(recent)
    pending = []
    for event in events:
        for veto in numbered_vetoes(event,root):
            if human_record.verify_standing_event(event,root,allow_first=True):
                pending.append({**event,**veto})
        for row in policy_rows(event):
            entry = {**event,**row}
            if not standing_verified(entry,root):
                continue
            if row.get('action') == 'merge' and not_his(event['message'], path, str(event.get('ts') or '')):
                continue  # record() shows it; a standing hold still counts
            pending.append(entry)
    added = []
    if pending:
        with store_lock(root):
            try:
                lines = record_sync.lines(root, "decisions")
            except FileNotFoundError:
                lines = []
            seen = set()
            for line in lines:
                try:
                    r = json.loads(line)
                    if (r.get('t') in ('standing','standing-end') or r.get('kind')=='native-veto') and hmac.compare_digest(str(r.get('sig','')), _sig(r)):
                        seen.add((r.get('event_id'),r.get('ordinal'),r.get('id')))
                except (AttributeError,TypeError,ValueError):
                    continue
            for entry in pending:
                key = entry['event_id'],entry['ordinal'],entry['id']
                if key not in seen:
                    _append_locked(root,entry)
                    seen.add(key)
                    added.append(entry)
    if progress and progress!=cursor:
        cursor_path.parent.mkdir(parents=True,exist_ok=True)
        progress = {**progress,'transcript':path}
        progress['sig'] = _sig(progress)
        atomic_file.write_text(cursor_path,json.dumps(progress))
    return added


def active_standing(root):
    import monitoring_only
    slug = monitoring_only.origin_slug(root)
    state = policy_states(root,slug) if slug else replay(root)
    return [d for d in state.values() if d.get('kind')=='standing' and d['status']=='active']


def pinned_class_pr(pr, number, slug, head):
    """The identity a class request needs before a route, login or journal can decide anything."""
    return (isinstance(pr, dict) and str(pr.get('number')) == str(number)
            and str(pr.get('url', '')).lower() == f'https://github.com/{slug}/pull/{number}'.lower()
            and bool(re.fullmatch(r'[0-9a-f]{40}', head or '')) and head == pr.get('headRefOid'))


def _class_lookup(state, number, pr, slug, head, spec, login=""):
    import monitoring_only
    if not pinned_class_pr(pr, number, slug, head):
        return None
    files = pr.get('files')
    inventory = (isinstance(files,list) and files and type(pr.get('changedFiles')) is int
                 and len(files)==pr['changedFiles'] and all(isinstance(f,dict) and
                 isinstance(f.get('path'),str) and monitoring_only._safe_path(f['path']) and
                 f.get('changeType') in monitoring_only.KNOWN_CHANGES for f in files)
                 and len({f['path'] for f in files})==len(files))
    complete = bool(inventory and spec and not monitoring_only.classify(files,pr.get('changedFiles'),spec))
    matches = []
    for order in state.values():
        action = order.get('action')
        if order.get('kind') != 'standing':
            if action in ('hold','cancel') and (order.get('pr')==str(number) or
                    not order.get('pr') and not order.get('target_text')):
                matches.append(order)
            continue
        if order.get('ended_by') and action=='merge':
            order = {**order, **order['ended_by'], 'action':'hold', 'status':'active'}
            action = 'hold'
        if order.get('status')!='active' or action not in ('merge','hold'):
            continue
        if not inventory:
            if action=='hold' or action=='merge' and (order.get('scope',{}).get('paths') or order.get('scope',{}).get('exclude')):
                matches.append({**order,'action':'hold'})
            continue
        actor_refused = (action=='merge' and order.get('scope',{}).get('class')=='sre-bot-fixes'
                         and not monitoring_only.registered_bot_pr(pr, spec)
                         and not monitoring_only.session_worker_pr(pr, login, spec))
        if action=='merge' and (not complete or not order.get('verified')):
            continue
        if action=='merge' and not order.get('source_complete'):
            matches.append({**order,'action':'hold','reason':'source backfill incomplete'})
            continue
        scope = order['scope']
        paths = [f['path'] for f in files]
        if action=='hold':
            applies = any((scope.get('class')!='sre-bot-fixes' or not spec or monitoring_only.path_matches(p,spec))
                          and (not scope.get('paths') or monitoring_only.matches_any(p, scope['paths']))
                          and not monitoring_only.matches_any(p, scope.get('exclude',[])) for p in paths)
        else:
            applies = all((not scope.get('paths') or monitoring_only.matches_any(p, scope['paths']))
                          and not monitoring_only.matches_any(p, scope.get('exclude',[])) for p in paths)
        if applies:
            matches.append({**order,'action':'hold','reason':'the SRE order excludes another author or a fork'}
                           if actor_refused else order)
        elif action=='merge' and complete and (scope.get('paths') or scope.get('exclude')):
            matches.append({**order,'action':'hold'})
    if not matches:
        return None
    order=max(matches,key=lambda d:(_instant(d.get('ts')) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),d.get('ordinal',0)))
    return dict(order, action='hold' if order['action'] in ('cancel','hold') else 'merge', scope=order.get('scope',{}),
                repo=slug,pr=str(number),head=head,standard_change=True,
                surfaced=int(order.get('shown',{}).get(str(number))==head))


def _session_worker_login(root):
    """Read the authenticated GitHub identity; never infer it from a PR."""
    try:
        result = _run(["gh", "api", "user", "--hostname", "github.com"], cwd=root,
                      capture_output=True, text=True, timeout=2)
        data = json.loads(result.stdout) if result.returncode == 0 else {}
        return str(data.get("login") or "").lower()
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return ""


def class_order_for(root, number, pr=None, repo=None, head=None, state=None):
    """Return a scoped policy decision only for an explicitly identified repository and pinned PR."""
    if not repo or not pinned_class_pr(pr, number, repo, head):
        return None
    import monitoring_only
    if not repo or repo.lower()!=monitoring_only.origin_slug(root).lower() or not re.fullmatch(r'[1-9]\d*',str(number)):
        return None
    spec,error=monitoring_only.spec_for(repo)
    login = (_session_worker_login(root) if spec and not error and spec.get('workerPaths')
             and not monitoring_only.registered_bot_pr(pr or {}, spec) else '')
    return _class_lookup(policy_states(root,repo) if state is None else state,number,pr,repo,head,spec if not error else None,login)


def standing_section(root):
    """Generated policy view, separate from finite Tasks. The decision ledger remains authoritative."""
    rows=active_standing(root)
    lines=['## Standing orders','','<!-- generated from .context/decisions.jsonl; never hand-edit -->']
    for title,kind in [('Standard changes','merge'),('Working policies','policy'),('Holds','hold')]:
        selected=[d for d in rows if d['action']==kind]
        if selected:
            lines+=['','### '+title,'']
            for d in selected:
                scope=d['scope'].get('class','policy');paths=', '.join(d['scope'].get('paths',[]))
                lines.append('- '+d['id']+' | '+scope+((': '+paths) if paths else '')+' | '+
                             ' '.join(d['quote'].split())+' | '+d['ts'][:10]+' | '+('enforced: '+d['enforcement'] if d.get('verified') else 'unverified source'))
    if not rows:lines+=['','No active standing orders.']
    return '\n'.join(lines)+'\n\n'


def now() -> str:
    return os.environ.get("DECISION_LEDGER_NOW") or dt.datetime.now().replace(microsecond=0).isoformat()


def intake_root(cwd):
    """Match git's worktree root without starting a subprocess on prompt submission."""
    return checkout_of(os.environ.get("CLAUDE_PROJECT_DIR") or cwd or os.getcwd())


def checkout_of(path):
    """The nearest folder Git itself would call a checkout, else the path. An empty .git folder is not one: a stray
    /tmp/.git on one server gave every project under /tmp the same record (2026-12-22)."""
    path = Path(path).resolve()
    return next((p for p in (path, *path.parents) if (p/".git").is_file() or (p/".git"/"HEAD").is_file()), path)


def root_of(cwd: str | None) -> Path:
    import scheduled_tasks
    return scheduled_tasks.root_of(cwd)


# ------------------------------------------------------------------ signed append-only store
def _key() -> bytes:
    home = Path(os.environ.get("DECISION_LEDGER_HOME") or Path.home() / ".agents" / "state")
    path = home / "decision-ledger.key"
    try:
        return path.read_bytes()
    except OSError:
        home.mkdir(parents=True, exist_ok=True)
        import tempfile
        with tempfile.NamedTemporaryFile(dir=home) as key:
            key.write(os.urandom(32))
            key.flush()
            try:
                os.link(key.name,path)
            except FileExistsError:
                pass
        return path.read_bytes()


def _sig(entry: dict, key=None) -> str:
    body = json.dumps({k: v for k, v in entry.items() if k != "sig"}, sort_keys=True, ensure_ascii=False)
    return hmac.new(_key() if key is None else key, body.encode(), hashlib.sha256).hexdigest()


@contextlib.contextmanager
def store_lock(root: Path):
    """The one lock on the store: every append and bin/state_retention.py's compaction take it (flock)."""
    lock = root / STORE.with_name(STORE.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


_intake_batch = None


def append(root: Path, entry: dict) -> None:
    if entry.get("not_before") == UNREADABLE and entry.get("t") in ("decision", "waits-for"):
        number = entry.get("target") or "N"
        stop_note(root, str(entry.get("session") or ""), f'WAITS #{number}: his words "{entry["time_words"]}" name a time nobody can tell. Ask him with one question when '
                                                        f'#{number} may merge; a new "merge #{number}" of his orders it now.')
    if _intake_batch is not None and root == _intake_batch['root']:
        entry = {**entry, 'ts': entry.get('ts') or _intake_batch['ts']}
        _intake_batch['rows'].append(entry)
        return
    append_many(root, [entry])


def append_many(root: Path, entries: list) -> None:
    """One signed append batch under the shared writer lock."""
    with store_lock(root):
        _append_many_locked(root, entries)


def _append_many_locked(root: Path, entries: list) -> None:
    """Caller holds store_lock, including any decision read used to build this batch."""
    signed = []
    for entry in entries:
        if entry.get("t") in ("standing", "standing-end") and any(sensitive(str(entry.get(k) or "")) for k in ("message", "quote")):
            continue
        entry = {**entry, 'ts': entry.get('ts') or now()}
        if entry.get("t") == "cancel":
            entry = record_sync.ending(root, entry)
        if entry.get("t") == "decision" and entry.get("action") in ("merge", "approve") and "repo" not in entry:
            entry["repo"] = repo_of(root, entry)
        entry['sig'] = _sig(entry)
        signed.append(json.dumps(entry, ensure_ascii=False))
    if not signed:
        return
    record_sync.save(root, "decisions", signed)


def heard_elsewhere(root):
    """[(machine, row)] of the orders the human gave on another machine, to read. They order nothing here: the key that signs them never
    leaves the machine that heard him, so nobody here can tell a real one from a line somebody wrote into the shared record. An order
    that must act elsewhere travels as a signed relay (`sync`)."""
    try:
        return [(machine, row) for machine, row in record_sync.load(root, "decisions") if machine and row.get("t") in ("decision", "standing")]
    except (OSError, ValueError):
        return []


def _append_locked(root, entry):
    _append_many_locked(root, [entry])


def replay(root: Path, *, source_root=None, lost_notices=None) -> dict:
    if _HOOK_READS is None or lost_notices is not None:
        return _replay(root, source_root=source_root, lost_notices=lost_notices)
    try:
        key = (str(root), str(source_root), record_sync.mark(root, "decisions"))
    except FileNotFoundError:
        return {}
    if key not in _HOOK_READS:
        _HOOK_READS[key] = _replay(root, source_root=source_root)
    return copy.deepcopy(_HOOK_READS[key])


def named_repo(number, *texts):
    """The repository the first of these texts names for this pull request (a link, or owner/name#N): "" for none, None for two."""
    number = number or r"\d+"
    for text in texts:
        found = {(a or b).casefold() for a, b in re.findall(rf"github\.com/([\w.-]+/[\w.-]+)/pull/{number}\b|(?<![\w/.-])([\w.-]+/[\w.-]+)#{number}\b", text)}
        if found:
            return found.pop() if len(found) == 1 else None
    return ""


OTHER_REPO = re.compile(r"\b(?:in|on|of|from|for)\s+(?:the\s+|my\s+)?([\w./-]+)\s+(?:repo|repository|project)\b", re.I)


def known_repo(name, home):
    """The followed repository he calls by this name, when it is another one than the project he typed in; else ""."""
    import merge_record
    import obligations
    plain = lambda text: re.sub(r"[-_]", "", text).casefold()  # noqa: E731
    return next((d["repo"] for d in obligations.product_inventories(merge_record.path().parent)
                 if d["repo"].casefold() != home.casefold() and plain(name) in (plain(d["repo"]), plain(d["repo"].split("/")[-1]))), "")


def repo_of(root, order):
    """The repository of the pull request an order names: the one on its row, else its link, else a followed one he calls by name, else
    the project he typed it in. "" when his links name two: such an order carries no merge."""
    if order.get("repo") or "sig" in order and "repo" in order:
        return order["repo"]
    import monitoring_only
    quote = str(order.get("quote") or "")
    named = named_repo(str(order.get("target") or ""), quote)
    if named or named is None:
        return named or ""
    home, other = monitoring_only.origin_slug(root), OTHER_REPO.search(quote)
    return other and known_repo(other[1], home) or home


# In an order: what he wants told around the merge names no pull request the merge waits for.
TELL_ME = re.compile(r"\b(?:(?:tell|ping|message|notify|show|send|report to) (?:me|us|him|her|them)|let (?:me|us|him|her|them) know)\b[^,.;!?\n]*", re.I)
# The order he gives several pull requests in. Every way he writes one reads as #N first (numbered).
PR_REF = re.compile(r"https?://\S+?/pulls?/(\d+)[^\s,;)]*|(?<![\w/.-])[\w.-]+/[\w.-]+#(\d+)\b|(?:\b(?:prs?|pull requests?)\s*#?\s*|#)(\d+)\b"
                    r"|(?<![\w.#/:%$-])(\d{3,6})(?![\w:%]|\.\d)", re.I)
_LIST = r"((?:both\s+)?#\d+\b(?:(?:\s*[,&+/]\s*|\s+)(?:and\s+|or\s+|also\s+)?#\d+\b(?!\s+(?:after|once|when|first|before|then|last)\b))*)"
_FIRST = _LIST.replace("|first", "")  # "#6 and #5 first" is one list
_DONE = (r"(?:(?:(?:you|we|i|they|he|she)(?:'ve|'re|\s+have|\s+has|\s+are)?\s+)?(?:also\s+|already\s+)?(?:merg(?:e[ds]?|ing)|land(?:ed|ing)?|ship(?:ped|ping)?"
         r"|deploy(?:ed|ing)?|(?:done|finished)\s+with)\s+|the\s+merge\s+of\s+)?")
_NEXT = r"(?:(?!(?:after|once|when|if|before|until|first)\b)[a-z']+\s+){0,3}"
NOT_AWAITED = re.compile(rf"(?:\beven\s+(?:if|when|before)|(?:n't|\b(?:not|no need to|never|without))\s+wait(?:ing)?\s+(?:for|on)|\bregardless\s+of)\s+{_DONE}{_LIST}", re.I)
AFTER_PR = re.compile(rf"\b(?:after|once|when(?:ever)?|if|as\s+soon\s+as|until|till|following|wait(?:s|ing)?\s+(?:for|on))\s+{_DONE}{_LIST}", re.I)
FIRST_PR = re.compile(rf"\bfirst\s+(?:please\s+)?{_DONE}{_LIST}|{_FIRST}\s+(?:(?:goes|comes|is|(?:has|needs)\s+to\s+go)\s+)?(?:first|beforehand)\b", re.I)
BEFORE_PR = re.compile(rf"\bbefore\s+{_DONE}{_LIST}", re.I)
THEN_PR = re.compile(rf"\b(?:then|after\s+that|afterwards|next|followed\s+by)\b,?\s+{_NEXT}{_LIST}", re.I)
IN_ORDER = re.compile(r"\bin\s+(?:that|this|the\s+(?:given|same))\s+(?:order|sequence)\b|\bone\s+after\s+(?:the\s+other|another)\b", re.I)
ORDER_WORD = re.compile(r"\b(?:after|once|until|till|before|then|following|followed|next|behind)\b", re.I)  # says an order when a number stands on both sides
ORDER_SAID = re.compile(r"\b(?:first|last|depends|needs|waits?|waiting)\b", re.I)
OWN_STATE = re.compile(r"^[^.!?;]*?\b(?:ready|green|done|finish\w*|pass\w*|safe|clean|complete\w*|good|works?)\b[^.!?;]*?\bmerge\b", re.I)


def numbered(quote):
    """The sentence with every pull request written as #N."""
    return PR_REF.sub(lambda m: " #" + str(int(next(g for g in m.groups() if g))) + " ", quote)


def merge_order(number, quote):
    """(the pull requests that must be merged before this one, is it named only as what another one waits for, can the order of the
    several numbers not be read?). The numbers are the fact: each one that stands before or after a word of order is read."""
    text, awaited, only, unclear = numbered(quote), set(), [], False
    numbers = lambda part: {n for n in re.findall(r"#(\d+)", part or "")}  # noqa: E731
    everyone = numbers(text)

    def read(pattern, keep=False):
        """Each hit, with its word taken out of the sentence and its numbers left in."""
        nonlocal text
        hits = [(m.start(), next(g for g in m.groups() if g), m.end()) for m in pattern.finditer(text)]
        for at, named, end in hits:
            where = text.index(named, at)
            text = text[:at] + "~" * (where - at) + named + "~" * (end - where - len(named)) + text[end:]
        return [(at, numbers(named), end) for at, named, end in hits]

    read(NOT_AWAITED)
    for at, named, end in read(AFTER_PR):
        if named == everyone and OWN_STATE.search(text[end:]):
            continue  # "when #7 is green, merge it": its own state, no order
        only += named
        if number not in named:
            awaited |= named
        elif len(named) > 1:
            unclear = True
    for at, named, end in read(FIRST_PR):
        if number not in named:
            awaited |= named
        elif named == everyone and len(named) > 1:
            unclear = True
    for at, named, end in read(BEFORE_PR):
        only += named
        ahead = numbers(re.split(r"[,;]", text[:at])[-1]) - named
        if number in named and len(re.findall(rf"#{number}\b", text)) > 1:
            awaited |= ahead
            unclear = unclear or not ahead
    for at, named, end in read(THEN_PR):
        if number in named:
            awaited |= numbers(text[:at]) - named
    for m in IN_ORDER.finditer(text):
        awaited |= numbers(text[:text.find(f"#{number}")])
    text = IN_ORDER.sub(" ", text)
    if len(everyone) > 1:
        unclear = unclear or bool(ORDER_SAID.search(text)) or any(numbers(text[:m.start()]) and numbers(text[m.end():]) for m in ORDER_WORD.finditer(text))
    alone = 0 < only.count(number) == len(re.findall(rf"#{number}\b", text))
    return awaited - {number}, alone, unclear and not alone


def order_words(order):
    """His sentence without what he wants told and without the skills he calls."""
    return TELL_ME.sub(" ", re.sub(r"(?<!\S)/[\w-]+:[\w-]+", " ", str(order.get("quote") or "").translate(_typed().APOSTROPHES)))


def only_awaited(number, quote):
    """Is this pull request named only as what the merge of another one waits for ("merge #8 after #6")?"""
    return merge_order(number, quote)[1]


# The closed list of phrases that read like a condition and are none. The ones that go on ("when you can confirm it") count only at the
# end of their clause; a next step ("after that ...", "and make sure it is live") only behind the merge of this pull request, never before it.
_ENDS = r"(?=\s*(?:$|[,.;:!)]|https?:|#\d|/|please\b|thanks\b))"
IDIOM = re.compile(r"\b(?:as soon as possible|asap|once and for all|(?:when(?:ever)? you (?:can|get a chance)|(?:wenn|sobald) du kannst|if possible|if you (?:have not|haven't) already"
                   r"|if (?:it is not|it isn't|it's not|not|you (?:have not|haven't)) (?:merged(?: it)?(?: yet| already)?|already merged(?: it)?)"
                   r"|unless (?:you (?:already (?:did|have|merged it)|have already|did already)|(?:it is |it's )?already merged)"
                   r"|even if (?:(?:the |some |its )?(?:checks?|ci|tests?|gate|it) )?(?:still )?(?:(?:is |are )?failing|fails?|failed|(?:is|are) (?:red|not green))"
                   r"|before (?:https?://\S+/pull/|prs? ?#?|#)\d+(?: (?:is merged|merges|lands|goes live))?)" + _ENDS + ")", re.I)
NEXT_STEP = re.compile(r"(?:,|\band\b|\bthen\b)\s*(?:and\s+|then\s+)?(?:(?:after (?:the )?deploy|after that|afterwards)\b,?(?=\s+[a-z]+)"
                       r"(?!\s+(?:is|are|was|were|has|have|had|goes|went|comes|works?|succeed\w*|finish\w*|pass\w*|complete\w*|land\w*|merg\w*)\b)"
                       r"|make sure (?:that )?(?:it is|it's|it goes|it gets) (?:live|deployed|shipped|in production)\b" + _ENDS + ")", re.I)
# Beside a phrase of that list, each of these is something he waits for.
BESIDE = re.compile(r"\b(?:until|till|only|first|wait\w*|must|needs?|has to|have to|with|without|reviews?|reviewed|green|red|checks?|tests?|ci|approv\w*|agree\w*)\b", re.I)
PLAIN_WORDS = frozenset("""merge merging automerge please pr prs pull request requests this that it them these those both all now go ahead just and also the yes yep yeah ok okay
thanks bitte thank you can could do so then too as well in into to main master hey hi""".split())


def without_idioms(order, quote):
    """(his sentence without the phrases of the closed list, was one there?, where the first next step behind the merge begins)."""
    named = re.search(rf"(?:#|/pull/|\b){re.escape(str(order.get('target') or order.get('pr') or ''))}\b", quote)
    verb = re.search(r"\bmerg", quote, re.I)
    behind = max(verb.start() if verb else len(quote), named.start() if named else 0)
    rest = IDIOM.sub(lambda m: " " * len(m[0]), quote)
    steps = [m.start() for m in NEXT_STEP.finditer(rest) if m.start() > behind]
    rest = NEXT_STEP.sub(lambda m: " " * len(m[0]) if m.start() > behind else m[0], rest)
    return rest, rest != quote, min(steps, default=len(quote))


def only_idioms(order):
    """Does `when_ready` stand on this row for a phrase of the closed list alone? Nothing but plain words of the order may be left
    before a next step, and nothing that reads like a condition behind it; else it waits."""
    t = _typed()
    rest, found, step = without_idioms(order, str(order.get("quote") or "").translate(t.APOSTROPHES))
    words = re.findall(r"[a-z']+", OTHER_REPO.sub(" ", numbered(rest[:step])).lower())
    return found and set(words) <= PLAIN_WORDS and not (t.order_conditions(rest) or t.CONDITIONAL_RE.search(rest) or BESIDE.search(rest[step:]))


ASKED_IF = re.compile(r"\b((?:check|see|ask|tell (?:me|us|them)|know|look|find out|test|verify)\s+)if\b", re.I)  # behind the merge: another act
SAYS_IF = re.compile(r"\b(?:if|unless|make sure|as long as|provided)\b", re.I)
MERGE_TAIL = re.compile(r"[\s,]*\b(?:(?:and|if so|then|so|please)\b[\s,]*)*(?:auto[- ]?)?merge\b.*$", re.I)


def set_condition(quote, number):
    """What his sentence makes the merge of #N wait for beyond the checks, in his words; "" for none. Another pull request that goes
    first is no such condition (merge_order), nor is a phrase of the closed list."""
    order = {"quote": quote, "target": number}
    if only_idioms(order):
        return ""
    if verb := re.search(r"\bmerg", quote, re.I):
        order["quote"] = quote[:verb.start()] + _typed().without_acts(quote[verb.start():])
    text = without_idioms(order, order_words(order))[0]
    verb = re.search(r"\bmerg", text, re.I)
    text = text[:verb.start()] + ASKED_IF.sub(r"\1whether", text[verb.start():]) if verb else text
    others = lambda m: number not in re.findall(r"#(\d+)", m[0])  # noqa: E731
    if any(map(others, AFTER_PR.finditer(numbered(text)))):
        text = AFTER_PR.sub(lambda m: " " if others(m) else m[0], numbered(text))
    said = " ".join(" and ".join(_typed().order_conditions(text)).split())
    if (not said or said.lower().startswith("if not")) and (proof := _typed().check_beside(text)):
        return " ".join(proof.split())
    if (re.fullmatch(r"(?:make sure|ensure)(?: that)?(?: to| you)?(?:\s*[.!?]\S.*)?", said, re.I)
            and (whole := re.search(r"\b(?:make sure|ensure)\b(?:[^.!?\n]|[.!?](?=\S))*", quote, re.I))):
        return " ".join(whole[0].split())  # what he wants told is cut out above; alone it says nothing to its reader
    cut = MERGE_TAIL.sub("", said)
    return cut if len(cut.split()) > 2 and not re.search(r"\b(?:the|a|an|this|that|to)$", cut, re.I) else said


def stated(prompt, number, sentence, condition="now"):
    """The condition fields of an order row: `condition_text` keeps his own words for it, from the sentence of the order and the ones
    beside it, and such a row never says `now`. "Once the checks are green" beside it is no condition of his own: that is the PASS."""
    t = _typed()
    beside = t.condition_beside(prompt, number, sentence)
    if beside and t._bar_only(beside):
        beside, condition = "", "when_ready" if condition == "now" else condition
    own = set_condition(t.SO_THEN_RE.sub("", sentence) if beside else sentence, number)
    own = (own.replace(t.SAID_BEFORE, beside) if beside and t.SAID_BEFORE in own else "; ".join(filter(None, (beside, own))))[:300]
    return {"condition": "when_ready" if own and condition == "now" else condition, **({"condition_text": own} if own else {}),
            **(when(beside) if (beside := time_beside(prompt, number, sentence)) else put_off(prompt, number, sentence, own))}


def free_condition(condition):
    """The model step's own words for a condition, "" when they ask for the checks alone."""
    t = _typed()
    return (t.order_conditions(condition) or ([] if t.CONDITIONAL_RE.search(condition) else [condition]) or [""])[0][:120]


def only_time(words: str) -> bool:
    """Do his words name a time and nothing else?"""
    text = re.sub("|".join(_unnamed(p.pattern) for p in (_IN_TIME, _DATE, _DAY, _PART, _CLOCK, _VAGUE_TIME)), " ", own_words(words).lower())
    return not re.sub(r"\b(?:auto[- ]?merge|merge|it|this|that|them|at|on|in|the|not|before|no|earlier|than|please|pls|ok|yes|only|but|then|and|start|prs?)\b|\W|\d{2,}", "", text)


def his_condition(order: dict) -> str:
    """His own words for a condition, without a time that has come (his_time)."""
    own = str(order.get("condition_text") or "")
    return "" if order.get("not_before") and only_time(own) else own


def unproven(order):
    """The condition he set himself, "" for none and once the merge is done. Its proof is the PASS on the commit, or his next word;
    whatever helps to make that PASS, or acts on his leave, counts the order as not yet given (given)."""
    condition = str(order.get("condition") or "now")
    if order.get("status") == "executed":
        return ""
    if time := his_time(order):
        return time
    if order.get("condition_text") or condition in ("now", "when_done", FINISH_LINE):
        return str(order.get("condition_text") or "")
    if condition == "when_ready":
        return set_condition(str(order.get("quote") or ""), str(order.get("target") or order.get("pr") or ""))
    return free_condition(condition)


def given(orders):
    """Those of his orders for one pull request that are his leave now: none while his newest one waits for its condition."""
    first = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    newest = max(enumerate(orders), key=lambda o: (_instant(str(o[1].get("ts") or "")) or first, o[0]), default=(0, {}))[1]
    return [] if unproven(newest) else [o for o in orders if not unproven(o)]


def conditional(order, state=None):
    """What everybody is told about an order that still waits, "" for one that counts now or waits for the PASS alone: the plain text asks
    for that PASS too, and the guard waits for it all the same."""
    state = state or {}
    if time := his_time(order):
        return f"timed, {time}. It is no leave to merge earlier, and the merge guard holds it until then"
    waits, own = order_waits(order, state), unproven(order) if his_condition(order) == order.get("condition_text", "") else ""
    if not waits or not own and waits == THE_PASS:
        return ""
    why, left = own or waits, order_waits(order, state, passed=True)
    return (f"conditional, prove first: {why}. It is no leave to merge until bin/pr-landing-gate.py passes on the final commit"
            + (" and that is met" if left == why else f" and {left}" if left else "")
            + (". The gate does not read his condition: name what shows it on the pull request before the merge" if own else ""))


def waiting(orders, root):
    """{id: what everybody is told} of those that still wait. The ledger is read once, and only when one may wait."""
    state = replay(Path(root)) if root and any(order_waits(d, {}) for d in orders) else {}
    return {d["id"]: said for d in orders if (said := conditional(d, state))}


THE_PASS = "its checks pass on this commit"


def time_first(order, passed) -> str:
    """his_time, but for words of his that are a condition too ("after the sale"): those ask for the checks first, and for the moment then."""
    return "" if not passed and order.get("not_before") == UNREADABLE and order.get("condition_text") else his_time(order)


def merged_first(order, state, merged=()) -> list:
    """The pull requests he puts before this one ("once #102 is merged") that nobody knows as merged."""
    awaited = merge_order(str(order.get("target") or order.get("pr") or ""), order_words(order))[0] | set(order.get("after_prs") or [])
    done = {str(n) for n in merged} | {d.get("pr") for d in state.values() if d.get("action") == "merge" and d.get("status") == "executed"}
    return sorted(awaited - done, key=int)


def order_waits(order, state, passed=False, merged=()):
    """What his merge order still waits for, or "" when it counts now. Only a record makes it wait: another pull request he names by
    number, until it is merged (`merged`, or in this ledger; every one of several, and the checks where their order cannot be read), and the `condition` the intake wrote on the row. The checks are met by
    their PASS on this commit (`passed`); a condition in free words only he can say is met. `when_ready` waits whatever his sentence
    names, but for the closed list (only_idioms). What a pattern finds behind a `now` holds nothing (order_doubt)."""
    if time := time_first(order, passed):
        return time
    condition = str(order.get("condition") or "now")
    quote, number = order_words(order), str(order.get("target") or order.get("pr") or "")
    _, alone, unclear = merge_order(number, quote)
    if alone:
        return f"an order for #{number} itself"
    if left := merged_first(order, state, merged):
        return " and ".join("#" + n for n in left) + (" is merged" if len(left) == 1 else " are merged")
    if unclear and not passed:
        return THE_PASS + ", since the order of the pull requests he names cannot be read"
    own = his_condition(order)
    if not own and (condition == "now" or condition == "when_ready" and not order.get("not_before") and only_idioms(order)):
        return ""
    if condition not in ("now", "when_ready", "when_done", FINISH_LINE) and (free := free_condition(condition)):
        return free
    return "" if passed else THE_PASS + (f" and show it: {own}" if own else "")


def order_doubt(order):
    """The words of an order whose row says `now`, but that may name a condition, or numbers in an order nobody can read; "" for none."""
    if merge_order(str(order.get("target") or order.get("pr") or ""), order_words(order))[2]:
        return "the order of the pull requests in: " + " ".join(str(order.get("quote") or "").split())[:80]
    if str(order.get("condition") or "now") != "now":
        return ""
    t, quote = _typed(), without_idioms(order, order_words(order))[0]
    found = t.order_conditions(quote) or [m[0] for m in [t.CONDITIONAL_RE.search(quote)] if m]
    return found[0][:100] if found else ""


def merge_orders(root, repo, pr, head, state=None):
    """His live signed merge orders for this pull request of this repository, the ones of this ledger first, then a relayed one. A row
    about another repository, or one nobody knows, is none."""
    import monitoring_only
    state = replay(root) if state is None else state
    mine = [d for d in state.values() if d["action"] == "merge" and d["pr"] == str(pr) and d["status"] in ("pending", "queued", "executed")
            and order_at_head(d, head) and not orders_nothing(d.get("quote", "")) and repo_of(root, d).casefold() == repo.casefold()]
    relay = relayed_for(str(pr), repo, head)
    here = relay and monitoring_only.origin_slug(root).casefold() == repo.casefold()
    return mine + ([relay] if relay and (not here or order_at_head(state.get(relay["id"], relay), head)) else [])


def finite_veto_covers(control, order):
    """Scope of a signed numbered, order-specific or global finite hold/cancellation."""
    covers = set(control.get("supersedes") or [])
    target = control.get("pr")
    if control.get("elsewhere") and str(order.get("repo") or "").casefold() != control["repo"]:
        target = ""  # another repository's number: it covers only an order that names that repository
        if not covers:
            return False
    return ("all" in covers or order.get("id") in covers or
            (target and (target == order.get("pr") or target in order.get("carried_from", []))) or
            (not target and not covers and not control.get("target_text")))


def status_decisions(roots):
    """Read-only repository view. A later sibling veto can withdraw an existing finite order."""
    records = [(root, row) for root in roots for row in replay(Path(root)).values()]
    controls = [(root, row, _instant(row.get('ts'))) for root, row in records
                if row.get('action') in ('hold', 'cancel') and (row.get('status') == 'recorded' or row.get('pause_over'))
                and row.get('kind') != 'standing']
    result = []
    for root, order in records:
        if order.get('action') in ('merge', 'approve') and order.get('status') in ('pending', 'queued'):
            stamp = _instant(order.get('ts'))
            if any(source != root and finite_veto_covers(control, order) and
                   (not stamp or not when or when >= stamp) for source, control, when in controls):
                continue
        result.append(order)
    return result


def lift_rows(out: dict, ended) -> None:
    """A bare word's own rows go as if it had not been said. A hold read from the same words some other way stays, for
    what it did stands, and only its hold on a merge ends (`lifted`)."""
    for ident, d in list(out.items()):
        if d["action"] in ("hold", "cancel") and ended(d):
            if d.get("kind") == "bare-stop":
                del out[ident]
            else:
                d["lifted"] = True


def _replay(root: Path, *, source_root=None, lost_notices=None) -> dict:
    """id -> decision state after replaying every valid line: status pending|superseded|executed|cancelled,
    pr (the number it is bound to), surfaced (count)."""
    out: dict = {}
    try:
        lines = record_sync.lines(root, "decisions")
    except FileNotFoundError:  # any other error means that nobody knows what he ordered: never "no order"
        lines = []
    if _intake_batch is not None and root == _intake_batch["root"]:
        lines.extend(json.dumps({**r,"sig":_sig(r)}) for r in _intake_batch["rows"])
    key = _key() if lines else None
    corrections = correction_requests(lines,key)
    read = words_read(lines, key)
    policies, shown, converted = [], [], []
    for position, line in enumerate(lines):
        try:
            e = json.loads(line)
            if not isinstance(e, dict) or not hmac.compare_digest(str(e.get("sig", "")), _sig(e,key)):
                continue
        except Exception:
            continue
        t = e.get("t")
        if t == "lost" and lost_notices is not None and e.get("session"):
            lost_notices.append(e)
        if t in ('standing','standing-end'):
            policies.append(e)
        elif t=='standing-converted':
            converted.append(e)
        elif t=='standing-surfaced':
            shown.append(e)
        elif t == "decision" and e.get("action") in ACTIONS:
            if e.get("words") in read:  # a wait that is over: the rows written with its answer speak
                continue
            if e['id'] in corrections:
                e = corrected_hold(source_root or root,e,corrections[e['id']]) or e
            d = {**e, "status": "pending", "pr": e["target"] if re.fullmatch(r"\d+", str(e.get("target", ""))) else "",
                 "surfaced": 0}
            if e["action"] in ("hold", "cancel"):
                d["status"] = "recorded"
                for prev in out.values():
                    if ((e.get('kind')=='native-veto' or e.get("late")) and _instant(prev.get('ts')) and _instant(e.get('ts'))
                            and _instant(prev['ts'])>_instant(e['ts'])):
                        continue
                    if (prev["status"] in ("pending", "queued") and prev["action"] in ("merge", "approve")
                            and finite_veto_covers(d, prev)):
                        if e.get("kind") == "bare-stop":
                            prev.update(stopped=e["stop"], stopped_in=e.get("session"), stopped_at=position)
                        prev["status"] = "superseded"
                    elif prev.get("stopped") and e.get("kind") != "bare-stop" and finite_veto_covers(d, prev):
                        prev.pop("stopped")  # a hold of its own now covers it: no "go" gives it back
            if e.get("kind") == "bare-stop":
                d["at_line"] = position
            out[e["id"]] = d
        elif t == "bind" and e.get("id") in out and out[e["id"]]["status"] == "pending":
            out[e["id"]]["pr"] = str(e.get("pr", ""))
            if e.get("head"):
                out[e["id"]]["head"] = e["head"]
        elif t == "lapse-shown" and e.get("id") in out:
            out[e["id"]]["lapse_shown"] = True
        elif t == "surfaced" and e.get("id") in out:
            out[e["id"]]["surfaced"] += 1
        elif t in ("queued", "executed", "ejected", "unqueued"):
            # queued: a merge run reached GitHub (the queue may still eject it); executed: GitHub reports MERGED;
            # ejected: the queue removed it unmerged, so the order is pending again and surfaced once more;
            # unqueued: the run never queued it (refused or failed), so it is pending with no new demand.
            frm, to = {"queued": (("pending",), "queued"), "executed": (("pending", "queued"), "executed"),
                       "ejected": (("queued",), "pending"), "unqueued": (("queued",), "pending")}[t]
            for d in out.values():
                if (d["status"] in frm and d["pr"] == str(e.get("pr", "")) and d["action"] == "merge"
                        and (not e.get("id") or e["id"]==d["id"])):
                    d["status"] = to
                    if t == "executed":
                        d["executed_at"] = str(e.get("ts") or "")
                    if t == "queued":
                        d["queued_at"] = str(e.get("ts") or "")
                    if t == "ejected":
                        d["ejected"], d["surfaced"] = d.get("ejected", 0) + 1, 0
        elif t == "words-end" and not e.get("closed"):
            for d in out.values():
                if d.get("kind") == "unread" and d.get("words") == e["id"]:
                    d["asked"] = True  # nobody could tell yet, and he is asked
        elif t == "waits-for" and out.get(e.get("id"), {}).get("status") in ("pending", "queued", "superseded"):  # said behind the order: only later, never earlier
            d = out[e["id"]]
            old, new = _instant(str(d.get("not_before") or "")), _instant(str(e.get("not_before") or ""))
            if e.get("not_before") and d.get("not_before") != UNREADABLE and (not new or not old or new > old):
                d.update(not_before=e["not_before"], time_words=e.get("time_words", ""), moved=e["row"])
            if e.get("after_prs"):
                d.update(after_prs=sorted({*(d.get("after_prs") or []), *e["after_prs"]}), moved=e["row"])
        elif t == "lift" and e.get("every"):  # his "resume merging": every stop on all merges ends, with the rows of its word
            over = [d for d in out.values() if d["action"] in ("hold", "cancel") and d.get("every")]
            stops = {d["stop"] for d in over if d.get("stop")}
            lift_rows(out, lambda d: d in over or d.get("stop") in stops)
            for d in out.values():
                if d.get("stopped") in stops:
                    d.pop("stopped")
                    d.pop("cancel_reason", None)
                    d["status"], d["lifted"] = "pending", True
        elif t == "lift" and e.get("stop"):
            lift_rows(out, lambda d: d.get("stop") == e["stop"])
            for d in out.values():
                if d.get("stopped") == e["stop"]:
                    d.pop("stopped")
                    d.pop("cancel_reason", None)
                    d["status"], d["lifted"] = "pending", True  # never "queued": the hold may have taken it out of the queue
        elif t == "cancel" and e.get("id") in out and out[e['id']].get('kind')!='standing':
            if e.get("stop"):
                out[e["id"]].update(stopped=e["stop"], stopped_in=e.get("session"), stopped_at=position)
            else:
                out[e["id"]].pop("stopped", None)
            out[e["id"]]["status"] = "cancelled"
            out[e["id"]]["cancel_reason"] = str(e.get("reason") or "")
            if e.get("pause_over"):  # the pause of our own work ended by its time; a merge order it set aside stays set aside
                out[e["id"]]["pause_over"] = True
        elif t == "carry" and e.get("id") in out and out[e["id"]]["action"] == "merge" and (
                out[e["id"]]["status"] in ("pending", "queued")
                or (e.get("consolidation") is True and out[e["id"]]["status"] == "superseded")
                or (out[e["id"]]["status"] == "cancelled" and carriable(out[e["id"]]))) and out[e["id"]]["pr"] == str(
                e.get("from", "")):
            # The PR it named was closed and replaced (find_replacement): the order moves, still pending.
            d = out[e["id"]]
            d.update(status="superseded" if d["status"] == "superseded" or e.get("held") is True else "pending",
                     pr=str(e.get("to", "")), head=str(e.get("head") or ""), surfaced=0,
                     carried_at=str(e.get("ts") or ""), carried_from=d.get("carried_from", []) + [str(e["from"])])
            d.pop("consolidation_head", None)
            if e.get("consolidation") and e.get("source_head"):
                d.setdefault("carried_heads", {})[e["from"]] = e["source_head"]
                d["consolidation_head"] = e["head"]
            d.pop("cancel_reason", None)
        elif t == "rearm" and e.get("id") in out and out[e["id"]]["action"] == "merge" and (
                out[e["id"]]["status"] in ("pending", "queued")
                or (out[e["id"]]["status"] == "cancelled" and carriable(out[e["id"]]))):
            # Simon re-confirmed his earlier orders with no numbers (reaffirm): surfaced again, a cancelled one pending.
            d = out[e["id"]]
            if d["status"] == "cancelled":
                d["status"] = "pending"
                d.pop("cancel_reason", None)
            d["surfaced"], d["rearmed"], d["asked_at"] = 0, d.get("rearmed", 0) + 1, e.get("ts")
    _fold_policies(out,[(source_root or root,e) for e in policies],shown)
    for e in converted:
        old,target=out.get(e.get('id'),{}),out.get(e.get('standing_id'),{})
        if target.get('verified') and old.get('quote')==target.get('quote'):
            old['status']='converted'
            old.pop('stopped',None)  # the class order replaced it: no "go" gives the single one back
    clock = _instant(now())
    for d in out.values():
        asked = _instant(str(d.get("asked_at") or d.get("ts") or ""))
        if (d["status"] == "pending" and d.get("action") == "merge" and d.get("kind") != "standing" and not d["pr"]
                and asked and clock and (clock - asked).total_seconds() > (WORK_TTL_S if for_work(d) else UNNAMED_TTL_S)):
            d["status"], d["cancel_reason"] = "cancelled", LAPSED
    return out


# A merge order that still names no PR a day later must never bind to one he was not talking about then (23 Dec 2026:
# 11 such rows were open, up to 14 days old). Repeating the order, or "merge the ones I asked for", starts a new day.
UNNAMED_TTL_S = 86400
LAPSED = "lapsed: named no PR in time"
# "Merge it when you're done" waits for the PR its own work opens, which can take longer than a day. Past the first day
# only a PR opened after the order counts (bind).
WORK_TTL_S = 7 * 86400


REPEAT_S = 120  # an order and its link, or one sentence typed twice in a row, is one order


def order_metrics(states: list, since: float) -> dict:
    """KPIS.md § Units, "Merge orders": minutes from his first order for a PR to its merge as the ledger saw it, and the
    orders he typed again before that merge. A hold in between starts a new order; a cancelled row is not his order."""
    import statistics  # here, not at the top: every prompt hook loads this file
    minutes, repeated = [], []
    for state in states:
        byid = {}
        for d in state.values():
            if d.get("action") == "merge" and d.get("kind") != "standing" and d.get("pr") and _instant(str(d.get("ts") or "")) \
                    and d["status"] in ("pending", "queued", "executed"):
                byid.setdefault((d["pr"], d.get("executed_at", "")), []).append(_instant(str(d["ts"])))
        for (pr, done), typed in byid.items():
            typed, end = sorted(typed), _instant(done)
            if (end or typed[-1]).timestamp() < since:
                continue
            if end:
                minutes.append(max(0, round((end - typed[0]).total_seconds() / 60)))
            again = sum(1 for a, b in zip(typed, typed[1:]) if (b - a).total_seconds() > REPEAT_S)
            repeated += [pr] * again
    minutes.sort()
    return {"merged": len(minutes), "minutesMedian": statistics.median(minutes) if minutes else None,
            "minutesMax": minutes[-1] if minutes else None, "repeated": len(repeated), "repeatedPrs": sorted(set(repeated))}


def for_work(d: dict) -> bool:
    # His whole sentence kept as the target (an order that named nothing) describes no work.
    return d.get("condition") == "when_done" and d.get("target_text") not in (None, "", d.get("quote"))


def lapsed_rows(state: dict, session: str = "") -> list:
    """Once-shown clarification/lapse notices use the existing journal marker and quiet context path. Given a session,
    the question about an unbound order goes to the one he typed it in: another would use up its one showing."""
    out, clock = [], _instant(now())
    for d in state.values():
        if d.get("status") == "pending" and d.get("action") == "merge" and not d.get("pr") and not d.get("lapse_shown"):
            if session and d.get("session") and d["session"] != session:
                continue
            question = ('Which PRs? Ask Simon to reply "merge #N", naming each PR' if plural_order(d.get("quote", "")) else
                        'Which PR? In your next reply ask Simon that, with your best guess as the question "Merge #N now?" '
                        'about one PR; his "yes" or "merge #N" then binds it')
            out.append((d, f'Unbound merge order: "{d.get("quote", "")[:200]}". {question}; merge nothing on a guessed target.'))
            continue
        asked = _instant(str(d.get("asked_at") or d.get("ts") or ""))
        if d.get("cancel_reason") != LAPSED or d.get("lapse_shown") or not asked or (clock - asked).days >= 14:
            continue
        out.append((d, f'A merge order of his from {asked.astimezone():%d %b %H:%M} lapsed, because no PR was named or opened '
                       f'for it: "{d.get("quote", "")[:200]}". Merge nothing on it. If its PR is open now, name it to him and ask '
                       f'yes or no, so he need not repeat it.'))
    return out


def _fold_policies(out,policies,shown,keep_controls=False):
    for root, e in sorted(policies,key=lambda pair:(_instant(pair[1].get('ts')) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),pair[1].get('ordinal',0))):
        if e.get('action') == 'policy' and e.get('t') == 'standing':
            if not any(row.get('action') == 'policy' and row['ordinal'] == e.get('ordinal')
                       and row['quote'] == e.get('quote') for row in policy_rows(e)):
                continue
        verified = standing_verified(e,root)
        if e['t']=='standing-end':
            for item in out.values():
                if item.get('kind')=='standing' and e['id'] in (item['id'],'all standing orders'):
                    if verified or item['action']!='hold':
                        item['status']='superseded'
                        item['ended_by']={k:e.get(k) for k in ('quote','ts','ordinal')}
            if keep_controls:
                ident = 'control:'+str(e.get('event_id') or e.get('sig'))+':'+str(e.get('ordinal',0))
                out[ident]={**e,'id':ident,'action':'control','kind':'standing-control','status':'recorded','pr':''}
            continue
        if not verified and out.get(e['id'],{}).get('action')=='hold' and e.get('action')!='hold':
            continue
        out[e['id']]={**e,'status':'active','verified':verified,'source_complete':(verified and e.get('action')=='merge' and source_complete(root,e)),'pr':'','target':'',
                      'target_text':e.get('scope',{}).get('class',''),'surfaced':0,'shown':{}}
    for e in shown:
        if out.get(e['id'],{}).get('kind')=='standing':
            out[e['id']]['shown'][str(e.get('pr'))]=e.get('head','')


class PolicyStateUnavailable(RuntimeError):
    """A target repository's worktree journals could not be checked."""


def policy_roots(root, repo):
    """Registered checkouts sharing Git's common dir and the requested origin."""
    import monitoring_only
    root=Path(root)
    if not repo or monitoring_only.origin_slug(root).lower()!=repo.lower():
        raise PolicyStateUnavailable('checkout origin does not identify the target repository')
    try:
        listing=_run(['git','-C',str(root),'worktree','list','--porcelain','-z'],
                     capture_output=True,timeout=2,check=True)
        paths=[Path(os.fsdecode(field[9:])) for field in listing.stdout.split(b'\0') if field.startswith(b'worktree ')]
        if not paths:
            raise PolicyStateUnavailable('Git returned no registered worktrees')
        matching=[]
        for path in paths:
            _budget(2)
            slug=monitoring_only.origin_slug(path)
            if not slug:
                reason = 'registered worktree origin is unreadable' if path.is_dir() else 'a worktree folder is gone'
                raise PolicyStateUnavailable(reason)
            if slug.lower()==repo.lower():
                matching.append(path)
        return matching
    except (OSError,subprocess.SubprocessError,ValueError) as error:
        raise PolicyStateUnavailable('target repository worktree inventory is unavailable') from error


def policy_states(root, repo):
    """Fold verified policy journals and numbered vetoes without importing finite grants."""
    out, policies, shown = {}, [], []
    verify_key = None
    try:
        for path in policy_roots(root,repo):
            journal=path/STORE
            if journal.resolve()!=path.resolve()/STORE:
                raise PolicyStateUnavailable('unexpected policy journal location')
            try:
                lines=record_sync.lines(path, "decisions")
            except FileNotFoundError:
                continue
            if lines and verify_key is None:
                verify_key = (_home()/'decision-ledger.key').read_bytes()
            corrections = correction_requests(lines,verify_key)
            for line in lines:
                e=json.loads(line)
                if not isinstance(e,dict) or not hmac.compare_digest(str(e.get('sig','')), _sig(e,verify_key)):
                    continue
                kind=e.get('t')
                if kind in ('standing','standing-end'):
                    policies.append((path,e))
                elif kind=='standing-surfaced':
                    shown.append(e)
                elif kind=='decision' and not e.get('elsewhere') and e.get('action') in ('hold','cancel') and re.fullmatch(r'[1-9]\d*',str(e.get('target',''))):
                    if e['id'] in corrections:
                        e = corrected_hold(path,e,corrections[e['id']]) or e
                        if not e['target']:
                            continue
                    ident=str(path)+':'+str(e['id'])
                    out[ident]={**e,'pr':str(e['target']),'status':'recorded','surfaced':0}
        _fold_policies(out,policies,shown,keep_controls=True)
        return out
    except (OSError,subprocess.SubprocessError,ValueError,KeyError,TypeError) as error:
        raise PolicyStateUnavailable('target repository policy inventory is unavailable') from error


# Cancels a closed PR's order may come back from: retire/follow_queue closing it ("closed"), or a line written
# before cancels carried reasons (""). A retraction, a CLI cancel or an agent's note never comes back.
CARRIABLE_REASONS = ("", "closed")


def carriable(d: dict) -> bool:
    return d.get("cancel_reason", "") in CARRIABLE_REASONS


# ------------------------------------------------------------------ relay across sessions and machines
RELAY_TTL_H = 24


def _home() -> Path:
    return Path(os.environ.get("DECISION_LEDGER_HOME") or Path.home() / ".agents" / "state")


def _relay_key() -> bytes:
    path = _home() / "decision-relay.key"
    try:
        return path.read_bytes()
    except OSError:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(os.urandom(32))
        return path.read_bytes()


def _relay_sig(token: dict) -> str:
    body = json.dumps({k: v for k, v in token.items() if k != "sig"}, sort_keys=True, ensure_ascii=False)
    return hmac.new(_relay_key(), body.encode(), hashlib.sha256).hexdigest()


def _pr_facts(root: Path, pr: str, repo: str) -> dict:
    result = _run(["gh", "pr", "view", str(pr), "--repo", repo, "--json",
                   "number,url,headRefOid,files,changedFiles,author,headRefName,isCrossRepository"],
                  cwd=root, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise SystemExit(f"cannot read #{pr} on {repo}: {result.stderr.strip()[:200]}")
    return json.loads(result.stdout[result.stdout.index("{"):])


def forward_standing(root: Path, d: dict, repo: str, pr, ttl_h: float, facts=None) -> dict:
    """A standing merge order binds to each PR its scope covers: this ledger resolves it against #pr's live file
    list and head (class_order_for, the same check the landing gate runs here), and the token is pinned to that
    head, so a new push needs a new forward. A worker machine holds no copy of this ledger, so without the token
    the order never reached the PR (s-a19d9477dd79 and bot-only #2619/#2620 on the VPS, 2026-12-21)."""
    if d.get("action") != "merge":
        raise SystemExit(f"standing order {d['id']} is a {d.get('action')}; only a standing merge forwards per PR")
    if not pr or not re.fullmatch(r"[1-9]\d*", str(pr)):
        raise SystemExit(f"standing order {d['id']} forwards per PR: pass --pr N")
    facts = _pr_facts(root, str(pr), repo) if facts is None else facts
    head = facts.get("headRefOid", "")
    order = class_order_for(root, str(pr), facts, repo=repo, head=head)
    if order and order.get("reason") == "source backfill incomplete" and d.get("session") and d.get("transcript"):
        # The order's source session typed (or received an <hc>) after its last capture: run the same capture its
        # prompt hook runs, then decide once. A hold in that tail still wins (2026-12-21: #2623 refused while t1's
        # transcript ran ahead of its cursor; the same call passed seconds later).
        capture_standing(root, {"session_id": d["session"], "transcript_path": d["transcript"]})
        order = class_order_for(root, str(pr), facts, repo=repo, head=head)
    if not order or order.get("id") != d["id"] or order.get("action") != "merge" or not order.get("verified"):
        why = (order or {}).get("reason") or ("another order wins" if order else "its scope does not cover the PR")
        raise SystemExit(f"standing order {d['id']} does not cover #{pr} at {head[:12]}: {why}")
    stamp = dt.datetime.now(dt.timezone.utc)
    token = {"t": "relay", "id": d["id"], "action": "merge", "pr": str(pr), "repo": repo, "quote": d.get("quote", ""),
             "standing": True, "scope": d.get("scope", {}), "consolidation_head": head,
             "ts": stamp.isoformat(timespec="seconds"),
             "expires": (stamp + dt.timedelta(hours=ttl_h)).isoformat(timespec="seconds")}
    token["sig"] = _relay_sig(token)
    return token


def forward(root: Path, decision_id: str, repo: str, ttl_h: float = RELAY_TTL_H, pr=None, facts=None,
            ending=False, release_only=False) -> dict:
    """A signed token carrying one decision from this ledger to a worker session. Only a decision the hook logged
    from a typed prompt (HMAC-valid in this ledger) and bound to a PR can be forwarded: a merge still pending, or a
    hold or cancel. `ending` sends an order that a hold or cancel ended as a hold. A standing merge order binds to the PR named with `pr` when its scope covers it."""
    d = replay(root).get(decision_id)
    if not d:
        raise SystemExit(f"no valid decision {decision_id} in {root / STORE}")
    if release_only and (ending or d["action"] != "merge" or d["status"] != "pending" or worker_merge_named(d)):
        raise SystemExit("hold release requires a pending parent-only merge order")
    if d.get("kind") == "standing":
        return forward_standing(root, d, repo, pr, ttl_h, facts)
    if not d.get("pr"):
        raise SystemExit(f"decision {decision_id} is not bound to a PR yet")
    if ending and d["status"] not in ("superseded", "cancelled", "recorded"):
        raise SystemExit(f"decision {decision_id} is {d['status']}, not ended")
    if not ending and not release_only and d["action"] in ("merge", "approve") and not worker_merge_named(d):
        raise SystemExit("order does not name this PR in his own words; parent-session authority only")
    if not ending and d["action"] in ("merge", "approve") and (d["status"] != "pending" or class_merge_quote(d.get("quote", ""))):
        raise SystemExit(f"decision {decision_id} is {d['status']}, not pending")
    where = repo_of(root, d) if d["action"] in ("merge", "approve") else ""
    if where and where.casefold() != repo.casefold():
        raise SystemExit(f"decision {decision_id} is about {where}, not {repo}")
    stamp = dt.datetime.now(dt.timezone.utc)
    token = {"t": "relay", "id": decision_id, "action": "release" if release_only else "hold" if ending or d["action"] in ("hold", "cancel") else "merge",
             "pr": str(d["pr"]), "repo": repo, "quote": d.get("quote", ""), "condition": d.get("condition") or "now",
             **{k: d[k] for k in ("condition_text", "not_before", "time_words", "after_prs") if d.get(k)},
             **({"unread": True} if d.get("kind") == "unread" else {}), **({"asked": True} if d.get("asked") else {}), "ts": stamp.isoformat(timespec="seconds"),
             "expires": (stamp + dt.timedelta(hours=ttl_h)).isoformat(timespec="seconds")}
    if not ending and d.get("carried_from") and d["action"] in ("merge", "approve"):
        if not current_order(root, d):
            raise SystemExit("carried order needs its verified current head")
        token["consolidation_head"] = d["consolidation_head"]
    token["sig"] = _relay_sig(token)
    return token


def wait_over(mark: str, pr: str, repo: str) -> dict:
    """The signed end of a wait for a machine that heard of it, when no order and no hold of his follows it."""
    stamp = dt.datetime.now(dt.timezone.utc)
    token = {"t": "relay", "id": mark, "action": "release", "pr": pr, "repo": repo, "quote": "", "condition": "now",
             "ts": stamp.isoformat(timespec="seconds"), "expires": (stamp + dt.timedelta(hours=RELAY_TTL_H)).isoformat(timespec="seconds")}
    return {**token, "sig": _relay_sig(token)}


def relay_mark(d: dict) -> str:
    """What a machine was told, as the relay file keeps it: a wait is told once while his words are read and once when nobody could tell."""
    return ("asked:" if d.get("asked") else "wait:") + d["id"] if d.get("kind") == "unread" else d["id"] + ("@" + d["moved"] if d.get("moved") else "")


def waits_over(sent: dict, state: dict) -> list:
    """[(machine, pr, mark)] of each wait a machine still keeps and this ledger no longer does."""
    return [(m, pr, was[1]) for m, prs in sent.items() for pr, was in prs.items() if was[0] == "hold" and was[1].startswith(("wait:", "asked:"))
            and was[1].split(":")[1] not in state and time.time() - was[2] < RELAY_TTL_H * 3600]


def receive(token: dict) -> dict:
    """Verify a forwarded token on the worker's machine and keep it; SystemExit names a bad one."""
    if not isinstance(token, dict) or token.get("t") != "relay" or not hmac.compare_digest(str(token.get("sig", "")), _relay_sig(token)):
        raise SystemExit("relay token signature does not verify (run decision_ledger.py relay-key-sync on the home machine)")
    if dt.datetime.fromisoformat(token["expires"]) < dt.datetime.now(dt.timezone.utc):
        raise SystemExit("relay token expired")
    path = _home() / "decision-relays.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(token, ensure_ascii=False) + "\n")
    return token


def relay_wants(state: dict, stamp=None) -> dict:
    """{pr: (action, decision)} each worker machine must know: a pending order as merge; else, when nothing newer
    carried it out, the newest hold, or the order a hold or a cancel ended."""
    stamp = stamp or dt.datetime.now()
    rows: dict = {}
    for d in state.values():
        if d.get("pr") and d.get("kind") != "standing" and d["action"] in ACTIONS and not d.get("elsewhere"):
            rows.setdefault(str(d["pr"]), []).append(d)
    wants = {}
    for pr, all_ in rows.items():
        orders = [d for d in all_ if d["action"] in ("merge", "approve")]
        live = [d for d in orders if d["status"] == "pending" and d["action"] == "merge" and worker_merge_named(d)]
        last = all_[-1]
        if live:
            wants[pr] = ("merge", live[-1])
        elif parent := [d for d in orders if d["status"] == "pending" and d["action"] == "merge"]:
            if any(d["action"] in ("hold", "cancel") or d["status"] == "cancelled" or d.get("lifted") for d in all_):
                wants[pr] = ("release", parent[-1])  # Clear an earlier hold without granting worker authority.
        elif not any(d["status"] in ("queued", "executed") for d in orders) or last["action"] in ("hold", "cancel"):
            at = _instant(str(last.get("ts") or ""))
            if at and (stamp.astimezone() - at.astimezone()).total_seconds() < RELAY_TTL_H * 3600:
                wants[pr] = ("hold", last)
    return wants


def relay_machines(root: Path) -> list:
    """The names `hc` knows the registered remote machines of this repo's boundary by (its own or shared)."""
    import connector_registry
    try:
        import machine_allocator
        registry = json.loads((Path.home() / ".config" / "agents" / "machines.json").read_text())
        asleep = set(machine_allocator.left_alone())  # it gets the order with the first run after he is awake
        mine = connector_registry.session_boundary(connector_registry.origin(str(root)),
                                                   connector_registry.read_identity(), str(root))
    except Exception:
        return []
    return [m.get("herdr") or m["name"] for m in registry.get("machines", []) if not m.get("local") and m.get("ssh")
            and m.get("boundary") in (mine, "shared") and "none" not in (m.get("runs") or [])
            and not {m.get("herdr"), m["name"]} & asleep]


def _deliver(machine: str, token: dict) -> bool:
    try:
        import machine_allocator
        r = machine_allocator.run_hc(["hc", "exec", "--on", machine, "--timeout", "20", "-i", "python3",
                                      ".agents/bin/decision_ledger.py", "receive"], input=json.dumps(token), text=True,
                                     capture_output=True, timeout=30)
        return r.returncode == 0 and "received " + token["action"] in r.stdout
    except (OSError, subprocess.TimeoutExpired):
        return False


def _owner(root: Path, pr: str) -> str:
    """The live worker terminal that holds this PR (work_queue.pr_worker), else ""; never the calling session."""
    import work_queue
    import worker_liveness
    terms = worker_liveness.hc_json(["ls"], timeout=5)
    terms = terms if isinstance(terms, list) else (terms or {}).get("terminals", [])
    held = work_queue.pr_worker(pr, terms, root)
    return held if held and held != os.environ.get("HC_TERMINAL_ID") else ""


def _lead(root: Path, pr: str) -> str:
    """The live lead of the area that holds this PR, else of the standing area; "" when a worker holds it, this session leads it, or none is live."""
    import agent_roles
    import work_queue
    import worker_liveness
    live, terms = agent_roles.area_seats(me=""), worker_liveness.hc_json(["ls"], timeout=5)
    if not live or work_queue.pr_worker(pr, terms if isinstance(terms, list) else (terms or {}).get("terminals", []), root):
        return ""
    lead = agent_roles.home(dict(source="product", pr=pr, item="", next=""), live, agent_roles.profile_here(str(root))[0],
                            agent_roles.pr_areas([], live))[0]
    return lead if lead != os.environ.get("HC_TERMINAL_ID") else ""


def _set_draft(root: Path, pr: str, repo: str, draft: bool) -> bool:
    """Put Simon's own open PR in draft while he holds it (GitHub never merges a draft), or back. True when changed."""
    def gh(*args):
        return subprocess.run(["gh", *args], cwd=root, capture_output=True, text=True, timeout=20)
    try:
        seen = json.loads(gh("pr", "view", pr, "--repo", repo, "--json", "state,isDraft,author").stdout or "{}")
        if seen.get("state") != "OPEN" or seen.get("isDraft") is draft or _login(seen) != gh(
                "api", "user", "--jq", ".login").stdout.strip().lower():
            return False
        return gh("pr", "ready", pr, "--repo", repo, *(["--undo"] if draft else [])).returncode == 0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def armed_merges(root: Path, repo: str) -> list:
    """His open pull requests of this repository that GitHub will merge by itself: auto-merge armed, or in the merge queue."""
    query = ("query { viewer { pullRequests(states: OPEN, first: 100, orderBy: {field: UPDATED_AT, direction: DESC}) { nodes "
             "{ number repository { nameWithOwner } autoMergeRequest { enabledAt } mergeQueueEntry { id } } } } }")
    try:
        got = subprocess.run(["gh", "api", "graphql", "-f", "query=" + query], cwd=root, capture_output=True, text=True, timeout=20)
        nodes = json.loads(got.stdout)["data"]["viewer"]["pullRequests"]["nodes"]
        return [str(n["number"]) for n in nodes if n["repository"]["nameWithOwner"].casefold() == repo.casefold()
                and (n.get("autoMergeRequest") or n.get("mergeQueueEntry"))]
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return []  # asked again on the next sync


def sync(root: Path, dry: bool = False) -> list:
    """Carry each order and hold to where it acts, once per change: every worker machine gets the signed token (an
    unreachable one is retried on the next run), a held PR becomes a draft and its release makes it ready again, and
    the live worker of the PR is told. Returns the lines of what it did."""
    import monitoring_only
    repo = monitoring_only.origin_slug(root)
    if not repo or not (root / STORE).exists():
        return []
    path, out = root / ".context" / "decision-relays-sent.json", []
    with open(root / ".context" / "decision-relays-sent.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError):
            saved = {}
        sent, drafts, told = (saved.setdefault(k, {}) for k in ("sent", "drafts", "told"))
        workers, withdrawn, leads, waited = (saved.setdefault(k, {}) for k in ("workers", "withdrawn", "leads", "waited"))
        state, now_s = replay(root), time.time()
        wants, machines = relay_wants(state), relay_machines(root)
        for pr, (action, d) in wants.items():
            unread = d.get("kind") == "unread"  # a wait of ours while his words are read: never told as his hold
            typed_hold = action == "hold" and d["action"] == "hold" and not unread
            merge_token, wrong = None, told.get(pr)
            if (action == "release" and wrong != d["id"] and withdrawn.get(pr) != wrong
                    and state.get(wrong, {}).get("action") == "merge" and state[wrong]["status"] == "cancelled"):
                # Another order of his stands: "withdrawn" alone would read as his no.
                owner = workers.get(pr) or _owner(root, pr)
                import lost_machine
                if owner and (dry or lost_machine.tell(owner, f"[from decision ledger] One recorded merge order for #{pr} was "
                              f"wrong and is withdrawn. His other order stands (\"{str(d.get('quote') or '')[:80]}\""
                              + (f"; {waits}" if (waits := conditional(d, state)) else "") + "): your parent carries it out, undo nothing.")):
                    out.append(f"corrected {owner} #{pr}")
                    withdrawn[pr] = wrong
            if action == "release" and pr not in drafts and not any(
                    (sent.get(m, {}).get(pr) or [""])[0] == "hold" for m in machines):
                continue
            if (action == "merge" and told.get(pr) == d["id"] and not d.get("moved") and withdrawn.get(pr) != d["id"] and pr not in drafts
                    and all((was := sent.get(m, {}).get(pr, ["", "", 0]))[:2] == [action, d["id"]]
                            and now_s - was[2] < RELAY_TTL_H * 1800 for m in machines)):
                continue
            if action in ("merge", "release"):
                try:
                    merge_token = forward(root, d["id"], repo, release_only=action == "release")
                except SystemExit:
                    continue  # A failed carried/class proof cannot still produce a worker instruction.
            for m in machines:
                was = sent.setdefault(m, {}).get(pr) or ["", "", 0]
                fresh = was[:2] == [action, relay_mark(d)] and now_s - was[2] < RELAY_TTL_H * 1800
                if fresh or (action == "hold" and not typed_hold and not unread and was[0] != "merge"):
                    continue
                if action == "release" and was[0] != "hold":
                    continue
                try:
                    token = merge_token if action in ("merge", "release") else forward(root, d["id"], repo, ending=True)
                except SystemExit:
                    continue
                if dry or _deliver(m, token):
                    out.append(f"{m}: {action} #{pr}")
                    sent[m][pr] = [action, relay_mark(d), now_s]
            was_draft = drafts.get(pr)
            if typed_hold and was_draft is None:
                changed = not dry and _set_draft(root, pr, repo, True)
                drafts[pr] = changed
                out += [f"draft #{pr}"] if changed or dry else []
            elif action in ("merge", "release") and was_draft is not None:
                if was_draft and not dry and not _set_draft(root, pr, repo, False):
                    continue  # retried on the next run
                drafts.pop(pr)
                out += [f"ready #{pr}"] if was_draft else []
            previous = told.get(pr)
            prior_merge = state.get(str(previous or "").split("@")[0], {}).get("action") == "merge"
            told_as = d["id"] + ("@" + d.get("moved", "") if action == "merge" and (his_time(d) or d.get("moved") and order_waits(d, state, passed=True)) else "")  # told once with its time, and once more when that is there
            if action == "hold" and prior_merge:
                stage = relay_mark(d) if unread else ""  # each stage of a wait is told, and what came of it
                if withdrawn.get(pr) != previous or waited.get(pr, "") != stage:
                    now = queue_state(root, pr)
                    if now in ("MERGED", "CLOSED"):
                        withdrawn[pr], waited[pr] = previous, stage  # nothing left to stop; the line made an owner plan a revert (2026-12-24)
                        continue
                    if not now and not typed_hold:
                        continue  # unread: the signed hold is already on the worker's machine; asked again on the next run
                    owner = workers.get(pr) or _owner(root, pr)
                    if owner:
                        import lost_machine
                        if dry or lost_machine.tell(owner, "[from decision ledger] " + (
                                f"Nobody could tell whether his newest words on #{pr} stop it: do not merge it. Your parent asks him." if d.get("asked") else
                                f"His newest words on #{pr} are being read: do not merge it before you hear what they say." if unread else
                                f"The merge order for #{pr} is withdrawn: do not merge it. His new \"merge #{pr}\" orders it again.")):
                            out.append(f"withdrew {owner} #{pr}")
                            withdrawn[pr], waited[pr] = previous, stage
                continue
            if (previous != told_as or action == "merge" and str(withdrawn.get(pr) or "").split("@")[0] == d["id"]) and (typed_hold or action == "merge"):
                owner = _owner(root, pr)
                if owner:
                    import lost_machine
                    waits = "" if typed_hold else conditional(d, state)
                    message = (f"[from decision ledger] Simon holds #{pr}: do not merge it until his new \"merge #{pr}\"." if typed_hold else
                               f"[from decision ledger] Simon's word on #{pr} is {waits}. {'You are told again then. ' if his_time(d) else 'Prove it there, then merge it yourself, with no further ask.'}" if waits else
                               f"[from decision ledger] Simon ordered #{pr} merged. His signed order is on your "
                               "machine: merge it yourself once bin/pr-landing-gate.py passes, with no further ask.")
                    if dry or lost_machine.tell(owner, message):
                        out.append(f"told {owner} {action} #{pr}")
                        told[pr], workers[pr] = told_as, owner
                        if not (dry or typed_hold):  # read apart from `waits`: a word that holds an if and went out as a plain order
                            import orchestrator_log
                            orchestrator_log.signal("merge-word-told", conditional=int(bool(waits)), as_plain=int(not order_waits(d, state) and bool(SAYS_IF.search(without_idioms(d, order_words(d))[0]))))
                        if action == "merge":
                            withdrawn.pop(pr, None)
                            waited.pop(pr, None)
                elif leads.get(pr) != told_as:  # its worker is gone, unnamed, or on a machine that sleeps: whoever leads it finds it or starts one
                    import lost_machine
                    try:
                        lead = _lead(root, pr)
                    except Exception:  # noqa: BLE001 - the terminals can't be read now; the next look asks again
                        lead = ""
                    waits = "" if typed_hold else conditional(d, state)
                    if lead and (dry or lost_machine.tell(lead, "[from decision ledger] "
                                 + (f"Simon holds #{pr}" if typed_hold else f"Simon's word on #{pr} is {waits}" if waits else f"Simon ordered the merge of #{pr}")
                                 + f"{'.' if waits else ','} {'No' if waits else 'and no'} live worker of it is found to be told. "
                                 f"His signed word is in the ledger: hand it{' with its condition' if waits else ''} to whoever holds #{pr}.")):
                        out.append(f"told the lead {lead} {action} #{pr}")
                        leads[pr] = told_as
        for r in signed_rows(root, ("bare-number",)):
            at, seen = _instant(str(r.get("ts") or "")), saved.setdefault("bare", [])
            if r["id"] in seen or not at or now_s - at.timestamp() > 86400:
                continue
            import lost_machine
            hears = [h for h in dict.fromkeys(filter(None, (_owner(root, r["pr"]), _lead(root, r["pr"])))) if dry or lost_machine.tell(h, "[from decision ledger] " + bare_number(r["pr"], r["words"]))]
            if hears:
                seen.append(r["id"])
                out.append(f"told {', '.join(hears)} #{r['pr']} is not ordered")
        for m, pr, mark in waits_over({m: sent.get(m, {}) for m in machines}, state):
            if wants.get(pr, ("",))[0] != "hold" and (dry or _deliver(m, wait_over(mark, pr, repo))):
                out.append(f"{m}: release #{pr}")
                sent[m][pr] = ["release", mark, now_s]
        # A stop on every merge names no pull request, so what GitHub would merge by itself is read there and held as a numbered
        # hold is, in draft. A draft whose hold has ended and that no order above speaks of is made ready again.
        if any(not d.get("program") and not hold_over(d) for d in standing_stops(state)):
            for pr in armed_merges(root, repo):
                if pr not in drafts and his_stop([root], repo, pr) and (dry or _set_draft(root, pr, repo, True)):
                    drafts[pr] = "stop"
                    out.append(f"draft #{pr}")
        for pr in [p for p, why in drafts.items() if why == "stop" and p not in wants and not his_stop([root], repo, p)]:
            if drafts[pr] and not dry and not _set_draft(root, pr, repo, False):
                continue  # retried on the next run
            out += [f"ready #{pr}"] if drafts.pop(pr) else []
        if not dry:
            atomic_file.write_text(path, json.dumps(saved), mode=0o600)
    return out


def sync_in_background(root: Path) -> None:
    """Start sync apart from the prompt; a failure there never reaches it. Off with a test's own DECISION_LEDGER_HOME."""
    if os.environ.get("DECISION_LEDGER_HOME") or os.environ.get("AGENT_DELEGATED_WORKER") == "1":
        return
    try:
        subprocess.Popen([sys.executable, str(BIN / "decision_ledger.py"), "sync", "--root", str(root)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        pass


def words_waiting(root: Path) -> bool:
    return any((root / ".context" / "decision-intake").glob("*.json"))


def retry_sync(root: Path) -> None:
    """From the five-minute watch: an order that reached nobody, words no pass has read to the end, or a wait on them (asked about
    again, and carried to a machine that slept) go on without his next message."""
    root = Path(root)
    state = replay(root)
    try:
        sent = json.loads((root / ".context" / "decision-relays-sent.json").read_text())["sent"]
    except (OSError, ValueError, KeyError):
        sent = {}
    if (words_waiting(root) or unextracted(root)[0] or any(d.get("pr") and d["status"] == "pending" and d["action"] == "merge" for d in state.values()) or waiting_words(state)
            or any(d.get("kind") == "unread" for _, d in relay_wants(state).values()) or waits_over(sent, state)):
        sync_in_background(root)


def waiting_words(state: dict) -> dict:
    """{id of his words: the numbers that still wait for a model to read them}. A later word of his on a number ends its wait."""
    last, waiting = {d["pr"]: d for d in state.values() if d.get("pr") and d.get("kind") != "standing"}, {}
    for number, d in last.items():
        if d.get("kind") == "unread" and d.get("words"):
            waiting.setdefault(d["words"], []).append(number)
    return waiting


WORDS_TRIES, WORDS_AGAIN_S, WORDS_S = 3, 240, 30  # further readings of a wait, the least time between two, and how long one may take
WORDS_SLOW_S, WORDS_MOST = 1800, 6  # between two further readings of words behind an order, once the chat has its line, and after how many he is asked


def answered(got: dict) -> bool:
    return isinstance((got.get("data") or {}).get("numbers"), list)


def read_again(root: Path) -> bool:
    """Ask the model again about the words of a standing wait. Its answer is recorded as if it had come the first time, for the
    numbers he has said nothing newer about (said_since); after the last try they stay held and the chat gets one line. True when a wait ended or changed."""
    global _intake_batch
    changed = False
    if not waiting_words(replay(root)):
        return changed
    with open(root / ".context" / "decision-words.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return changed
        rows = signed_rows(root, ("unread-words", "words-try", "words-end"))
        ended, over = {r["id"] for r in rows if r["t"] == "words-end"}, {r["id"] for r in rows if r.get("closed")}
        for e in [e for e in reversed(rows) if e["t"] == "unread-words"]:  # the newest first: behind it an older wait can end in the same look
            state = replay(root)
            numbers, standing = waiting_words(state).get(e["id"]), {d["pr"]: d.get("repo") for d in state.values() if d.get("words") == e["id"]}
            tried = [r["ts"] for r in rows if r["t"] in ("words-try", "words-end") and r["id"] == e["id"]]
            back = bool(e["data"].get("ordered"))  # words behind orders of his
            if e["id"] in over or not numbers:
                continue
            last, gap = _instant((tried or [e["ts"]])[-1]), WORDS_AGAIN_S if len(tried) < WORDS_TRIES else WORDS_SLOW_S
            if e["id"] in ended:  # he is asked: read again as soon as the model answers anything, else each time after twice as long
                import haiku_judge
                gap = 0 if len(tried) == WORDS_MOST and haiku_judge.answered_at() > last.timestamp() else max(gap, (last - _instant(e["ts"])).total_seconds())
            if (_instant(now()) - last).total_seconds() < gap:
                continue
            if back and all(_gh_pr(root, n, standing.get(n)).get("state") in ("MERGED", "CLOSED") for n in numbers):
                append(root, {"t": "words-end", "id": e["id"], "closed": True})  # nothing left to stop
                continue
            typed = lambda: said_since(root, e["typed"], e["session"], e["chat"], e["ts"], numbers, back)  # noqa: E731
            later, stopped = typed()
            got, _ = _extract({**e["data"], **({"later": later[-10:]} if later else {})}, timeout=WORDS_S)
            import orchestrator_log
            orchestrator_log.signal("words-read-again", answered=int(answered(got)), nth=len(tried) + 1)
            if not answered(got):
                nth = len(tried) + 1
                if e["id"] in ended:
                    append(root, {"t": "words-try", "id": e["id"]})
                    continue
                if nth < (WORDS_MOST if back else WORDS_TRIES):
                    if back and nth == WORDS_TRIES:
                        held_until_read(root, e["session"], numbers, e["typed"])
                    append(root, {"t": "words-try", "id": e["id"]})
                    continue
                if back:  # it stays held, and he is asked
                    append(root, {"t": "words-end", "id": e["id"]})
                    held_until_read(root, e["session"], numbers, e["typed"], over=True)
                    continue
                got = {"data": {"numbers": []}}
            elif typed() != (later, stopped):
                continue  # he typed while the model read: asked again with it at the next look
            elif stopped:  # it may still hold, and what it would order is his question
                got = {"data": {k: [r for r in got["data"].get(k) or [] if isinstance(r, dict) and r.get(said) in ("hold", "cancel")]
                                for k, said in (("numbers", "verdict"), ("decisions", "action"))}}
            before, _intake_batch = _prev_had_merge(root), {"root": root, "ts": e["ts"], "rows": []}
            try:
                append(root, {"t": "words-read", "id": e["id"]})
                record(root, {**e["payload"], "ts": e["ts"]}, [{**p, "head": ""} for p in e["data"]["open_prs"]], captured=True, answer=(got, numbers))
                written = _intake_batch["rows"]
            finally:
                _intake_batch = None
                _set_prev(root, before)
            for r in written:
                if r["t"] == "decision" and r["action"] in ("merge", "approve"):
                    r["late"] = True  # ends no hold he typed after these words (his_stop)
            with store_lock(root):
                still = waiting_words(replay(root)).get(e["id"], [])
                _append_many_locked(root, [r for r in written if r["t"] in ("words-read", "stop-note") or r["t"] == "decision" and str(r.get("target")) in still])
            if e["id"] in ended:
                state = replay(root)
                last = {d["pr"]: d for d in state.values() if d.get("pr") and d.get("kind") != "standing"}
                stand = [n for n in still if last.get(n, {}).get("action") in ("hold", "cancel")]
                stop_note(root, e["session"], f'READ NOW, his words "{" ".join(e["typed"].split())[:300]}": ' + (f'they stop #{", #".join(stand)}. ' if stand else "they stop no merge. ")
                          + "The question to him is over.")
            changed = True
    return changed


def relayed_for(number: str, repo: str, head=None) -> dict | None:
    """The newest valid, unexpired relay for #N on repo, when it is a merge; None when there is none or the newest
    is a hold."""
    try:
        lines = (_home() / "decision-relays.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    newest = None
    stamp = dt.datetime.now(dt.timezone.utc)
    for line in lines:
        try:
            t = json.loads(line)
            if (t.get("pr") != str(number) or str(t.get("repo", "")).lower() != repo.lower()
                    or not hmac.compare_digest(str(t.get("sig", "")), _relay_sig(t))
                    or dt.datetime.fromisoformat(t["expires"]) < stamp):
                continue
        except Exception:
            continue
        if newest is None or t["ts"] >= newest["ts"]:
            newest = t
    # A standing order's quote is a class grant by design; its token is pinned to the head the scope was checked at.
    granted = (newest.get("standing") is True and bool(newest.get("consolidation_head"))) if newest else False
    return newest if newest and order_at_head(newest, head) and newest["action"] == "merge" and (
        granted or not class_merge_quote(newest.get('quote',''))) else None


def relay_key_sync() -> list:
    """Copy this machine's relay key to every registered remote machine (mode 600), never printing it."""
    key = _relay_key()
    out = []
    try:
        registry = json.loads((Path.home() / ".config" / "agents" / "machines.json").read_text())
    except (OSError, ValueError):
        return ["registry unreadable"]
    for m in registry.get("machines", []):
        if m.get("local") or not m.get("ssh"):
            continue
        import machine_allocator
        if why := machine_allocator.closed(m):
            out.append(f"{m['name']}: {why}")
            continue
        try:
            r = subprocess.run(machine_allocator.ssh_argv(m, timeout=10) +
                               ["umask 077; mkdir -p ~/.agents/state && cat > ~/.agents/state/decision-relay.key"],
                               input=key, capture_output=True, timeout=30)
            ok = r.returncode == 0
        except (OSError, ValueError, subprocess.TimeoutExpired):
            ok = False
        out.append(f"{m['name']}: {'synced' if ok else 'failed'}")
    return out


# ------------------------------------------------------------------ the Haiku step
_HOOK_DEADLINE = None


def _budget(seconds):
    if _HOOK_DEADLINE is None:
        return seconds
    remaining = _HOOK_DEADLINE-time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("decision ledger hook",seconds)
    return min(remaining,seconds)


def _run(command, **kwargs):
    kwargs['timeout'] = _budget(kwargs['timeout'])
    return subprocess.run(command, **kwargs)


def _haiku(kind: str, data: dict) -> dict:
    try:
        import haiku_judge
        v = haiku_judge.judge(kind, data, timeout=_budget(HAIKU_S))
        return v if v.get("ok") is True and isinstance(v.get("data"), dict) else {}
    except Exception:
        return {}


def _policy_pr_page(root, slug):
    """One cursor page per hook, with complete file inventories checked by the common classifier."""
    owner, name = slug.split('/')
    path = root/'.context'/'standing-discovery.json'
    try:
        progress = json.loads(path.read_text())
    except (OSError,ValueError):
        progress = {}
    cursor = progress.get('cursor') if progress.get('repo')==slug else None
    query = """query($owner:String!,$name:String!,$cursor:String){
      repository(owner:$owner,name:$name){pullRequests(states:OPEN,first:20,after:$cursor,
      orderBy:{field:CREATED_AT,direction:DESC}){pageInfo{endCursor hasNextPage}
      nodes{number title headRefName headRefOid author{login __typename} isCrossRepository changedFiles url files(first:100){nodes{path changeType}}}}}}"""
    command = ['gh','api','--hostname','github.com','graphql','-f','query='+query,
               '-f','owner='+owner,'-f','name='+name]
    if cursor:
        command += ['-f','cursor='+cursor]
    try:
        result = _run(command,cwd=root,capture_output=True,text=True,timeout=5)
        if result.returncode:
            return [], None
        data = json.loads(result.stdout)
        if data.get('errors'):
            return [], None
        page = data['data']['repository']['pullRequests']
        rows = [{**row,'files':(row.get('files') or {}).get('nodes')} for row in page['nodes']]
        next_cursor = page['pageInfo']['endCursor'] if page['pageInfo']['hasNextPage'] else None
        return rows, {'repo':slug,'cursor':next_cursor}
    except (KeyError,TypeError,ValueError,OSError,subprocess.TimeoutExpired):
        return [], None


def class_page(root):
    import monitoring_only
    slug = monitoring_only.origin_slug(root)
    if not slug:
        return [], None, {}
    try:
        state = policy_states(root,slug)
    except PolicyStateUnavailable:
        return [], None, {}
    if not any(d.get('kind')=='standing' and d.get('verified') and d['action']=='merge' and d['status']=='active'
               for d in state.values()):
        return [], None, state
    rows, cursor = _policy_pr_page(root,slug)
    return rows,cursor,state


def finish_class_page(root,cursor):
    if cursor is not None:
        path=root/'.context'/'standing-discovery.json'
        path.parent.mkdir(parents=True,exist_ok=True)
        atomic_file.write_text(path,json.dumps(cursor))


def open_prs(root: Path, deadline=None) -> list:
    deadline = time.monotonic() + 6 if deadline is None else deadline
    # Queue facts and the complete open inventory share one bounded read.
    q = ('query($o:String!,$r:String!,$endCursor:String){repository(owner:$o,name:$r){'
         'pullRequests(first:100,after:$endCursor,states:OPEN,orderBy:{field:CREATED_AT,direction:DESC})'
         '{pageInfo{hasNextPage endCursor} nodes{number title headRefName headRefOid state '
         'mergeQueueEntry{id} autoMergeRequest{enabledAt}}}}}')
    try:
        result = _run(["gh","api","graphql","--paginate","--slurp","-f","query="+q,
                                 "-F","o={owner}","-F","r={repo}"], cwd=root,capture_output=True,
                                text=True,timeout=max(0,deadline-time.monotonic()),check=True)
        pages = json.loads(result.stdout)
        if isinstance(pages, dict):
            pages = [pages]
        if not pages:
            raise ValueError("empty GraphQL page stream is not a complete inventory")
        rows = [row for page in pages for row in page["data"]["repository"]["pullRequests"]["nodes"]]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        try:
            limit = 100
            while True:
                result = _run(["gh","pr","list","--state","open","--limit",str(limit),"--json",
                                         "number,title,headRefName,headRefOid"],cwd=root,capture_output=True,
                                        text=True,timeout=max(0,deadline-time.monotonic()),check=True)
                rows = json.loads(result.stdout)
                if len(rows) < limit:
                    break
                limit *= 2
        except (OSError, subprocess.SubprocessError, ValueError):
            rows = []
    return [{**{k:r[k] for k in ("files","changedFiles","url","headRefOid") if k in r}, "queue": r, "number": str(r["number"]), "title": str(r.get("title", ""))[:200],
             "branch": str(r.get("headRefName", ""))[:120],
             "head": str(r.get("headRefOid") or "").lower() if re.fullmatch(r"[0-9a-fA-F]{40}", str(r.get("headRefOid") or "")) else ""}
            for r in rows if isinstance(r, dict) and "number" in r]


def last_assistant_text(path: str) -> str:
    """The newest assistant text, read from the transcript's end (bin/transcript_index.py), at most 1500 chars."""
    try:
        return _typed()._transcript_index().last_assistant_text(path, "\n")[-1500:] if path else ""
    except Exception:
        return ""


# ------------------------------------------------------------------ record, bind, surface
# A finish-line order (/sk:ship-finish-line-merge-or-close): Simon's typed call, or his words "take #N to the
# finish line". It orders each named PR merged once every check passes, and each follow-up fix PR the
# post-deploy loop opens for it (FOLLOWUP_MAX), so it is logged with no model step, from the typed prompt only.
FINISH_SKILL = "sk:ship-finish-line-merge-or-close"
FINISH_RE = re.compile(r"\A\s*/?" + re.escape(FINISH_SKILL) + r"\b(?P<args>[\s\S]*)|\bfinish[- ]line\b", re.I)
FINISH_NEGATED_RE = re.compile(r"\b(?:don'?t|do not|never|not|no need to)\b[^.!?\n]{0,30}\bfinish[- ]line\b", re.I)
FINISH_PR_RE = re.compile(r"(?:#|/pulls?/|\bprs?\s*#?\s*)(\d+)\b|(?<![\w#/.-])(\d{3,6})(?![\w/.-])", re.I)
FINISH_PASTED_RE = re.compile(r"<pasted_content\b[^>]*>[\s\S]*?</pasted_content\b[^>]*>|^[ \t]*(`{3,}|~{3,})[\s\S]*?^[ \t]*\1[ \t]*$"
                              r"|^[ \t]*>.*$", re.I | re.M)
FOLLOWUP_MAX = 3


def finish_line_order(prompt: str) -> tuple:
    """(PR numbers, quote) of a typed finish-line order, or ((), ""). The quote retains the native typed message: the arguments of a slash call, else the whole message."""
    own = FINISH_PASTED_RE.sub("", prompt or "")  # pasted material may be someone else's words
    m = FINISH_RE.search(own)
    if not m or FINISH_NEGATED_RE.search(own):
        return (), ""
    if m.group("args") is not None:
        text = m.group("args")
    else:  # the sentence that says it, to retain one complete typed sentence
        text = next(s for s in re.split(r"(?<=[.!?])\s+|\n+", own) if re.search(r"\bfinish[- ]line\b", s, re.I))
    numbers = tuple(dict.fromkeys(a or b for a, b in FINISH_PR_RE.findall(text)))
    return numbers, " ".join(text.split())[:300]


FINISH_LINE = "every finish-line check passes"


def _record_finish_line(root: Path, payload: dict, prompt: str, refused=frozenset()) -> None:
    numbers, quote = finish_line_order(prompt)
    for n in [n for n in numbers if n not in refused] if quote else ():
        append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": payload.get("session_id", ""),
                      "action": "merge", "kind": "finish-line", "target": n, "target_text": "", "exclude": [],
                      "condition": FINISH_LINE, "quote": quote, "supersedes": [],
                      "followups": FOLLOWUP_MAX, "open_before": []})


def _instant(stamp: str):
    """An aware datetime for a ledger ts (local, naive) or a GitHub createdAt (UTC, Z)."""
    try:
        t = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.astimezone()


# A merge or approve stands on its own words only with a merge-family verb; bare assent ("go ahead", "ok") counts
# only inside a merge exchange (2026-12-05: "Go ahead: #1298 base, then the heads", a recording order, armed a merge).
MERGE_VERB = re.compile(r"\b(?:merg\w*|land\w*|ship\w*|deploy\w*|approve\w*|auto[- ]?merge)\b", re.I)
MERGE_QUESTION = re.compile(r"[^.?!\n]*\bmerg\w*[^.?!\n]*\?", re.I)
PREV = Path(".context") / "decisions-prev.json"


def is_question(prompt: str, quote: str) -> bool:
    """True when the sentence holding the quote is a question: it ends with '?' (2026-12-03: "does it match the
    other 2 tabs or should we go harder? ... ie the spacing" was logged as a merge order)."""
    flat = " ".join(prompt.split())
    at = flat.lower().find(quote.lower())
    if at < 0:
        return False
    end = re.search(r"[.!?\n]", flat[at + len(quote) - 1:])
    tail = flat[at + len(quote) - 1:][end.start()] if end else ""
    return tail == "?" or quote.rstrip().endswith("?")


def _prev_had_merge(root: Path) -> bool:
    try:
        return bool(json.loads((root / PREV).read_text()).get("merge"))
    except (OSError, ValueError):
        return False


def _set_prev(root: Path, merge: bool) -> None:
    (root / PREV).parent.mkdir(parents=True, exist_ok=True)
    (root / PREV).write_text(json.dumps({"merge": merge}))


def void_merge_words(quote: str) -> bool:
    """True when the quote holds merge-family words and every one is void as an order: negated in its clause
    ("No main merge, no merge.") or part of a slash command or path token ("/sk:ship-full-detailed-workflow <url>").
    The extractor's quote then orders nothing, whatever the previous exchange was about (2026-12-19 and
    2026-12-21: both logged as merge orders on #2415)."""
    flat = str(quote or "").translate(_typed().APOSTROPHES)
    words = list(MERGE_VERB.finditer(flat))
    if not words:
        return False

    def void(m):
        token = flat[:m.start()].rsplit(None, 1)[-1] if flat[:m.start()].strip() and not flat[m.start() - 1].isspace() else ""
        return "/" in token or ":" in token or _typed()._negated_before(flat, m.start())
    return all(void(m) for m in words)


def keep(prompt: str, item: dict, prev_merge: bool, asked_merge: bool = False) -> bool:
    """A decision stands only when it is an order: never from a question. A merge or approve needs a merge-family
    verb in its quote, unless the exchange is about merging: the previous message logged a merge (a clarifying
    fragment such as "no not X, the one you're working on now") or the previous reply asked a merge question
    (then "go ahead" or "ok" answers it)."""
    quote = " ".join(str(item.get("quote") or "").split())
    if is_question(prompt, quote):
        return False
    if item.get("action") in ("merge", "approve") and third_party_merge(quote):
        return False
    if item.get("action") in ("merge", "approve") and void_merge_words(quote):
        return False
    if item.get("action") in ("merge", "approve") and not MERGE_VERB.search(quote) and not (prev_merge or asked_merge):
        return False
    return True


_TYPED = []


def _typed():
    """bin/typed_messages.py, loaded once: the one home of the typed-text and explicit-order rules."""
    if not _TYPED:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_typed_messages", BIN / "typed_messages.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _TYPED.append(mod)
    return _TYPED[0]


def typed_only(prompt: str) -> str:
    """Only what Simon typed: bin/typed_messages.py own_text, the one home of that rule (system blocks, Herdr
    relays, pasted content and quotes removed; a relayed peer note is "")."""
    return _typed().own_text(prompt)


REFUSALS = "agent-text.jsonl"  # in _home(): when, which kind, which row; never the words
UNPROVEN_DAYS = 2  # how long a refused prompt is still shown to a session that has not seen it
ORDERS = re.compile(r"\b(?:merge|merging|land|ship|automerge|auto-merge|accepted|finish[- ]line)\b", re.I)


def not_his(prompt: str, transcript: str = "", at: str = "", root: Path | None = None, sid: str = "", lifting=False, failed=None) -> str:
    """Why an unlabelled prompt that could order a merge may not (bin/agent_sends.py, with its limit), or "". With `root`,
    a machine that did not answer the lookup leaves a row, so an order that slipped past it can be found and counted."""
    if not (lifting or ORDERS.search(prompt) or _typed().PR_NUMBERS_RE.search(prompt)):
        return ""  # nothing in it can become a merge order: no lookup
    import agent_sends
    stamp, failed = _instant(at), [] if failed is None else failed
    why = agent_sends.not_his(prompt, transcript, at=stamp and stamp.timestamp(), to=os.environ.get("HC_TERMINAL_ID", ""),
                              failed=failed)
    if failed and not why and root:
        refuse(root, sid, "lookup failed: " + ", ".join(sorted(failed)), prompt, kind="lookup-failed")
    return why


def refuse(root: Path, sid: str, reason: str, prompt: str, kind: str = "unproven", **extra) -> None:
    """One signed row with the words, and one line without them in the weekly count (`refusals`, bin/config_health.py)."""
    ident = uuid.uuid4().hex[:8]
    append(root, {"t": kind, "id": ident, "session": sid, "reason": reason, **extra, "quote": " ".join(prompt.split())[:300]})
    count_refusal(kind, ident)


def count_refusal(kind: str, ident: str) -> None:
    try:
        with open(_home() / REFUSALS, "a", encoding="utf-8") as out:
            out.write(json.dumps({"at": time.time(), "kind": kind, "id": ident}) + "\n")
    except OSError:
        pass


def refusals() -> dict:
    """{ISO week: {kind: count}} of this machine: `unproven` refused, `his` refused by mistake, `lookup-failed`."""
    weeks: dict = {}
    try:
        lines = (_home() / REFUSALS).read_text(encoding="utf-8").splitlines()
    except OSError:
        return weeks
    for line in lines:
        try:
            row = json.loads(line)
            year, week, _ = dt.datetime.fromtimestamp(row["at"]).isocalendar()
            kinds = weeks.setdefault("%d-W%02d" % (year, week), {})
            kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
        except (ValueError, KeyError, TypeError):
            continue
    return weeks


def signed_rows(root: Path, kinds: tuple, *, after=0, strict=False) -> list:
    """This ledger's own lines of these kinds, forged ones left out; with `after` those behind that many lines."""
    try:
        lines = record_sync.lines(root, "decisions")[after:]
    except OSError:
        if strict:
            raise
        return []
    key, out = None, []
    for line in lines:
        if not strict and not any(f'"t": "{kind}"' in line for kind in kinds):
            continue
        try:
            e = json.loads(line)
            key = key or _key()
            verified = isinstance(e, dict) and hmac.compare_digest(str(e.get("sig", "")), _sig(e, key))
            if strict and not verified:
                raise ValueError('unverified decision row')
            if verified and e.get("t") in kinds:
                out.append(e)
        except (ValueError, TypeError, AttributeError):
            if strict:
                raise
            continue
    return out


def unproven_rows(state_rows: list) -> list:
    """[(row, line)] for each prompt that was refused as an order and not shown yet: never in silence."""
    shown = {e.get("id") for e in state_rows if e.get("t") == "unproven-shown"}
    clock, out = _instant(now()), []
    for e in state_rows:
        at = _instant(str(e.get("ts") or ""))
        if e.get("t") != "unproven" or e.get("id") in shown or not at or (clock - at).days >= UNPROVEN_DAYS:
            continue
        if e.get("held"):
            out.append((e, f'Not an order yet: {e["reason"]}. His words: "{e["quote"]}". Merge nothing they name before he '
                           'confirms: ask him with one question he can click.'))
            continue
        out.append((e, f'NOT an order from Simon: {e["reason"]}. The words: "{e["quote"]}". Merge nothing on them. Check who '
                       f'sent them. If they are his, ask him with one question he can click; he never types it again, and run '
                       f'`decision_ledger.py his {e["id"]}`, which counts the mistake and orders nothing.'))
    return out


def scheduled_text(root: Path, prompt: str) -> bool:
    """True when the prompt is a scheduled task's own text (bin/scheduled_tasks.py store). An agent wrote it, and
    Claude Code delivers it like a typed prompt (22 Dec 2026: "HARD: >=5 errors ..." became a merge order)."""
    try:
        saved = json.loads((root / ".context" / "scheduled-tasks.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    flat = " ".join(str(prompt or "").split())
    return bool(flat) and any(isinstance(row, dict) and " ".join(str(row.get("prompt") or "").split()) == flat
                              for row in (saved.get("tasks") if isinstance(saved, dict) else saved) or [])


TYPED_HOLD_CHARS = 600  # his typed holds are short; a longer text (a pasted brief) keeps the model step alone
_HOLD_EXCEPT = re.compile(r"\b(?:except|excluding|other than|apart from|besides|instead of)\b|\b(?!it)\w+'s prs?\b", re.I)
_NOT_A_HOLD = re.compile(r"\b(?:why|how come|(?:don't|didn't|do not|did not) you)\b", re.I)
_BARE_HOLD = re.compile(r"(?:(?:but|and|so|ok|okay|also|please)[, ]+)*(?:don't|dont|do not|never) (?:merge|land)"
                        r"(?: (?:it|this|that|them|anything|yet|now))*(?: (?:before|until|till|unless|without) [^#]*)?[.!]*", re.I)


# A stop word of his that names no pull request holds at once and asks nothing (29 Dec 2026: after a "yes", "hold it" left
# the merge order pending and nothing refused the merge). Only the word alone: a line that names another thing ("stop using
# that word") is the model step's to read. With "merging", "merges", "anything" or "all" it speaks of every merge.
BARE_MAX = 80  # characters; a longer message is no bare word
_STOP_LEAD = r"\W*(?:(?:no|nope|ok(?:ay)?|but|and|so|oh|please|pls|actually|yes|yeah|wait)\W+)*"
_EVERY_MERGE = (r"(?:(?:all|every)(?:\W+of)?(?:\W+(?:the|these|those|them|my|our))?(?:\W+(?:merg(?:es|ing|e)|prs?|pull\W+requests?))?"
                r"|everything|anything|(?:the\W+|any\W+(?:more\W+)?)?(?:merges|merging|landings?))")
STOP_ALL = re.compile(_STOP_LEAD + r"(?:(?:stop|hold(?:\s+(?:off|on|up))?(?:\s+on)?|wait(?:\s+(?:on|with))?|pause|cancel|halt|freeze)\W+"
                      + _EVERY_MERGE + r"|no(?:\s+more)?\s+(?:merges|merging|landings?)"
                      r"|(?:don'?t|do\s+not|never)\s+(?:merge|land)\W+(?:anything|everything|any\W+more|them\W+all|all(?:\W+of\W+them)?"
                      r"|any\W+(?:prs?|pull\W+requests?)))"
                      r"(?:\W+(?:for\s+(?:now|today|tonight|the\s+(?:day|night|moment))|now|please|pls|then|today|tonight|tomorrow"
                      r"|(?:until|till|before)\b[^.!?\n]{1,40}))*\W*", re.I)
BARE_STOP = re.compile(_STOP_LEAD + r"(?:(?:stop|hold(?:\s+(?:off|on|up))?|wait|pause|cancel|halt|freeze|not\s+(?:now|yet)"
                       r"|(?:don'?t|do\s+not)(?!\W+(?:stop|wait|hold|pause|cancel|halt|freeze)))\b"
                       r"(?:\W+(?:it|that|this|them|both|the\s+merge|merge|for\s+now|now|please|pls))*\W*)+", re.I)
BARE_LIFT = re.compile(r"\W*(?:(?:ok(?:ay)?|yes|yeah|yep|alright|fine|now|please|pls)\W+)*"
                       r"(?:go(?:\s+(?:on|ahead))?|merge\s+(?:it|them)|continue)(?:\W+(?:then|now|please|pls))*\W*", re.I)


LIFT_ALL = re.compile(r"\W*(?:(?:ok(?:ay)?|yes|yeah|yep|alright|fine|now|please|pls|and|so)\W+)*"
                      r"(?:(?:you|u)\s+(?:can|may)\s+(?:start\s+merging|merge|merging)\s+again|start\s+merging\s+again"
                      r"|(?:resume|restart|unfreeze|unpause)\s+(?:the\s+)?(?:merges|merging|merge)|merges?\s+(?:are\s+)?(?:back\s+on|resumed))"
                      r"(?:\W+(?:then|now|please|pls))*\W*", re.I)
# The reply asks for his word without a question mark: "reply go and I'll start".
ASKS_FOR_WORD = re.compile(r"\b(?:say|reply|type|send|answer)\W{1,4}(?:with\s+)?(?:go|yes|continue|ok(?:ay)?)\b", re.I)


def bare_word(pattern, prompt) -> bool:
    """Is his whole message that word and nothing else? A question ("wait?") is none."""
    if len(str(prompt)) > BARE_MAX:
        return False
    typed = _typed()
    text = " ".join(re.sub(typed.ATTACHMENT_TAG, " ", str(prompt).translate(typed.APOSTROPHES)).split())
    return not text.endswith("?") and bool(pattern.fullmatch(text))


def stops_all(text) -> bool:
    """Do these words, alone, stop every merge?"""
    return bare_word(STOP_ALL, text) or bare_word(_GLOBAL_PAUSE, text)


# A hold clause aimed at merging that names no number, with a reason behind it at most: "don't merge before i tell you",
# "stop merging, i want to check something first". With "it", "this" or "that" it means what the word alone means; with no
# object, or "prs" or "stuff", every merge. Another named thing ("stop merging the two lists") is the model step's to read.
CLAUSE_MAX = 160  # characters: a clause and its reason
_IT = (r"(?:(?:it|this|that|them)(?:\W+(?:one|merge|pr|pull\W+request))?(?!\W+(?:one|merge|pr)\b)"
       r"|(?:the|this|that)\W+(?:merge|pr|pull\W+request))")
_ALL_OBJECT = (r"(?:anything|everything|any\W+more|them\W+all|all(?:\W+of\W+them)?"
               r"|(?:(?:any|the|all|all\W+the|these|those|my)\W+)?(?:prs|pull\W+requests|stuff|things)|any\W+(?:pr|pull\W+request|stuff))")
_MODS = r"(?:\W+(?:just\W+yet|yet|for\W+now|right\W+now|now|please|pls|today|tonight|tomorrow|for\W+(?:today|tonight|the\W+moment)))*"
_UNTIL = r"(?:\W+(?:until|till|before|unless|without)\b[^,.;!?\n]{0,60})?"
_REASON = (r"(?:[\s,.;:!-]+(?:(?:and|as|so)\W+)?(?:i\b|i'(?:m|d|ll|ve)\b|let\s+me\b|lemme\b|because\b|cause\b|cuz\b|since\b|we\b|first\b)"
           r"[^?]{0,100})?")
HOLD_CLAUSE = re.compile(
    _STOP_LEAD + r"(?:(?:(?:don'?t|do\s+not|never)\s+(?:merge|land)|stop\s+(?:merging|landing)"
    r"|(?:hold(?:\s+(?:off|on|up))?(?:\s+on)?|pause|halt|freeze|cancel|wait(?:\s+(?:on|with))?)\s+(?:the\s+)?(?:merges|merging|landings?)"
    r"|no(?:\s+more)?\s+(?:merge|merges|merging|landings?))(?:\W+(?P<it>" + _IT + r")|\W+(?P<all>" + _ALL_OBJECT + r"))?"
    r"|(?P<one>(?:hold(?:\s+(?:off|on|up))?(?:\s+on)?|stop|pause|cancel|halt|wait(?:\s+(?:on|with))?)\s+(?:the|this|that)\s+merge))"
    + _MODS + _UNTIL + _REASON + r"\W*", re.I)
# A bare "wait" or "hold on" with its reason to look first: the word alone, explained.
LOOK_FIRST = re.compile(
    _STOP_LEAD + r"(?:wait|hold(?:\s+(?:on|off|up))?|stop|pause)[\s,.;:!-]+(?:let\s+me|lemme|i\s+(?:want|need|have|wanna|gotta)(?:\s+to)?|i'll|i\s+will)"
    r"\s+(?:see|check|look|test|try|review|read|walk|verify|confirm)\b[^?]{0,40}\b(?:it|this|that|first|them)\b\W*", re.I)
# A stop word on "it" with its reason behind it, whatever the reason: "hold it, the price looks wrong". A condition
# ("until", "before", "if") is no reason and keeps its own reading.
REASONED = re.compile(
    _STOP_LEAD + r"(?:(?:stop|hold(?:\s+(?:off|on|up))?(?:\s+on)?|wait(?:\s+(?:on|with))?|pause|cancel|halt|freeze)\s+(?:it|this|that)"
    r"|(?:don'?t|do\s+not)\s+merge\s+(?:it|this|that))(?:\s*[,.;:!]|\s+-|\s+(?:because|cause|cuz|since))\s+([^?]+)", re.I)
_CONDITION = re.compile(r"\b(?:until|till|before|unless|without|if|when|once|after)\b", re.I)
# "pause #7", "hold 101", "wait with #7": a hold on that number, with or without the #, as an order may name it.
NUMBER_STOP = re.compile(_STOP_LEAD + r"(?:stop|hold(?:\s+off)?(?:\s+on)?|pause|halt|freeze|wait(?:\s+(?:with|on))?)\s+(?:(?:#|(?:pr|pull\W+request)\s*#?)(?=\d)|(?=\d{3,6}\b))(\d+)"
                         r"(?:\W+(?:for\s+now|now|please|pls))*(?:[.!]*|(?:\s*[,.;:]|\s+-|\s+(?:because|cause|cuz|since))\s+[^?]*)", re.I)
# A reason that orders a merge after all, or names one, is read by the other rules.
_REASON_ORDERS = re.compile(r"#\d|/pull/|\b\d{3,}\b|\b(?:but|except)\b|\bmerge\s+(?:it|them|this|that)\s+(?:now|anyway)\b|[,;]\s*(?:just\s+)?merge\b", re.I)


_UNTIL_PART = re.compile(r"\b(?:until|till|before)\b([^.;!?\n]*)", re.I)
_CHECK_WORDS = re.compile(r"\b(?:checks?|ci|tests?|green|pass(?:es|ed)?)\b", re.I)


def checks_only(text) -> bool:
    """Does the hold wait only for what the guard proves itself ("until the checks are green")? A passed check then meets it,
    so it is no hold of his. A part that names him or anything else ("until i tested it") is."""
    typed = _typed()
    part = _UNTIL_PART.search(str(text).translate(typed.APOSTROPHES))
    return bool(part and _CHECK_WORDS.search(part[1]) and not re.search(r"\b(?:i|me|my|we|you)\b", part[1], re.I)
                and typed._bar_only(part[1].strip()))


def hold_word(clause) -> str:
    """"all" or "newest" for a clause that holds merging and names no number, as stop_word reads it, else ""."""
    typed = _typed()
    text = " ".join(re.sub(typed.ATTACHMENT_TAG, " ", str(clause).translate(typed.APOSTROPHES)).split())
    if len(text) > CLAUSE_MAX or text.endswith("?") or checks_only(text) or _REASON_ORDERS.search(text, re.match(_STOP_LEAD, text).end()):
        return ""
    if said := HOLD_CLAUSE.fullmatch(text):
        return "newest" if said["it"] or said["one"] else "all"
    why = REASONED.fullmatch(text)  # a reason that speaks of a merge is read by the other rules
    return "newest" if LOOK_FIRST.fullmatch(text) or why and not _CONDITION.search(text) and not re.search(r"\bmerg", why[1], re.I) else ""


def stop_word(prompt) -> str:
    """"all" when his message only stops every merge, "newest" when it is only a stop word, else ""."""
    if checks_only(prompt):
        return ""
    return "all" if stops_all(prompt) else hold_word(prompt) or ("newest" if bare_word(BARE_STOP, prompt) else "")


def stop_note(root: Path, session: str, line: str) -> None:
    append(root, {"t": "stop-note", "id": uuid.uuid4().hex[:8], "session": session, "line": line})


def stop_notes(root: Path, session: str) -> list:
    """The lines about a hold or its end that this chat has not been told yet."""
    rows = signed_rows(root, ("stop-note", "stop-note-shown"))
    shown = {e.get("id") for e in rows if e.get("t") == "stop-note-shown"}
    return [e for e in rows if e.get("t") == "stop-note" and e.get("session") == session and e.get("id") not in shown]


# The agent's own line that a merge is under way: "Merging #7 now". It needs no order of his to be true.
ANNOUNCES = re.compile(r"\b(?:merging|(?:i'll|i will|i'm going to|i am going to|about to|going to)\s+(?:now\s+)?(?:auto[- ]?)?merge)\b", re.I)


def announced_merges(reply) -> dict:
    """{number: the sentence} for each pull request a sentence of the reply says it is merging."""
    out = {}
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", str(reply).translate(_typed().APOSTROPHES)):
        if ANNOUNCES.search(sentence):
            out.update({n: out.get(n, sentence) for n in _HOLD_PR.findall(sentence)})
    return out


def met_or_ordered(prompt: str, number: str, sentence: str) -> bool:
    """A typed hold the guard does not read, though it sets orders aside like any other: a passed check meets it, or the
    same words order that pull request's merge first ("wait for CI then merge #7", "don't merge #8 before #7")."""
    if checks_only(sentence):
        return True
    parts = re.split(r"\b(?:before|until|till)\b", sentence, maxsplit=1, flags=re.I)
    first = len(parts) == 2 and _HOLD_PR.findall(parts[0]) and number not in _HOLD_PR.findall(parts[0]) and number in _HOLD_PR.findall(parts[1])
    return bool(number and (first or ordered_after(prompt, sentence, number)))


def hold_places(root: Path, number: str, sentence: str, prompt: str, here: bool) -> list:
    """The repositories a typed hold on this number speaks of: each it links, and this one too when `here`."""
    places = link_repos(root, number, sentence, prompt) if number else [{}]
    if here and number and all(where.get("elsewhere") for where in places):
        places = [{}, *places]
    return places


def link_repos(root: Path, number: str, *texts) -> list:
    """The repository fields of a hold on this number: one row for each repository the first text that links it names, {} with no
    link. `elsewhere` marks another repository than this project's: its number is not this project's number."""
    for text in texts:
        found = sorted({(a or b).casefold() for a, b in re.findall(
            rf"github\.com/([\w.-]+/[\w.-]+)/pull/{number}\b|(?<![\w/.-])([\w.-]+/[\w.-]+)#{number}\b", text)})
        if found:
            import monitoring_only
            home = monitoring_only.origin_slug(root).casefold()
            return [{"repo": repo, **({} if repo == home else {"elsewhere": True})} for repo in found]
    return [{}]


def apply_stop(root: Path, session: str, prompt: str, reply: str, every=False, mark=None) -> bool:
    """Hold what his bare stop word means, with no model step. `every`: all his pending and queued orders and every other merge
    of the project. Else his newest order in this chat, every order the last reply names (several from one message count
    together), any order that names no PR yet and each pull request the reply says it is merging, order or none. The id of the
    stop, "" when it made none."""
    words = " ".join(prompt.split())
    orders = [d for d in replay(root).values() if d.get("action") == "merge" and d.get("kind") != "standing"
              and d["status"] in ("pending", "queued", "executed")]
    open_ = [d for d in orders if d["status"] != "executed"]
    mine = [d for d in orders if d.get("session") == session]
    shown = set(_HOLD_PR.findall(reply))
    if every:
        held = open_
    else:
        newest = next((d for d in reversed(open_) if d.get("session") == session and d["pr"]), None)
        both = re.search(r"\bboth\b", words, re.I)  # "hold both": every order of this chat
        held = [d for d in open_ if d["pr"] and (d["pr"] in shown or both and d.get("session") == session
                or newest and d.get("session") == session and (
                    d.get("ts") == newest.get("ts")  # one message's orders; a quote with no number ("yes") joins none
                    or d["quote"] == newest["quote"] and re.search(r"\d", d["quote"])))]
        held += [d for d in open_ if d.get("session") == session and not d["pr"]]
    done = {d["pr"] for d in orders if d["status"] == "executed"} - {d["pr"] for d in open_}
    said = {} if every else {n: line for n, line in announced_merges(reply).items() if n not in done}
    if not held and not said and not every:  # nothing left to hold: say so when the one he means is merged
        if any(d.get("stopped") and d.get("stopped_in") == session for d in replay(root).values()):
            return ""  # held already
        last = next((d for d in reversed(mine) if d["pr"]), None)
        merged = sorted({d["pr"] for d in orders if d["status"] == "executed" and d["pr"] and (d["pr"] in shown or d is last)}, key=int)
        if merged:
            stop_note(root, session, f'#{", #".join(merged)} is already merged, so "{words}" holds nothing there.')
        return ""
    stop = uuid.uuid4().hex[:8]
    numbers = list(dict.fromkeys(d["pr"] for d in held if d["pr"]))
    for number in numbers:  # a hold like any typed one: it drafts the PR and withdraws what a worker was told
        same = [d for d in held if d["pr"] == number]
        append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": session, "action": "hold", "kind": "bare-stop",
                      "stop": stop, "target": number, "target_text": "", "exclude": [], "condition": "until the developer says so",
                      "quote": words, "supersedes": [d["id"] for d in same], "open_before": [], "head": "",
                      "repo": repo_of(root, same[-1]), **(mark or {})})
    for number, sentence in said.items():
        if number in numbers:
            continue
        numbers.append(number)
        for where in link_repos(root, number, sentence):
            append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": session, "action": "hold", "kind": "bare-stop",
                          "stop": stop, "target": number, "target_text": "", "exclude": [], "condition": "until the developer says so",
                          "quote": words, "supersedes": [], "open_before": [], "head": "", **where, **(mark or {})})
    if every:  # no number: it covers each order, those with no PR yet included, and every merge the guard is asked about
        append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": session, "action": "hold", "kind": "bare-stop",
                      "stop": stop, "every": True, "target": "", "target_text": "", "exclude": [],
                      "condition": "until the developer says so", "quote": words, "supersedes": [], "open_before": [], "head": ""})
    for d in [] if every else held:
        if not d["pr"]:  # nothing to draft or withdraw: set aside, so it cannot bind later
            append(root, {"t": "cancel", "id": d["id"], "reason": "stopped by his bare word", "stop": stop, "session": session})
    what = "every merge in this project" if every else ", ".join("#" + n for n in numbers) or "the merge order that names no PR yet"
    stop_note(root, session, f'held {what} on "{words}"; his "merge it" lifts it, and so does "go" under a reply about this hold.')
    import orchestrator_log
    orchestrator_log.signal("bare-stop-hold", orders=len(held))
    return stop


HOLD_TALK = re.compile(r"\b(?:held|holding|on\s+hold|(?:the|a|that|this|your|my)\s+hold|lift\w*)\b"
                       r"|\bmerg\w*\b[^.?!\n]{0,60}\b(?:prs?|pull\W+requests?)\b"
                       r"|\b(?:prs?|pull\W+requests?)\b[^.?!\n]{0,60}\bmerg", re.I)


def speaks_of_the_hold(reply, numbers) -> bool:
    """Does the reply name a held number, a hold, or the merging of pull requests? A "go" or "continue" under anything
    else ("The form is half done.") is about that."""
    text = NOT_HIS_QUESTION.sub("", str(reply).translate(_typed().APOSTROPHES))
    return bool(set(_HOLD_PR.findall(text)) & set(numbers) or HOLD_TALK.search(text))


def asks_something_else(reply, numbers) -> bool:
    """Does the reply ask him something, and nothing it asks is about merging, a hold or one of these numbers? Then a "go" or
    "continue" answers that."""
    text = NOT_HIS_QUESTION.sub("", str(reply).translate(_typed().APOSTROPHES))
    asks = [s for s in re.split(r"(?<=[.?!])[\s*_\"')]+|\n+", text) if s.rstrip(" *_`\"')").endswith("?") or ASKS_FOR_WORD.search(s)]
    return bool(asks) and not any(re.search(r"\bmerg|\bhold\b|\blift", s, re.I) or set(_HOLD_PR.findall(s)) & set(numbers) for s in asks)


def standing_stops(state: dict) -> list:
    """The stops on every merge that stand: no lift of his ended them."""
    return [d for d in state.values() if d.get("every") and d["action"] in ("hold", "cancel") and d["status"] == "recorded"
            and not d.get("lifted") and not d.get("soft")]


def restored(root: Path, before: dict) -> list:
    """The pull requests whose order the lift just appended gave back."""
    return [d["pr"] for i, d in replay(root).items() if d["action"] == "merge" and d["status"] == "pending" and d["pr"]
            and before.get(i, {}).get("status") != "pending"]


def apply_lift_all(root: Path, session: str, prompt: str, sender=lambda: "") -> bool:
    """His "resume merging" ends every stop on all merges that stands, whichever chat he said it in. False when none does.
    `sender`: why the words are not his, asked only when there is something to end."""
    if not standing_stops(replay(root)) or sender():
        return False
    before = replay(root)
    stops = {d["stop"] for d in before.values() if d["action"] in ("hold", "cancel") and d.get("every") and d.get("stop")}
    aside = {i for d in before.values() if d.get("stop") in stops for i in d.get("supersedes") or []}
    append(root, {"t": "lift", "every": True, "session": session})
    gone = sorted({d["pr"] for i, d in replay(root).items() if i in aside and d["pr"] and d["status"] == "superseded"}, key=int)
    stop_note(root, session, f'lifted on "{" ".join(prompt.split())}": no stop on every merge stands.'
              + "".join(f' The order for #{n} it set aside stays off: only his new "merge #{n}" gives it. Tell him so.' for n in gone))
    return True


def go_lifts_nothing(root: Path, session: str, prompt: str, reply: str, sender=lambda: "") -> None:
    """Says which hold of this chat a "go" left standing, and the words that end it, unless the go answers something else."""
    state = replay(root)
    last = {d["pr"]: d for d in state.values() if d.get("pr") and d.get("kind") != "standing"}
    held = [n for n, d in last.items() if d["action"] == "hold" and d["status"] == "recorded" and not d.get("lifted") and d.get("session") == session
            and any(o["action"] == "merge" and o["pr"] == n and o["status"] == "superseded" for o in state.values())]
    asked = asked_merge_of(reply, root)
    if not held or asks_something_else(reply, held) or asked and asked not in held or sender():
        return
    for n in held:
        stop_note(root, session, f'"{" ".join(prompt.split())}" does not lift his "{last[n]["quote"][:80]}": #{n} stays held, and only his new "merge #{n}" orders it. Tell him so.')


def apply_lift(root: Path, session: str, prompt: str, reply: str, sender=lambda: "") -> bool:
    """His "go" or "merge it" ends the newest hold a bare word of this chat made: the guard reads it no more, and an order
    comes back only where the word alone had set it aside. True when an order came back and nothing else is to be read; else
    his words are read on, as an order they may give. Nothing is lifted when the last reply asks him about another pull
    request: his word answers that."""
    took = []  # (place in the ledger, the stop, the row): the orders a bare word of this chat set aside, and its own rows
    state = replay(root)
    for d in state.values():
        if d.get("stopped") and d.get("stopped_in") == session:
            took.append((d["stopped_at"], d["stopped"], d))
        elif d.get("kind") == "bare-stop" and d.get("session") == session:
            took.append((d["at_line"], d["stop"], d))
    if not took:
        return False
    newest = max(took, key=lambda t: t[0])[1]
    numbers = list(dict.fromkeys(d["pr"] for _, stop, d in took if stop == newest and d["pr"]))
    every = any(d.get("every") for _, stop, d in took if stop == newest)
    asked = asked_merge_of(reply, root)
    if asked and asked not in numbers:
        return False
    if not re.search(r"\bmerge\b", prompt, re.I) and (not speaks_of_the_hold(reply, numbers) or asks_something_else(reply, numbers)):
        return False  # "merge it" speaks of merging by itself; "go" may be about anything else in the reply
    if sender():
        return False
    append(root, {"t": "lift", "stop": newest, "session": session})
    back = restored(root, state)
    said = (f'his order for {", ".join("#" + n for n in back)} stands again' if back else
            "no stop on every merge stands" if every else "that hold has ended; an order it set aside for good is given again")
    stop_note(root, session, f'lifted on "{" ".join(prompt.split())}": {said}.')
    return bool(back)


def holds_now(folder: Path, prompt: str, number: str, repo: str) -> bool:
    """Do these words, not in the ledger yet, hold this pull request: a stop word, or a typed hold on it or on every merge?
    Text that carries an agent's label is none of his and holds nothing."""
    words = typed_only(prompt).strip()
    return bool(words and (stop_word(words) or any(
        not met_or_ordered(words, n, sentence) and (not n or n == number and any(
            where.get("repo", repo).casefold() == repo.casefold() for where in link_repos(folder, n, sentence, words)))
        for n, sentence in typed_holds(folder, words))))


def being_read(folder: Path, receipt: dict, number: str, repo: str, newer=False) -> bool:
    """Is the model still to say what these words mean for this pull request? For a bare order beside no stop word the wait is short.
    `newer`: a later message orders it, and nobody has read that one either."""
    words = typed_only(str(receipt.get("prompt") or "")).strip()
    at, clock = _instant(str(receipt.get("ts") or "")), _instant(now())
    if number and (order := taken_back(folder, words, str(receipt.get("session_id") or "")).get(number)):
        return (repo_of(folder, order) or repo).casefold() == repo.casefold()
    sid = str(receipt.get("session_id") or "")
    if (number and not newer and number not in bare_orders(words) | commanded(words) and at and (words or receipt.get("prompt_digest")) and not BENIGN.fullmatch(words)
            and (order := orders_beside(folder, "", sid).get(number)) and (_instant(str(order.get("ts") or "")) or at) <= at
            and (repo_of(folder, order) or repo).casefold() == repo.casefold()):
        return True  # typed after his order in its chat: whatever it says, the merge waits until somebody has read it
    return bool(number and number in mixed(words) and (may_stop(words) or number not in bare_orders(words) | commanded(words) or at and clock and (clock - at).total_seconds() < READ_S)
                and any(where.get("repo", repo).casefold() == repo.casefold() for where in link_repos(folder, number, words)))


def stop_waiting(folder: Path, number: str = "", repo: str = "") -> str:
    """A hold of his that the prompt hook stored and no drain has read yet, when it covers this pull request, else ""."""
    try:
        names = sorted(os.listdir(folder / ".context" / "decision-intake"))  # a folder nobody can list is no empty one
    except FileNotFoundError:
        return ""
    receipts = {}
    for path in (folder / ".context" / "decision-intake" / n for n in names if n.endswith(".json")):
        with contextlib.suppress(FileNotFoundError, ValueError):
            receipts[path] = json.loads(path.read_text())
    orders = [str(r.get("ts") or "") for r in receipts.values() if isinstance(r, dict) and number and number in bare_orders(str(r.get("prompt") or ""))
              and hmac.compare_digest(str(r.get("sig") or ""), _sig({k: v for k, v in r.items() if k != "sig"}))]
    for path, receipt in receipts.items():
        try:
            signature = receipt.pop("sig")
            if (hmac.compare_digest(signature, _sig(receipt)) and not receipt.get("headless")
                    and path.stem == receipt["id"] and receipt["root"] == str(folder.resolve())  # else no drain removes it
                    and (holds_now(folder, str(receipt.get("prompt") or ""), number, repo) or being_read(folder, receipt, number, repo, any(ts > str(receipt.get("ts") or "") for ts in orders)))):
                return " ".join(str(receipt.get("prompt") or "a long message").split())
        except (FileNotFoundError, ValueError, TypeError, KeyError, AttributeError):  # drained meanwhile, or no receipt
            continue
    return ""


def hold_over(hold) -> bool:
    """A hold for a time his words name ("today", "this week") has ended: the reading bin/ask_audit.py gives a hold. Never
    a row with another condition still open, where the time word speaks of something else (29 Dec 2026: "tonight")."""
    import ask_audit
    condition = str(hold.get("condition") or "now")
    if (condition not in ("now", "when_done") and not condition.startswith("until the developer says")
            and not ask_audit.SPAN.search(condition)):
        return False
    at = _instant(str(hold.get("ts") or ""))
    end = at and ask_audit.span_end({"type": "hold", "quote": str(hold.get("quote") or ""), "t": at.timestamp()})
    return bool(end and _instant(now()).timestamp() > end)


def readable_key(roots) -> None:
    """Raise when a ledger holds rows and the key that proves them is gone: every row would read as nobody's, and no hold would
    stand. Asked before anything writes a new key over the lost one."""
    if (_home() / "decision-ledger.key").is_file():
        return
    for root in roots:
        try:
            rows = record_sync.lines(root, "decisions")
        except FileNotFoundError:
            continue
        if rows:
            raise OSError(f"the key of {root / STORE} is missing")


def relay_rows(repo: str, number: str) -> list:
    """The signed hold forwarded to this machine for #N, as a ledger row, when nothing forwarded after it ends it: on a worker's
    machine it is all there is of his word. A forwarded order carries the time it was sent, not said, so it ends no hold of a
    ledger. A file that cannot be read, or whose key is gone, raises."""
    try:
        lines = (_home() / "decision-relays.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    if lines and not (_home() / "decision-relay.key").is_file():
        raise OSError("the key of the forwarded orders is missing")
    rows, stamp = [], dt.datetime.now(dt.timezone.utc)
    for line in lines:
        try:
            t = json.loads(line)
            if (t.get("pr") != str(number) or str(t.get("repo", "")).lower() != repo.lower()
                    or not hmac.compare_digest(str(t.get("sig", "")), _relay_sig(t))
                    or dt.datetime.fromisoformat(t["expires"]) < stamp):
                continue
            hold = t["action"] == "hold"
            rows.append({"action": "hold" if hold else "merge", "status": "recorded" if hold else "pending", "kind": "unread" if t.get("unread") else "relay", "asked": bool(t.get("asked")),
                         "pr": str(number), "repo": t["repo"], "ts": t["ts"], "quote": t.get("quote", ""),
                         "condition": t.get("condition") or "now"})
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    newest = max(reversed(rows), key=lambda row: _instant(row["ts"]) or stamp, default=None)  # within one second the later line
    return [newest] if newest and newest["action"] == "hold" else []


def his_stop(roots: list, repo: str, number: str, beside=()) -> dict | None:
    """The row of the hold of his that stands on this pull request, None for none. His newest word per pull request decides,
    across the ledgers of `roots`: a hold or cancel that names it, or one on every merge, against a later merge order for it.
    `beside` are other projects' ledgers: only a row that links this repository speaks here. A ledger that cannot be read
    raises: nobody knows then what he holds."""
    readable_key([*roots, *beside])
    first = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    ledgers = [[(root, d) for d in replay(root).values()] for root in roots]
    ledgers += [[(root, d) for d in replay(root).values() if d.get("pr") and str(d.get("repo") or "").casefold() == repo.casefold()]
                for root in beside if root not in roots]
    if number:
        ledgers.append([(None, d) for d in relay_rows(repo, number)])
    def moment(pair):  # the record's own order stands inside a ledger; between two the time decides, and a hold wins a tie and a time nobody can read
        hold = pair[1].get("action") in ("hold", "cancel")
        return _instant(str(pair[1].get("ts") or "")) or (last_ if hold else first), hold
    last_ = dt.datetime.max.replace(tzinfo=dt.timezone.utc)
    rows = list(heapq.merge(*ledgers, key=moment))
    ordered = max((moment(pair)[0] for pair in rows if pair[1].get("action") == "merge" and number and pair[1].get("pr") == number and pair[1]["status"] != "cancelled"), default=first)
    names = {number, *(old for _, d in rows if d.get("pr") == number for old in d.get("carried_from", []))} if number else set()
    held, origins = None, {}
    for root, d in rows:
        if d.get("action") in ("hold", "cancel") and d.get("status") == "recorded" and d.get("kind") != "standing":
            if d.get("late") and moment((root, d))[0] < ordered:
                continue  # read late, and he ordered it after he typed this
            if d.get("program") or d.get("lifted") or d.get("soft") or not (d.get("every") or d.get("pr") in names) or hold_over(d):
                continue
            if not d.get("every"):  # a number is the number of one repository
                if not d.get("repo") and root not in origins:
                    import monitoring_only
                    origins[root] = monitoring_only.origin_slug(root)
                if str(d.get("repo") or origins.get(root) or repo).casefold() != repo.casefold():
                    continue
            held = held if held and d.get("kind") == "unread" else d  # a wait of ours covers no hold of his
        elif d.get("action") == "merge" and number and d.get("pr") == number and d["status"] != "cancelled":
            if d.get("late") and held and moment((root, held))[0] >= moment((root, d))[0]:
                continue  # read late, and he held it after he typed this
            held = None  # "superseded" too: a later hold that counts is read in its own turn, one that does not must not revive this
    return held


def old_stops(root: Path) -> str:
    """One line on the stops of every merge written before such a stop was marked: told, not enforced. "" for none."""
    old = [d for d in replay(root).values() if d.get("action") in ("hold", "cancel") and d.get("status") == "recorded"
           and d.get("kind") != "standing" and not d.get("every") and not d.get("pr")
           and finite_veto_covers(d, {"id": "", "pr": "0"})]
    return (f'not enforced: {len(old)} older stop(s) of his on every merge ({", ".join(d["id"] for d in old)}). '
            "`decision_ledger.py list` shows them") if old else ""


def typed_target(number: str, sentence: str) -> dict:
    """The text fields of a typed hold row: a sentence with no number is kept, unless it stops every merge."""
    every = not number and (stops_all(sentence) or hold_word(sentence) == "all")
    return {"target_text": "" if number or every else sentence[:300], **({"every": True} if every else {})}


_LATER = re.compile(r"\b(?:later|tomorrow|not|never|(?:after|once|when|if)\s+i)\b", re.I)


def ordered_after(prompt: str, part: str, number: str) -> bool:
    """Is "merge" for this pull request the last thing the sentence with this hold says ("wait for CI then merge #7", "don't
    hold #7, merge it")? Then the stop word before it speaks of something else, and #N is ordered, not held."""
    typed = _typed()
    flat, want = str(prompt).translate(typed.APOSTROPHES), " ".join(str(part).translate(typed.APOSTROPHES).split()).strip(" .!")
    sentence = next((s for s in typed.SENTENCE_SPLIT_RE.split(flat) if want in " ".join(s.split())), str(part))
    last = re.split(r",|\bthen\b|\bbut\b", sentence)[-1].strip().rstrip(".!")
    return bool(re.match(r"(?:(?:and|so|just|please|ok(?:ay)?)\s+)*merge\b", last, re.I) and not _LATER.search(last)
                and (number in _HOLD_PR.findall(last) or not re.search(r"\d", last)) and typed.explicit_order(sentence, number))


MIXED_CHARS = 2000  # what the model step is given of a message; a longer text is a pasted one
READ_S = 60  # how long a number ordered with no word of its own beside it waits for the model
# With one of these in the message, no answer of the model means that every number in it waits. Else bare_orders are ordered.
_ASIDE = re.compile(r"\b(?:stop|hold|wait|pause|cancel|halt|freeze|skip|close|later|tomorrow|yet|leave|keep|forget|ignore|drop|instead|except|nvm|mind"
                    r"|no|nope|not|never|dont|cannot|(?:do|ca|wo|is|are|should|must)n'?t)\b", re.I)


_JOINS_ONLY = re.compile(r"\b(?:(?:when|if) ready|(?:auto[- ]?)?merge|\d+|and|also|then|now|the|it|this|these|them|both|in|prs?|pull|requests?|ok(?:ay)?|yes|yeah|please|pls|thanks|thx|thank you)\b", re.I)


def own_words(prompt: str) -> str:
    """A link and a command's name are no words of his."""
    return re.sub(r"https?://\S+|\(typed /[^)]*\)|(?<!\S)/[a-z][\w:-]*|\[(?:Image|Pasted text) #\d+[^\]]*\]", " ", prompt.translate(_typed().APOSTROPHES))


def may_stop(prompt: str) -> bool:
    return bool(_ASIDE.search(own_words(prompt)))


_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_WEEKDAYS = "mon tue wed thu fri sat sun".split()
_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_WEEKDAY = r"(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)"
_COUNT = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "ten": 10, "half an": .5}
_TIME_ENDS = r"(?![\w:'’%/#-]|\.\d)"
_IN_TIME = re.compile(r"\b(?:in|after) (half an|an?|one|two|three|four|five|ten|\d{1,3}(?:[.,]\d+)?) ?(m|mins?|minutes?|h|hrs?|hours?|days?)" + _TIME_ENDS
                      + r"|\bin (two|three|four|five|ten|\d{1,3})(?![.,]\d)(?=\W*(?:$|[,.;!?)]| (?:then|please|pls|and|but|if|when|once)\b))", re.I)  # "after 6" is a clock
_MORE_TIME = re.compile(r"\s*(?:and (?:a )?(?:half|quarter|\d+ ?m)|or (?!so\b)|to \d|[-–]|\d)", re.I)  # "an hour and a half", "an hour or two"
_DATE = re.compile(rf"\b(?:(\d{{4}})-(\d\d)-(\d\d)|(\d{{1,2}})(?:st|nd|rd|th)?(?: of)? ({_MONTH})|({_MONTH}) (\d{{1,2}})(?:st|nd|rd|th)?)" + _TIME_ENDS, re.I)
_DAY = re.compile(rf"\b(today|tonight|tomorrow|(?:next )?(?:week(?!end)|{_WEEKDAY}|weekend))" + _TIME_ENDS, re.I)
_PART = re.compile(r"\b(tonight|(?:this |the )?(?:morning|afternoon|evening|night)|noon|midnight)" + _TIME_ENDS, re.I)
_CLOCK = re.compile(r"(?:\b(?:at|after|from|around|not before) |@ ?|(?<![\w#:.,-]))(?:(\d{1,2})[:.](\d\d) ?(am|pm|h|uhr)?|(\d{1,2}) ?(am|pm|h|uhr|o'?clock))" + _TIME_ENDS
                    + r"|(?:\b(?:at|after|from|around|not before) |@ ?)(\d{1,2})(?=\W*(?:$|[,.;!?)]| (?:then|please|pls|on|today|tonight|tomorrow|in the|and)\b))", re.I)
_VAGUE_TIME = re.compile(r"\b(?:later|soon|eod|end of (?:the )?day|in (?:a )?(?:bit|while|moment|few (?:min\w*|hours?|days?))|after (?:lunch|dinner|breakfast|work)|next week(?!end))" + _TIME_ENDS, re.I)
UNREADABLE = "?"


def start_time(words: str, at) -> object:
    """The moment these words let a merge begin, counted from `at`, when he typed them, on his clock. None when they name no start ("today", "by 5"),
    UNREADABLE when they name one that nobody can tell. A bare hour is the next one on the clock; beside a day 1 to 6 are the afternoon."""
    text = " ".join(own_words(words).lower().replace("no earlier than", "not before").split())
    text = re.sub(r"\bnot (?:until|till)\b", "not before", re.sub(r"\b(at|around) ([01]?\d|2[0-3])([0-5]\d)\b", r"\1 \2:\3", text))
    if re.search(r"\b(?:by|until|till|no later than|latest)\b|(?<!not )\bbefore\b", text):
        return None
    if m := _IN_TIME.search(text):
        if _MORE_TIME.match(text[m.end():]):
            return UNREADABLE
        said = m[1] or m[3]
        count = _COUNT.get(said) or float(said.replace(",", "."))
        unit = (m[2] or "m")[0]
        return at + dt.timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[unit]: count})
    if _VAGUE_TIME.search(text):
        return UNREADABLE
    midnight, day, rest = at.replace(hour=0, minute=0, second=0, microsecond=0), None, text
    if m := _DATE.search(text):
        month = int(m[2]) if m[1] else _MONTHS.index((m[5] or m[6])[:3]) + 1
        try:
            day = midnight.replace(year=int(m[1] or at.year), month=month, day=int(m[3] or m[4] or m[7]))
            if not m[1] and (midnight - day).days > 180:
                day = day.replace(year=at.year + 1)
        except ValueError:
            return UNREADABLE
        rest = text[:m.start()] + " ; " + text[m.end():]
    elif m := _DAY.search(text):
        name = m[1]
        if name in ("today", "tonight"):
            day = midnight
        elif name == "tomorrow":
            day = midnight + dt.timedelta(days=1)
        elif name == "weekend":
            day = midnight + dt.timedelta(days=max(0, 5 - at.weekday()))
        elif name.startswith("next ") or name == "week" or _WEEKDAYS.index(name[:3]) == at.weekday():
            return UNREADABLE if name != "week" else None  # "next friday", or friday said on a friday: which one?
        else:
            day = midnight + dt.timedelta(days=(_WEEKDAYS.index(name[:3]) - at.weekday()) % 7)
    part, clock = _PART.search(rest), _CLOCK.search(rest)
    late = bool(part and re.search("tonight|afternoon|evening|night|noon", part[1]))
    if clock:
        hour, minute = int(clock[1] or clock[4] or clock[6]), int(clock[2] or 0)
        half = (clock[3] or clock[5] or "") if (clock[3] or clock[5]) in ("am", "pm") else ""
        if hour > 24 or minute > 59 or half and not 1 <= hour <= 12:
            return UNREADABLE
        either = not half and 1 <= hour <= 12 and not str(clock[1] or "").startswith("0") and not (clock[3] or clock[5]) in ("h", "uhr")
        if part and re.search("(?<!mid)night", part[1]) and half != "pm" and hour <= 12 and (half or hour % 12 < 5):
            hour, either = hour % 12 + 24, False  # "tonight at 1" is after midnight
        elif half:
            hour = hour % 12 + 12 * (half == "pm")
        elif either and (late or day and day != midnight and hour < 7 and not part):
            hour, either = hour % 12 + 12, False
        elif either and part:
            either = False
        moment = lambda d, h: d + dt.timedelta(hours=h, minutes=minute)  # noqa: E731
        if day and day != midnight:
            found = moment(day, hour)
            return found if found > at else UNREADABLE
        today = [moment(midnight, h) for h in ([hour % 12, hour % 12 + 12] if either else [hour])]
        ahead = [t for t in today if t > at - dt.timedelta(minutes=1)]
        if ahead:
            return ahead[0]
        return UNREADABLE if day or at - today[-1] < dt.timedelta(hours=1) else today[0] + dt.timedelta(days=1)
    if part:
        name = part[1].split()[-1]
        hour = {"morning": 6, "noon": 12, "afternoon": 12, "evening": 18, "tonight": 18, "night": 18, "midnight": 24}[name]
        found = (day or midnight) + dt.timedelta(hours=hour)
        if found > at:
            return found
        if name == "morning" and not day and not part[1].startswith("this"):
            return found + dt.timedelta(days=1)
        return UNREADABLE if name == "noon" or day and day < midnight else None
    if day is None:
        return None
    return UNREADABLE if day < midnight else day if day > at else None


def pr_numbers(prompt: str) -> set:
    """The numbers of a message that name a pull request, so that "in 5" and "30 dec" beside them are none."""
    return numbers_named(prompt) | {n for n, _ in order_numbers(prompt)}


_FILLER = r"(?:[\s,:&+]|#\d+|\b(?:it|them|that|this|these|both|all|and|also|too|prs?|pull|requests?|please|pls|the|then|in|into|main|master)\b(?! \d)(?!\s+(?:morning|afternoon|evening|night|next)))*"
_OPENING = r"(?:ok(?:ay)?|yes|yeah|yep|alright|fine|so|and|please|pls|then)"
_MERGE = r"(?:auto[- ]?)?merge\b"


def marked(prompt: str, number: str, sentence: str) -> str:
    """The sentence with "#" before each number that names a pull request, so that every other one counts something. "At 1530" is a clock."""
    known, text = pr_numbers(prompt) | {number}, re.sub(r"https?://[^\s,;]*/pull/(\d+)[^\s,;]*", r" #\1 ", sentence.translate(_typed().APOSTROPHES))
    text = _AT_HHMM.sub(r"\1 \2:\3", text)
    return " ".join(re.sub(r"#?\b(\d+)\b(?![:.]\d)", lambda m: f"#{m[1].lstrip('0')}" if m[1].lstrip("0") in known else m[0], text).split())


_AT_HHMM = re.compile(r"\b(at|around) ([01]?\d|2[0-3])([0-5]\d)\b(?![:.\d])", re.I)
_EVENT = re.compile(r"(?:(?:but|only|and|just|not)\s+)*(?:when(?:ever)?|once|after|until|till|before|as soon as|as of|the moment)\b", re.I)
_SPAN = re.compile(r"\d ?(?:h|m|s)\b|\b(?:sec|min|hour|hr|day|week|month|year|moment|while|bit)", re.I)
_HIS_OWN = re.compile(r"\b(?:i|i'\w+|im|ive|me|my|we|we'\w+)\b", re.I)
_OF_THE_WORK = re.compile(r"#\d|\b(?:you|you'\w+|youre|your|it|it's|its|ci|checks?|tests?|build|pipeline|deploy\w*|releas\w*|rebas\w*|fix\w*)\b|\bthat$", re.I)


def untellable(words: str) -> bool:
    """Do these words, right behind or before a merge, put it off to a moment that no clock and no check can tell ("when i'm back",
    "after the call", "in a couple of hours")? What the work itself can show ("once you fixed it", "when CI is green") is a condition."""
    t, text = _typed(), " ".join(words.split()).lower()
    clock = _CLOCK.search(text) or _DAY.search(text) or _PART.search(text) or _DATE.search(text) or _IN_TIME.search(text) or _SPAN.search(text) or re.search(r"\b(?:it's|its|it is) \d", text)
    if _EVENT.match(text) and (not re.match(r"before\b", text)):
        if re.search(r"#\d", text) or t._bar_only(re.sub(r"\d+", " ", text)) and not clock:
            return False
        return bool(clock or _HIS_OWN.search(text) or not (_OF_THE_WORK.search(text) or t.CONDITIONAL_RE.search(text) or t.STATE_RE.search(text) or t.STILL_WAITS_RE.search(text)))
    return bool(clock or re.match(r"around\b|(?:at|from)\b.*\d", text) or re.match(r"on\b.*\d(?:st|nd|rd|th)\b", text)) and not re.match(r"(?:by|today)\b", text)


def put_off(prompt: str, number: str, sentence: str, own="") -> dict:
    """The row's time field for words beside the merge that time_beside could not read: UNREADABLE, so the order waits and he is asked."""
    text, opens = marked(prompt, number, sentence), rf"(?:{_EVENT.pattern}|(?:in|at|on|around|from)\b|{'|'.join(_unnamed(p.pattern) for p in (_DAY, _PART, _DATE, _CLOCK))})"
    rest = r"(?:(?!\b(?:then|but|so|please|pls|if|unless|merge)\b|\band\b(?! (?:a )?(?:half|quarter)\b| \d+ ?m))(?:[^.,;!?\n]|[.,](?=\d)))*"
    behind = rf"#{number}\b" if re.search(rf"#{number}\b", text) else rf"\b{_MERGE}"
    found = [m["w"] for m in (re.search(rf"{behind}{_FILLER}(?:but\s+|only\s+)*(?P<w>{opens}{rest})", text, re.I),
                              re.match(rf"\W*(?:{_OPENING}[\s,]+)*(?P<w>{opens}{rest})[\s,]*(?:(?:then|please|pls|so|you can|just)\s+)*{_MERGE}", text, re.I)) if m]
    words = next((w.strip(" ,") for w in (*found, *own.split("; ")) if untellable(w.strip(" ,"))), "")
    if not words:
        return {}
    return only_time(words) and when(words) or {"not_before": UNREADABLE, "time_words": words[:80]}


def time_beside(prompt: str, number: str, sentence: str) -> str:
    """The words for a time that stand right beside the merge of this number ("merge #101 in 5", "tomorrow merge it"), "" for none. A time
    further off speaks of something else ("I tested it this morning, merge 101") and is the model's to judge."""
    text = marked(prompt, number, sentence)
    one = rf"(?:(?:(?:at|on|in|the|from|around|after|not before|not|no earlier than|and)\s+)*(?:{_IN_TIME.pattern}|{_DATE.pattern}|{_DAY.pattern}|{_PART.pattern}|{_CLOCK.pattern}|{_VAGUE_TIME.pattern}))"
    phrase = rf"(?P<when>{_unnamed(one)}(?:[\s,]+{_unnamed(one)})*)"
    ends = r"(?=\s*(?:$|[.;!?\n,)]|and\b(?! (?:(?:a )?(?:half|quarter)\b|\d+ ?m))|or so\b|(?:then|please|pls|if|when|once|but|so|not|ok|thanks?)\b))"
    filler, lead, merge = _FILLER, _OPENING, _MERGE
    behind = [rf"#{number}\b{filler}{phrase}{ends}", rf"\b{merge}\s+{phrase}(?:[\s,:&+]|#\d+|\b(?:and|also|prs?)\b)*#{number}\b"] if number and re.search(rf"#{number}\b", text) else [rf"\b{merge}{filler}{phrase}{ends}"]
    before = rf"(?:^|[.;!?\n]\s*)(?:{lead}[\s,]+)*{phrase}[\s,]*{merge}"
    found = next(filter(None, (re.search(pattern, text, re.I) for pattern in (*behind, before))), None)
    return found["when"].strip(" ,") if found else ""


def _unnamed(pattern: str) -> str:
    """The same pattern with no groups of its own."""
    return re.sub(r"(?<!\\)\((?!\?)", "(?:", pattern)


def when(words: str) -> dict:
    """The row's field for his time: `not_before`, a moment with its offset, or UNREADABLE. Empty when the words name no start."""
    typed_at = _instant((_intake_batch or {}).get("ts") or now())
    start = start_time(words, typed_at.astimezone()) if words and typed_at else None
    return {} if start is None else {"not_before": start if start == UNREADABLE else start.isoformat(timespec="seconds"), "time_words": words[:80]}


def his_time(order: dict) -> str:
    """What an order with a time of his waits for, "" once it is there. A time nobody can read never comes by itself: it is a question to him."""
    start = str(order.get("not_before") or "")
    if not start:
        return ""
    words, begins = order.get("time_words") or order.get("quote") or "", _instant(start)
    if not begins:
        return f'{HIS_TIME} "{words}", and nobody can tell when that is. Ask him with one question; a new "merge #{order.get("target") or order.get("pr") or "N"}" of his orders it now'
    if (_instant(now()) or begins) >= begins:
        return ""
    return f'{HIS_TIME} "{words}", not before {begins.astimezone():%d %b %H:%M (%z)}'


HIS_TIME = "his time"


def timed(prompt: str, text: str) -> str:
    """The text with "at" for each small number that names no pull request: "in 5" and "30 dec" are words beside the merge, a list's "1." is none."""
    known = pr_numbers(prompt)
    return re.sub(r"(?<!\d)\d{1,2}(?!\d)", lambda m: m[0] if m[0].lstrip("0") in known else "at", re.sub(r"(?m)^\s*\d{1,2}[.)]\s", " ", text))


def says_when(prompt: str) -> bool:
    text = own_words(prompt)
    return timed(prompt, text) != re.sub(r"(?m)^\s*\d{1,2}[.)]\s", " ", text) or bool(re.search(
        r"\b(?:tomorrow|tonight|today|later|noon|midnight|morning|afternoon|evening|weekend|next week|(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b", text, re.I))


def mixed(prompt: str) -> list:
    """The numbers of a message that orders a merge and says anything beside it, else []. No pattern splits such a sentence surely
    (30 Dec 2026: "hold 101 and merge 102" ordered both and held none; "merge 101, 102 nah" too), so the model step reads it."""
    if len(prompt) > MIXED_CHARS or not re.search(r"[^\W\d_]", _JOINS_ONLY.sub(" ", timed(prompt, own_words(prompt)))) or not (order_numbers(prompt) or leanings(prompt)):
        return []
    clocks = {h + m for _, h, m in _AT_HHMM.findall(prompt)}
    return [n for n in dict.fromkeys((a or b).lstrip("0") for a, b in _typed().PR_NUMBERS_RE.findall(prompt) if b not in clocks or not b) if n]


_DOUBT_FIRST = re.compile(r"\W*(?:(?:but|actually|and|wait|oh|hmm)\W+)*(?:no|not|nope|never|don['’]?t|do not|close|cancel|stop|hold)\b", re.I)


def held_until_read(root: Path, session: str, numbers: list, words: str, unclear=False, over=False) -> None:
    """The line about orders of his that a short "no" holds."""
    stop_note(root, session, f'HELD #{", #".join(numbers)} on his words "{" ".join(words.split())[:300]}": ' + (
        "the model could not tell whether they take the merge back. Read them yourself; if they leave it open, ask him with one question. "
        f'Only his new "merge #{numbers[0]}" orders it.' if unclear else
        f"no model answered in {WORDS_MOST} tries, and it is not asked again. Read them yourself; if they leave it open, ask him with one question. "
        f'A new "merge #{numbers[0]}" of his orders it.' if over else
        "no model answered yet whether they take the merge back. It is asked again by itself, and its reading ends this hold or makes it his. "
        f'A new "merge #{numbers[0]}" of his ends it too.'))


def no_order(root: Path, session: str, numbers: list, words: str) -> None:
    """One line to the chat, once for these words of his."""
    words = " ".join(words.split())[:300]
    if numbers and not any(words in str(e.get("line")) for e in signed_rows(root, ("stop-note",))):
        stop_note(root, session, f'NO ORDER recorded for #{", #".join(numbers)} on his words "{words}". Read them yourself; '
                                 f'if they leave open what he wants merged, ask him with one question. Only his new "merge #{numbers[0]}" orders it.')


BENIGN = re.compile(r"\W*(?=.*\b(?:thanks?|thx|go on|carry on|continue|keep going|nice|great|perfect|cool)\b)(?:(?:ok(?:ay)?|thanks?|thank you|thx|great|nice|cool|perfect|good"
                    r"|go on|carry on|continue|keep going|with|the|your|this|list|next|rest|work|one|then|now|please|pls|and|so|very|much|a lot)\b\W*)+", re.I | re.S)


def takes_back(prompt: str) -> list:
    """The short parts that may take an order back and that no other rule reads ("no", "never mind", "close #101", "actually dont, …"): the
    first of a message, one that begins with a doubt, or one that names a number."""
    typed = _typed()
    if len(prompt) > MIXED_CHARS or not may_stop(prompt) or stop_word(prompt) or RETRACT_RE.search(prompt.replace("’", "'")) or typed.unnamed_order(prompt) or mixed(prompt):
        return []
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+|[,;\n]+", own_words(prompt)) if p.strip()]
    return [p for i, p in enumerate(parts) if may_stop(p) and not p.endswith("?") and len(p.split()) <= 6 and (i == 0 or _DOUBT_FIRST.match(p) or typed.PR_NUMBERS_RE.search(p))]


def numbers_named(text: str) -> set:
    return {(a or b).lstrip("0") for a, b in _typed().PR_NUMBERS_RE.findall(text)}


def bare_number(number: str, words: str) -> str:
    return f'NOT ORDERED: he named #{number} in "{words}", and a bare number orders no merge. Only his "merge #{number}" does.'


def bare_numbers(prompt: str) -> list:
    """The numbers of a message that stand alone in their part of it ("no, 102", "102 first, then 101")."""
    parts = re.split(r"[,;\n]|[.!?](?=\s|$)|\b(?:then|but|and)\b", own_words(prompt), flags=re.I)
    return [n for part in parts if not re.search(r"[^\W\d_]", re.sub(r"\b(?:prs?|first|instead|just|only|please|pls|rather|do|no|nope|take|use)\b", " ", part, flags=re.I)) for n in numbers_named(part)]


def said_behind(root: Path, prompt: str, session: str) -> None:
    """What a later message puts before a merge he ordered: a time ("wait until 5pm") or another pull request ("102 first, then 101").
    It only adds a wait; whether the words also stop the merge is read as ever."""
    ordered = {n for n, _ in order_numbers(prompt)}
    beside = {n: d for n, d in orders_beside(root, prompt, session).items() if n not in ordered}
    if not beside or prompt.rstrip().endswith("?"):
        return
    text = re.sub(r"#\d+", " ", marked(prompt, "", prompt))
    text = re.sub(r"^\W*(?:(?:wait|hold|off|on|actually|no|nah|ok(?:ay)?|but|make it|better|rather|sorry|and|please|pls|just|do|merge|it|that|them)\b\W*)*", "", text, flags=re.I)
    text = re.sub(r"^(?:not )?(?:until|till|for)\b(?: at\b)?", "at", text.strip(), flags=re.I)
    begins = when(text) if only_time(text) else {}
    for n, d in beside.items():
        after = sorted(merge_order(n, marked(prompt, n, prompt))[0]) if n in numbers_named(prompt) else []
        if begins or after:
            append(root, {"t": "waits-for", "id": d["id"], "row": uuid.uuid4().hex[:8], "session": session, "target": n, **begins, **({"after_prs": after} if after else {})})


def doubts_the_rest(prompt: str) -> bool:
    """Does a message with a number of its own doubt what he ordered before ("no, merge 102 instead")?"""
    return bool(re.search(r"\binstead\b(?!\s+of)", own_words(prompt), re.I) or any(not re.search(r"\d", part) for part in takes_back(prompt)))


def orders_beside(root: Path, prompt: str, session: str, rest=False) -> dict:
    """{number: the open order that this message may speak of}: of the numbers it names, else every one given in this chat. An order that
    waits behind words nobody has read is still open. `rest`: those of this chat that it does not name."""
    named = numbers_named(prompt)
    rows = [d for d in replay(root).values() if d.get("pr") and d.get("kind") != "standing"]
    last = {d["pr"]: d for d in rows}
    found = {d["pr"]: d for d in rows if d["action"] == "merge" and (d["pr"] in named or d.get("session") == session)
             and (d["status"] in ("pending", "queued") or d["status"] == "superseded" and last[d["pr"]].get("kind") == "unread")}
    return {n: d for n, d in found.items() if n not in named} if rest else {n: d for n, d in found.items() if n in named} or found


def placed(order: dict) -> dict:
    """Where the pull request of an order is, for the hold on it."""
    return {k: order[k] for k in ("repo", "elsewhere") if order.get(k)}


def taken_back(root: Path, prompt: str, session: str) -> dict:
    """The open orders that wait from the moment he types a clear "no" (takes_back): a number he names is the only one he speaks of,
    but for a "no" that stands by itself beside it."""
    named = set() if doubts_the_rest(prompt) else numbers_named(prompt)
    rest = orders_beside(root, prompt, session, rest=True) if mixed(prompt) and doubts_the_rest(prompt) else {}
    return rest | {n: d for n, d in orders_beside(root, prompt, session).items() if not named or n in named} if takes_back(prompt) and not typed_holds(root, prompt) else {}


def bare_orders(prompt: str) -> set:
    """The numbers with nothing but the merge and joining words beside them: ordered when no model answers. Words with no number of their own belong to the number before them, at the start to the one after."""
    text = timed(prompt, own_words(re.sub(r"https?://[^\s,;]*/pull/(\d+)[^\s,;]*", r" \1 ", prompt)))
    bare, words, last = {}, False, []
    for part in re.split(r"[,;\n]|(?<=[.!?])\s|\b(?:and|but|then|also)\b", text, flags=re.I):
        numbers, other = re.findall(r"\d+", part), bool(re.search(r"[^\W\d_]", _JOINS_ONLY.sub(" ", part)))
        for n in numbers or last:
            bare[n] = bare.get(n, True) and not other and not (numbers and words)
        words, last = not numbers and not last and (words or other), numbers or last
    return {n.lstrip("0") for n, alone in bare.items() if alone}


def commanded(prompt: str) -> set:
    """The numbers of a finish line he typed: the command is the order, whatever is said beside it."""
    numbers, quote = finish_line_order(prompt)
    return set(numbers) if quote else set()


def verdicts(prompt: str, numbers: list, got: dict) -> dict:
    """{number: (verdict, his words)} of a mixed message, for each number the model step was sure of. A verdict stands only on words
    he typed, and a hold it lists beside it wins."""
    flat, data, typed = " ".join(prompt.split()), got.get("data") or {}, set(re.findall(r"\w+", prompt.lower()))
    rows = [(str(r.get("n")), r.get("verdict"), " ".join(str(r.get("words") or "").split())) for r in data.get("numbers") or [] if isinstance(r, dict)]
    rows += [(str(r.get("target")), "hold", flat) for r in data.get("decisions") or [] if isinstance(r, dict) and r.get("action") in ("hold", "cancel")]
    return {n: (said, words) for n, said, words in rows if n in numbers and said in ("order", "condition", "hold", "none") and words and set(re.findall(r"\w+", words.lower())) <= typed}


def typed_holds(root: Path, prompt: str) -> list:
    """[(PR, sentence)] for every merge hold he typed, with no model step. A hold that names no PR takes the PRs its
    own message names (22 Dec 2026: "... so that i see the video for <#2706 link> and don't merge before i tell you"
    was logged without 2706, so the order stayed open); "" when a plain "don't merge before i tell you" names none.
    Two readings together: the one his orders are set aside by (plain_holds), and one that also takes the numbers of
    another repository's links. Neither leaves a hold out for what follows it: `met_or_ordered` does that, for the guard."""
    both = plain_holds(root, prompt) + _holds(prompt, _numbers, lambda s: hold_word(s) or _BARE_HOLD.fullmatch(s)) + numbered_stop(prompt)
    return list(dict.fromkeys(both))


def _numbers(text) -> list:
    return list(dict.fromkeys(_HOLD_PR.findall(text)))


def numbered_stop(prompt: str) -> list:
    """[(PR, his words)] when his whole message stops one numbered pull request with no condition and no merge in it."""
    text = " ".join(str(prompt).translate(_typed().APOSTROPHES).split())
    said = len(text) <= CLAUSE_MAX and not text.endswith("?") and NUMBER_STOP.fullmatch(text)
    return [(said[1], text)] if said and not _CONDITION.search(text) and not re.search(r"\bmerge\b", text, re.I) else []


def plain_holds(root: Path, prompt: str) -> list:
    """The holds that name this repository's numbers, or none: what they cover is dropped for good."""
    import monitoring_only
    if not _typed().HOLD_MERGE_RE.search(prompt.translate(_typed().APOSTROPHES)):
        return []
    slug = monitoring_only.origin_slug(root).lower()
    def here(text):
        return [n for n in _numbers(text)
                if slug in {s.lower() for s in re.findall(r"github\.com/([\w.-]+/[\w.-]+)/pull/" + n + r"\b", text)} or
                not re.search(r"/pull/" + n + r"\b", text)]
    return _holds(prompt, here, _BARE_HOLD.fullmatch)


def _bare_numbers(sentence: str) -> list:
    """The numbers without a # that a hold names, as an order may ("merge 101"); one behind its condition ("until 500 users are in") is none."""
    return [bare for _, bare in _typed().PR_NUMBERS_RE.findall(re.split(r"\b(?:before|until|till|unless|if|when|because|since)\b", sentence, maxsplit=1, flags=re.I)[0]) if bare]


def _holds(prompt: str, named, bare) -> list:
    typed, found = _typed(), []
    if len(prompt) > TYPED_HOLD_CHARS or not typed.HOLD_MERGE_RE.search(prompt.translate(typed.APOSTROPHES)):
        return []
    ordered = {n for n, _, _ in explicit_orders(prompt)}
    for clause in directive_clauses(prompt.translate(typed.APOSTROPHES)):
        if (not typed.HOLD_MERGE_RE.search(clause) or not any(typed.holds(clause, n) for n in named(clause) or ["0"])
                or _HOLD_EXCEPT.search(clause) or _NOT_A_HOLD.search(clause)):
            continue
        sentence = next((s for s in re.split(r",?\s+(?:and|but|so)\s+(?!(?:#|pr\s*)?\d)", clause, flags=re.I)
                         if typed.HOLD_MERGE_RE.search(s)), clause)
        everywhere, plain = named(prompt), _bare_numbers(sentence)
        numbers = named(sentence) or [n for n in everywhere if n not in ordered] or ([] if plain else everywhere)
        numbers = list(dict.fromkeys([*numbers, *plain]))
        if numbers:
            found += [(n, sentence) for n in numbers]
        elif bare(sentence.strip()):
            found.append(("", sentence))
    return list(dict.fromkeys(found))


def conditions(text: str) -> str:
    """One sentence that names the conditional ones among the orders of a typed message, "" when all are plain."""
    found = {n: own for n, sentence, _ in explicit_orders(text) if (own := stated(text, n, sentence).get("condition_text"))}
    return " Conditional, prove first, no leave to merge before: " + "; ".join(f"#{n} ({own})" for n, own in found.items()) + "." if found else ""


def explicit_orders(prompt: str) -> list:
    """[(number, sentence, conditional)] for each PR an explicit typed order names (bin/typed_messages.py
    explicit_order): "merge #1848 #1649 #1857" gives three, "merge if ready <url>" one conditional order."""
    g = _typed()
    out = []
    for a, b in g.PR_NUMBERS_RE.findall(g.APOSTROPHES and prompt.translate(g.APOSTROPHES)):
        n = (a or b).lstrip("0")
        if b and any(b == h + m for _, h, m in _AT_HHMM.findall(prompt)):
            continue  # "merge 101 at 1530": a clock, no pull request
        if n and n not in [x[0] for x in out]:
            sentence = g.explicit_order(prompt, n)
            if sentence and not only_awaited(n, sentence):
                out.append((n, sentence, bool(g.CONDITIONAL_RE.search(sentence) or g.order_conditions(sentence)
                                              or g.condition_beside(prompt, n, sentence))))
    return out


def leanings(prompt: str) -> list:
    """[(number, sentence, asked)] for each PR he leans to merging and does not order outright; `asked` when the same message
    asks something: his question is then the only condition (Simon, 24 Dec 2026: "I already told you to merge that")."""
    g = _typed()
    ordered = {n for n, _, _ in explicit_orders(prompt)}
    numbers = dict.fromkeys((a or b).lstrip("0") for a, b in g.PR_NUMBERS_RE.findall(prompt.translate(g.APOSTROPHES)))
    return [(n, sentence, g.asks(prompt)) for n in numbers if n and n not in ordered for sentence in [g.leaning(prompt, n)] if sentence]


# A whole message that orders the PRs of a list and names none: "merge all four", "ok merge all the cleanup prs".
LIST_ORDER_RE = re.compile(
    r"\W*(?:(?:ok(?:ay)?|yes|yep|and|so|then|now|please|pls|great|cool)\W+)*(?:auto[- ]?)?merge\s+"
    r"(?:all(?:\s+of)?(?:\s+(?:them|these|those))?|(?:them|these|those)\s+all|both(?:\s+of)?(?:\s+(?:them|these|those))?|them|these|those)"
    r"(?:\s+(?P<count>two|three|four|five|six|seven|eight|nine|ten|\d{1,2}))?"
    r"(?:\s+(?:the\s+)?(?P<group>(?!(?:prs?|pull|now|please|then|too|later|tomorrow|tonight|after|first|when|if|not|once)\b)[a-z][a-z-]*))?"
    r"(?:\s+(?:prs?|pull requests?))?(?:\s+(?:now|please|then|too))*[\s.!]*", re.I)
_COUNTS = {word: n for n, word in enumerate("two three four five six seven eight nine ten".split(), 2)}


def list_orders(prompt: str, reply: str) -> list:
    """[(number, his message)] for a typed order that names no PR and answers the list his last reply asked him to merge.
    The reply only names which PRs his words mean, as for the merge guard (bin/typed_messages.py handback_merge_list). One ask
    in the reply, two PRs or more, the count he said and the group he named; else none, and the order stays unbound."""
    g = _typed()
    said = LIST_ORDER_RE.fullmatch(" ".join(str(prompt or "").translate(g.APOSTROPHES).split()))
    if not said or not reply:
        return []
    asks = [p for p in re.split(r"\n[ \t]*\n", g.LINK_LABEL_RE.sub(r"\1", reply))
            if re.search(r"\bmerge\b[^?\n]*\?|\breply\b[^\n]{0,40}`[^`\n]*\bmerge\b", p, re.I)]
    if len(asks) != 1:
        return []
    words = re.search(r"`\s*merge((?:[\s,&]+(?:and\s+)?#?\d+)+)\s*`", asks[0], re.I)
    if words:  # the reply words name the PRs
        numbers = re.findall(r"\d+", words[1])
    else:  # the question itself names them
        numbers = [n for q in re.findall(r"[^.?!\n]*\bmerge\b[^?\n]*\?", asks[0], re.I) for n in g.PR_REF_RE.findall(q)]
    numbers = list(dict.fromkeys(numbers))
    count, group = said["count"], (said["group"] or "").lower().replace("-", "")
    want = _COUNTS.get((count or "").lower()) or (int(count) if count and count.isdigit() else 0)
    if not want and re.search(r"\bboth\b", said[0], re.I):
        want = 2
    if len(numbers) < 2 or want and want != len(numbers) or group and group not in asks[0].lower().replace("-", ""):
        return []
    return [(n, " ".join(prompt.split())) for n in numbers]


PAIR_S = 900  # the bare link of an order typed in two messages follows within this
_LINKS_ONLY = re.compile(r"(?:https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+\S*[\s,]*)+", re.I)


TALK_TAIL = 8_000_000  # bytes of a transcript read for orders; a long chat writes 3 MB of tool output in a few replies


def exchange(path: str) -> list:
    """[(uuid, epoch, typed by him, text)] of the end of a session's transcript: his messages, the ones Claude Code
    queued mid-turn included (those reach no prompt hook), and the replies between them."""
    typed, out = _typed(), []
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(path) - TALK_TAIL))
            lines = fh.read().splitlines()
    except (OSError, TypeError):
        return []
    for line in lines:
        if not any(k in line for k in (b'"user"', b'"assistant"', b"queued_command")):
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if (not isinstance(e, dict) or e.get("isSidechain") or e.get("isCompactSummary")  # a summary quotes orders
                or e.get("turnOrigin") not in (None, "human")
                or e.get("type") != "assistant" and typed.headless(e)):
            continue
        att, message = e.get("attachment") or {}, e.get("message") or {}
        if e.get("type") == "assistant":
            mine, text = False, typed.part_text(message.get("content")).strip()
        elif e.get("type") == "attachment" and typed.typed_queued(att):
            mine, text = True, typed.own_text(typed._content_text(att.get("prompt") or "")).strip()
        elif e.get("type") == "user" and not e.get("isMeta") and typed.typed_origin(e):
            mine, text = True, typed.own_text(typed._content_text(message.get("content"))).strip()
        else:
            continue
        at = _instant(str(e.get("timestamp") or ""))
        if text and at and not (mine and out and out[-1][2] and out[-1][3] == text):
            out.append((str(e.get("uuid") or ""), at.timestamp(), mine, text))
    return out


def order_numbers(text: str) -> list:
    """[(number, sentence)] for each PR a typed message orders merged, before any rule of the ledger narrows it."""
    found = [(n, sentence) for n, sentence, _ in explicit_orders(text)]
    if FINISH_SKILL in text and not text.rstrip().endswith("?"):
        numbers, quote = finish_line_order(text)
        found += [(n, quote) for n in numbers if n not in [x[0] for x in found]]
    return found


def unlogged_orders(text: str, before: list, said: str) -> list:
    """[(number, sentence)] the prompt hook would have logged from this message alone: his own new words, past the rules
    record() applies. It reaches the ledger through pair_orders when that hook never ran or was cut off (24 Dec 2026:
    "merge #N" typed while the machine was busy left no row, and he had to say it again)."""
    # `before`: the replies ahead of this message, so words he quoted from the newest ones drop as the hook drops them.
    # `said`: the whole session's, for a line he pasted back from further up. Each pass only takes words away.
    text = finite_merge_text(_typed().strip_echoes(_typed().strip_echoes(text, before), said))
    return order_numbers(" ".join(c for c in clauses(text) if not standing_clause(c)))


def pair_orders(root: Path, payload: dict, open_numbers: set = frozenset()) -> list:
    """Log an order he typed without a PR on the PR it means: the bare link of his next message, else the one PR the
    reply before it asked to merge (23 Dec 2026: "merge when ready v", then the #2709 link one second later, gave no
    order, so its worker waited). An order that opens a longer message takes only a link sent right after it. An order
    that names an open PR and has no row is logged too, from the transcript every message stands in. A hold on that PR,
    or one typed after the order, still wins. After anything else he typed that could touch it (typed_after) it is no order
    but a question for the lead. [(PR, quote)] logged."""
    import monitoring_only
    typed, sid = _typed(), str(payload.get("session_id") or "")
    slug = monitoring_only.origin_slug(root).lower()
    talk, logged = exchange(str(payload.get("transcript_path") or "")), []
    if not slug or not sid:
        return []
    cut = bool(talk) and os.path.getsize(str(payload["transcript_path"])) > TALK_TAIL
    for i, (uid, at, mine, text) in enumerate(talk):
        if not mine or time.time() - at > RELAY_TTL_H * 3600:
            continue
        after = [t for t in talk[i + 1:] if t[2]]
        link_next = bool(after and _LINKS_ONLY.fullmatch(after[0][3]))
        unnamed = typed.unnamed_order(text)
        opening = not unnamed and link_next and after[0][1] - at <= REPEAT_S and typed.opening_order(text)
        missed, meant = False, []
        before = [t[3] for t in talk[:i] if not t[2]]
        if unnamed or opening:
            said = next((t[3] for t in reversed(talk[:i]) if not t[2]), "")
            if link_next and after[0][1] - at <= PAIR_S:
                named = {s.lower() for s in re.findall(r"github\.com/([\w.-]+/[\w.-]+)/pull/", after[0][3])}
                both = f"{text} {after[0][3]}"
                meant = [(n, both) for n, _, _ in explicit_orders(both)] if named == {slug} else []
            else:
                asked = {(a or b).lstrip("0") for q in MERGE_QUESTION.findall(said[-1500:])
                         for a, b in typed.PR_NUMBERS_RE.findall(q)}
                meant = [(n, f"{text} (answers the question about #{n})") for n in asked] if len(asked) == 1 else []
        # A message this fresh may still wait in the intake queue for record(), which reads it with the replies.
        elif (open_numbers and time.time() - at > REPEAT_S and (ordered := {n for n, _ in order_numbers(text)} & open_numbers)
              and any(not _settled(list(replay(root).values()), n, at - REPEAT_S) for n in ordered)
              # Without the replies he may be quoting, nothing is read into his words; the daily count still lists it.
              and (not cut or len(before) >= typed.QUOTED_FROM)
              and not scheduled_text(root, text)):
            missed = True
            meant = [(n, q) for n, q in unlogged_orders(text, before,
                                                        typed.said_corpus(str(payload.get("transcript_path") or "")))
                     if n in open_numbers
                     and {s.lower() for s in re.findall(r"github\.com/([\w.-]+/[\w.-]+)/pull/" + n + r"\b", text)} <= {slug}]
        if meant:  # a PR with a row from this order or a later one needs nothing, so no lookup is made for it
            rows = [d for d in replay(root).values() if d.get("kind") != "standing"]
            since_floor = at - REPEAT_S if missed else at
            meant = [(n, q) for n, q in meant if not any(d.get("pair_of") == uid and d["pr"] == n for d in rows)
                     and not _settled(rows, n, since_floor)]
        if meant and (missed or not any(d.get("pair_of") == uid for d in replay(root).values())):
            if any(e.get("pair_of") == uid or e.get("held") and e.get("quote") == " ".join(text.split())[:300]
                   and abs(_instant(e["ts"]).timestamp() - at) <= (REPEAT_S if e.get("session") == sid else 3)  # 3: a resumed chat's copy
                   for e in signed_rows(root, ("unproven",))):
                continue
            when = dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat()
            why = not_his(meant[0][1], str(payload.get("transcript_path") or ""), when) or not_his(text, "", when, root, sid)
            if why:
                refuse(root, sid, why, meant[0][1], pair_of=uid)
                continue
            if missed and mixed(text):  # the model step never read it
                no_order(root, sid, [n for n, _ in meant], text)
                continue
        stops = {n for t in ([finite_merge_text(text)] if missed else []) + [a[3] for a in after]  # its own, as record() reads it
                 for n, _ in typed_holds(root, t)}
        taken_back = missed and any(RETRACT_RE.search(t[3].replace("\u2019", "'")) for t in after)
        later = bool(meant) and typed_after(
            {"transcript_path": str(payload["transcript_path"]), "prompt": text, "session_id": sid}, at,
            "" if scheduled_text(root, payload.get("prompt")) else str(payload.get("prompt") or ""))
        with store_lock(root):
            state = replay(root)
            rows = [d for d in state.values() if d.get("kind") != "standing"]
            asks = []
            new = [dict(t="cancel", id=d["id"], reason="his next message named another PR") for d in rows
                   if (unnamed or opening) and d.get("pair_of") == uid and waiting_order(d) and meant
                   and d["pr"] not in [n for n, _ in meant]]
            for n, quote in meant:
                if taken_back or stops & {n, ""} or _settled(rows, n, at - REPEAT_S if missed else at):
                    continue
                if later:
                    asks.append(n)
                    continue
                new += [dict(t="cancel", id=d["id"], reason=f"paired with #{n}") for d in rows if not d["pr"]
                        and d["action"] == "merge" and waiting_order(d) and d.get("session") == sid
                        and d.get("quote") and d["quote"] in " ".join(text.split())]
                finish = missed and FINISH_SKILL in text
                new.append({"t": "decision", "id": uuid.uuid4().hex[:8], "session": sid, "action": "merge",
                            "kind": "finish-line" if finish else "explicit", "target": n, "target_text": "", "exclude": [],
                            "pair_of": uid, "quote": quote[:300], "supersedes": [], "open_before": [], "head": "",
                            **({"condition": FINISH_LINE} if finish else stated(
                                text, n, quote if missed else next((s for s in typed.SENTENCE_SPLIT_RE.split(text) if typed.EXPLICIT_VERB_RE.search(s)), text),
                                "when_ready" if typed.CONDITIONAL_RE.search(quote if missed else text) or typed.order_conditions(quote) else "now")),
                            **({"followups": FOLLOWUP_MAX} if finish else {})})
                logged.append((n, quote))
            if asks:  # once: the row stops the next look, above
                new.append({"t": "unproven", "held": True, "id": uuid.uuid4().hex[:8], "session": sid,
                            "ts": dt.datetime.fromtimestamp(at).isoformat(), "quote": " ".join(text.split())[:300],
                            "reason": f"he typed more in that chat after it, so #{', #'.join(asks)} is not ordered"})
            if new:
                _append_many_locked(root, new)
    return logged


def _settled(rows: list, number: str, since: float) -> bool:
    """The ledger already has its answer on this PR: a hold or cancel stands last, or a row is as new as the order."""
    last = next((d for d in reversed(rows) if d["pr"] == number), None)
    at = _instant(str((last or {}).get("ts") or ""))
    return bool(last and (last["action"] in ("hold", "cancel") or at and at.timestamp() >= since))


def missing_orders(states: list, said: list) -> tuple:
    """([(time, chat, [numbers])], messages): the typed messages that order a PR merged and left no row for it in any of
    these ledgers. `own` is what he typed himself, from the shared reader (bin/typed_messages.py typed_messages)."""
    rows = [d for state in states for d in state.values() if d.get("action") in ("merge", "approve", "hold", "cancel")]
    missed, total = [], 0
    for m in said:
        numbers = [n for n, _ in order_numbers(m.get("own") or "")]
        if not numbers:
            continue
        total += 1
        lacking = [n for n in numbers if not any(
            n in (d.get("pr"), d.get("target")) and (d.get("status") in ("pending", "queued") or
                                                   (at := _instant(str(d.get("ts") or ""))) and at.timestamp() >= m["t"] - REPEAT_S)
            for d in rows)]
        if lacking:
            missed.append((m["t"], m["sid"], lacking))
    return missed, total


def binds_nothing(quote: str) -> bool:
    """A merge word naming no PR, link, referent or "all" ("merge v"): never logged or bound, the agent asks which
    (bin/typed_messages.py bare_merge_word)."""
    return _typed().bare_merge_word(str(quote or ""))


def reap(root: Path, pr: str) -> None:
    """A followed PR just read MERGED or CLOSED: start the gated cleanup of its finished worktrees, refs and worker
    terminals here and on every remote machine (bin/session-reaper.py kick), the same run a merge command starts.
    A days-long session sees merges only here, never at a hand-back (2026-12-10). Never raises."""
    try:
        _run([sys.executable, str(Path(__file__).resolve().parent / "session-reaper.py"), "kick",
                        "--repo", str(root), "--pr", str(pr)], capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001 - cleanup never blocks the ledger
        pass


def _retirement_states(root, numbers):
    """One repo-pinned batch read per 50 absent finite PRs within the remaining hook deadline."""
    import monitoring_only
    if len(numbers)==1 or _HOOK_DEADLINE is None:
        states={}
        for number in numbers:
            try:
                p=_run(['gh','pr','view',number,'--json','state'],cwd=root,capture_output=True,text=True,timeout=3)
                if p.returncode==0:
                    result = json.loads(p.stdout)
                    if isinstance(result, dict):
                        states[number] = result.get('state')
            except (OSError,ValueError,subprocess.TimeoutExpired):
                break
        return states
    slug=monitoring_only.origin_slug(root)
    if '/' not in slug:
        return {}
    owner,name=slug.split('/')
    states={}
    for start in range(0,len(numbers),50):
        batch=numbers[start:start+50]
        fields=' '.join('p'+n+':pullRequest(number:'+n+'){state}' for n in batch)
        query='query($owner:String!,$name:String!){repository(owner:$owner,name:$name){'+fields+'}}'
        try:
            p=_run(['gh','api','--hostname','github.com','graphql','-f','query='+query,'-f','owner='+owner,
                    '-f','name='+name],cwd=root,capture_output=True,text=True,timeout=2)
            if p.returncode:
                break
            repo=json.loads(p.stdout)['data']['repository']
            if isinstance(repo, dict):
                for number in batch:
                    node = repo.get('p' + number)
                    if isinstance(node, dict):
                        states[number] = node.get('state')
        except (OSError,KeyError,TypeError,ValueError,subprocess.TimeoutExpired):
            break
    return states


def retire_closed_order(root, decision):
    with store_lock(root):
        current = replay(root).get(decision["id"], {})
        if current.get("pr") == decision["pr"] and current.get("status") in ("pending","queued"):
            _append_many_locked(root, [{"t":"cancel","id":decision["id"],"reason":"closed"}])


def retire(root: Path, open_numbers: set) -> None:
    """Reconcile finite orders using the full finite inventory, independently of class discovery."""
    missing=[d for d in replay(root).values() if d['status'] in ('pending','queued') and d['action']=='merge'
             and re.fullmatch(r'[1-9]\d*',str(d.get('pr',''))) and d['pr'] not in open_numbers]
    states=_retirement_states(root,list(dict.fromkeys(d['pr'] for d in missing))) if missing else {}
    for d in missing:
        state=states.get(d['pr'])
        if state == "MERGED":
            append(root, {"t": "executed", "pr": d["pr"]})
            close_replaced_in_background(root, d["pr"])
        elif state == "CLOSED" and not carry(root, d):
            retire_closed_order(root,d)
        if state in ("MERGED", "CLOSED"):
            reap(root, d["pr"])


# ------------------------------------------------------------------ carry an order to a replacement PR
# A PR closed and replaced by a clean re-cut ("split the Pip PRs clean", 2026-12-10: #2004 -> #2128, #1997 -> #2116)
# took Simon's typed merge order with it to 'cancelled', and he had to type the new number again. The order moves
# when GitHub reports exactly one open PR that replaces it: same repo, same author, the same ticket ids in its title,
# and a body that says "Replaces #N". Only GitHub's record decides, never an agent's text.
TICKET_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d+)\b")  # a tracker key in the title ("[TKT-2418]"); a branch
# name is not read: "pip-2004-clean" names the old PR, not a ticket
CARRY_WINDOW_H = 72
CARRY_EVERY_S = 300
CARRY_STAMP = Path(".context") / "decisions-carry.json"


def _gh_pr(root: Path, number: str, repo: str | None = None) -> dict:
    try:
        p = _run(["gh", "pr", "view", str(number), "--json", "number,state,author,title,headRefName,headRefOid,url,body"] +
                 (["--repo", repo] if repo else []),
                           cwd=root, capture_output=True, text=True, timeout=6)
        return json.loads(p.stdout) if p.returncode == 0 else {}
    except Exception:
        return {}


def tickets(pr: dict) -> set:
    return set(TICKET_RE.findall(str(pr.get("title", ""))))


def _repo(url: str) -> str:
    got = re.search(r"github\.com/([^/]+/[^/]+)/pull/\d+", str(url or ""))
    return got.group(1).lower() if got else ""


def _login(pr: dict) -> str:
    a = pr.get("author")
    return str((a or {}).get("login") if isinstance(a, dict) else a or "").lower()


def find_replacement(root: Path, closed: dict) -> dict | None:
    """The one open PR that replaces `closed` (a gh pr view row of a CLOSED, unmerged PR), or None: same repo, same
    author, the same non-empty ticket set, and a body saying "Replaces #N" (or the PR's URL)."""
    n, repo, who, want = str(closed.get("number", "")), _repo(closed.get("url", "")), _login(closed), tickets(closed)
    if closed.get("state") != "CLOSED" or not (n and repo and who and want):
        return None
    try:
        p = _run(["gh", "pr", "list", "--state", "open", "--limit", "100", "--json",
                            "number,author,title,headRefName,url,body,headRefOid"], cwd=root, capture_output=True,
                           text=True, timeout=8)
        rows = json.loads(p.stdout) if p.returncode == 0 else []
    except Exception:
        return None
    says = re.compile(rf"\breplac(?:es|ing)\s+(?:pr\s*)?(?:#{n}|https://github\.com/{re.escape(repo)}/pull/{n})(?!\d)", re.I)
    hits = [r for r in rows if isinstance(r, dict) and str(r.get("number")) != n and _repo(r.get("url", "")) == repo
            and _login(r) == who and tickets(r) == want and says.search(str(r.get("body") or ""))]
    return hits[0] if len(hits) == 1 else None


def carry(root: Path, d: dict, closed: dict | None = None) -> bool:
    """Move merge order `d` from its closed PR to the PR that replaces it (find_replacement); True when it moved.
    The carry line retains both numbers and the replacement's head for the decision journal."""
    closed = closed if closed is not None else _gh_pr(root, d["pr"])
    source = str(closed.get("headRefOid") or "").lower()
    if not re.fullmatch("[0-9a-f]{40}", source) or source != d.get("head") or not order_at_head(d, source):
        return False
    new = find_replacement(root, closed)
    if not new:
        return False
    import guarded_rollback
    import monitoring_only
    import tempfile
    repo, n, to = _repo(closed.get("url")), d["pr"], str(new["number"])
    if not repo or monitoring_only.origin_slug(root).lower() != repo:
        return False
    try:
        read = guarded_rollback.github(root, "github.read")
        old = supersession_pull(read, repo, n)
        replacement = supersession_pull(read, repo, to)
        if (old[0] != "closed" or old[3] != source or replacement[0] != "open"
                or replacement[3] != new.get("headRefOid") or replacement[5] != new.get("body")
                or old[4].casefold() != replacement[4].casefold()):
            return False
        with tempfile.TemporaryDirectory(prefix="carry-proof-") as tmp:
            _, exact = supersession_proof(root, tmp, {n:old}, replacement[1:5], to, require_checkout=False)
        if (not exact or supersession_pull(read, repo, n) != old or supersession_pull(read, repo, to) != replacement
                or monitoring_only.origin_slug(root).lower() != repo):
            return False
        with store_lock(root):
            current = replay(root).get(d["id"], {})
            if (current.get("pr") != n or current.get("head") != source or current.get("action") != "merge"
                    or current.get("status") not in ("pending", "queued") and not (
                        current.get("status") == "cancelled" and carriable(current))):
                return False
            _append_many_locked(root, [{"t":"carry", "id":d["id"], "from":n, "to":to, "head":replacement[3],
                                        "consolidation":True, "source_head":source}])
        return True
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
        return False


def carry_sweep(root: Path, force: bool = False, ids: set | None = None) -> list:
    """Carry every merge order cancelled because its PR closed (CARRIABLE_REASONS) within CARRY_WINDOW_H, when a
    replacement has opened since; at most once per CARRY_EVERY_S unless forced. Returns the carried ids."""
    stamp = root / CARRY_STAMP
    t = _now_s(None)
    try:
        if not force and t - float(json.loads(stamp.read_text()).get("at", 0)) < CARRY_EVERY_S:
            return []
    except (OSError, ValueError, AttributeError):
        pass
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(json.dumps({"at": t}))
    except OSError:
        pass
    lines, out = {}, []
    try:
        for line in record_sync.lines(root, "decisions"):
            e = json.loads(line)
            if e.get("t") == "cancel":
                lines[e.get("id")] = str(e.get("ts") or "")
    except (OSError, ValueError):
        return []
    for d in replay(root).values():
        if (d["status"] != "cancelled" or d["action"] != "merge" or not d["pr"] or not carriable(d)
                or (ids is not None and d["id"] not in ids)):
            continue
        when = _instant(lines.get(d["id"], ""))
        if not when or t - when.timestamp() > CARRY_WINDOW_H * 3600:
            continue
        if carry(root, d):
            out.append(d["id"])
    return out


def supersession_pull(read, repo, n):
    data = read(["api", f"repos/{repo}/pulls/{n}"])
    base, tip = data["base"], data["head"]
    if (str(data["number"]) != n or base["repo"]["full_name"].lower() != repo
            or tip["repo"]["full_name"].lower() != repo or not data["user"]["login"]
            or data.get("merged") is not False):
        raise ValueError(f"#{n} is not an unmerged PR in the verified repository")
    if not all(re.fullmatch(r"[0-9a-f]{40}", ref["sha"]) for ref in (base, tip)):
        raise ValueError(f"#{n} has no verified base and head")
    return (data["state"], base["ref"], base["sha"], tip["sha"], data["user"]["login"],
            data.get("body") or "")


def supersession_proof(root, tmp, old, target, replacement, *, require_checkout=True):
    """Evaluate immutable objects in a disposable bare Git database with no repository merge drivers."""
    branch, base, head, author = target
    env = dict(PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ATTR_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1")
    def git(*args, binary=False, stdin=None):
        proc = _run(["git", "-c", "merge.default=text", "-c", "merge.renormalize=false", *args],
                    cwd=root, env=env, capture_output=True, input=stdin, timeout=30)
        if proc.returncode:
            raise ValueError("Git containment unproven: unavailable immutable objects or conflicting changes")
        return proc.stdout if binary else proc.stdout.decode().strip()
    if require_checkout and replacement and git("rev-parse", "HEAD") != head:
        raise ValueError("replacement is not the pushed head of this checkout")
    objects = git("rev-parse", "--path-format=absolute", "--git-path", "objects")
    git("init", "--bare", "--template=", tmp)
    env.update(GIT_DIR=tmp, GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)
    actual = git("rev-parse", head + "^{tree}")
    combined = base
    evidence = {}
    for n, (state, source_branch, source_base, source, owner, _) in old.items():
        if (state not in ("open", "closed") or source_branch != branch or author and owner != author
                or replacement and source_base != base):
            raise ValueError(f"#{n} has incompatible state, author or target base")
        if source_base != base:  # GitHub keeps the base sha of the PR's last push, so any merge since leaves it behind
            git("merge-base", "--is-ancestor", source_base, base)
        fork = git("merge-base", "--all", source_base, source)
        if (not re.fullmatch(r"[0-9a-f]{40}", fork) or fork == source
                or git("rev-parse", fork + "^{tree}") == git("rev-parse", source + "^{tree}")):
            raise ValueError(f"#{n} has no unambiguous original delta")
        def merged_tree(onto):
            paths = git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
                        fork, source, binary=True) + git("diff", "--no-ext-diff", "--no-textconv",
                        "--no-renames", "--name-only", "-z", fork, onto, binary=True)
            paths = b"\0".join(sorted(set(paths.split(b"\0")) - {b""})) + b"\0"
            for revision in (fork, source, onto):
                fields = git("check-attr", "--source=" + revision, "-z", "--stdin", "merge",
                             binary=True, stdin=paths).split(b"\0")
                if any(value not in (b"unspecified", b"set", b"unset", b"text", b"binary") for value in fields[2::3]):
                    raise ValueError(f"#{n} has a nonstandard merge attribute; containment is unproven")
            return git("merge-tree", "--write-tree", "--merge-base", fork, onto, source)
        if merged_tree(head) != actual:
            raise ValueError(f"#{n} still has unique changes at destination")
        if replacement:
            combined = merged_tree(combined)
        evidence[n] = f"{fork}..{source} adds zero changes to destination tree {actual}"
    return evidence, not replacement or combined == actual


def replaced_numbers(body: str, repo: str) -> set:
    """The PR numbers of `repo` a body names on its `Supersedes: #A, #B` (or `Replaces:`) lines; `other/repo#C` is none."""
    refs = set()
    for line in body.splitlines():
        if re.match(r"\s*(?:replaces|supersedes)\s*:", line, re.I):
            refs.update(n for where, n in re.findall(r"([\w.-]+/[\w.-]+)?#([1-9]\d*)\b", line)
                        if not where or where.lower() == repo)
    return refs


def supersede_prs(root: Path, originals: list, replacement: str | None) -> dict:
    """Close lossless inputs at verified remote revisions without deleting their branches."""
    import guarded_rollback
    import monitoring_only
    from urllib.parse import quote
    originals = list(dict.fromkeys(str(n) for n in originals))
    if not originals or replacement in originals or not all(re.fullmatch(r"[1-9]\d*", n)
            for n in originals + ([replacement] if replacement is not None else [])):
        raise ValueError("supersede needs distinct original PR numbers and a different destination")
    repo = monitoring_only.origin_slug(root).lower()
    if not repo:
        raise ValueError("supersession requires a verified GitHub origin")
    read = guarded_rollback.github(root, "github.read")
    write = guarded_rollback.github(root, "github.write")
    actor = write(["api", "user"]).get("login")
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("supersession requires a verified write identity")
    def pull(n):
        return supersession_pull(read, repo, n)
    def destination():
        if replacement:
            record = pull(replacement)
            if record[0] != "open" or replaced_numbers(record[5], repo) != set(originals):
                raise ValueError("open replacement must identify exactly the originals")
            return record[1:5]
        branch = read(["api", f"repos/{repo}"])["default_branch"]
        head = read(["api", f"repos/{repo}/branches/{quote(branch, safe='')}"])["commit"]["sha"]
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            raise ValueError("default branch lacks a verified head")
        return branch, head, head, None
    import tempfile
    target = destination()
    branch, base, head, author = target
    old = {n: pull(n) for n in originals}
    with tempfile.TemporaryDirectory(prefix="supersession-proof-") as tmp:
        evidence, exact_scope = supersession_proof(root, tmp, old, target, replacement)
    def check_permissions(n):
        states = replay(root).values()
        def approved(number, revision):
            return any(d["action"] == "merge" and d["status"] in ("pending", "queued")
                       and d["pr"] == number and d.get("head") == revision and not d.get("carried_from")
                       and not d.get("standard_change") and d.get("kind") != "standing" for d in states)
        previously_closed = old[n][0] == "closed" and any(
            d.get("carried_heads", {}).get(n) == old[n][3] and d["pr"] == replacement and d.get("head") == head
            or d["pr"] == n and d.get("head") == old[n][3] and d["status"] == "cancelled"
            and d.get("cancel_reason") in ("already on default branch", "source approval does not cover replacement scope or head")
            for d in states)
        if old[n][4].casefold() != actor.casefold() and not (approved(n, old[n][3]) or previously_closed):
            raise ValueError(f"another owner’s #{n} requires native approval covering its exact head")
        if not exact_scope and not approved(replacement, head):
            raise ValueError("replacement includes additional scope without an exact-head native approval")
        for d in states:
            if d["action"] in ("hold", "cancel") and d["status"] == "recorded" and d["pr"] in ("", n, replacement):
                if re.search(r"\b(?:clos(?:e|ing|ure)|keep\b[^.!?\n]*\bopen)\b", str(d.get("quote")), re.I):
                    raise ValueError(f"recorded hold on closing #{n}")
    for n in originals:
        check_permissions(n)
    link = f"https://github.com/{repo}/" + (f"pull/{replacement}" if replacement else f"commit/{head}")
    closed, failure = set(), ""
    close_writes = {}
    destination_moved = False
    def destination_matches():
        try:
            return destination() == target
        except ValueError:
            return False

    def check_destination():
        if monitoring_only.origin_slug(root).lower() != repo:
            raise RuntimeError("Git origin changed during closure; no orders transferred")
        if not destination_moved and destination_matches():
            return
        restored = []
        for n, started in close_writes.items():
            # Reopen only our own newly closed, unchanged original. A human close or intervening
            # lifecycle change belongs to its actor. Existing closed inputs never enter close_writes.
            record = old[n]
            current = pull(n)
            if (current[0] != "closed" or current[1] != record[1] or current[3:5] != record[3:5]
                    or record[4].casefold() != actor.casefold()):
                continue
            changes, page = [], 1
            while True:
                events = read(["api", f"repos/{repo}/issues/{n}/events?per_page=100&page={page}"])
                if not isinstance(events, list):
                    raise RuntimeError("destination moved; original closure ownership unverifiable")
                changes.extend(e for e in events if e.get("event") in ("closed", "reopened")
                               and (_instant(e.get("created_at")) or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
                               >= started)
                if len(events) < 100:
                    break
                page += 1
            if (len(changes) == 1 and changes[0]["event"] == "closed"
                    and ((changes[0].get("actor") or {}).get("login") or "").casefold() == actor.casefold()
                    and pull(n)[:5] == current[:5]):
                write(["pr", "reopen", n, "--repo", repo])
                reopened = pull(n)
                if reopened[0] == "open" and reopened[1] == record[1] and reopened[3:5] == record[3:5]:
                    restored.append(n)
        raise RuntimeError("destination changed during closure; no orders transferred; verified reopened originals: "
                           + (", ".join(restored) or "none"))
    try:
        for n, record in old.items():
            why = f"Superseded by #{replacement}" if replacement else f"Already present on {branch}"
            comment = f"{why}: {link}. Verified {evidence[n]} at {head}."
            # A prior attempt may have commented before its close failed. Avoid repeating the evidence.
            def commented():
                page = 1
                while True:
                    rows = read(["api", f"repos/{repo}/issues/{n}/comments?per_page=100&page={page}"])
                    if not isinstance(rows, list):
                        raise RuntimeError(f"cannot verify evidence comment on #{n}")
                    if any(r.get("body") == comment for r in rows):
                        return True
                    if len(rows) < 100:
                        return False
                    page += 1
            has_comment = commented()
            latest = pull(n)
            destination_moved = not destination_matches()
            if (monitoring_only.origin_slug(root).lower() != repo or destination_moved
                    or latest[:5] != record[:5]):
                raise RuntimeError(f"verified PR identity, state or revisions moved before closing #{n}")
            check_permissions(n)
            try:
                if latest[0] == "open":
                    args = ["pr", "close", n, "--repo", repo]
                    started = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
                    close_writes[n] = started
                    write(args if has_comment else args + ["--comment", comment])
                elif not has_comment:
                    import tempfile
                    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as body:
                        body.write(comment)
                        body.flush()
                        write(["pr", "comment", n, "--repo", repo, "--body-file", body.name])
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                # Either write may have succeeded even if its response was lost.
                pass
            confirmed = pull(n)
            if confirmed[0] != "closed" or confirmed[1:5] != record[1:5] or not commented():
                raise RuntimeError(f"closure or evidence comment on #{n} at the verified revisions is unconfirmed")
            destination_moved = not destination_matches()
            if monitoring_only.origin_slug(root).lower() != repo or destination_moved:
                failure = "destination moved"
                break
            closed.add(n)
    except (ValueError, KeyError, TypeError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        failure = str(exc) or "closure could not be verified"
    try:
        for n in closed:
            if pull(n)[:5] != ("closed", *old[n][1:5]):
                raise RuntimeError(f"#{n} changed before order transfer")
    except (ValueError, KeyError, TypeError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        failure = str(exc) or "final source verification unavailable"
        closed.clear()
    finally:
        check_destination()
    if failure and not closed:
        raise RuntimeError(failure)
    if not replacement:
        with store_lock(root):
            _append_many_locked(root, [{"t": "cancel", "id": d["id"], "reason": "already on default branch"}
                for d in replay(root).values() if d["action"] == "merge" and d["pr"] in closed
                and (d["status"] in ("pending", "queued", "superseded") or d["status"] == "cancelled" and carriable(d))])
        if failure:
            raise RuntimeError(failure)
        return {"destination": link, "closed": sorted(closed), "orders_moved": [], "branches": "retained"}
    with store_lock(root):
        # Re-read signed decisions after the service writes: a hold arriving during closure must win.
        states = list(replay(root).values())
        moves, holds = [], []
        def binds(d, n):
            return ((d["pr"] == n and d.get("head") == old[n][3] and not d.get("standard_change")
                     and d.get("kind") != "standing" and (not d.get("carried_from") or d.get("consolidation_head") == old[n][3]))
                    or (d["pr"] == replacement and d.get("consolidation_head") == head
                        and d.get("carried_heads", {}).get(n) == old[n][3]))
        ordered = {n for d in states if d["action"] == "merge" and
                   (d["status"] in ("pending", "queued", "superseded") or d["status"] == "cancelled" and carriable(d))
                   for n in originals if binds(d, n)}
        incomplete_authority = not set(originals).issubset(ordered)
        for index, d in enumerate(states):
            if exact_scope and d["action"] == "merge" and d["pr"] in closed and binds(d, d["pr"]) and (d["status"] in ("pending", "queued", "superseded")
                    or d["status"] == "cancelled" and carriable(d)):
                # A global hold also covers orders retired for closure before that hold arrived.
                held = any(h["action"] in ("hold", "cancel") and (h["status"] == "recorded" or h.get("pause_over")) and not h["pr"]
                           and ("all" in h.get("supersedes", []) or d["id"] in h.get("supersedes", [])
                                or not h.get("supersedes") and not h.get("target_text"))
                           for h in states[index + 1:])
                moves.append({"t": "carry", "id": d["id"], "from": d["pr"], "to": replacement,
                              "head": head.lower(), "source_head": old[d["pr"]][3],
                              "consolidation": True, "held": held or incomplete_authority})
            if d["action"] in ("hold", "cancel") and d["status"] == "recorded" and d["pr"] in set(originals + [replacement]):
                # An old hold lifted by a later live merge order is history, not a new hold on the combination.
                lifted = any(later["pr"] == d["pr"] and later["action"] == "merge"
                             and later["status"] in ("pending", "queued") for later in states[index + 1:])
                if not lifted:
                    h = {k: v for k, v in d.items() if k not in ("sig", "status", "surfaced", "pr")}
                    h.update(target=replacement, head=head.lower(),
                             carried_from=d.get("carried_from", []) + ([d["pr"]] if d["pr"] != replacement else []))
                    holds.append(h)
        # Existing decision events keep holds effective for guards running the previous reader too.
        retired = [{"t": "cancel", "id": d["id"], "reason": "source approval does not cover replacement scope or head"}
                   for d in states if d["pr"] in closed and d["action"] == "merge" and
                   (not exact_scope or not binds(d, d["pr"]))
                   and (d["status"] in ("pending", "queued", "superseded") or d["status"] == "cancelled" and carriable(d))]
        if moves or retired or any(d["pr"] in originals and d["action"] in ("hold", "cancel") for d in states):
            _append_many_locked(root, moves + retired + holds)
    if failure:
        raise RuntimeError(failure + "; orders transferred for verified closed originals")
    return {"replacement": replacement, "closed": sorted(closed), "orders_moved": [m["id"] for m in moves],
            "holds_moved": [h["id"] for h in holds], "branches": "retained"}


# ------------------------------------------------------------------ close what a merged PR replaced
# "did you superseeded the prior prs? which you merged? if not then fix the config" (2026-12-14): the command above
# existed and nothing ran it. A confirmed merge now starts it apart from the merge path. Every refusal stays a refusal.
REPLACED = Path(".context") / "replaced-prs.json"
# {"merged": {pr: "done" | WAITING | why it failed}, "open": {pr: {why, by, ts}}, "dropped": {no PR here: {by, ts}},
#  "told": {note id: ts}}
MERGE_RUN = re.compile(r"\bgh\s+pr\s+merge\s+(?:\S+\s+)*?(\d+)\b")
WAITING, CUT_OFF = "waiting", "the run did not finish"


def _replaced_path(root: Path) -> Path:
    """One file per clone, in the main checkout: a worker merges in its own worktree and the home session sits in another."""
    with contextlib.suppress(OSError, IndexError):
        dot = root / ".git"
        if dot.is_file():
            own = (root / dot.read_text(encoding="utf-8").split(":", 1)[1].strip()).resolve()
            if own.parent.name == "worktrees" and own.parent.parent.name == ".git":
                return own.parent.parent.parent / REPLACED
    return root / REPLACED


def _replaced_state(root: Path) -> dict:
    try:
        saved = json.loads(_replaced_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    return {k: saved.get(k) if isinstance(saved, dict) and isinstance(saved.get(k), dict) else {}
            for k in ("merged", "open", "dropped", "told")}


def _replaced_change(root: Path, change) -> None:
    """Apply `change(state)` to the newest state. This lock is held for one write only, never for a closing run."""
    path = _replaced_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".write-lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = _replaced_state(root)
        change(state)
        atomic_file.write_text(path, json.dumps(state), mode=0o600)


def merge_waits_for_closing(root: Path, merged: str) -> None:
    """Record that #N was merged, or a merge of it was run, for the next closing run. Never raises."""
    if os.environ.get("DECISION_LEDGER_HOME"):
        return
    with contextlib.suppress(Exception):
        _replaced_change(root, lambda state: state["merged"].setdefault(str(merged), WAITING))


def close_replaced_in_background(root: Path, merged: str | None = None) -> None:
    """Start `close-replaced` for a PR GitHub reports MERGED, or for the recorded ones. A delegated worker only records
    its merge: a home session's next prompt or merge runs it. Never waits, never raises; off in a test's own home."""
    if os.environ.get("DECISION_LEDGER_HOME"):
        return
    if os.environ.get("AGENT_DELEGATED_WORKER") == "1":
        if merged:
            merge_waits_for_closing(root, merged)
        return
    try:
        subprocess.Popen([sys.executable, str(BIN / "decision_ledger.py"), "close-replaced",
                          *(["--pr", str(merged)] if merged else []), "--root", str(root)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:  # noqa: BLE001 - side work never reaches the merge
        pass


def close_waiting_in_background(root: Path, open_numbers: set) -> None:
    """At a home prompt: start one run when a recorded merge has left the open list. No GitHub call of its own; an
    empty list is unreadable or leaves nothing to close."""
    if open_numbers and any(said == WAITING and n not in open_numbers
                            for n, said in _replaced_state(root)["merged"].items()):
        close_replaced_in_background(root)


def close_replaced(root: Path, merged: str | None = None) -> dict:
    """Close, one by one through supersede_prs, the PRs merged #N (and each recorded merge) names on its Supersedes line,
    our own open PRs whose whole change the default branch already holds (one list call), and those an earlier merge left
    open. One run per merged PR; what fails is kept with its reason (replaced_rows) and tried again at the next merge,
    never in a loop. A number that is no PR here is dropped with one note."""
    import guarded_rollback
    import monitoring_only
    import tempfile
    from urllib.parse import quote
    failed = (ValueError, KeyError, TypeError, AttributeError, RuntimeError, OSError, subprocess.SubprocessError)
    def why(exc):
        said = str(exc) if type(exc) in (ValueError, RuntimeError) else ""
        return " ".join((said or type(exc).__name__).split())[:200]
    path = _replaced_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = _replaced_state(root)
        if merged and state["merged"].get(merged) == "done":
            return {"closed": [], "open": {}}
        waiting = list(dict.fromkeys([n for n, said in state["merged"].items() if said != "done"] + ([merged] if merged else [])))
        if not waiting:
            return {"closed": [], "open": {}}
        _replaced_change(root, lambda now_state: now_state["merged"].update({n: CUT_OFF for n in waiting}))
        try:
            repo = monitoring_only.origin_slug(root).lower()
            if not repo:
                raise ValueError("no verified GitHub origin")
            read = guarded_rollback.github(root, "github.read")
            actor = str(guarded_rollback.github(root, "github.write")(["api", "user"])["login"]).casefold()
            default = read(["api", f"repos/{repo}"])["default_branch"]
        except failed as exc:
            said = why(exc)
            _replaced_change(root, lambda now_state: now_state["merged"].update({n: said for n in waiting}))
            return {"closed": [], "open": {n: said for n in waiting}}

        def fetch(*refs):
            """Objects only: no local ref or FETCH_HEAD moves. One missing ref aborts its whole fetch and nothing else."""
            with contextlib.suppress(*failed):
                _run(["git", "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "--quiet", "--no-tags",
                      "--no-write-fetch-head", "--no-recurse-submodules", "--refmap=", "origin", *refs], cwd=root,
                     stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        def have(sha):
            with contextlib.suppress(*failed):
                return _run(["git", "cat-file", "-e", sha + "^{commit}"], cwd=root, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=30).returncode == 0
            return False
        def no_pr(n):
            """True for an issue, or for a number GitHub does not know while it answers for the repository."""
            with contextlib.suppress(*failed):
                return "pull_request" not in read(["api", f"repos/{repo}/issues/{n}"])
            with contextlib.suppress(*failed):
                return read(["api", f"repos/{repo}"])["default_branch"] == default
            return False

        wanted = {n: row.get("by") or waiting[-1] for n, row in state["open"].items()}
        results, closed, left, settled, dropped = {}, [], {}, [], {}
        for by in waiting:
            try:
                pr = read(["api", f"repos/{repo}/pulls/{by}"])
                if pr.get("merged") is True:
                    wanted.update({n: by for n in replaced_numbers(pr.get("body") or "", repo) if n != by})
                    results[by] = "done"
                else:  # still in the merge queue, or closed unmerged and so replacing nothing
                    results[by] = WAITING if pr["state"] == "open" else "done"
            except failed as exc:
                results[by] = why(exc)
        try:
            mine = {str(p["number"]): ("open", default, p["base"]["sha"], p["head"]["sha"], p["user"]["login"], "")
                    for p in read(["api", f"repos/{repo}/pulls?state=open&per_page=100"])
                    if p["user"]["login"].casefold() == actor and p["base"]["ref"] == default
                    and ((p["head"].get("repo") or {}).get("full_name") or "").lower() == repo}
        except failed:
            mine = {}  # The named ones do not depend on this scan
        fetch("refs/heads/" + default)
        try:
            head = read(["api", f"repos/{repo}/branches/{quote(default, safe='')}"])["commit"]["sha"]
        except failed:
            head = ""
        missing = {n for n, record in mine.items() if not have(record[3])}
        if missing:
            fetch(*(f"refs/pull/{n}/head" for n in sorted(missing, key=int)))
        for n, record in mine.items() if head else ():
            if n not in wanted:
                if n in missing and not have(record[3]):
                    fetch(f"refs/pull/{n}/head")
                with contextlib.suppress(*failed), tempfile.TemporaryDirectory(prefix="replaced-proof-") as tmp:
                    supersession_proof(root, tmp, {n: record}, (default, head, head, None), None)
                    wanted[n] = merged or waiting[-1]
        for n, by in sorted(wanted.items(), key=lambda row: int(row[0])):
            try:
                pr = read(["api", f"repos/{repo}/pulls/{n}"])
            except failed as exc:
                if no_pr(n):
                    dropped[n] = {"by": by, "ts": now()}
                else:
                    left[n] = {"why": why(exc), "by": by}
                continue
            try:
                if pr["state"] == "open":
                    if not have(pr["head"]["sha"]):
                        fetch(f"refs/pull/{n}/head")
                    supersede_prs(root, [n], None)
                    closed.append(n)
                settled.append(n)
            except failed as exc:
                left[n] = {"why": why(exc), "by": by}

        def finish(now_state):
            now_state["merged"].update(results)
            for n in settled + list(dropped):
                now_state["open"].pop(n, None)
            now_state["dropped"].update(dropped)
            for n, row in left.items():
                was = now_state["open"].get(n) or {}
                now_state["open"][n] = {**row, "ts": was.get("ts") if was.get("why") == row["why"] else now()}
        _replaced_change(root, finish)
        still = {n: row["why"] for n, row in _replaced_state(root)["open"].items()}
    with contextlib.suppress(Exception):  # the count for the scheduled check; never fails the run
        import orchestrator_log
        orchestrator_log._append([{"t": "replaced-prs", "at": now(), "closed": len(closed), "open": len(still)}],
                                 orchestrator_log.log_path())
    return {"closed": closed, "open": still}


def replaced_rows(root: Path) -> list:
    """[(id, line)] for each replaced PR that could not be closed and was not told yet: one note per reason."""
    state = _replaced_state(root)
    def recent(row):
        at = _instant(str(row.get("ts") or ""))
        return at and (_instant(now()) - at).days < UNPROVEN_DAYS
    lines = [(f"{n}: {row.get('why')}", f"#{n} is still open after #{row.get('by')} merged and replaced it: {row.get('why')}. "
              "It is tried again at the next merge.") for n, row in state["open"].items() if recent(row)]
    lines += [(f"{n}: no PR", f"#{n}, on the Supersedes line of merged #{row.get('by')}, is no PR in this repository. Nothing "
               "was closed for it and it is not tried again.") for n, row in state["dropped"].items() if recent(row)]
    lines += [(f"after {n}: {said}", f"The PRs that merged #{n} replaces were not checked: {said}. It is tried again at the "
               "next merge.") for n, said in state["merged"].items()
              if said not in ("done", WAITING) and not (said == CUT_OFF and _closing_now(root))]
    return [(ident, line) for ident, line in lines if ident not in state["told"]]


def _closing_now(root: Path) -> bool:
    try:
        with open(_replaced_path(root).with_suffix(".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def replaced_told(root: Path, idents: list) -> None:
    if idents:
        with contextlib.suppress(OSError):
            _replaced_change(root, lambda state: state["told"].update({ident: now() for ident in idents}))


# ------------------------------------------------------------------ re-affirm earlier orders with no numbers
# "merge the ones that I've asked you to merge", "merge what I already told you" (2026-12-10): re-arms every merge
# order he typed this session that is still open or carried. It never creates an order: no PR it did not already name.
REAFFIRM_RE = re.compile(r"\b(?:auto[- ]?)?merg\w*\b[^.?!\n]{0,40}?\b(?:ones?|what|prs?|those|these|them|everything|all)\b"
                         r"[^.?!\n]{0,24}?\bi(?:'ve|\s+have|\s+had)?\s+(?:already\s+)?(?:asked|told|said|ordered|requested"
                         r"|gave|named)\b", re.I)


def reaffirms(text: str) -> bool:
    """A typed sentence re-confirming earlier merge orders with no numbers: REAFFIRM_RE, as an order (not a question,
    not negated)."""
    flat = str(text or "").translate(_typed().APOSTROPHES)
    for s in _typed().SENTENCE_SPLIT_RE.split(flat):
        m = REAFFIRM_RE.search(s)
        verb = re.compile(r"(?:auto[- ]?)?merg\w*", re.I).match(s, m.start()) if m else None
        if verb and not s.rstrip().endswith("?") and not _typed().QUESTION_RE.match(s) and _typed()._verb_orders(s, verb):
            return True
    return False


def reaffirm(root: Path, prompt: str, session: str) -> list:
    """Re-arm this session's merge orders on a typed re-confirmation: carry closed ones to their replacement, surface
    pending and queued ones again, and put back one cancelled for a close whose PR is open again. A retraction or any
    other cancel stays cancelled, a held (superseded) order stays held, a merged one stays done. Returns the ids."""
    if not reaffirms(prompt):
        return []
    mine = [d for d in replay(root).values() if d["action"] == "merge" and d["pr"] and d.get("session") == session
            and not orders_nothing(d.get("quote", ""))]
    carry_sweep(root, force=True, ids={d["id"] for d in mine})
    out = []
    for d in replay(root).values():
        if d["id"] not in {m["id"] for m in mine}:
            continue
        if d["status"] == "cancelled" and (not carriable(d) or _gh_pr(root, d["pr"]).get("state") != "OPEN"):
            continue
        if d["status"] in ("pending", "queued", "cancelled"):
            append(root, {"t": "rearm", "id": d["id"], "quote": " ".join(prompt.split())[:200]})
            out.append(d["id"])
    return out


# "i will tell david to merge his own prs" (2026-12-10, 0b407351): someone else merging their own PRs is no order for
# us, and binds to no PR.
THIRD_PARTY_MERGE_RE = re.compile(
    r"\b(?:tell|ask|let|have|get|remind|ping)\s+(?!you\b|claude\b)[a-z]+\s+(?:to\s+)?(?:auto[- ]?)?merg\w*"
    r"|\b(?:he|she|they|[a-z]+)\s+(?:will|'ll|can|should|is going to|wants to)\s+(?:auto[- ]?)?merg\w*\s+(?:his|her|their)\b"
    r"|\b(?:his|her|their)\s+own\s+prs?\b", re.I)


def third_party_merge(text: str) -> bool:
    flat = str(text or "").translate(_typed().APOSTROPHES)
    return bool(THIRD_PARTY_MERGE_RE.search(flat)) and not re.search(r"\b(?:you|claude)\s+(?:can\s+|should\s+)?merge\b", flat, re.I)


# "ensure you deploy all what was asked" (24 Dec 2026) asks for finished work; it was logged as a merge order without a PR.
ALL_HE_ASKED = re.compile(r"\b(?:merge|land|ship|deploy)\s+(?:all|everything)\b[^.!?;\n]*\b(?:asked|requested|wanted|told)\b", re.I)


def orders_nothing(quote: str) -> bool:
    """A merge quote that orders no PR of its own: a bare merge word (binds_nothing), a re-confirmation of earlier
    orders (reaffirms: those orders carry it), or someone else merging their own PRs (third_party_merge)."""
    named = bool(_typed().PR_NUMBERS_RE.search(str(quote or "")) or "/pull/" in str(quote or ""))
    return class_merge_quote(quote) or binds_nothing(quote) or (not named and (reaffirms(quote) or third_party_merge(quote)
                                                                             or bool(ALL_HE_ASKED.search(str(quote or "")))))


def _entered_since(node: dict, since: str):
    """True when the PR's timeline shows it added to the merge queue or auto-merge enabled at or after `since` (the
    ledger's local-time queued stamp); False when the timeline was read and shows neither; None when unreadable."""
    items = (node.get("timelineItems") or {}).get("nodes") if isinstance(node.get("timelineItems"), dict) else None
    if not isinstance(items, list) or not since:
        return None
    try:
        start = dt.datetime.fromisoformat(since)
        start = (start if start.tzinfo else start.astimezone()) - dt.timedelta(minutes=2)
        return any(dt.datetime.fromisoformat(str(i.get("createdAt")).replace("Z", "+00:00")) >= start
                   for i in items if isinstance(i, dict) and i.get("createdAt"))
    except (TypeError, ValueError):
        return None


def platform_queue_wait(pr_snapshot: dict, expected_head: str) -> bool:
    """True only for a platform-armed open PR at its expected immutable head. No I/O."""
    if (not isinstance(pr_snapshot,dict) or pr_snapshot.get("state")!="OPEN"
            or not re.fullmatch(r"[0-9a-fA-F]{40}",expected_head or "")
            or str(pr_snapshot.get("headRefOid") or "").lower()!=expected_head.lower()):
        return False
    entry, auto = pr_snapshot.get("mergeQueueEntry"), pr_snapshot.get("autoMergeRequest")
    return bool(isinstance(entry,dict) and (entry.get("id") or entry.get("state") in
                ("QUEUED","AWAITING_CHECKS","LOCKED","MERGEABLE","UNMERGEABLE"))
                or isinstance(auto,dict) and auto.get("enabledAt"))


def observed_queue(root, candidates, session, state=None):
    """Fold externally armed entries into matching pending orders using the existing inventory read."""
    snapshots = {p["number"]:p.get("queue",{}) for p in candidates}
    pending = []
    for d in ready(root,session,prs=candidates,state=state,policies={}):
        snapshot = snapshots.get(d["pr"])
        if platform_queue_wait(snapshot,d.get("head","")):
            append(root,{"t":"queued","id":d["id"],"pr":d["pr"],"head":d["head"]})
        else:
            pending.append(d)
    return pending


def queue_state(root: Path, number: str, since: str = "", expected_head: str = "", deadline=None) -> str:
    """MERGED, CLOSED, QUEUED (open with a merge-queue entry or auto-merge armed: a merge run on a BEHIND PR only
    arms it), NEVER (open, and its timeline shows no queue entry or auto-merge since `since`: the run was refused or
    failed), OPEN (open, not queued: ejected) or "" when unreadable."""
    deadline = time.monotonic()+6 if deadline is None else deadline
    try:
        p = _run(["gh", "pr", "view", str(number), "--json", "state,url,headRefOid"], cwd=root, capture_output=True,
                           text=True, timeout=max(0,deadline-time.monotonic()))
        pr = json.loads(p.stdout) if p.returncode == 0 else {}
        if pr.get("state") != "OPEN":
            return str(pr.get("state") or "")
        got = re.search(r"github\.com/([^/]+)/([^/]+)/pull/(\d+)", str(pr.get("url", "")))
        if not got or got.group(3)!=str(number):
            return ""
        q = ('query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n)'
             '{state headRefOid mergeQueueEntry{id} autoMergeRequest{enabledAt} timelineItems(last:20,itemTypes:'
             '[ADDED_TO_MERGE_QUEUE_EVENT,AUTO_MERGE_ENABLED_EVENT]){nodes{__typename '
             '...on AddedToMergeQueueEvent{createdAt} ...on AutoMergeEnabledEvent{createdAt}}}}}}')
        p = _run(["gh", "api", "graphql", "-f", f"query={q}", "-F", f"o={got.group(1)}", "-F",
                            f"r={got.group(2)}", "-F", f"n={got.group(3)}"], cwd=root, capture_output=True, text=True,
                           timeout=max(0,deadline-time.monotonic()))
        node = ((json.loads(p.stdout) if p.returncode == 0 else {}).get("data") or {}).get("repository") or {}
        node = node.get("pullRequest") or {}
        if node.get("state") != "OPEN":
            return str(node.get("state") or "")
        if node.get("mergeQueueEntry") or node.get("autoMergeRequest"):
            if platform_queue_wait(node, expected_head or pr.get("headRefOid","")):
                return "QUEUED"
            return "NEVER" if expected_head and node.get("headRefOid")!=expected_head else ""
        return "NEVER" if _entered_since(node, since) is False else "OPEN"
    except Exception:
        return ""


def follow_queue(root: Path, session: str = "", candidates=(), deadline=None) -> list:
    """Follow every queued merge (this session's, when given): MERGED marks it executed, CLOSED carries it
    to its replacement (carry) or cancels it, and a
    PR the queue ejected (open with no queue entry) goes back to pending; returns the ejected decisions for quiet next-prompt delivery. Simon's order stands across the ejection."""
    ejected = []
    snapshots = {p["number"]:p.get("queue",{}) for p in candidates}
    for d in replay(root).values():
        if d["status"] != "queued" or d["action"] != "merge" or (session and d.get("session") and d["session"] != session):
            continue
        if platform_queue_wait(snapshots.get(d["pr"]),d.get("head","")):
            continue
        if deadline is not None and time.monotonic()>=deadline:
            break
        state = queue_state(root, d["pr"], d.get("queued_at", ""), d.get("head",""),deadline)
        if state == "MERGED":
            append(root, {"t": "executed", "pr": d["pr"]})
            close_replaced_in_background(root, d["pr"])
        elif state == "CLOSED" and not carry(root, d):
            retire_closed_order(root,d)
        if state in ("MERGED", "CLOSED"):
            reap(root, d["pr"])
        elif state == "NEVER":  # the run never queued it: no "left the merge queue" demand (2026-12-08, #1924)
            append(root, {"t": "unqueued", "pr": d["pr"], "id":d["id"]})
        elif state == "OPEN":
            append(root, {"t": "ejected", "pr": d["pr"], "id":d["id"]})
            ejected.append(d["pr"])
    return ejected


RETRACT_RE = re.compile(r"\b(?:i\s+)?(?:didn'?t|did not|never)\s+(?:tell|told|ask|asked|say|said|want|wanted)\s+"
                        r"(?:you\s+)?(?:to\s+)?(?:auto[- ]?)?merg\w*", re.I)


def waiting_order(d: dict) -> bool:
    """Is this order still to be carried out, one that a stop word set aside included? Whatever takes an order back or
    converts it has to see those: his "go" would else give back what he took back."""
    return d["status"] in ("pending", "queued") or bool(d.get("stopped"))


def retract(root: Path, prompt: str) -> list:
    """Cancel the orders a typed retraction takes back ("wait i didn't tell you to merge them all", 2026-12-08): the
    pending or queued merge decisions for each PR it names; naming none, every decision logged from the newest
    inferred (not explicit) merge prompt, since an explicit "merge #N" he typed is not what he says he never said.
    Returns the cancelled ids."""
    flat = prompt.replace("’", "'")
    if not RETRACT_RE.search(flat):
        return []
    live = [d for d in replay(root).values() if d["action"] == "merge" and waiting_order(d)]
    named = {(a or b).lstrip("0") for a, b in _typed().PR_NUMBERS_RE.findall(flat)}
    if named:
        hit = [d for d in live if d["pr"] in named]
    else:
        inferred = [d for d in live if d.get("kind") != "explicit"]
        hit = [d for d in inferred if d["quote"] == inferred[-1]["quote"]] if inferred else []
    for d in hit:
        append(root, {"t": "cancel", "id": d["id"], "reason": f"retracted: {' '.join(prompt.split())[:120]}"})
    return [d["id"] for d in hit]


def record(root: Path, payload: dict, prs: list | None = None, captured=False, answer=None) -> None:
    """`answer`: what the model said on a later reading of these words, and the numbers it was asked about (read_again)."""
    # A reply he pasted back to ask about it is not his order: only his own new words count (bin/typed_messages.py
    # strip_echoes, 2026-12-08: five merge orders logged from a pasted reply).
    # The corpus comes from the session's transcript index, so a multi-day transcript costs only its new bytes.
    if scheduled_text(root, payload.get("prompt")):
        return
    whole = typed_only(str(payload.get("prompt") or "")).strip()
    prompt = _typed().strip_echoes(whole, _typed().said_corpus(str(payload.get("transcript_path") or "")))
    program = payload.get("headless")  # a headless chat's words order nothing (capture_intake)
    unproven = "" if answer else program or not_his(prompt, str(payload.get("transcript_path") or ""), str(payload.get("ts") or ""), root,
                                  payload.get("session_id", ""))
    session, reply = str(payload.get("session_id") or ""), str(payload.get("binding_reply") or "")
    if unproven:
        # Orders nothing, but a hold in it still holds, and a retraction still retracts: both are the safe side.
        # Words not proven his never stop every merge: an agent's brief says "don't merge anything" too.
        retract(root, prompt)
        mark = {"unproven": True, **({"program": True} if program else {})}
        stop = apply_stop(root, session, prompt, reply, mark=mark) if not program and stop_word(prompt) else ""
        plain = plain_holds(root, prompt)
        for n, sentence in typed_holds(root, prompt):
            soft = {"soft": True} if met_or_ordered(prompt, n, sentence) else {}
            for where in hold_places(root, n, sentence, prompt, (n, sentence) in plain):
                append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": payload.get("session_id", ""),
                              "action": "hold", "kind": "typed-hold", "target": n, "target_text": "" if n else sentence[:300], **where, **mark,
                              **soft, **({"stop": stop} if stop else {}),
                              "exclude": [], "condition": "until the developer says so", "quote": sentence[:300],
                              "supersedes": [], "open_before": [], "head": ""})
        if not program:  # no program's probe is put to him as a question
            refuse(root, payload.get("session_id", ""), unproven, prompt)
        else:
            import orchestrator_log
            orchestrator_log.signal("program-words", orders=sum(d["action"] != "hold" and d.get("session") == payload.get("session_id") for d in replay(root).values()))
        return
    if whole and not prompt:  # nothing of his own beside it: a reply pasted under a question of his is no order he waits for
        lost = {n: line for n, line, _ in explicit_orders(whole)}
        if lost:
            stop_note(root, session, f"NOT COUNTED as his order for {', '.join('#' + n for n in lost)}: he pasted \"{next(iter(lost.values()))[:160]}\", words a "
                                     "reply had written, and only his own count. Nothing is logged. Tell him so now; "
                                     f"{' and '.join(f'`merge #{n}`' for n in lost)} alone counts.")
    if not captured:
        capture_standing(root,payload)
    said = stop_word(prompt)
    stop = apply_stop(root, session, prompt, reply, said == "all") if said else ""  # holds before anything else is read
    def sender():  # an agent's unlabelled "go" lifts nothing: looked up as an order is
        return not_his(prompt, str(payload.get("transcript_path") or ""), str(payload.get("ts") or ""), root, session, lifting=True)
    if bare_word(LIFT_ALL, prompt) and apply_lift_all(root, session, prompt, sender):
        _set_prev(root, False)
        return
    if bare_word(BARE_LIFT, prompt):
        if apply_lift(root, session, prompt, reply, sender):
            _set_prev(root, False)
            return
        go_lifts_nothing(root, session, prompt, reply, sender)
    state=replay(root)
    for d in state.values():
        if d.get('kind')!='standing' and d['action']=='merge' and (d['status']=='pending' or d.get('stopped')):
            policy=standing_policy(d.get('quote',''))
            target=next((x for x in state.values() if x.get('kind')=='standing' and x.get('verified') and policy and x.get('quote')==d.get('quote')),None)
            if target:append(root,dict(t='standing-converted',id=d['id'],standing_id=target['id']))
    said_whole, prompt = prompt, finite_merge_text(prompt)
    remaining = [c for c in clauses(prompt) if not standing_clause(c)]
    if not remaining and not takes_back(said_whole):
        return
    if len(remaining) != len(clauses(prompt)):
        prompt = ' '.join(remaining)
    prs = open_prs(root) if prs is None else prs  # one `gh pr list` per hook run, not one per step
    previous = payload.get("prior_reply") if "prior_reply" in payload else last_assistant_text(str(payload.get("transcript_path") or ""))
    def extract(message, **more):
        pending = [{k: d.get(k) for k in ("id", "action", "target", "target_text")} for d in replay(root).values() if d["status"] == "pending"]
        data = {"message": message, "previous_assistant": previous,
                "open_prs": [{k: p[k] for k in ("number", "title", "branch")} for p in prs], "pending": pending, **more}
        return data, *_extract(data)
    if not answer and not program and not stop:
        said_behind(root, said_whole, session)
    held, each, found, aside, unread, refused = typed_holds(root, prompt), answer[1] if answer else mixed(said_whole), {}, [], [], set()
    vague = set()
    # While an order of his is open, whatever else he types there is read for whether it takes the order back; with no answer the order waits.
    orders_only = not may_stop(said_whole) and bool(order_numbers(prompt) or commanded(prompt) or explicit_orders(prompt) or leanings(prompt))
    own = mixed(said_whole)
    # "no, merge 102 instead": 102 is his order, and the open ones he does not name are doubted
    rest = orders_beside(root, said_whole, session, rest=True) if own and not stop and not program and doubts_the_rest(said_whole) else {}
    first, back = None, {} if not said_whole or stop or program or not answer and (orders_only or own) else {
        n: d for n, d in orders_beside(root, said_whole, session).items() if n not in dict(held)}
    back = {**back, **{n: d for n, d in rest.items() if n not in dict(held)}}
    if back and not answer and not rest and (DECISION_WORDS.search(prompt) or awaits_a_number(state)):  # read for orders as before, and that reading knows the open ones
        first = extract(prompt[:MIXED_CHARS])
        said = {str(d.get("target")) for d in (first[1].get("data") or {}).get("decisions") or [] if isinstance(d, dict)}
        known, back = back, back if first[2] or takes_back(said_whole) and not said & set(back) else {}
    if back and not answer and not takes_back(said_whole) and (BENIGN.fullmatch(said_whole) or sender()):
        back = {}  # nothing in it can take an order back, or it is an agent's unlabelled text
    asks_back = bool(back) and not own
    each = list(dict.fromkeys([*each, *back])) if rest and not answer else each or list(back)
    if asks_back and len(said_whole) > MIXED_CHARS:
        said_whole = said_whole[:MIXED_CHARS // 2] + " ... " + said_whole[-MIXED_CHARS // 2:]
    whole_words, stopped = " ".join(said_whole.split()), {n for n, sentence in held if not met_or_ordered(prompt, n, sentence)}
    if each:
        # Of a number he named, the model may hold any and order only one the rules below order too; what it leaves open is held.
        global _HOOK_DEADLINE
        stops = may_stop(said_whole)
        # With no stop word the rules' own reading stands: of a finish line when the answer leaves it out, of a bare order too when none comes.
        sure = set() if stops else commanded(prompt)
        tries = 0 if answer else 1 if first or not stops and (sure | bare_orders(prompt)).issuperset(each) else 2
        if _HOOK_DEADLINE:  # an order waits on this answer: whole tries, inside the 25 s of the background step
            _HOOK_DEADLINE = max(_HOOK_DEADLINE, time.monotonic() + tries * HAIKU_S)
        got, found, failed = answer[0] if answer else {}, verdicts(said_whole, each, answer[0]) if answer else {}, False
        clear = bool(answer)  # it answered: a number it left out is one it could not tell
        for _ in range(tries):  # now and then it is late, or judges and leaves the numbers out
            data, got, failed = extract(said_whole, numbers=each, **({"timed": True} if rest or not back else {}), **({"ordered": [{"number": n, "words": str(back[n].get("quote") or "")[:300]} for n in each if n in back]} if back else {}))
            found = verdicts(said_whole, each, got)
            clear = clear or bool(found) or answered(got)
            if found:
                break
        vague = {str(r.get("n")) for r in (got.get("data") or {}).get("numbers") or [] if isinstance(r, dict) and r.get("when") == "unclear"} & set(found)
        aside = [(n, found[n][1]) for n in each if n in found and found[n][0] == "hold"]
        if not (stops or clear):
            sure |= bare_orders(prompt)
        spoken = each if doubts_the_rest(said_whole) else numbers_named(said_whole) or each  # the "no" of "no, 102" is about what he ordered
        unread = [n for n in each if n not in found and n not in sure and not (n in rest and clear and not takes_back(said_whole)) and not (asks_back and (clear and not takes_back(said_whole) or n not in spoken))]
        refused = {n for n in each if n in found and found[n][0] not in ("order", "condition")} | set(unread)
        typed_out = {row[0] for row in explicit_orders(prompt) + leanings(prompt)}  # a finish line he typed stands on its command, whatever is said beside it
        ruled = typed_out | {n for n, _ in order_numbers(prompt)}
        waiting = {n for numbers in waiting_words(state).values() for n in numbers}
        if asks_back and unread and (clear or len(unread) > 1 and not waiting.issuperset(unread)):  # one line while they wait, not one per message
            held_until_read(root, session, unread, said_whole, unclear=clear)
        no_order(root, session, [n for n in each if not asks_back and n not in rest and (n in unread and clear or n in found and (n in typed_out if found[n][0] == "none" else found[n][0] != "hold" and n not in ruled - stopped))], said_whole)
        if got and (found or unread):  # his word on a number is read above
            got = {**got, "data": {"decisions": [d for d in (got.get("data") or {}).get("decisions") or [] if isinstance(d, dict) and str(d.get("target")) not in each
                                                 and not _typed().PR_NUMBERS_RE.search(str(d.get("quote") or ""))]}}
    _record_finish_line(root, payload, prompt, {n for n, _ in aside} | set(unread))  # the command he typed is an order in itself
    retract(root, prompt)
    reaffirm(root, prompt, str(payload.get("session_id") or ""))
    explicit = [row for row in explicit_orders(prompt) if row[0] not in refused]
    def linked(n, sentence):  # a link elsewhere in the same message names the repository too
        named = named_repo(n, sentence, prompt)
        return {} if named == "" else {"repo": named or ""}
    def conditions(n, own):  # what the model read as his condition stands when the rules saw none
        words = found.get(n, ("", ""))
        if n in vague and not own.get("not_before"):  # the model: a time nobody can tell
            own = {**own, "not_before": UNREADABLE, "time_words": words[1][:80]}
        if words[0] != "condition" or own.get("condition_text"):
            return own
        if says_when(words[1]):  # the time beside the merge, else the one the model read
            own = {**when(words[1]), **own}
        return {**own, "condition": "when_ready", **({} if not says_when(words[1]) and (_typed()._bar_only(words[1]) or checks_only(words[1])) else {"condition_text": words[1][:300]})}
    if explicit:  # no model step: the guard's own rule reads these, so they are logged exactly as he typed them
        heads = {p["number"]: p.get("head", "") for p in prs}
        for n, sentence, waits in explicit:
            append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": payload.get("session_id", ""),
                          "action": "merge", "kind": "explicit", "target": n, "target_text": "", "exclude": [],
                          **conditions(n, stated(prompt, n, sentence, "when_ready" if waits else "now")), "quote": sentence[:300],
                          **linked(n, sentence), "supersedes": [], "open_before": list(heads), "head": heads.get(n, "")})
        _set_prev(root, True)
    heads = {p["number"]: p.get("head", "") for p in prs}
    last = {d["pr"]: d["action"] for d in replay(root).values() if d.get("pr") and d.get("kind") != "standing"}
    listed = [(n, quote) for n, quote in list_orders(prompt, str(payload.get("binding_reply") or ""))
              if n in heads and n not in refused and last.get(n) not in ("hold", "cancel")]
    for n, quote in listed:
        append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": payload.get("session_id", ""),
                      "action": "merge", "kind": "explicit", "target": n, "target_text": "", "exclude": [],
                      "condition": "now", "quote": quote[:300], "supersedes": [], "open_before": list(heads), "head": heads[n]})
    if listed:
        _set_prev(root, True)
        # "" in the list: the model step's unbound reading of the same words adds no second row
        explicit = explicit + [(n, quote, False) for n, quote in listed] + [("", "", False)]
    ours = [(n, whole_words) for n in unread if n not in stopped]  # nobody read whether he holds these: a wait, never told as his
    wait = {"asked": True} if ours and clear else {"words": uuid.uuid4().hex[:8]} if ours else {}
    if "words" in wait:  # kept whole for read_again, with no transcript: a reply that has quoted him since would pass for their source
        append(root, {"t": "unread-words", "id": wait["words"], "session": session, "data": data, "typed": whole, "chat": str(payload.get("transcript_path") or ""), "payload": {
            k: payload[k] for k in ("session_id", "prior_reply", "binding_reply") if k in payload} | {"prompt": said_whole}})
    aside += ours
    held += [row for row in aside if row not in held]  # after the orders of the same message: a hold always wins
    leans = [row for row in leanings(prompt) if row[0] not in refused and row[0] not in {n for n, _ in held} and "" not in {n for n, _ in held}]
    for n, sentence, asked in leans:
        append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": payload.get("session_id", ""),
                      "action": "merge", "kind": "explicit", "target": n, "target_text": "", "exclude": [],
                      **stated(prompt, n, sentence, ANSWER_FIRST if asked else "now"), "quote": sentence[:300],
                      **linked(n, sentence), "supersedes": [], "open_before": list(heads), "head": heads.get(n, "")})
    explicit = explicit + leans
    plain = plain_holds(root, prompt)
    for n, sentence in held:
        # "don't merge it yet" behind other words: what the word alone holds, the pull request the reply says it merges too
        if not stop and not n and hold_word(sentence) == "newest":
            stop = apply_stop(root, session, sentence, reply)
        mine = [d["id"] for d in replay(root).values() if d["action"] == "merge" and d.get("kind") != "standing"
                and (d["status"] in ("pending", "queued") or d.get("stopped")) and d.get("session") == session]
        soft = {"soft": True} if (n, sentence) not in aside and met_or_ordered(prompt, n, sentence) else {}
        there = [placed(back[n])] if n in back and (n, sentence) in aside else []
        for where in there or hold_places(root, n, sentence, prompt, (n, sentence) in plain or (n, sentence) in aside and n in heads):
            append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": payload.get("session_id", ""),
                          "action": "hold", "kind": "unread" if (n, sentence) in ours else "typed-hold", "target": n, **typed_target(n, sentence), **where, **soft,
                          **({"stop": stop} if stop else {}), **(wait if (n, sentence) in ours else {}), "exclude": [],
                          "condition": "until his words are read" if (n, sentence) in ours else "until the developer says so", "quote": sentence[:300],
                          "supersedes": [] if n else mine, "open_before": [p["number"] for p in prs], "head": ""})
    state = replay(root)
    if not answer and any(d["action"] == "merge" and d.get("session") == session and d["pr"] for d in state.values()):
        last = {d["pr"]: d for d in state.values() if d.get("pr") and d.get("kind") != "standing"}
        for n in [n for n in bare_numbers(said_whole) if n in heads and n not in last and re.search(r"[^\W\d_]", own_words(said_whole))]:
            words = " ".join(said_whole.split())[:120]
            stop_note(root, session, bare_number(n, words) + " Ask him with one question if it is to go.")
            append(root, {"t": "bare-number", "id": uuid.uuid4().hex[:8], "session": session, "pr": n, "words": words})
    unbound = awaits_a_number(state)
    if not prompt or not (DECISION_WORDS.search(prompt) or unbound):  # a clarification follows an unbound order
        return
    asked_merge = bool(MERGE_QUESTION.search(previous))
    binding_reply = payload.get("binding_reply") or ""
    if not each:
        data, got, failed = first or extract(prompt[:MIXED_CHARS])
    elif first:  # beside the wait for its open orders the reading for new ones stands, or is kept too
        data, got, failed = first[0], got if first[2] else first[1], first[2] and not clear
    if failed and not stop_word(said_whole) and (first or "words" not in wait if each else not explicit):  # a bare stop was carried out above
        # The model step timed out, failed or had no time left: that never means "nothing in it". The words are kept, signed, and
        # read again at the next hook event or by the watch (retry_unextracted), whatever verbs they have (2026-12-09: "ok so do
        # that ie automerge" was never logged; 30 Dec 2026: nor "yes do it" and "actually dont, the button is broken").
        append(root, {"t": "unextracted", "id": uuid.uuid4().hex[:8], "session": payload.get("session_id", ""),
                      "typed": whole, "chat": str(payload.get("transcript_path") or ""),
                      "data": data, "explicit": sorted({n for n, _, _ in explicit}),
                      "prev_merge": _prev_had_merge(root), "asked_merge": asked_merge,
                      "previous_assistant": binding_reply, **({"quiet": True} if BENIGN.fullmatch(said_whole) else {})})
    logged_merge = _log_extracted(root, str(payload.get("session_id") or ""), prompt, got, prs,
                                  {n for n, _, _ in explicit}, _prev_had_merge(root), asked_merge, payload,
                                  held={n for n, _ in plain}, previous_assistant=binding_reply, stop=stop)
    if first and not failed:  # it says he takes an open order back, and the rules above made no hold of it
        still, holds = orders_beside(root, said_whole, session), {str(r.get("target")) for r in (got.get("data") or {}).get("decisions") or []
                                                                  if isinstance(r, dict) and r.get("action") in ("hold", "cancel")}
        for n in known:
            if n in holds and n in still:
                append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": session, "action": "hold", "kind": "typed-hold", "target": n, "target_text": "",
                              **placed(known[n]), "exclude": [], "condition": "until the developer says so", "quote": whole_words[:300], "supersedes": [],
                              "open_before": [p["number"] for p in prs], "head": ""})
    _set_prev(root, logged_merge or bool(explicit))


LATE_ORDER_S = 1800  # words read later than this order nothing by themselves: they become a question to him
UNEXTRACTED_TRIES = 6  # hook events a timed-out extraction is retried on before it is surfaced as lost


def awaits_a_number(state: dict) -> bool:
    """Does an order wait for a later message to name its pull request? Such a message is then read without any decision
    word ("sure"). Not one whose reply named a single number: a merge word under it takes no number that was only
    mentioned, and reading on would let a yes to another question order that one."""
    return any(d["status"] == "pending" and d["action"] == "merge" and not d["pr"] and not d.get("reply_named")
               for d in state.values())


def _extract(data: dict, timeout=HAIKU_S) -> tuple:
    """(verdict, failed): the decision-extract verdict ({} when it has none), and whether the model step itself
    timed out or failed (ok None from a call that ran), as opposed to finding no decision or being switched off."""
    try:
        import haiku_judge
        v = haiku_judge.judge("decision-extract", data, timeout=_budget(timeout))
    except Exception:
        return {}, True
    found = v.get("data") if isinstance(v.get("data"), dict) else {}
    if v.get("ok") and (found.get("decisions") or found.get("numbers")) or data.get("numbers") and v.get("ok") is False and found:  # no order in it: still a verdict on each number
        return v, False
    # "yes, he holds all merging" with no details is no "nothing in it": the words are kept and read again.
    return {}, bool(v.get("ok")) or v.get("ok") is None and v.get("source") not in ("off",)


def unextracted(root: Path) -> tuple:
    """({id: words the model step has not read}, {id: [when it was tried again]})."""
    try:
        lines = record_sync.lines(root, "decisions")
    except OSError:
        return {}, {}
    open_, tries = {}, {}
    for line in lines:
        try:
            e = json.loads(line)
            if not isinstance(e, dict) or not hmac.compare_digest(str(e.get("sig", "")), _sig(e)):
                continue
        except Exception:
            continue
        if e.get("t") == "unextracted":
            open_[e["id"]] = e
        elif e.get("t") in ("extracted", "lost"):
            open_.pop(e.get("id"), None)
        elif e.get("t") == "extract_try":
            tries.setdefault(e.get("id"), []).append(str(e.get("ts") or ""))
    return open_, tries


def retry_unextracted(root: Path, budget_s: float = HAIKU_S - 1, apart_s: float = 0) -> list:
    """Extract again every signed `unextracted` prompt that no later `extracted` or `lost` record closes; log its decisions exactly
    as record() would. After UNEXTRACTED_TRIES failed tries it is marked lost for quiet delivery on the next prompt.
    Oldest first, and no new try once `budget_s` is nearly spent, so one hook stays inside its settings.json timeout; the watch leaves
    `apart_s` between two tries. One pass at a time: three at once wrote three equal orders (30 Dec 2026)."""
    if not (root / ".context").is_dir():
        return []
    with open(root / ".context" / "decision-extract.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        return _retry_unextracted(root, budget_s, apart_s)


def _retry_unextracted(root: Path, budget_s: float, apart_s: float) -> list:
    global _intake_batch
    open_, tries = unextracted(root)
    lost, started = [], time.monotonic()
    for i, e in list(open_.items()):
        room = min(budget_s - (time.monotonic() - started), WORDS_S if _HOOK_DEADLINE is None else _HOOK_DEADLINE - time.monotonic())
        if room < HAIKU_S / 2:  # a call with no time to answer is no try: left for the next pass
            break
        last = _instant((tries.get(i) or [str(e.get("ts") or "")])[-1])
        if apart_s and last and (_instant(now()) - last).total_seconds() < apart_s:
            continue
        data = e.get("data") or {}
        message, session = str(data.get("message") or ""), str(e.get("session") or "")
        def typed():
            return said_since(root, e.get("typed") or message, session, str(e.get("chat") or ""), e.get("ts"), re.findall(r"\d+", message))
        later, stopped = typed()
        got, failed = _extract({**data, **({"later": later[-10:]} if later else {})}, timeout=room)
        if not failed and typed() != (later, stopped):
            continue  # he typed while the model read: asked again with it at the next hook event
        if failed:
            append(root, {"t": "extract_try", "id": i})
            if len(tries.get(i, [])) + 1 >= UNEXTRACTED_TRIES:
                append(root, {"t": "lost", "id": i, "session": "" if e.get("quiet") else e.get("session",""),
                              "message":str(data.get("message") or "")[:200]})
                lost.append(str(data.get("message") or "")[:200])
            continue
        if data.get("numbers"):  # beside a number of his the rules' reading stands: a late answer orders none of these
            got = {**got, "data": {"decisions": [d for d in (got.get("data") or {}).get("decisions") or [] if isinstance(d, dict) and (d.get("action") not in ("merge", "approve")
                                                 or str(d.get("target")) not in data["numbers"] and not _typed().PR_NUMBERS_RE.search(str(d.get("quote") or "")))]}}
        at, _intake_batch = _instant(str(e.get("ts"))), {"root": root, "ts": e.get("ts"), "rows": []}
        try:
            _log_extracted(root, session, message, got,
                           [{"number": p.get("number"), "head": ""} for p in data.get("open_prs") or []],
                           set(e.get("explicit") or []), bool(e.get("prev_merge")), bool(e.get("asked_merge")),
                           previous_assistant=str(e.get("previous_assistant") or ""))
            written = _intake_batch["rows"]
        finally:
            _intake_batch = None
        with store_lock(root):
            newer = {d["pr"] for d in replay(root).values() if d.get("pr") and d.get("kind") != "standing" and (t := _instant(str(d.get("ts") or ""))) and at and t > at}
            late = bool(at and (_instant(now()) - at).total_seconds() > LATE_ORDER_S)
            orders = [r for r in written if r.get("t") == "decision" and r["action"] in ("merge", "approve") and (stopped or late or r["target"] in newer)]
            asks = [r for r in orders if r["target"] not in newer]
            # His newer word beats a hold that is read late too: a newer order of the number, "resume merging" or "go" after a stop with none.
            lifted = any((t := _instant(str(r.get("ts") or ""))) and at and t > at for r in signed_rows(root, ("lift",)))
            holds = [r for r in written if r.get("t") == "decision" and r["action"] in ("hold", "cancel")]
            orders += [r for r in holds if r["target"] in newer or lifted and not r["target"]]
            for r in written:
                if r.get("t") == "decision":
                    r["late"] = True
            _append_many_locked(root, [r for r in written if r not in orders] + [{"t": "extracted", "id": i}] + ([{
                "t": "unproven", "held": True, "id": uuid.uuid4().hex[:8], "session": session, "ts": e.get("ts"), "quote": " ".join(message.split())[:300],
                "reason": "the model read it only after he typed more" if stopped else "the model read it more than 30 min after he typed it"}] if asks else []))
    return lost


_HOLD_PR = re.compile(r"(?:#|\bPR\s+|/pull/)([1-9]\d*)\b", re.I)
_FEATURE_OFF = re.compile(r"(?:but\s+)?(?:keep|leave)\s+(?:it|that|this)\s+(?:off|disabled)"
                          r"(?:[, ]+i (?:want|need) to see it first(?: in (?:the )?(?:test |preview )?"
                          r"(?:chrome|browser))?)?[.!]?", re.I)
_GLOBAL_PAUSE = re.compile(r"(?:please )?(?:hold off (?:on )?(?:merging|landing)|(?:hold|cancel|pause|stop) "
                           r"(?:(?:all|every) (?:merges?|pull requests?|prs?)|everything)|"
                           r"(?:do not|don't|never) (?:merge|land) anything)(?: for now)?[.!]?", re.I)


def hold_context(root, session, path, prompt, *, offset=None, receipt=None):
    """Read an original native prompt and its uninterrupted human topic within a bounded source window."""
    import human_record as hr
    if not path or not session or not prompt:
        return None
    try:
        path, project = hr._standing_path(path, session, root)
        with path.open('rb') as f:
            end = f.seek(0, 2)
            anchor = (receipt or {}).get("end")
            if anchor is not None:
                if (not isinstance(anchor,(list,tuple)) or len(anchor)!=3
                        or any(type(value) is not int or value<0 for value in anchor)):
                    return None
                stat = os.fstat(f.fileno())
                if anchor[:2] != [stat.st_dev, stat.st_ino]:
                    return None
                end = min(end,anchor[2]+256*1024)
            if offset is not None:
                if type(offset) is not int or not 0 <= offset < end:
                    return None
                f.seek(offset)
                end = offset + len(f.readline(128 * 1024))
            start = max(0, end - 512 * 1024)
            f.seek(start)
            if start:
                f.readline(end - start)
            previous = found = None
            repos = {}
            while f.tell() < end:
                at = f.tell()
                raw = f.readline(end-at)
                if not raw.endswith(b'\n'):
                    break
                row = json.loads(raw)
                kind = row.get('type')
                a = row.get('attachment') or {}
                if kind == 'assistant' and any(b.get('type')=='text' for b in
                        row.get('message',{}).get('content',[]) if isinstance(b,dict)):
                    previous = None
                    continue
                elif kind != 'user' and not (kind == 'attachment' and a.get('type') == 'queued_command'):
                    continue
                content = row.get('message',{}).get('content')
                if isinstance(content,list) and content and all(isinstance(b,dict) and b.get('type')=='tool_result' for b in content):
                    continue
                event = hr._standing_frame(raw,path,session,project,at,repos)
                if event and event['message'] == prompt and (offset is None or at == offset):
                    recorded = _instant((receipt or {}).get('ts') or now())
                    if offset is not None or abs((recorded-_instant(event['ts'])).total_seconds())<=2:
                        if found:
                            return None
                        found = (event, previous)
                previous = event
        return found
    except (AttributeError, KeyError, OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return None


def hold_scope(root, prompt, quote, context=None, *, proposed=""):
    """Only the actual directive or its single native antecedent supplies a finite PR target."""
    clauses_ = directive_clauses(prompt)
    matching = [c for c in clauses_ if quote.casefold() in c.casefold()]
    clause = matching[0] if len(matching)==1 else ''
    if not clause:
        return '', quote
    if _GLOBAL_PAUSE.fullmatch(clause) or STOP_ALL.fullmatch(clause):
        return '', ''
    explicit = numbered_vetoes({'event_id':'scope','message':clause}, root)
    numbers = {item['target'] for item in explicit if not item.get('elsewhere')}
    if len(numbers)==1 or proposed in numbers:
        return (proposed if proposed in numbers else numbers.pop()), ''
    named = re.fullmatch(r"(?:please )?(?:hold|cancel|do not merge|don't merge|pause) (?:PR #?|#)([1-9]\d*)"
                         r"(?: for now| until [^#]+)?[.!]?", clause, re.I)
    if named:
        return named[1], ''
    if (context and context[1] and len(clauses_)==1 and not _HOLD_PR.search(clause)
            and re.match(r"(?:but )?(?:hold|pause|cancel|keep|leave) (?:it|this|that)\b", clause, re.I)):
        prior = context[1]['message']
        hits = set(_HOLD_PR.findall(prior))
        if (context[0]['project']==context[1]['project'] and len(hits)==1 and len(directive_clauses(prior))==1
                and not re.search(r'https?://|[?`"<>]|\b(?:except|instead|not|unrelated|example|ignore|excluding)\b',prior,re.I)
                and re.match(r'(?:please )?(?:add|build|fix|implement|review|test|work on|show|merge|hold)\b',prior,re.I)):
            return hits.pop(), ''
    return '', quote


def corrected_hold(root, row, request):
    """A correction is a source locator. Re-derive the scope or leave the original veto in force."""
    if (row.get('action')!='hold' or row.get('kind') or not str(row.get('target','')).isdigit()
            or request.get('original') != row.get('sig') or not row.get('sig')):
        return None
    quote = row.get('quote','')
    source = hold_context(root,row.get('session'),request.get('transcript'),quote,offset=request.get('offset'))
    if (not source or not source[1] or source[0]['event_id']!=request.get('event_id')
            or source[1]['project']!=source[0]['project']):
        return None
    stamp, logged = _instant(source[0]['ts']), _instant(row.get('ts'))
    if not stamp or not logged or abs((stamp-logged).total_seconds())>2:
        return None
    # Legacy rows lack scope provenance. Only repair independently identifiable feature-state controls.
    # A bare merge pause, an explicit PR, or a class control stays a veto.
    prior = source[1]['message']
    if (not _FEATURE_OFF.fullmatch(quote) or len(directive_clauses(quote))!=1
            or re.search(r'#\d|/pull/|\b(?:prs?|merge\w*|land|deploy|release|orders?|all|every|except|unless|hold|cancel)\b',quote,re.I)
            or re.search(r'\b(?:merge\w*|land|ship|deploy|release|standing order|branch|patch)\b',prior,re.I)
            or not re.search(r"\b(?:add|build|change|implement|test|track|show|enable|disable|feature|flag)\b",prior,re.I)
            or _HOLD_PR.search(prior) and not hold_scope(root,quote,quote,source)[0]):
        return None
    target, description = hold_scope(root,quote,quote,source)
    if target == row['target']:
        return None
    return {**row, 'target':target, 'target_text':description, 'supersedes':[], 'head':'',
            'binding_corrected':source[0]['event_id']}


def words_read(lines, key) -> set:
    """The ids of the words a later pass has read (read_again)."""
    ids = set()
    for line in lines:
        if '"words-read"' in line:
            try:
                e = json.loads(line)
                if e.get("t") == "words-read" and hmac.compare_digest(str(e.get("sig", "")), _sig(e, key)):
                    ids.add(e.get("id"))
            except (ValueError, TypeError, AttributeError):
                continue
    return ids


def correction_requests(lines, key):
    requests = {}
    for line in lines:
        if 'hold-binding-review' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry,dict) and entry.get('t')=='hold-binding-review' and hmac.compare_digest(str(entry.get('sig','')), _sig(entry,key)):
            requests[entry.get('id')] = entry
    return requests


def binding_words(quote):
    """Descriptive object words actually present in his quote, never an extractor paraphrase."""
    typed = _typed()
    if binds_nothing(quote) or typed.unnamed_order(quote) or plural_order(quote):
        return []
    match = re.search(r"\b(?:auto[- ]?merge|merge|land|ship|deploy|approve)\b\s+(.+?)(?=\b(?:if|when|once|after|before|unless)\b|[.!?;\n]|$)", quote, re.I)
    if not match:
        return []
    if re.match(r"it\b|(?:this|that)\b(?!(?:\W+\w+){0,4}?\W+(?:prs?|pull|fix|change|feature|one)\b)", match[1], re.I):
        return []  # The object is a referent; its action/destination tail is not a PR description.
    filler = typed.BAR_WORDS | set("a an the pr pull request change fix feature it this that one ones thing my our your of for to other new current latest existing earlier latter former same we discussed mentioned above below here"
                                  # his verb and where it goes, never the name of the work ("merge and deploy if ...", "deploy to completion")
                                  " merge automerge auto land ship deploy approve release then also please completion live prod production staging main master".split())
    return [word for word in re.findall(r"[a-z0-9]+", match[1].casefold()) if word not in filler and len(word) > 1]


def plural_order(quote):
    return bool(len(re.findall(r"\bpr\b|\bpull request\b", quote, re.I)) > 1 or re.search(r"\b(?:prs|pull requests)\b|\b(?:auto[- ]?merge|merge|land|ship|deploy|approve)\s+(?:the\s+)?"
                          r"(?:all|both|every|each|these|those|them)\b", quote, re.I))


# "Merge it" names nothing. 29 Dec 2026: a message about another subject held "merge it in the boat when it is ready"
# ("the bot"), and the one number the agent's last reply happened to mention became a merge order. Such a line now takes a
# number from that reply only when the reply asks him for that very merge and the line speaks of nothing else.
MERGE_ASK = re.compile(r"(?:^|[:,;]\s*|\b(?:and|so|or)\s+)(?:(?:shall|should|can|may) (?:i|we) |(?:do you )?want me to "
                       r"|would you like me to |ok(?:ay)? (?:(?:for me )?to|if i) |(?:good|ready) to )?merge\b", re.I)
BARE_ASK = re.compile(r"(?:[^?:]*:\s*)?merge\?", re.I)  # "#12 is green. Merge?": the number is in the sentence before it
# The number may belong to another act than the merge ("close #12"), or be where something is merged into.
OTHER_ACT = re.compile(r"\b(?:close|revert|after|before|instead)\b|\binto\b.*\d", re.I)
NOT_HIS_QUESTION = re.compile(r"(?ms)^[ \t]*(```|~~~).*?(?:^[ \t]*\1[^\n]*$|\Z)|^[ \t]*>[^\n]*$")  # a fence, a quoted line
ORDER_EXTRA = frozenset("""pr pull request change fix feature one deploy ship land release approve approved let feel free
with up ie live prod production staging completion yup lgtm sounds fine cool alright already asap build of course i want
you said to looks""".split())


def plain_order(said):
    """Is his text only the order, an ordinary condition and who to tell? A thing it names ("the bot") is no plain word."""
    typed = _typed()
    text = re.sub(typed.ATTACHMENT_TAG, " ", str(said).translate(typed.APOSTROPHES))
    text = TELL_ME.sub(" ", text)  # "it's" reads as "it" and "s"; "don't" leaves a "t", which is no plain word
    return set(re.findall(r"[a-z]+|\d+", text.lower())) <= PLAIN_WORDS | typed.ASSENT | typed.BAR_WORDS | ORDER_EXTRA


def said_through(prompt, quote):
    """His typed text from the start through the sentence that holds the quote: what a "merge it" there can point at."""
    flat = " ".join(str(prompt).split())
    at = flat.lower().find(quote.lower())
    end = re.compile(r"[.!?](?=\s|$)").search(flat, max(0, at + len(quote) - 1)) if at >= 0 else None
    return flat[:end.end()] if end else flat


def asked_merge_of(reply, root=None):
    """The one pull request the reply asks him to merge in a question ("Merge #12 now?"), else ""."""
    link = r"https?://[^\s<>()]+/pull/(?P<pr>[1-9]\d*)[^\s<>()]*"
    links = []

    def read(sentence):
        """The sentence without markdown, each link as #N and kept in `links`."""
        def numbered_link(match):
            links.append(match[0])
            return f" #{match['pr']} "
        flat = re.sub(rf"\[([^\]\n]*)\]\({link}\)", lambda m: m[1] + " " + numbered_link(re.search(link, m[0])), sentence)
        return re.sub(r"[*_`]+|^[\s-]+", "", re.sub(link, numbered_link, flat)).strip()  # links first: "_" is in names

    def numbers_in(flat):
        return {next(filter(None, found.groups())) for found in PR_REF.finditer(flat)}

    asks, numbers = [], set()
    for line in NOT_HIS_QUESTION.sub("", str(reply).translate(_typed().APOSTROPHES)).split("\n"):
        before = ""
        for sentence in re.split(r"(?<=[.?!])[\s*_\"')]+", line):
            previous, before = before, sentence
            if not sentence.rstrip(" *_`\"')").endswith("?"):
                continue
            mark = len(links)
            flat = read(sentence)
            if not MERGE_ASK.search(flat):
                del links[mark:]
                continue
            if OTHER_ACT.search(flat):
                return ""
            asks.append(flat)
            numbers |= numbers_in(flat) or (numbers_in(read(previous)) if BARE_ASK.fullmatch(flat) else set())
    if links:
        import monitoring_only
        repo = monitoring_only.origin_slug(root) if root is not None else ""
        if not repo or any(_repo(found.rstrip(").,?")).lower() != repo.lower() for found in links):
            return ""
    return numbers.pop() if asks and len(numbers) == 1 else ""


def binding_target(quote, candidates, previous_assistant="", root=None):
    """Exactly one code-grounded open PR, or none. Model choices and target_text are not evidence."""
    if orders_nothing(quote) or plural_order(quote):
        return ""
    previous_assistant = previous_assistant if isinstance(previous_assistant, str) else ""
    words = binding_words(quote)
    if words:
        named = set(_HOLD_PR.findall(previous_assistant))
        matches = [c for c in candidates if set(words) <= set(re.findall(r"[a-z0-9]+",
                   (str(c.get("title") or "") + " " + str(c.get("branch") or "")).casefold()))]
        if len(named) == 1 and len(matches) == 1 and str(matches[0]["number"]) not in named:
            return ""  # A real description and the one answered PR disagree; do not pick either.
    else:
        # Both readings have to agree: the reply names this one number and no other, and it asks for its merge.
        named = set(_HOLD_PR.findall(previous_assistant))
        links = re.findall(r"https?://[^\s<>()]+/pull/[1-9]\d*", previous_assistant)
        if links:
            import monitoring_only
            repo = monitoring_only.origin_slug(root) if root is not None else ""
            if not repo or any(_repo(link).lower() != repo.lower() for link in links):
                return ""
        asked = asked_merge_of(previous_assistant, root) if plain_order(quote) else ""
        matches = [c for c in candidates if named == {str(c["number"])} and str(c["number"]) == asked]
    if len(matches) == 1 and re.search(r"(?<!\d)" + str(matches[0]["number"]) + r"(?!\d)", quote):
        return ""  # a number in his quote that is no order for it ("no not 12, the other one") is never its target
    if len(matches) != 1 or _typed().holds(str(matches[0].get("title") or ""), str(matches[0]["number"])):
        return ""
    return str(matches[0]["number"])


def worker_merge_named(order):
    """Descriptive/reply-bound authority stays with the parent; carried and standing proofs keep their owners."""
    return bool(order.get("kind") in ("standing", "explicit") or order.get("carried_from") or order.get("consolidation_head")
                or _typed().names_pr(str(order.get("quote") or ""), str(order.get("pr") or "0")))


def _log_extracted(root: Path, session: str, prompt: str, got: dict, prs: list, logged: set, prev_merge: bool,
                   asked_merge: bool, receipt=None, held=frozenset(), previous_assistant="", stop="") -> bool:
    """Append each decision an extract verdict holds whose quote is in the typed prompt and that keep() accepts; True
    when one is a merge or approve."""
    heads, logged_merge = {p["number"]: p.get("head", "") for p in prs}, False
    for item in (got.get("data") or {}).get("decisions", []) or []:
        if not isinstance(item, dict) or item.get("action") not in ACTIONS:
            continue
        quote = " ".join(str(item.get("quote") or "").split())
        if not quote or quote.lower() not in " ".join(prompt.split()).lower():
            continue  # a quote that is not in the typed message is not a decision
        if not keep(prompt, item, prev_merge, asked_merge):
            continue  # a question, or a fragment with no order verb outside a merge exchange
        target = re.sub(r"\D", "", str(item.get("target") or ""))
        if item["action"] == "merge" and target in logged:
            continue  # already logged from the explicit order
        if item["action"] in ("merge", "approve") and (orders_nothing(quote) or void_merge_words(prompt)):
            continue  # "merge v", "merge the ones I asked you to", "tell david to merge his own prs": no PR of its own
        description = str(item.get("target_text") or "")[:300]
        answered = previous_assistant
        if item["action"] in ("merge", "approve"):
            # A bare "merge it" reads against the last reply only when his text up to there is nothing but the order. The
            # model's quote may leave out what he named, and the stored row must not let the later bind forget it.
            if not binding_words(quote) and not plain_order(said_through(prompt, quote)):
                answered = ""
            named = (_typed().explicit_order(prompt, target) if item["action"] == "merge" else
                     _typed().names_pr(quote, target)) if target else False
            if not named:
                target = binding_target(quote, prs, answered, root)
            if target in {str(value) for value in (item.get("exclude") or [])}:
                target = ""
            if item["action"] == "merge" and not named:
                with contextlib.suppress(Exception):  # read in real use: a line with no name takes only an asked number
                    import orchestrator_log
                    orchestrator_log.signal("unnamed-merge-order", bound=int(bool(target)), guessed=int(
                        bool(target) and not binding_words(quote) and target != asked_merge_of(answered, root)))
            # Unbound and undescribed: his own words are the target, kept for the question back to him.
            description = (" ".join(binding_words(quote)) or ("" if target else quote))[:300]
        condition = {"condition": str(item.get("condition") or "now")[:80]}
        if item["action"] in ("merge", "approve"):  # his whole sentence: the model's quote may leave the condition out
            sentence = next((s for s in map(str.strip, _typed().SENTENCE_SPLIT_RE.split(prompt)) if quote.lower() in " ".join(s.split()).lower()), quote)
            condition = stated(prompt, target, sentence, condition["condition"])
        supersedes = [str(x) for x in (item.get("supersedes") or [])][:10]
        if item["action"] in ("hold","cancel"):
            source = hold_context(root,session,(receipt or {}).get('transcript_path'),prompt,receipt=receipt)
            target, description = hold_scope(root,prompt,quote,source,proposed=target)
            asked = re.sub(r"\D", "", str(item.get("target") or ""))
            if not target and description and asked and (asked in orders_beside(root, prompt, session) or numbers_named(quote) == {asked}):
                target, description = asked, ""  # "actually dont do #101", or a "dont" while the order of that number is open
            supersedes = []  # replay derives covered orders from the grounded scope
            if held and (target in held or not target and description):
                continue  # typed_holds already logged it, with its PR
        logged_merge = logged_merge or item["action"] in ("merge", "approve")
        append(root, {"t": "decision", "id": uuid.uuid4().hex[:8], "session": session,
                      "action": item["action"], "target": target, "target_text": description,
                      "exclude": [re.sub(r"\D", "", str(x)) for x in (item.get("exclude") or []) if re.sub(r"\D", "", str(x))],
                      **condition, "quote": quote[:300],
                      "supersedes": supersedes,
                      **({"every": True} if item["action"] == "hold" and not target and not description else {}),
                      **({"soft": True} if item["action"] == "hold" and met_or_ordered(prompt, target, quote) else {}),
                      **({"stop": stop} if stop and item["action"] in ("hold", "cancel") else {}),
                      **({"reply_named": True} if item["action"] == "merge" and not target
                         and len(set(_HOLD_PR.findall(str(previous_assistant)))) == 1 else {}),
                      "open_before": [p["number"] for p in prs], "head": heads.get(target, ""),
                      "previous_assistant": answered})
    return logged_merge


def bind(root: Path, candidates: list) -> None:
    """Only his quoted description, or the one merge the answered message asked for, can select an open PR."""
    for d in replay(root).values():
        if d["status"] != "pending" or d["action"] != "merge" or d["pr"] or orders_nothing(d.get("quote", "")):
            continue
        cands = [c for c in candidates if c["number"] not in d.get("exclude", [])
                 # what the bot opened after he spoke is not the work he spoke of
                 and (c["number"] in d.get("open_before", []) or not str(c.get("branch") or "").startswith("sre-agent/"))]
        asked, clock = _instant(str(d.get("asked_at") or d.get("ts") or "")), _instant(now())
        if asked and clock and (clock - asked).total_seconds() > UNNAMED_TTL_S:
            cands = [c for c in cands if c["number"] not in d.get("open_before", [])]
        pr = binding_target(d.get("quote", ""), candidates, d.get("previous_assistant", ""), root)
        if pr and pr in {str(c["number"]) for c in cands}:
            append(root, {"t": "bind", "id": d["id"], "pr": pr,
                          "head": next(c.get("head", "") for c in cands if str(c["number"]) == pr)})


def order_at_head(order, head):
    """Ordinary native orders stand. Carried authority covers only its proven destination generation."""
    if not order.get("carried_from") and not order.get("consolidation_head"):
        return True
    return bool(head and head == order.get("consolidation_head"))


def current_order(root, order):
    if not order.get("carried_from") and not order.get("consolidation_head"):
        return True
    import monitoring_only
    repo = monitoring_only.origin_slug(root).lower()
    if not repo or (order.get("repo") and order["repo"].lower() != repo):
        return False
    pr = _gh_pr(root, order["pr"], repo)
    return (_repo(pr.get("url")) == repo and str(pr.get("number")) == order["pr"] and pr.get("state") == "OPEN"
            and order_at_head(order, pr.get("headRefOid")))


def ready(root: Path, session: str = "", prs=None, policies=None, *, state=None) -> list:
    """Pending bound merges to surface. Given a session, only those logged from that session's own prompts: the
    store is per project, and another session reading one as its own order is the failure this prevents
    (2026-12-03: an orchestrator's prompt hook showed a worker session's "Logged decision", read as its own)."""
    state = replay(root) if state is None else state
    normal = [d for d in state.values() if d["status"] == "pending" and d["action"] == "merge" and d["pr"]
              and not orders_nothing(d.get("quote","")) and not (session and d.get("session") and d["session"] != session)]
    heads = {str(p.get("number")): p.get("headRefOid") or p.get("head") for p in prs or [] if p.get("state","OPEN") == "OPEN"}
    normal = [d for d in normal if (order_at_head(d, heads.get(d["pr"])) if prs is not None else current_order(root, d))]
    if policies is not None:
        state=policies
    if not any(d.get('kind')=='standing' and d.get('status')=='active' and d['action']=='merge' for d in state.values()):
        return normal
    import monitoring_only
    slug = monitoring_only.origin_slug(root)
    spec, error = monitoring_only.spec_for(slug) if slug else (None, '')
    if not spec or error:
        return normal
    numbers = {d['pr'] for d in normal}
    candidates = prs or []
    login = (_session_worker_login(root) if spec.get('workerPaths') and any(not monitoring_only.registered_bot_pr(p,spec)
                                               for p in candidates) else '')
    for pr in candidates:
        number = str(pr.get('number',''))
        if number not in numbers:
            order = _class_lookup(state, number, pr, slug, pr.get('headRefOid'), spec, login)
            if order and order['action']=='merge' and not order['surfaced']:
                normal.append(order)
    return normal


def pickup_orders(root, payload):
    """Consult live ownership once per actionable page before issuing pickup instructions."""
    prs,cursor,policies = class_page(root)
    orders = ready(root,str(payload.get('session_id') or ''),prs,policies)
    classes = [row for row in orders if row.get('standard_change')]
    if not classes:
        return orders,cursor
    try:
        # Reserve time for one bounded native inventory plus its metadata window.
        if _budget(3.5)<3.5:
            raise subprocess.TimeoutExpired('class pickup ownership',3.5)
        foreign,error = class_owner_problems(payload,classes[0]['repo'])
    except (OSError,ValueError,subprocess.TimeoutExpired):
        foreign,error = {},'ownership unavailable'
    if error:
        return [row for row in orders if not row.get('standard_change')], None
    return [row for row in orders if not row.get('standard_change') or row['pr'] not in foreign],cursor


ANSWER_FIRST = "once his question is answered in favour"


def surface_text(decisions: list, root=None, heads=None) -> str:
    waits = {i: said + ". " for i, said in waiting([d for d in decisions if not d.get("standard_change") and d.get("condition") != ANSWER_FIRST], root).items()}
    if heads is not None:
        decisions = [d for d in decisions if order_at_head(d, heads.get(d["pr"]))]
    elif any(d.get("carried_from") or d.get("consolidation_head") for d in decisions):
        project = root or root_of(os.getcwd())
        decisions = [d for d in decisions if current_order(project, d)]
    classes=[f"Standing merge orders: {d['id']}, #{d['pr']} matches {d['scope']['class']}. Run its validation bar; "
             f"after {'the named bot checks pass' if d['scope']['class']=='sre-bot-fixes' else 'gate PASS and green CI'} "
             f"on {d['head']}, mark it ready if draft, "
             f"{'require CLEAN status, ' if d['scope']['class']=='sre-bot-fixes' else ''}then run "
             f"`gh pr merge {d['pr']} --repo {d['repo']} --squash --match-head-commit {d['head']}` "
             "without asking Simon. Skip a PR another live session owns. A later hold supersedes it." for d in decisions if d.get('standard_change')]
    return "\n".join(classes+[
        (f"Logged decision {d['id']}: #{d['pr']} left the merge queue without merging; Simon's order "
         f"(\"{d['quote'][:80]}\") stands. {waits.get(d['id'], '')}Re-queue it {'then' if d['id'] in waits else 'now'} without asking: merge the base in if it conflicts, wait for "
         f"CI on the new head, then run `gh pr merge {d['pr']} --match-head-commit <new head sha>`. A later "
         "hold supersedes it." if d.get("ejected") else
         f"Logged decision {d['id']}: Simon ordered #{d['pr']} merged ({d['condition']}; \"{d['quote'][:80]}\""
         + (f"; carried from #{', #'.join(d['carried_from'])}, which #{d['pr']} replaces" if d.get("carried_from") else "")
         + "). "
         + ("He asked something in the same message, and that is the only condition. Answer it first: when the answer bears him "
            "out, merge at once and say both in one message; when it goes against him or shows a risk or cost he has not heard, "
            "say that and ask. " if d["condition"] == ANSWER_FIRST else "") +
         waits.get(d["id"], "") +
         f"Carry it out {'then, ' if d['id'] in waits else ''}without being told again: when the ship gate passes and CI is green on its head, run "
         f"`gh pr merge {d['pr']} --match-head-commit <head sha>`. A later hold supersedes it.") for d in decisions if not d.get('standard_change') and not d.get("consolidation_head")] + [
            f"Standing merge order for #{d['pr']} applies only to {d['consolidation_head']}. {waits.get(d['id'], '')}After the ship gate and CI pass, "
            f"run `gh pr merge {d['pr']} --match-head-commit {d['consolidation_head']}`."
            for d in decisions if d.get("consolidation_head")])


# Re-injection delta (Anthropic, "Effective context engineering for AI agents": clear what the agent no longer
# needs). A standing order is shown in full the prompt it is logged or ejected, and again once REPROMPT_S has
# passed; every other prompt gets one line naming the standing PRs. 2026-12-08: nine unchanged orders re-sent
# 2.8 KB on every prompt of a long orchestrator thread.
REPROMPT_S = 6 * 3600
PROMPTED = Path(".context") / "decisions-prompted.json"


def _prompted(root: Path) -> dict:
    try:
        seen = json.loads((root / PROMPTED).read_text())
        return seen if isinstance(seen, dict) else {}
    except (OSError, ValueError):
        return {}


def _now_s(now_s: float | None) -> float:
    return dt.datetime.fromisoformat(now()).timestamp() if now_s is None else now_s


def to_show(root: Path, decisions: list, now_s: float | None = None) -> list:
    """The orders to print in full: new, ejected since last shown, or last shown REPROMPT_S ago."""
    t, seen = _now_s(now_s), _prompted(root)
    return [d for d in decisions if d.get("ejected", 0) > seen.get(d["id"] + ":ejected", 0)
            or d.get("rearmed", 0) > seen.get(d["id"] + ":rearmed", 0) or d.get("carried_from")
            and seen.get(d["id"] + ":pr") != d["pr"] or t - float(seen.get(d["id"], 0)) >= REPROMPT_S]


def live_orders(root: Path, decisions: list, open_numbers: set | None = None) -> list:
    """Exclude closed PRs and stale targets from both legacy summaries and current class pickup."""
    current = replay(root)
    live = []
    for d in decisions:
        if open_numbers is not None and d["pr"] not in open_numbers:
            continue
        latest = current.get(d["id"], d)
        if (latest.get("status", "pending") not in ("pending", "queued") or latest["pr"] != d["pr"]
                or not current_order(root, latest)):
            continue
        live.append(latest if latest.get("consolidation_head") else d)
    return live


def prompt_text(root: Path, decisions: list, now_s: float | None = None, open_numbers: set | None = None) -> str:
    """What the prompt hook prints: full lines for new, ejected or REPROMPT_S-stale orders, one summary line for
    the rest. Closed orders never appear (ready() lists only pending ones)."""
    decisions = live_orders(root, decisions, open_numbers)
    full = to_show(root, decisions, now_s)
    rest = [d for d in decisions if d not in full]
    lines = [surface_text(full,root=root)] if full else []
    if rest:
        prs = ", ".join(dict.fromkeys(f"#{d['pr']}" for d in rest))
        waits = ", ".join(dict.fromkeys(f"#{d['pr']}" for d in rest if not d.get("standard_change") and unproven(d)))
        lines.append(f"Standing merge orders, unchanged since last shown ({prs}): carry each out when its ship gate "
                     f"and CI pass{f' (conditional, prove first: {waits})' if waits else ''}; `decision_ledger.py list` shows the quotes.")
    return "\n".join(x for x in lines if x)


def mark_prompted(root: Path, decisions: list, now_s: float | None = None) -> None:
    """Record the full lines as shown, AFTER the hook printed them. Entries of every order still pending in the
    store stay (any session's), so sessions sharing one store never re-send each other's orders."""
    t, seen = _now_s(now_s), _prompted(root)
    full = to_show(root, decisions, t)
    live = {d["id"] for d in replay(root).values() if d["status"] in ("pending", "queued")}
    keep = {k: v for k, v in seen.items() if k.split(":")[0] in live}
    for d in full:
        keep[d["id"]] = t
        if d.get("ejected"):
            keep[d["id"] + ":ejected"] = d["ejected"]
        if d.get("rearmed"):
            keep[d["id"] + ":rearmed"] = d["rearmed"]
        if d.get("carried_from"):
            keep[d["id"] + ":pr"] = d["pr"]
    try:
        (root / PROMPTED).parent.mkdir(parents=True, exist_ok=True)
        atomic_file.write_text(root / PROMPTED, json.dumps(keep))
    except OSError:
        pass


def waiver_order(root, decision_id, state=None):
    """Read the signed local decision or verified relay without consulting a service."""
    d = (replay(root) if state is None else state).get(decision_id)
    if d:
        if d["action"] == "merge" and d["status"] in ("pending", "queued", "executed") and not orders_nothing(d.get("quote","")):
            if d.get("kind") == "standing":
                return d
            same = [o for o in (replay(root) if state is None else state).values() if o["action"] == "merge" and o.get("kind") != "standing"
                    and o["pr"] == d["pr"] and o["status"] in ("pending", "queued", "executed") and repo_of(root, o) == repo_of(root, d)]
            return d if d in given(same) else {}
        return {}
    try:
        lines = (_home() / "decision-relays.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    found, stamp = {}, dt.datetime.now(dt.timezone.utc)
    for line in lines:
        try:
            t = json.loads(line)
            if (t.get("id") == decision_id and hmac.compare_digest(str(t.get("sig", "")), _relay_sig(t))
                    and dt.datetime.fromisoformat(t["expires"]) >= stamp):
                import monitoring_only
                if not t.get("consolidation_head") or monitoring_only.origin_slug(root).lower() == str(t.get("repo","")).lower():
                    found = t if t.get("action") == "merge" and not unproven(t) and not class_merge_quote(t.get("quote","")) else {}
        except (KeyError, TypeError, ValueError, OSError):
            continue
    return found


def order_quote(root: Path, decision_id: str, head=None) -> str:
    """The gate can verify a signed waiver at a supplied Git head entirely locally."""
    order = waiver_order(root, decision_id)
    if order and (order_at_head(order, head) if head is not None else current_order(root, order)):
        return str(order.get("quote", ""))
    return ""


def saved_gate_pairs(root, mode, lines):
    """Filter order-backed waiver receipts against their signed scope in one local ledger read."""
    state, orders = replay(root), {}
    for line in lines:
        row = line.split()
        if len(row) not in (2, 3):
            continue
        branch, sha = row[:2]
        if len(row) == 3:
            ident = row[2]
            if ident not in orders:
                orders[ident] = waiver_order(root, ident, state)
            order = orders[ident]
            if not order or not order_at_head(order, sha):
                continue
            if mode == "waivers" and order.get("consolidation_head"):
                continue
        print(branch, sha)


def foreground_intake(payload):
    """Persist this human input for the existing refresh worker; perform no remote or model work."""
    if payload.get("hook_event_name")!="UserPromptSubmit":
        return
    if os.environ.get("AGENT_DELEGATED_WORKER")=="1":
        hear_worker(payload)
    else:
        capture_intake(intake_root(payload.get("cwd")),payload)


def hear_worker(payload):
    """Hand a prompt of a delegated worker's chat to worker_words, apart from the prompt, which never waits for it."""
    words = typed_only(str(payload.get("prompt") or "")).strip()
    path = str(payload.get("transcript_path") or "")
    if not words or not os.path.isfile(path) or os.environ.get("DECISION_LEDGER_HOME") or _typed().headless():
        return
    try:
        run = subprocess.Popen([sys.executable, str(BIN / "decision_ledger.py"), "worker-words"], stdin=subprocess.PIPE,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                               env={**os.environ, "AGENT_DELEGATED_WORKER": "0"})
        run.stdin.write(json.dumps({k: payload.get(k) for k in ("hook_event_name", "prompt", "session_id", "transcript_path", "cwd")}).encode())
        run.stdin.close()
    except OSError:
        pass


def worker_words(payload, wait=time.sleep) -> str:
    """Tell a delegated worker's parent what he typed into its chat, and keep a hold in it; returns why not, else "".
    It orders no merge: mostly agents write there, and bin/agent_sends.py is no proof of who typed. Taken are only words that
    the chat's own file holds as typed, that are not its first message, no brief and no known send of an agent."""
    import human_record
    root, path, sid = intake_root(payload.get("cwd")), str(payload["transcript_path"]), str(payload.get("session_id") or "")
    words, me = typed_only(payload["prompt"]).strip(), os.environ.get("HC_TERMINAL_ID", "")
    for _ in range(5):  # the host writes the message down just before or after its hook ran
        typed = [human_record._flat(t) for t in human_record._typed_texts(path)]
        if human_record._flat(words) in typed:
            break
        wait(1)
    else:
        return "not typed in this chat"
    import prompt_hook
    first = prompt_hook.first_transcript_prompt(payload)
    if not first or first[1] in {hashlib.sha256(t.encode()).hexdigest() for t in (payload["prompt"], words)} or human_record.is_brief(words, me or None):
        return "the brief this chat was started with"
    unasked = []
    if agent := not_his(words, path, "", root, sid, lifting=True, failed=unasked):
        return agent
    capture_intake(root, {**payload, "headless": True})
    drain_intakes(root, open_prs(root))
    os.environ.pop("HC_TERMINAL_ID", None)  # the worker itself may be the one the order is for
    sync(root)
    from config_events import scrub
    import lost_machine
    import worker_liveness
    seat = worker_liveness.hc_json(["get", me]) if me else {}
    if seat.get("parent"):
        lost_machine.tell(seat["parent"], f"[from decision ledger] Typed in the chat of your worker {me} ({seat.get('name') or 'unnamed'}). "
                          + (f"Not known who wrote it: {', '.join(sorted(unasked))} did not answer whether an agent sent it. " if unasked else
                             "No record shows an agent sent it, so it may be Simon's; a send without a record looks the same. ")
                          + "Weigh it, it may change the plan, and a hold in it holds. Until you have checked with him it is not his yes for a merge, "
                          f"money, access, production or a message to people:\n\n{scrub(words, limit=8000)}")
    return ""


def capture_intake(root, payload):
    """Store a signed input receipt. A receipt never enters the decision replay or grants approval."""
    prompt = payload.get("prompt") or ""
    if not isinstance(prompt,str) or not prompt.strip():
        return
    sid = str(payload.get("session_id") or "")
    if not sid or scheduled_text(root, prompt):
        return
    directory = root/".context"/"decision-intake"
    # Non-decision follow-ups can clarify an earlier unbound order. A fresh project
    # with no decisions has no reason to persist unrelated conversation.
    if (not DECISION_WORDS.search(prompt) and not re.search(r"\b(?:always|never|all|remember|hold|cancel)\b",prompt,re.I)
            and not stop_word(prompt) and not bare_word(BARE_LIFT, prompt)):
        # A pre-existing journal may contain unbound legacy orders before the
        # first worker creates its summary. Only a live or queued referent needs clarification.
        try:
            marker = json.loads((directory/"unbound").read_text())
            if marker==[record_sync.tip(root, "decisions"),False] and not any(p.name.endswith(".json") for p in directory.iterdir()):
                return
        except (FileNotFoundError, ValueError):
            if not (root/STORE).exists() and not directory.exists():
                return
        except OSError:  # nobody knows yet what waits: his words are kept, never dropped
            pass
    path = str(payload.get("transcript_path") or "")
    end = None
    try:
        if path:
            st = os.stat(path)
            end = [st.st_dev,st.st_ino,st.st_size]
    except OSError:
        pass
    ident = f"{time.time_ns():020d}-{uuid.uuid4().hex}"
    # Retain just the typed decision candidate, never a whole hook payload,
    # attachment or truncated directive whose missing tail might restrict it.
    words = typed_only(prompt)
    if not words:
        return
    # Do not copy or hash credential-bearing prose into a project-side receipt.
    from config_events import SCRUB
    if (any("[secret]" in mask and pattern.search(words) for pattern,mask in SCRUB)
            or re.search(r"\b(?:password|api[_-]?key|access[_-]?token|secret)\s*[:=]\s*\S+",words,re.I)):
        return
    receipt = dict(id=ident,ts=now(),root=str(root.resolve()),session_id=sid,transcript_path=path,end=end)
    if payload.get("headless") or _typed().headless():  # known only now, in the chat's own hook: the drain may run in any chat
        receipt["headless"] = True
    if len(words)>32768 and end:
        receipt["prompt_digest"] = hashlib.sha256(words.encode()).hexdigest()
    else:
        receipt["prompt"] = words
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    if payload.get("kept"):  # the saved file names the time he typed, so whoever takes it, and however often, writes one receipt
        at, pid = (int(x) for x in Path(payload["kept"]).stem.split("-"))
        ident = f"{at*10**9+pid:020d}-saved"
        receipt.update(id=ident, ts=dt.datetime.fromtimestamp(at).isoformat())
    if payload.get("left"):  # read from the file later: a reply the chat has now is no reply he had then, so it binds nothing
        receipt.pop("prompt_digest", None)
        receipt.update(prompt=words, end=None, left=True, unseen=bool(payload.get("unseen")))
    atomic_file.write_text(directory/(ident+".json"),json.dumps({**receipt,"sig":_sig(receipt)}),mode=0o600)
    if _typed().unnamed_order(words):
        (directory/"open-order").touch(mode=0o600)


PROOF_S = 30  # Claude Code writes the chat's row some seconds after the hooks end
ONLY_ORDERS = re.compile(r"(?:please )?(?:merge|land|ship)(?:(?:,| and)? (?:#?\d+|https://\S+/pull/\d+))+ ?[.!]?")


def _typed_rows(path):
    """[(flattened words, epoch)] of what he typed in this chat (bin/human_record.py)."""
    import human_record
    try:
        return [(human_record._flat(text), _typed()._epoch(stamp) or 0) for text, stamp in human_record._typed_stamped(path)]
    except (OSError, ValueError):
        return []


def _own_row(rows, path, words, at):
    """Which row is this message, typed at `at`: None when the chat does not hold these words as typed by him since then."""
    import human_record
    if not rows:
        return None
    said = human_record._flat(_typed().strip_echoes(words, _typed().said_corpus(path)))
    if not said:  # only words of a reply he pasted back: nothing in them to order
        return len(rows) - 1
    return next((i for i, (text, when) in enumerate(rows) if when >= at - 60
                 and (said == text or said.startswith("/") and text and said.endswith(text))), None)


def typed_there(path, words, at):
    """Whether the chat holds these words as typed by him. A fresh message is looked for again before the verdict."""
    while True:
        rows = _typed_rows(path)
        if _own_row(rows, path, words, at) is not None:
            return True
        if time.time() - at >= PROOF_S:
            return False
        time.sleep(0.5)


def typed_after(receipt, at, newest=""):
    """What he typed in that chat after this message that touches it or could: everything does, but the same words
    again, a bare pull request link (the second half of "merge when ready v") and a bare merge order of other pull requests.
    `newest`: the prompt of the hook that asks, whose row the chat may not have yet. It counts unless it is the order itself.
    What he dictates arrives as a paste and counts like what he types (bin/ask_audit.py his_words)."""
    import ask_audit
    path, words = receipt["transcript_path"], receipt["prompt"]

    def flat(text):
        return " ".join(str(text).lower().split())

    def whole(prompt, when):  # everything he put in it, a paste included; "" for what an agent or a program sent
        stamp = dt.datetime.fromtimestamp(when, dt.timezone.utc).isoformat()
        return ask_audit.his_words({"type": "user", "timestamp": stamp, "message": {"content": str(prompt or "")}})
    rows, said = _typed_rows(path), flat(words)
    # The row with these very words first: a later reply that quotes them would make them look like a reply he pasted back.
    own = next((i for i, (text, when) in enumerate(rows) if when >= at - 60 and text == said), None)
    own = _own_row(rows, path, words, at) if own is None else own
    later = [text for text, _ in rows[own + 1:]] if own is not None else [text for text, when in rows if when > at]
    start = rows[own][1] if own is not None else at
    try:
        chat = ask_audit.read_chat(path, start, float("inf"), "", set(), {})[0]  # the typed rows above hold no paste
    except (OSError, ValueError, TypeError):
        chat = []
    itself = {said, *(flat(m["text"]) for m in chat if own is not None and m["t"] == start)}
    later += [m["text"] for m in chat if m["t"] > start] + [whole(newest, time.time())]
    for saved in (Path(__file__).resolve().parent.parent / "state" / "prompts").glob("*"):
        try:
            if saved.suffix in (".json", ".late") and int(saved.name.split("-")[0]) > at:
                payload = json.loads(saved.read_text(encoding="utf-8").split("\n", 3)[3])
                if payload.get("session_id") == receipt["session_id"]:
                    later.append(whole(payload.get("prompt"), int(saved.name.split("-")[0])))
        except (OSError, ValueError, IndexError, AttributeError):
            continue
    named = set(re.findall(r"\d+", words))
    return list(dict.fromkeys(text for text in map(flat, later) if text and text not in itself and not _LINKS_ONLY.fullmatch(text)
                              and not (ONLY_ORDERS.fullmatch(text) and not named & set(re.findall(r"\d+", text)))))


def said_since(root, words, session, path, ts, numbers=(), back=False):
    """(what he typed in that chat after these words, may it stop them), for an answer of the model that comes late: his later word
    wins, by the time he typed it. A stop word in any later message, one that names a number of theirs, a stop on every merge from
    any chat, or a chat that cannot be read: the late answer orders nothing. The rest is shown to the model. `back`: the words are a "no" behind an
    order, whose end gives back what stood; there only a stop that the rules read counts, and another such "no" has a wait of its own."""
    at = _instant(str(ts))
    if not at or not _typed_rows(path):
        return [], True
    later = typed_after({"transcript_path": path, "prompt": words, "session_id": session}, at.timestamp())
    stopped = any(d.get("every") and not d.get("lifted") and not d.get("program") and (t := _instant(str(d.get("ts") or ""))) and t > at
                  for d in replay(root).values() if d["action"] in ("hold", "cancel"))
    for file in sorted((root / ".context" / "decision-intake").glob("*.json")):  # typed, and not drained yet
        try:
            receipt = json.loads(file.read_text())
            text, t = typed_only(str(receipt.get("prompt") or "")), _instant(receipt["ts"])
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if t and t > at and text:
            stopped = stopped or stop_word(text) == "all"
            if receipt.get("session_id") == session and " ".join(text.lower().split()) not in later:
                later.append(" ".join(text.lower().split()))
    if back:
        return later, stopped or any(not takes_back(text) and (stop_word(text) or typed_holds(root, text)) for text in later)
    return later, stopped or any(may_stop(text) or set(numbers) & set(re.findall(r"\d+", text)) for text in later)


def take_left(payload):
    """The ledger's receipt from a saved file whose hook was ended before its intake (bin/obligations.py left_prompts). A saved file
    is a file: merge words order only when the chat holds them as typed by him, and never in a chat a launcher started."""
    import ask_audit
    import obligations
    words = typed_only(str(payload.get("prompt") or "")).strip()
    if not words or str(payload.get("session_id") or "") in ask_audit.worker_chats():
        obligations.took(payload["kept"], "ledger")
        return
    root = intake_root(payload.get("cwd"))
    at = int(Path(payload["kept"]).name.split("-")[0])
    capture_intake(root, {**payload, "left": True,
                          "unseen": not typed_there(str(payload.get("transcript_path") or ""), words, at)})
    obligations.took(payload["kept"], "ledger")
    drain_waiting(root, open_prs(root))


def read_late(root, receipt, rows):
    """The rows of a message read from its saved file, so perhaps after newer ones: it never undoes what he said later, and pairing from
    the chat may have logged it already. Words the chat does not hold order and lift nothing; a hold in them stays, the safe side.
    Nor does it order or lift when it is read more than five minutes late, or after he typed something that could touch it: that
    stays a question for the lead."""
    import obligations
    at, typed_at = _instant(receipt["ts"]), int(receipt["id"][:20]) // 10 ** 9
    unseen = receipt.get("unseen")
    late = ("it was read back more than 5 min after he typed it" if time.time() - typed_at > obligations.SAVED_LATE_S else
            "it was read back after he typed more in that chat" if not unseen and typed_after(receipt, typed_at) else "")
    newer = [d for d in replay(root).values() if d.get("kind") != "standing" and (t := _instant(str(d.get("ts") or ""))) and t > at]
    answered = {d.get("pr") or d.get("target") for d in newer} - {""}
    holds = [d for d in newer if d.get("action") == "hold"]
    stopped = any(not d.get("pr") and not d.get("target") for d in holds)
    named = {(a or b).lstrip("0") for a, b in _typed().PR_NUMBERS_RE.findall(receipt["prompt"])}
    held, kept = False, []
    for r in rows:
        kind, gives = r.get("t"), r.get("t") == "decision" and r.get("action") != "hold"
        if (late or unseen) and (kind == "unread-words" or r.get("kind") == "unread"):  # no later answer may order from these words
            held = True
            if kind == "decision" and may_stop(receipt["prompt"]) and r.get("target") not in answered:
                kept.append({k: v for k, v in r.items() if k != "words"} | {"asked": True})
            continue
        if late and (gives or kind in ("lift", "rearm", "unextracted")):
            held = True
            continue
        if (kind == "decision" and r.get("target") in answered or kind == "cancel" and r.get("id") in {d["id"] for d in newer}
                or (kind in ("lift", "rearm") or gives) and (unseen or (holds if kind != "decision" else stopped))
                or kind == "unextracted" and (unseen or stopped or named & answered)  # the model's retry would not look for newer words
                or unseen and kind == "standing"):
            continue
        kept.append(r)
    if unseen and not any(r.get("t") == "unproven" for r in kept):
        ident = uuid.uuid4().hex[:8]
        kept.append({"t": "unproven", "id": ident, "session": receipt["session_id"], "ts": receipt["ts"],
                     "reason": "the chat does not hold these words as typed by him", "quote": " ".join(receipt["prompt"].split())[:300]})
        count_refusal("unproven", ident)
    elif held:
        kept.append({"t": "unproven", "held": True, "id": uuid.uuid4().hex[:8], "session": receipt["session_id"], "ts": receipt["ts"],
                     "reason": late, "quote": " ".join(receipt["prompt"].split())[:300]})
    return kept


MERGE_ASKED = re.compile(r"\b(?:auto[- ]?)?merge\b|\bland\b|\bship\b", re.I)


def unanswered(roots, at: float, words: str) -> bool:
    """Whether a message typed at `at` holds a merge verb with a pull request and no ledger of `roots` answered it: no order row and no
    hold row. A refused or held one is still unanswered. It reads nothing into the words; bin/ask_audit.py watch tells it (30 Dec 2026: a merge word with a question
    behind it left nothing)."""
    g = _typed()
    numbers = {(a or b).lstrip("0") for a, b in g.PR_NUMBERS_RE.findall(words.translate(g.APOSTROPHES))}
    if not numbers or not MERGE_ASKED.search(words):
        return False
    flat = " ".join(words.split())

    def new(row):
        t = _instant(str(row.get("ts") or ""))
        return bool(t and t.timestamp() >= at - REPEAT_S)
    for root in roots:
        for d in replay(root).values():
            if (d.get("kind") != "standing" and d.get("action") in ("merge", "approve", "hold", "cancel")
                    and (numbers & {d.get("pr"), d.get("target")} or d.get("quote") and d["quote"] in flat)
                    and (d.get("status") in ("pending", "queued") or new(d))):
                return False
    return True


def receipt_words(receipt):
    if "prompt" in receipt:
        return receipt["prompt"]
    path, end = receipt["transcript_path"],receipt["end"]
    try:
        with open(path,"rb") as stream:
            stat = os.fstat(stream.fileno())
            if [stat.st_dev,stat.st_ino]!=end[:2]:
                return ""
            # Native hosts may append the exact typed frame before or just after intake.
            start = max(0,end[2]-4*1024*1024)
            stream.seek(start)
            lines = stream.read(end[2]-start+4*1024*1024).splitlines()
        for line in lines[1:] if start else lines:
            if b'"user"' not in line and b'"queued_command"' not in line:
                continue
            try:
                e=json.loads(line)
            except ValueError:
                continue
            if not isinstance(e,dict) or e.get("sessionId")!=receipt["session_id"] or e.get("isMeta") or e.get("isSidechain"):
                continue
            content = (e.get("message") or {}).get("content")
            attachment = e.get("attachment") or {}
            if e.get("type")=="attachment" and attachment.get("type")=="queued_command" and not attachment.get("isMeta"):
                if (attachment.get("origin") or {}).get("kind") not in (None,"human") or attachment.get("commandMode") not in (None,"prompt"):
                    continue
                content = attachment.get("prompt")
            elif e.get("type")!="user" or not _typed().typed_origin(e):
                continue
            if isinstance(content,list) and any(isinstance(block,dict) and block.get("type")=="tool_result" for block in content):
                continue
            words = typed_only(_typed()._content_text(content))
            if hashlib.sha256(words.encode()).hexdigest()==receipt["prompt_digest"]:
                return words
    except OSError:
        pass
    return ""


def prior_reply(receipt, complete=False):
    """Only a reply already present at intake can explain a referent in that input."""
    end = receipt.get("end")
    if not end:
        return ""
    import transcript_index
    try:
        with open(receipt["transcript_path"],"rb") as stream:
            st = os.fstat(stream.fileno())
            if [st.st_dev,st.st_ino]!=end[:2] or st.st_size<end[2]:
                return ""
            start = max(0,end[2]-(1<<20))
            stream.seek(start)
            lines = stream.read(end[2]-start).splitlines()
        for line in reversed(lines[1:] if start else lines):
            if b'"assistant"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event,dict) and event.get("type")=="assistant" and not event.get("isSidechain"):
                text = transcript_index.content_text((event.get("message") or {}).get("content"))
                if text.strip():
                    return text if complete else text[-1500:]
    except OSError:
        pass
    return ""


def waiting_receipts(directory, seen, end):
    """Each receipt once until `end`, the oldest first, listed again after every one: what he types while the reader works is read too."""
    while time.monotonic() <= end and (new := [path for path in sorted(directory.glob("*.json")) if path not in seen]):
        seen.add(new[0])
        yield new[0]


DRAIN_S = 120  # how long one reader reads before the next takes over: a steady stream never keeps the lock for good


def hand_over(root):
    """Start a reader under no timer for the receipts this one leaves."""
    with contextlib.suppress(OSError):
        subprocess.Popen([sys.executable, str(BIN / "decision_ledger.py"), "drain", "--root", str(root)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def drain_waiting(root, prs, seconds=2 * DRAIN_S):
    """drain_intakes for a program under no timer: the reader it meets at work can be ended before it is done, so it waits for its turn.
    One waits; it lists the receipts when its turn comes, so those of a second one are among them."""
    directory, end = root/".context"/"decision-intake", time.monotonic() + seconds
    if not directory.is_dir():
        return
    with (directory/".next").open("a") as place:
        try:
            fcntl.flock(place, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        while drain_intakes(root, prs, turn=lambda: fcntl.flock(place, fcntl.LOCK_UN)) is False and time.monotonic() < end:
            time.sleep(0.2)


def drain_intakes(root, prs, turn=None):
    """Process accepted inputs in order, serially per project, independently of which session woke the worker. False when another reader is
    at work, else `turn` is called first. It takes a receipt only while a whole try of the model fits before the hook's deadline, and
    hands what is left to a reader under no timer: a receipt goes only after it was read (30 Dec 2026)."""
    directory = root/".context"/"decision-intake"
    if not directory.is_dir():
        return
    end, seen = time.monotonic() + DRAIN_S if _HOOK_DEADLINE is None else _HOOK_DEADLINE - HAIKU_S, set()
    with (directory/".lock").open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if turn:
            turn()
        _drain(root, prs, waiting_receipts(directory, seen, end))
    if any(path not in seen for path in directory.glob("*.json")):  # out of time, or typed since the last look
        hand_over(root)


def _drain(root, prs, paths):
    global _intake_batch
    for path in paths:
        try:
            receipt = json.loads(path.read_text())
            signature = receipt.pop("sig")
            if (not hmac.compare_digest(signature,_sig(receipt)) or path.stem!=receipt["id"]
                    or receipt.get("root")!=str(root.resolve())):
                continue
        except (OSError,ValueError,TypeError,KeyError):
            continue
        # A killed worker can leave the receipt after its batch was appended.
        marker = {"t":"intake-done","id":receipt["id"],"ts":receipt["ts"]}
        marker["sig"] = _sig(marker)
        if (root/STORE).exists() and any(marker["sig"] in line for line in record_sync.lines(root, "decisions")):
            path.unlink()
            continue
        words = receipt_words(receipt)
        if not words:
            continue
        batch = {"root":root,"ts":receipt["ts"],"rows":[]}
        _intake_batch = batch
        try:
            # A head read later is not evidence of the head when the human spoke.
            answered = prior_reply(receipt, complete=True)
            record(root,{**receipt,"prompt":words,"prior_reply":answered[-1500:],"binding_reply":answered},
                   [{**p,"head":""} for p in prs])
        finally:
            _intake_batch = None
        if receipt.get("left"):
            batch["rows"] = read_late(root, receipt, batch["rows"])
        with store_lock(root):
            rows = [json.dumps({**r,"sig":_sig(r)},ensure_ascii=False) for r in batch["rows"]]
            record_sync.save(root, "decisions", [*rows, json.dumps(marker)] if rows else [])
        path.unlink()


# ------------------------------------------------------------------ hook
def main(argv: list) -> int:
    if not argv:
        print(__doc__)
        return 2
    if argv[0] == "left":
        take_left(json.load(sys.stdin))
        return 0
    if argv[0] in ("hook","refresh"):
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            return 0
        if payload.get("hook_event_name") == "PostToolUse":
            # Native executions establish rollout ownership, including workers. This writes only
            # the rollout receipt store, never the supervisor's plan or decision ledger.
            try:
                import guarded_rollback
                guarded_rollback.capture_merges(payload)
            except Exception:
                pass  # A missing receipt declines rollback authority, never the native tool event.
            # Any session's own merge run, a worker's included, waits here until a home prompt sees it merged.
            m = MERGE_RUN.search(str((payload.get("tool_input") or {}).get("command", ""))) if payload.get(
                "tool_name") == "Bash" and isinstance(payload.get("tool_input"), dict) else None
            if m:
                merge_waits_for_closing(root_of(payload.get("cwd")), m.group(1))
        if os.environ.get("AGENT_DELEGATED_WORKER") == "1":
            if argv[0] == "hook":
                foreground_intake(payload)
            return 0
        try:
            global _HOOK_READS, _HOOK_DEADLINE
            _HOOK_READS = {}
            event = payload.get("hook_event_name")
            if event not in ("UserPromptSubmit","SessionStart","PostToolUse"):
                return 0
            if argv[0]=="hook" and event in ("UserPromptSubmit","SessionStart"):
                foreground_intake(payload)
                return 0
            root = root_of(payload.get("cwd"))
            if event in ("UserPromptSubmit","SessionStart"):
                _HOOK_DEADLINE = time.monotonic()+11
                added = capture_standing(root,payload) if event=="UserPromptSubmit" else []
                deadline = min(_HOOK_DEADLINE,time.monotonic()+6)
                prs = open_prs(root,deadline)
                retry_unextracted(root,budget_s=max(0,deadline-time.monotonic()))
                drain_intakes(root,prs)
                pair_orders(root,payload,{p["number"] for p in prs})
                retire(root, {p["number"] for p in prs})
                close_waiting_in_background(root, {str(p["number"]) for p in prs})
                carry_sweep(root)
                bind(root, prs) if any(
                    d["status"] == "pending" and not d["pr"] and d["action"] == "merge"
                    for d in replay(root).values()) else None
                from obligations import quiet_context
                sid = str(payload.get("session_id") or "")
                follow_queue(root,sid,prs,deadline)
                lost = []
                state_size = record_sync.tip(root, "decisions")
                state = replay(root, lost_notices=lost)
                directory = root/".context"/"decision-intake"
                if directory.is_dir():
                    # with an order open every message of his is kept to be read (record)
                    unbound = awaits_a_number(state) or any(d["action"] == "merge" and d["status"] in ("pending", "queued") for d in state.values() if d.get("kind") != "standing")
                    atomic_file.write_text(directory/"unbound",json.dumps([state_size,unbound]),mode=0o600)
                mine = observed_queue(root, prs, sid, state)
                heads = {str(p["number"]):p.get("head") for p in prs}
                rows = [(d["id"],surface_text([d],root=root,heads=heads)) for d in mine]
                if mine_lost := [e for e in lost if e.get("session")==sid]:  # one line, however many the model did not answer
                    rows.append(("-".join(e["id"] for e in mine_lost), "Extraction timed out: no model answered on these words of his. Read them in the chat; if one "
                                 "orders or stops a merge, ask him with one question: " + " | ".join(f'"{e["message"][:120]}"' for e in mine_lost)))
                orders,cursor = pickup_orders(root,payload)
                classes = live_orders(root, [item for item in orders if item.get("standard_change")],
                                      {p["number"] for p in prs})
                rows.extend((f"class:{d['id']}:{d['pr']}:{d['head']}", surface_text([d])) for d in classes)
                for entry in added:
                    if entry.get("kind") != "native-veto":
                        label = "Standing merge orders" if entry.get("action") == "merge" else "Standing orders updated"
                        rows.append((f"policy:{entry['id']}:{entry.get('event_id','')}", f"{label}: {entry['quote']}"))
                ended = lapsed_rows(state, sid)
                rows.extend((f"lapsed:{d['id']}", line) for d, line in ended)
                noted = stop_notes(root, sid)
                rows.extend((f"stop:{e['id']}", e["line"]) for e in noted)
                refused = unproven_rows(signed_rows(root, ("unproven", "unproven-shown")))
                rows.extend((f"unproven:{e['id']}", line) for e, line in refused)
                unclosed = replaced_rows(root)
                rows.extend((f"replaced:{ident}", line) for ident, line in unclosed)
                out = quiet_context(root,sid,"decisions",rows)
                if out:
                    print(json.dumps({"hookSpecificOutput":{"hookEventName":event,"additionalContext":out}}))
                for d, line in ended:
                    if line in out:
                        append(root, {"t": "lapse-shown", "id": d["id"]})
                for e in noted:
                    if e["line"] in out:
                        append(root, {"t": "stop-note-shown", "id": e["id"]})
                for e, line in refused:
                    if line in out:
                        append(root, {"t": "unproven-shown", "id": e["id"]})
                replaced_told(root, [ident for ident, line in unclosed if line in out])
                for d in classes:
                    if surface_text([d],root=root,heads=heads) in out:
                        append(root,dict(t="standing-surfaced",id=d["id"],pr=d["pr"],head=d["head"]))
                finish_class_page(root,cursor)
                sync_in_background(root)
            elif event == "PostToolUse" and payload.get("tool_name") == "Bash":
                waits = root/".context"/"decision-intake"/"open-order"  # his link may be queued mid-turn
                if waits.exists():
                    if pair_orders(root, payload):
                        sync_in_background(root)
                    if time.time()-waits.stat().st_mtime > PAIR_S:
                        waits.unlink(missing_ok=True)
                m = MERGE_RUN.search(str((payload.get("tool_input") or {}).get("command", "")))
                if m and not (payload.get("tool_response") or {}).get("interrupted"):
                    append(root, {"t": "queued", "pr": m.group(1)})
        except Exception:
            pass
        finally:
            _HOOK_READS = _HOOK_DEADLINE = None
        return 0
    if argv[0] == "worker-words":
        print(worker_words(json.load(sys.stdin)) or "recorded")
        return 0
    if argv[0] == "waiver-pairs" and argv[1:2] in (["gates"], ["waivers"]) and "--root" in argv:
        saved_gate_pairs(Path(argv[argv.index("--root")+1]),argv[1],sys.stdin)
        return 0
    root = root_of(argv[argv.index("--root") + 1] if "--root" in argv else None)
    if argv[0] == "supersede":
        import argparse
        parser = argparse.ArgumentParser(description="Close consolidation inputs and move their signed orders/holds")
        parser.add_argument("--from", dest="originals", action="append", required=True)
        dest = parser.add_mutually_exclusive_group(required=True)
        dest.add_argument("--to")
        dest.add_argument("--to-main", action="store_true")
        parser.add_argument("--root")
        args = parser.parse_args(argv[1:])
        try:
            print(json.dumps(supersede_prs(root, args.originals, args.to)))
            return 0
        except (ValueError, KeyError, TypeError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(f"supersede incomplete: {exc}", file=sys.stderr)
            return 2
    if argv[0] == "close-replaced":
        number = argv[argv.index("--pr") + 1] if "--pr" in argv[:-1] else None
        if number is not None and not re.fullmatch(r"[1-9]\d*", number):
            print("close-replaced needs --pr <number>, or no --pr for the recorded merges", file=sys.stderr)
            return 2
        print(json.dumps(close_replaced(root, number)))
        return 0
    if argv[0] == "correct-hold-binding" and len(argv) >= 5:
        ident, path, offset, event_id = argv[1:5]
        row = replay(root).get(ident,{})
        if row.get('binding_corrected') == event_id:
            return 0
        if not offset.isdecimal():
            return 2
        request = dict(t='hold-binding-review',id=ident,original=row.get('sig'),transcript=path,
                       offset=int(offset),event_id=event_id)
        if not corrected_hold(root,row,request):
            print("Native source does not establish a mistaken feature hold binding.",file=sys.stderr)
            return 1
        append(root,request)
        return 0
    if argv[0] == "list":
        for d in replay(root).values():
            print(f"{d['id']}\t{d['status']}\t{d['action']}\t#{d['pr'] or '-'}"
                  f"{' (from #' + ', #'.join(d['carried_from']) + ')' if d.get('carried_from') else ''}\t{d.get('target_text', '')[:50]}\t{d['quote'][:60]}")
        for machine, row in heard_elsewhere(root):
            print(f"{row['id']}\theard on {machine}, no order here\t{row.get('action') or row['t']}\t#{row.get('target') or '-'}\t{str(row.get('target_text') or '')[:50]}\t{str(row.get('quote') or '')[:60]}")
        return 0
    if argv[0] == "quote" and len(argv) > 1:
        said = order_quote(root, argv[1], argv[argv.index("--head")+1] if "--head" in argv else None)
        if not said:
            waits = unproven(replay(root).get(argv[1], {}))
            print(f"merge order {argv[1]} is conditional, prove first: {waits}" if waits else
                  f"no live merge order {argv[1]} in {root / STORE} or the verified relays", file=sys.stderr)
            return 1
        print(said)
        return 0
    if argv[0] == "refusals":
        for week, kinds in sorted(refusals().items()):
            print(f"{week}: {kinds.get('unproven', 0)} refused, {kinds.get('his', 0)} of them his, "
                  f"{kinds.get('lookup-failed', 0)} lookups failed")
        return 0
    if argv[0] == "his" and len(argv) > 1:
        if not any(e.get("id") == argv[1] for e in signed_rows(root, ("unproven",))):
            print(f"no refused text {argv[1]} in {root / STORE}", file=sys.stderr)
            return 1
        if not any(e.get("id") == argv[1] for e in signed_rows(root, ("unproven-his",))):
            append(root, {"t": "unproven-his", "id": argv[1]})
            count_refusal("his", argv[1])
        print("counted; it orders nothing: ask him with one question he can click")
        return 0
    if argv[0] == "cancel" and len(argv) > 1:
        if replay(root).get(argv[1],{}).get('kind')=='standing':
            print('A standing order ends only on a verified typed hold or cancel.',file=sys.stderr);return 1
        if argv[1] not in replay(root):
            print(f"no decision {argv[1]} in {root / STORE}", file=sys.stderr)
            return 1
        why = argv[argv.index("--reason") + 1] if "--reason" in argv[:-1] else ""
        append(root, {"t": "cancel", "id": argv[1], "reason": f"cli: {why}" if why else "cli"})
        return 0
    if argv[0] == "forward" and len(argv) > 1 and "--repo" in argv:
        pr = argv[argv.index("--pr") + 1] if "--pr" in argv else None
        print(json.dumps(forward(root, argv[1], argv[argv.index("--repo") + 1], pr=pr), ensure_ascii=False))
        return 0
    if argv[0] == "receive":
        t = receive(json.loads(sys.stdin.read() or "{}"))
        print(f"received {t['action']} #{t['pr']} on {t['repo']} (decision {t['id']}, until {t['expires']})")
        return 0
    if argv[0] == "drain":
        drain_waiting(root, open_prs(root))
        sync_in_background(root)
        return 0
    if argv[0] == "sync":
        if "--dry-run" not in argv and words_waiting(root):  # a pass that was cut off left them
            drain_intakes(root, open_prs(root))
        print("\n".join(sync(root, dry="--dry-run" in argv)))  # a wait is carried before the model is asked again
        if "--dry-run" in argv:
            return 0
        kept = unextracted(root)[0]
        if kept:
            retry_unextracted(root, 2 * WORDS_S, WORDS_AGAIN_S)
        if read_again(root) or kept.keys() - unextracted(root)[0].keys():
            print("\n".join(sync(root)))
        return 0
    if argv[0] == "relay-key-sync":
        print("\n".join(relay_key_sync()))
        return 0
    print(__doc__)
    return 2


def class_owner_problems(payload, slug):
    """Respect another live source session; this session's own children may hand it a gated PR."""
    import worker_liveness
    import obligations
    import monitoring_only
    import time
    from concurrent.futures import ThreadPoolExecutor
    result = worker_liveness.hc_json(['ls','--label','queue.role=source'], timeout=1)
    if not isinstance(result, dict) or not isinstance(result.get('terminals'), list):
        return {}, 'live source ownership could not be checked'
    terms = result['terminals']
    me = os.environ.get('HC_TERMINAL_ID', '')
    deadline = time.monotonic() + 2
    candidates = []
    terms = [t for t in terms if t.get('agent') in ('codex','claude-code')
             and t.get('state') not in ('finished','ended','dead','exited')]
    def metadata(term):
        remaining = deadline-time.monotonic()
        if remaining <= 0:
            return None
        return worker_liveness.hc_json(['get', term['address']], timeout=remaining)
    with ThreadPoolExecutor(max_workers=4) as pool:
        details = list(pool.map(metadata, terms))
    for term, meta in zip(terms, details):
        if not isinstance(meta, dict):
            return {}, 'live source ownership metadata could not be read'
        term.update({k:meta[k] for k in ('parent','labels','name') if k in meta})
        origin = monitoring_only.origin_slug(term.get('cwd') or '')
        if origin and origin.lower() != slug.lower():
            continue
        labels = term.get('labels') or {}
        number = str(labels.get('queue.pr') or '')
        if number.isdigit() and labels.get('queue.role') == 'source' and labels.get('queue.state') != 'superseded':
            target = str(labels.get('queue.repo') or origin).lower()
            if not target or target == slug.lower():
                candidates.append(term)
    mine = {me, *[t.get('address') for t in obligations._descendants(terms, me)]} if me else set()
    foreign = {}
    for term in candidates:
        if term['address'] not in mine:
            number = str(term['labels']['queue.pr'])
            foreign[number] = 'another live source session owns this PR: ' + term['address']
    return foreign, ''


def policy_native_control(payload, root, slug, number, state, pr=None, cache=None):
    """Newest exact native finite instruction, independently of extractor success."""
    import human_record
    import decision_ledger
    import monitoring_only
    cache = {} if cache is None else cache
    sources = {(str(d.get('transcript') or ''), str(d.get('session') or '')) for d in state.values()}
    sources.add((str(payload.get('transcript_path') or ''), str(payload.get('session_id') or '')))
    controls = []
    for path, sid in sources:
        if not path or not sid:
            continue
        if (path,sid) not in cache:
            terminal = (os.environ.get('HC_TERMINAL_ID','') if path == str(payload.get('transcript_path') or '')
                        and sid == str(payload.get('session_id') or '') else '')
            cache[path,sid] = human_record.standing_events(path, sid, root, terminal)
        for event in cache[path,sid]:
            text = event['message']
            stamp = _instant(event.get('ts'))
            if not stamp:
                continue
            # Cursors and signed journal rows cannot hide a later native class veto.
            for row in decision_ledger.policy_rows(event):
                if row.get('action') != 'hold' and row.get('t') != 'standing-end':
                    continue
                if not human_record.verify_standing_event(event, root, allow_first=True):
                    continue
                scope = row.get('scope') or {}
                cancel_all = row.get('t')=='standing-end' and row['id']=='all standing orders'
                if row.get('t')=='standing-end' and not cancel_all:
                    target = state.get(row['id']) or {}
                    if target.get('action') not in ('merge','hold'):
                        continue
                    scope = target.get('scope') or {}
                if pr is None:
                    controls.append((stamp, False, event))
                    continue
                spec, error = monitoring_only.spec_for(slug)
                if error or not spec:
                    continue
                files, count = pr.get('files'), pr.get('changedFiles')
                if (not isinstance(files,list) or type(count) is not int or len(files)!=count or
                        not all(isinstance(f,dict) and isinstance(f.get('path'),str) for f in files)):
                    controls.append((stamp, False, event))
                    continue
                if cancel_all:
                    applies = not monitoring_only.classify(files, count, spec)
                else:
                    applies = any((scope.get('class') != 'sre-bot-fixes' or monitoring_only.path_matches(f['path'],spec))
                                  and (not scope.get('paths') or monitoring_only.matches_any(f['path'],scope['paths']))
                                  and not monitoring_only.matches_any(f['path'],scope.get('exclude',[])) for f in files)
                if applies:
                    controls.append((stamp, False, event))
            for clause in decision_ledger.directive_clauses(text):
                if decision_ledger.standing_clause(clause):
                    continue
                matched = {**event,'matched_clause':clause}
                vetoes = [v for v in decision_ledger.numbered_vetoes({**event,'message':clause},root) if not v.get('elsewhere')]
                if vetoes:
                    if (any(row['target']==number for row in vetoes)
                            and human_record.verify_standing_event(event,root,allow_first=True)):
                        controls.append((stamp,False,matched))
                    continue
                refs = re.findall(r'github\.com/([\w.-]+/[\w.-]+)/pull/\d+|([\w.-]+/[\w.-]+)#\d+|'
                                  r'(?:--repo|-R|\brepository|\brepo|\bin)\s+([\w.-]+/[\w.-]+)(?![\w./*-])',
                                  clause,re.I)
                if any(ref.lower().removesuffix('.git')!=slug.lower() for group in refs for ref in group if ref):
                    continue
                if (not _typed().PR_REF_RE.search(clause) or _typed().names_pr(clause,number)) and _typed().holds(clause,number):
                    if human_record.verify_standing_event(event,root,allow_first=True):
                        controls.append((stamp,False,matched))
                elif event.get('eligible_for_grant') and _typed().explicit_order(clause,number):
                    if human_record.verify_standing_event(event,root):
                        controls.append((stamp,True,matched))
    if controls:
        stamp,positive,event = max(controls,key=lambda row:(row[0],not row[1],str(row[2].get('event_id') or '')))
        return stamp,positive,{**event,'supersedes_veto':positive and any(not row[1] for row in controls)}
    return None




def policy_checkout(where, slug):
    """Find the target's local journal without borrowing a same-number PR from cwd."""
    import decision_ledger
    import monitoring_only as mo
    root = decision_ledger.root_of(where or os.getcwd())
    if mo.origin_slug(root).lower() == slug.lower():
        return root
    spec, error = mo.spec_for(slug)
    if not spec and not error:
        return None
    import obligations
    for ledger in obligations.registered():
        candidate = Path(ledger).parent.parent
        if mo.origin_slug(candidate).lower() == slug.lower():
            return candidate
    raise ValueError("target policy journal unavailable; run this merge from its repository checkout")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
