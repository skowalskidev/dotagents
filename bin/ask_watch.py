#!/usr/bin/env python3
"""Every open ask of Simon's keeps moving: the ask, not a queue row or a worker's exit, is the source of truth.

At each `work_queue.py check --apply` (and so at every orchestrator wake that runs it), for each open Simon-ask
obligation (bin/obligations.py collect: merge orders, typed requests, asks, scheduled checks):
  1. find its owner: a queue row for the ask (merge-N, ob <id>) bound to a live worker, or for a merge order an
     armed auto-merge / merge-queue entry on the open PR;
  2. fingerprint its progress (obligation next/owner/status, queue row state/worker, PR head) and remember when
     the fingerprint last changed;
  3. with no live owner and no movement past its interval (merge order 30 min, other asks 2x their ETA, default
     60 min), repair it: re-open or create its queue row at high priority in the merge lane, launch a claim that
     was handed out but never launched, and print one line the orchestrator acts on:
       ORDER NOT MOVING #2561 (124 min, no live owner) -> relaunched claim 056f1abe
       ASK NOT MOVING: send the weekly data (75 min, no live owner) -> queued "ob work-ask-..." at high priority
The ask closes only when obligations.py closes it on delivered evidence; a queue row marked done or removed while
the ask is still open is re-opened here (2026-12-21: Simon's merge order for #2561 was claimed by the merge lane at
11:15, never launched, then skipped as `running` for two hours; its OVERDUE line was 426th of 428).
"""
# Closest checked: Temporal activity heartbeat timeouts (temporalio/temporal, 25.2k stars) and Celery's visibility
# timeout redelivery (celery/celery, 29.4k stars) both re-dispatch a silent task, but each replaces the whole
# Herdr-backed queue; this extends work_queue.py with the same heartbeat-timeout rule keyed on the ask.
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

ASK_SOURCES = ('decision', 'request', 'ask', 'scheduled')
HUMAN_ONLY = ('simon', 'blocked')       # a named human-only step or a recorded block: Simon's, not a relaunch
ORDER_INTERVAL_S = 30 * 60
DEFAULT_INTERVAL_S = 60 * 60            # 2x the 30-minute default worker ETA
WINDOW_S = 24 * 3600                    # older asks are counted, not relaunched: a day-old backlog is a triage job
LAUNCH_LIMIT = 2                        # workers one unchanged row gets (Kubernetes Job backoffLimit); then it waits for a look
LAUNCH_GRACE_S = 10 * 60                # a handed-out claim gets this long to launch before the watch launches it
MAX_REPAIRS = 3                         # repairs per check, newest asks first; the next check takes the next ones
SHOW_MAX = 8
PR_RE = re.compile(r'(?<!\d)(\d{3,5})(?!\d)')


def state_path():
    import machine_allocator as alloc
    return alloc.parked_path().with_name('ask-watch.json')


def read_state(path=None):
    try:
        return json.loads(Path(path or state_path()).read_text())
    except (OSError, ValueError):
        return {}


def write_state(state, path=None):
    path = Path(path or state_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.replace(tmp, path)


# Words that name no task without the message they answer: 21 Dec 2026, "ok then finish it all to completion" went to
# server workers that could see neither the message nor its session.
NO_SUBJECT = frozenset('''a about again all also am an and any are as at be but can completion continue do does doing done
everything finish first fix for from get go good great had has have he her him his i i'm if im in is it it's its just keep
let me more my need no not now of off ok okay on one or other our out please proceed rest right same she should so start
still sure telling than that that's the their them then these they thing things this those to too until up us want was we
what when will with work yeah yes you your'''.split())


# "by ready i mean that the tests are green" explains a word of his own; it asks for no work of its own.
EXPLAINS = re.compile(r'\W*(?:(?:and|so|ok|also)\W+)?by [^.,;:\n]{1,40}?\bi (?:mean|meant)\b', re.I)


def conversational(item):
    """A chat question, a few-word ask ("tldr", "is it safe?") or a reply that names no task of its own: the
    orchestrator that holds the conversation answers it. Surfaced, never handed to a worker."""
    text = re.sub(r'https?://\S+', '', str(item.get('item') or '')).strip()
    return not item.get('merge_order') and (text.endswith('?') or len(text.split()) <= 4 or names_no_task(item)
                                            or bool(EXPLAINS.match(text)))


def names_no_task(item):
    """True for "ok then finish it all": only the session holding the conversation knows what it means."""
    words = re.findall(r"[^\W_]+(?:'[a-z]+)?", str(item.get('item') or '').lower())
    return not item.get('merge_order') and all(w in NO_SUBJECT for w in words)


def is_ask(item):
    return (item.get('source') in ASK_SOURCES and item.get('status') not in HUMAN_ONLY
            and item.get('kind') != 'simon')


def ask_rows(item, rows):
    """The queue rows carrying this ask: `ob <id>` rows, and for a merge order every merge row naming its PR and the queue's own row of it."""
    pr = str(item.get('pr') or '')
    out = []
    for r in rows:
        label = r.get('label') or ''
        if (label == 'ob %s' % item['id'] or item['id'] in (r.get('ask_id'), r.get('typed'))
                or str(r.get('source_id') or '').endswith('/ob/' + item['id'])):
            out.append(r)
        elif item.get('merge_order') and pr and (label.startswith('merge') and pr in PR_RE.findall(label) or str(r.get('source_id') or '').endswith('/pr/' + pr)):
            out.append(r)
    return out


def pr_facts(prs, number):
    """(state, pr): 'open' with its rollup, 'gone' when a readable inventory lacks it, 'unknown' without one."""
    if not prs:
        return 'unknown', {}
    pr = next((p for p in prs if str(p.get('number')) == str(number)), None)
    return ('open', pr) if pr else ('gone', {})


def merge_terminal(pr, name, labels):
    """True when a terminal named merge-<N> or labelled queue.pr=<N> works PR <N>'s merge (merge-<N>0 never
    matches). The one PR-ownership test for asks here and queue rows in work_queue.terminal_for_row."""
    pr = str(pr or '')
    labels = labels if isinstance(labels, dict) else {}
    return bool(pr) and (str(labels.get('queue.pr') or '') == pr
                         or bool(re.search(r'(?:^|[^0-9])merge[-_ ]?%s(?![0-9])' % pr, str(name or ''))))


def terminal_owner(item, terms):
    """A live agent terminal working this ask though no queue row is bound to it: named merge-<N> / labelled
    queue.pr=<N> for a merge order, or carrying the ask id in its name (2026-12-21: #2561 relaunched by hand as
    merge-2561 while its old claim sat unbound)."""
    pr = str(item.get('pr') or '') if item.get('merge_order') else ''
    for t in terms or ():
        if t.get('state', 'live') in ('finished', 'exited', 'ended', 'dead'):
            continue
        name = str(t.get('name') or '')
        if merge_terminal(pr, name, t.get('labels')):
            return t.get('address') or name
        if item['id'] in name:
            return t.get('address') or name
    return None


def live_owner(rows, pr, alive, item=None, terms=()):
    """A short owner description, or None: a merge GitHub does by itself and nothing stops, a running row bound to a live worker, or a live
    terminal named for the ask."""
    import pr_status
    import work_queue
    if pr_status.github_wait(pr) and not work_queue.pr_work(pr):
        return 'auto-merge armed'
    named = terminal_owner(item, terms) if item else None
    if named:
        return 'worker %s' % named
    for r in rows:
        if r.get('state') == 'running' and r.get('worker') and alive(r['worker']) is not False:
            return 'worker %s' % r['worker']
    return None


def waits_for(rows):
    """What a parked row says it waits for, when no other row of the ask could run: nothing here is stuck."""
    if rows and all(r.get('state') in ('waiting-human', 'waiting-parent') and r.get('on') for r in rows):
        return str(rows[0]['on'])[:120]
    return None


def fingerprint(item, rows, pr):
    import pr_status
    return json.dumps([item.get('status'), item.get('next'), item.get('owner'), item.get('since'),
                       sorted((r.get('label') or '', r.get('state') or '', r.get('worker') or '',
                               bool(r.get('launch_attempted'))) for r in rows),
                       pr.get('headRefOid'), bool(pr_status.github_wait(pr))],
                      default=str)


def interval(item):
    if item.get('merge_order'):
        return ORDER_INTERVAL_S
    eta = item.get('eta_min')
    return 2 * float(eta) * 60 if isinstance(eta, (int, float)) and eta > 0 else DEFAULT_INTERVAL_S


def merge_brief(item):
    from decision_ledger import merge_step
    pr = item['pr']
    return ('Simon\'s merge order for #%s (%s): %s\n%sDo: fetch the branch (fast-forward first), merge origin/main in '
            '(never rebase/force), resolve conflicts keeping main\'s newer code and the PR\'s intent. '
            'No other check of ours comes before the merge: %s. After the deploy verify the run and its Deploy TLDR.\n'
            'Rules: prod read-only except the PR\'s own Deploy TLDR; no paid calls.\n'
            'Report to your lead: merge sha, deploy run, smoke. A finding that changes the plan, a risk, or no '
            'answer in 10 minutes also goes to the Orchestrator (`agent_roles.py send orchestrator`). Never address Simon.'
            % (pr, item['id'], item.get('item', ''), 'It is %s. Prove it before the merge.\n' % item['conditional'] if item.get('conditional') else '', merge_step(pr)))


def ask_brief(item):
    """The one brief for a worker on an obligation. It says where the ask came from: a worker on another machine
    cannot read that session, so it asks its parent instead of tracing the subject."""
    came = [('from', item.get('from')), ('session', item.get('session')), ('owner', item.get('owner')),
            ('PR', item.get('pr') and '#%s' % item['pr']),
            ('at', item.get('since') and time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(item['since'])))]
    return ('Open obligation %s: %s. Next: %s. Source: %s. If these words do not name their subject, or a live worker '
            'already has it, ask your parent before any work. Close it only on delivered evidence (merged sha, sent '
            'permalink, landed sha or a verdict report). Report to your lead; never address Simon.'
            % (item['id'], item.get('item', ''), item.get('next', ''),
               ', '.join('%s %s' % (k, v) for k, v in came if v) or 'not recorded'))


def tried_out(row, item, pr):
    """True while LAUNCH_LIMIT workers have ended on this row and neither its next step nor its PR head has changed."""
    if row.get('state', 'queued') != 'queued' or row.get('attempts', 0) < LAUNCH_LIMIT:
        return False
    step, head = item.get('next'), pr.get('headRefOid')
    tried = row.setdefault('tried_on', [step, head])
    if tried[0] == step and (not head or tried[1] in (None, head)):   # an unread PR is not a new head
        tried[1] = tried[1] or head
        return True
    for key in ('attempts', 'tried_on', 'discovery_hold'):
        row.pop(key, None)
    return False


def repair(item, rows, matched, ts, ctx):
    """Apply the one repair this ask needs; returns (action text, claim to launch, claim to reclaim)."""
    for r in matched:   # a claim handed out but never launched: the 2026-12-21 #2561 shape
        if (r.get('state') == 'running' and not r.get('worker') and r.get('decision_id')
                and ts - r.get('started_at', ts) >= LAUNCH_GRACE_S):
            if r.get('launch_attempted'):
                return 'verified-absence reclaim of claim %s' % r['decision_id'][:8], None, r['decision_id']
            return 'relaunched claim %s' % r['decision_id'][:8], r['decision_id'], None
    fillable = [r for r in matched if r.get('state', 'queued') in ('queued', 'paused')]
    if fillable:
        r = min(fillable, key=lambda f: bool(f.get('discovery_hold')))  # the one the queue offers, before one it holds
        r['priority'] = 'high'
        r['merge_lane'] = True
        held = r.pop('discovery_hold', None)
        return ('promoted queue row "%s" to the merge lane' % r['label']
                + (' (cleared hold: %s)' % held if held else '')), None, None
    if any(r.get('state') == 'running' for r in matched):
        return 'claim inside its %d-min launch grace' % (LAUNCH_GRACE_S // 60), None, None
    # No row, or only done/waiting rows while the ask is open: re-open it (a worker's exit never closes an ask).
    label = 'merge-%s' % item['pr'] if item.get('merge_order') and item.get('pr') else 'ob %s' % item['id']
    old = next((r for r in rows if r.get('label') == label), None)
    if old is not None:
        for k in ('decision_id', 'started_at', 'to', 'launch_attempted', 'worker', 'on'):
            old.pop(k, None)
        old.update(state='queued', priority='high', merge_lane=True, reopened_at=ts, ask_id=item['id'])
        return 're-opened queue row "%s" (ask open without delivered evidence)' % label, None, None
    rows.append({'label': label, 'state': 'queued', 'priority': 'high', 'merge_lane': True, 'machine': None,
                 'worker': None, 'at': ts, 'owner': None, 'where': 'any', 'boundary': ctx.get('boundary'),
                 'cwd': ctx.get('cwd'), 'project_root': ctx.get('cwd'), 'agent': 'claude', 'ask_id': item['id'],
                 'brief': merge_brief(item) if item.get('merge_order') else ask_brief(item)})
    return 'queued "%s" at high priority' % label, None, None


def watch(items, rows, prs, ts, alive, state, apply=False, ctx=None, terms=()):
    """(lines, launches, reclaims, rows, state). The lines lead the check output; launches and reclaims run after
    the queue is written so they never race its write."""
    import obligations
    import work_queue
    ctx = ctx or {}
    # Orders first: every part of his messages has a row, and only SHOW_MAX lines are shown.
    asks = sorted((i for i in items if is_ask(i)), key=lambda i: (not i.get('merge_order'), -(i.get('since') or 0)))
    seen, lines, launches, reclaims, older, repairs = set(), [], [], [], 0, 0
    for item in asks:
        pr = {}
        if item.get('merge_order') and item.get('pr'):
            pr_state, pr = pr_facts(prs, item['pr'])
            if pr_state == 'gone':
                continue    # merged or closed: obligations.py closes the order on its evidence
        matched = ask_rows(item, rows)
        spent = next((r for r in matched if tried_out(r, item, pr)), None)
        fp = fingerprint(item, matched, pr)
        key = item['id']
        seen.add(key)
        prior = state.get(key)
        if not prior or prior.get('fp') != fp:
            moved = min(item.get('since') or ts, ts) if not prior else ts
            state[key] = {'fp': fp, 'moved_at': moved}
        age = ts - state[key]['moved_at']
        if live_owner(matched, pr, alive, item, terms) or age < interval(item):
            continue
        if any(r.get('typed') == item['id'] for r in matched):
            continue    # its lead queued it
        if (item.get('late') or ts - (item.get('since') or ts) > WINDOW_S) and not item.get('merge_order'):
            older += 1
            continue
        if conversational(item):
            action = 'answer it in your next reply, then close it with its evidence'
        elif obligations.only_typed(item):
            action = 'answer it, name its owner and next step, or close it with its proof; no worker is started on it'
        elif item.get('merge_order') and not item.get('pr'):   # 31 Dec 2026: "so merge if ready" of an hour before stood in line as a new worker's merge job
            action = 'its words name no pull request: the chat he wrote them in reads which one he meant and carries it out; no worker is started on it'
        elif spent:
            action = ('%d workers ended without closing it; read the last one (%s), then answer it or give it a new next step'
                      % (spent['attempts'], (spent.get('last_claim') or {}).get('worker') or 'never bound'))
        elif waits_for(matched):
            action = 'waits for: %s. Read whether that still holds; the check starts nothing' % waits_for(matched)
        elif not item.get('merge_order') and work_queue.item_hold(item, terms or None, ts):
            action = work_queue.item_hold(item, terms or None, ts) + '. The check starts nothing'
        elif apply and repairs < MAX_REPAIRS:
            action, launch, reclaim = repair(item, rows, matched, ts, ctx)
            repairs += 1
            launches += [launch] if launch else []
            reclaims += [reclaim] if reclaim else []
            # The repair is movement: the relaunched owner gets a fresh interval before the next line.
            state[key] = {'fp': fingerprint(item, ask_rows(item, rows), pr), 'moved_at': ts}
        else:
            action = ('next check repairs it (%d per check)' % MAX_REPAIRS if apply
                      else 'fix: ' + work_queue.next_command() if item.get('merge_order')
                      else 'answer it, close it with his words, or hand it out: ' + work_queue.next_command())
        if item.get('merge_order') and item.get('pr'):
            lines.append('ORDER NOT MOVING #%s (%d min, no live owner) -> %s' % (item['pr'], age // 60, action))
        else:
            lines.append('ASK NOT MOVING: %s (%d min, no live owner) -> %s' % (
                (item.get('item') or item['id'])[:90].replace('\n', ' '), age // 60, action))
    for key in [k for k in state if k not in seen]:
        state.pop(key)      # the ask closed on its evidence
    shown = lines[:SHOW_MAX]
    if len(lines) > SHOW_MAX:
        shown.append('ASK NOT MOVING: %d more; obligations.py open --root <project> lists them' % (len(lines) - SHOW_MAX))
    if older:
        shown.append('ASK NOT MOVING: %d ask(s) over %d h old without an owner; triage them in obligations.py open'
                     % (older, WINDOW_S // 3600))
    return shown, launches, reclaims, rows, state


def start_detached(argv, log):
    """Fire-and-forget: the launch serializes itself on its claim lock; the next check reads the outcome."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, 'a') as out:
        subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         start_new_session=True)


def run_actions(launches, reclaims, start=start_detached):
    log = state_path().with_name('ask-watch.log')
    queue = str(HERE / 'work_queue.py')
    for claim in launches:
        start([sys.executable, queue, 'launch', '--claim', claim, '--path', 'check --apply'], log)
    for claim in reclaims:
        start([sys.executable, queue, 'reclaim', '--claim', claim, '--confirmed-absent'], log)


def now_ts():
    return time.time()
