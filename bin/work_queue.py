#!/usr/bin/env python3
"""Dispatch queued work from parked.json by value on fresh fleet capacity.

next and report claim one row. A paused worker remains on its source. A queued follow-up can reuse
its reporting owner when placement selects that machine. Fresh launches use worker_launch.py,
then started binds the actual worker address. READY and BLOCKED reports name the human step.

check --apply refills eligible open work, queues follow-ups for stalled PRs and dispatches to
available capacity. Prompt hooks record reports and supply the command for a fresh fleet check.
"""
import fcntl
import hashlib
import io
import signal
import shlex
import statistics
from contextlib import contextmanager, redirect_stdout, suppress
from functools import lru_cache
import argparse
import copy
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import machine_allocator as alloc  # noqa: E402
import ask_watch  # noqa: E402
import overview  # noqa: E402
import pr_status  # noqa: E402
import ci_checks  # noqa: E402
import record_sync  # noqa: E402

IDLE_MIN = 10
DONE_RE = re.compile(r"done, preserved:|\bdone\b|\bfinished\b|\bcomplete[d]?\b", re.I)
READY_RE = re.compile(r"\bREADY\b|ready (?:to|for) (?:queue|merge|land|review|ship|simon|you)", re.I)
BLOCKED_RE = re.compile(r"\bBLOCKED\b|\bblocked\b|needs? (?:a |your |simon'?s )?(?:decision|merge word|login|word)",
                        re.I)


def now_ts():
    fixed = os.environ.get('WORK_QUEUE_NOW')
    return float(fixed) if fixed else time.time()


def workers_path():
    return alloc.registry_path().with_name('queue-workers.json')


def read_workers():
    try:
        return json.loads(workers_path().read_text())
    except (OSError, ValueError):
        return {}


def write(rows=None, workers=None):
    for path, value in ((alloc.parked_path(), rows), (workers_path(), workers)):
        if value is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            alloc._write_rows(path, value)


def machines_by_name():
    return {m['name']: m for m in alloc.read_registry().get('machines', [])}


def machine_of(worker, machines):
    """The machine a worker address runs on: `<machine>/tN` remote, a bare `tN` or name on the local machine."""
    if worker and '/' in worker:
        return worker.split('/', 1)[0]
    return next((n for n, m in machines.items() if m.get('local')), 'local')


def slug(label):
    return re.sub(r'[^a-z0-9]+', '-', (label or 'task').lower()).strip('-')[:40] or 'task'


HERDR_NAME_MAX = 32


def worker_name(label, claim):
    """The Herdr terminal name for a claim: 1-32 of a-z 0-9 - _ . starting with a letter (`hc run` refuses any
    other, so a '#2464 ...' label never launched and its claim sat NOT LAUNCHED, 2026-12-21)."""
    base = slug(label)
    if not base[0].isalpha():
        base = ('pr-' if (label or '').lstrip().startswith('#') else 'w-') + base
    suffix = '-' + claim[:10]
    return base[:HERDR_NAME_MAX - len(suffix)].rstrip('-') + suffix


def action_line(row, machine, worker=None):
    brief = shlex.quote(row.get('brief') or row['label'])
    if row.get('state') == 'paused' and row.get('worker'):
        return 'resume: %s on %s (%s): hc send %s "resume heavy"' % (
            row['label'], machine['name'], row['priority'], shlex.quote(row['worker']))
    if worker and row.get('owner') == worker:
        return 'send: %s (%s) to its owner: hc send %s %s' % (
            row['label'], row['priority'], shlex.quote(worker), brief)
    claim = row.get('decision_id')
    command = ('python3 ~/.agents/bin/work_queue.py launch --claim ' + shlex.quote(claim)
               if claim else 'preview only; run next to claim this row')
    return f'launch: {row["label"]} ({row["priority"]}) on {machine["name"]}: {command}'


@contextmanager
def queue_lock(wait=True, timeout=None):
    path = workers_path().with_suffix('.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as lock:
        began, told = time.monotonic(), False
        while True:     # whoever waits says so, and a typed command gives up: none hangs in silence
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                waited = time.monotonic() - began
                if not wait or timeout is not None and waited >= timeout:
                    raise
                if waited >= LOCK_TELL_S and not told:
                    told = True
                    print('the queue is held by a pass or another command; this waits %s' % (
                        'until it is free' if timeout is None else 'up to %d s' % timeout), file=sys.stderr, flush=True)
                time.sleep(.2)
        yield


def fleet_loads(machines, rows, ts, looks=None):
    """`looks`: a live read of these machines that runs already."""
    data = {'machines': list(machines.values())}
    loads, _ = looks.result() if looks else alloc.live_loads(dict(alloc.read_registry(), **data))
    alloc.apply_reservations(data, loads, ts)
    if any(alloc.quiet_active(m.get('_quiet_order')) for m in data['machines']):
        alloc.log_rows(alloc.capacity_rows(data['machines'],loads,rows))
    charge_queue_claims(machines, rows, loads, ts)
    for name, until in shut_machines().items():
        if until > ts and name in loads:
            loads[name] = None   # it said itself that it has no place; unread counts as no room
    return loads


def charge_queue_claims(machines, rows, loads, ts):
    # Awaiting launch is a queue claim. The launcher owns the durable reservation once started.
    launched = {(r.get('name'), r.get('label')) for r in alloc._reserved(ts)}
    for r in rows:
        if (r.get('state') == 'running' and not r.get('worker') and (r.get('to'), r.get('label')) not in launched and
                ts - r.get('started_at', 0) < alloc.RESERVE_MINUTES * 60):
            name = r.get('to')
            if loads.get(name):
                alloc.charge(loads[name], machines[name]['audit']['hardware'])


def provider_hold(agent):
    import quota_resume
    import subscription_balance
    if subscription_balance.load_subs():
        allowed = subscription_balance.decide()['order']
        return agent not in {subscription_balance.RUNTIME[p] for p in allowed}
    return bool(quota_resume.soft_stop(agent))


def generated_repair(row):
    brief = (row.get('brief') or '').split('\nOriginal assignment:', 1)[0]
    if not (row.get('refilled') or row.get('source_id')):
        return None
    return re.match(r'(?:Continue|Repair) PR (?:https://github\.com/([\w.-]+/[\w.-]+)/pull/|#)(\d+)\b',brief,re.I)


def obsolete_refresh(row):
    match = generated_repair(row)
    if not match:
        return False
    brief = row['brief'].split('\nOriginal assignment:',1)[0]
    return ('merge conflicts (DIRTY): merge origin/main, resolve, rerun its gates' in brief or
            bool(re.search(r'failing check [^.\n:]*\bSelect work\b[^.\n:]*: fix it and push',brief,re.I)))


def with_source_brief(brief, source):
    """Carry source requirements through repeated discovery, omitting obsolete generated repair envelopes."""
    for part in (source or '').split('\nOriginal assignment:'):
        part = part.strip()
        part = re.sub(
            r'^(?:Continue PR (?:https://github\.com/[\w.-]+/[\w.-]+/pull/|#)\d+ \([^\n]*?\) in its isolated checkout\. '
            r'|Repair PR (?:https://github\.com/[\w.-]+/[\w.-]+/pull/|#)\d+ in its isolated checkout: )'
            r'(?:merge conflicts \(DIRTY\): merge origin/main, resolve, rerun its gates'
            r'|failing check [^.:\n]*\bSelect work\b[^.:\n]*: fix it and push)\.'
            r'(?: Return the repaired head for review\. Leave merge and close pending\.)?', '', part).strip()
        if part:
            brief += '\nOriginal assignment: ' + part
    return brief


def clean_generated_source(row):
    """Upgrade recalled source instructions on older queue rows, retaining their primary assignment."""
    if generated_repair(row):
        primary, marker, source = row['brief'].partition('\nOriginal assignment:')
        if marker:
            row['brief'] = with_source_brief(primary, source)


def cached_repair_hold(row):
    """Keep direct dispatch local; discovery replaces stale generated instructions with the current assignment."""
    match = generated_repair(row)
    primary = (row.get('brief') or '').split('\nOriginal assignment:', 1)[0]
    if not match or not re.search(r'\bfailing checks?\b', primary, re.I):
        return False
    root = folder_here(row)
    if not root:
        return False
    import monitoring_only
    repo = monitoring_only.origin_slug(root)
    if not repo:
        return bool(match[1]) or 'select work' in primary.casefold()
    if match[1] and match[1].casefold() != repo.casefold():
        return True
    cache = read_pr_cache(root, repo)
    if not cache:
        return False
    if not cache.get('ok') or not 0 <= time.time()-cache.get('at',0) < PR_CACHE_TTL_S:
        return True
    pr = next((p for p in cache['prs'] if str(p['number'])==match[2]),None)
    why = pr_repair(pr) if pr else None
    return not why or why not in primary


def log_held(held):
    """One journal row per pass for the rows a named reason holds: a row each made 0.6 MB of log per check."""
    if held:
        alloc.log_rows([dict(t='queue-held', at=alloc.now(), rows=len(held), reasons=dict(Counter(held)))])


def refusal_changed(label, why):
    """True when a row finds no machine for another reason than at its last recorded try. Every pass tried every row and
    wrote each one again: 6,381 lines a day that said nothing new (24 Dec 2026). Numbers alone are no other reason."""
    path = workers_path().with_name('queue-refusals.json')
    said = {name: re.sub(r'\d+(?:\.\d+)?', '#', str(reason)) for name, reason in why.items()}
    try:
        last = json.loads(path.read_text())
    except (OSError, ValueError):
        last = None
    last = last if isinstance(last, dict) else {}
    if last.get(label) == said:
        return False
    last.pop(label, None)
    try:
        alloc._write_rows(path, dict(list(last.items())[-REFUSALS_KEPT:], **{label: said}))
    except OSError:
        pass   # it is written again next time; the queue goes on
    return True


REFUSALS_KEPT = 400


# --- One order by value --------------------------------------------------------------------------------------------
# Start the most valuable work first; start other work when you can say why. The score is WSJF, value and urgency over the work
# left (https://framework.scaledagile.com/wsjf/). How many pull requests are in work is counted, never limited: the machine and
# the plan say how many fit.
READING_S = 10 * 60     # a reading of the workers or the pull requests counts for this long
ORDER_H = 24            # the lead's written order ends by itself
SEATS = ('orchestrator', 'sub-orchestrator', 'reviewer')
def leads_in(terms):
    """The addresses of the live leads among the terminals."""
    return {t.get('address') for t in terms if (t.get('labels') or {}).get('role') in SEATS}


def follows_up(row, leads):
    """The live worker a row waits for as its follow-up, or ''. A lead as owner, or the word "orchestrator", only says whose area the row is,
    so the row starts like any other (31 Dec 2026: a lead's own job was left out of every pass, without a word)."""
    import agent_roles
    owner = str(row.get('owner') or '')
    return '' if owner == 'orchestrator' or (agent_roles.terminal_of(owner) or owner) in leads else owner


def left_out(rows, eligible, local, boundary, leads):
    """{why: labels} of the queued rows a pass neither offers nor holds, and the reason on each row for whoever reads the queue."""
    offered, out = {id(r) for r in eligible}, {}
    for r in rows:
        if r.get('state', 'queued') != 'queued' or r.get('discovery_hold') or id(r) in offered:
            r.pop('left_out', None)
            continue
        why = ('another project, which this pass does not serve' if not local(r) else
                         'another login: ' + str(r.get('boundary')) if r.get('boundary') not in (None, boundary) else
                         'its owner %s goes on with it' % follows_up(r, leads) if follows_up(r, leads) else
                         'a follow-up for its worker' if r.get('stalled_followup') else 'its source offers nothing to start')
        out.setdefault(why, []).append(r['label'])
        if r.get('left_out') != why:   # an unchanged row is not written to the database again
            r['left_out'] = why
    return out


def left_out_line(rows):
    """One line for the queued rows the last pass left out without a hold, counted by reason."""
    why = {}
    for r in rows:
        if r.get('left_out') and r.get('state', 'queued') == 'queued' and not r.get('discovery_hold'):
            why.setdefault(r['left_out'], []).append(r['label'])
    return why and 'LEFT OUT: ' + '; '.join('%d: %s (%s)' % (len(labels), reason, ', '.join(l[:50] for l in labels[:3]) + ', ...' * (len(labels) > 3))
                                            for reason, labels in sorted(why.items(), key=lambda kv: -len(kv[1])))


BREAKS = ('production-break', 'money-fault')   # they go before everything
STEP_NAMES = ('payment', 'sign-up', 'first result', 'upgrade', 'messages or settings')   # pr_status.EFFECT_STEPS in words


def known_prs():
    """{repository: {'at': time of its last good read, 'prs': {number: pull request}}} from what open_prs kept."""
    fixture = os.environ.get('WORK_QUEUE_PRS')
    if fixture is not None:
        return {'': dict(at=now_ts(), prs={str(p['number']): p for p in (json.loads(fixture) if fixture.strip() else [])})}
    out = {}
    for path in workers_path().parent.glob('queue-prs-*.json'):
        try:
            kept = json.loads(path.read_text())
            at = kept.get('read_at') or (kept['at'] if kept.get('ok') else 0)
            repo, prs = str(kept.get('repo') or '').lower(), {str(p['number']): p for p in kept['prs']}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        if repo and at >= out.get(repo, {'at': 0})['at']:
            out[repo] = dict(at=at, prs=prs, folder=kept.get('folder'), order_states=kept.get('order_states') or {},
                             order_prs=kept.get('order_prs') or {})
    return out


def repo_at(path, known):
    """The repository a checkout path belongs to, matched by its folder's name: a git call for each row would eat the seconds a
    selection has. owner/name when one list fits, else the folder's name."""
    name = repo_name(path).lower()
    fits = [repo for repo, got in known.items() if name and name in (got.get('folder'), repo.rsplit('/', 1)[-1])]
    return fits[0] if len(fits) == 1 else name


def prs_of(path, known):
    """What is known about the pull requests of the repository this path belongs to, or None."""
    return known.get('') or known.get(repo_at(path, known))


def fresh(reading, ts):
    return bool(reading) and ts - reading['at'] <= READING_S


BRIEF_BASE = re.compile(r'\b(?:base[ds]?(?: on)?|on top of|stacked on|after|needs|blocked by|behind)\s+(?:PR\s*)?#\d+', re.I)


def job_pr(job, known):
    """The open pull request a job is about, '' when it is about none. A list that was never read takes the job's word. One that its brief only waits
    for or builds on is not its own: a new job took the value and the place of the pull request it was based on (31 Dec 2026)."""
    label, brief = job.get('label') or '', job.get('brief') or ''
    named = [n for n in [row_pr(job), *named_prs(label), *named_prs(job.get('name'))] if n]
    got = prs_of(job.get('cwd') or job.get('project_root'), known)
    if not got:
        return named[0] if named else ''
    numbers = got['prs']
    held = [n for n in named if n in numbers] or worker_prs(label, {}, BRIEF_BASE.sub(' ', BRIEF_WAITS.sub(' ', brief)), None, numbers, {})
    if held:
        return held[0]
    branches = checkouts(brief, job.get('cwd'))
    return next((n for n, p in numbers.items() if branches and str(p.get('headRefName') or '').lower() in branches), '')


def order_path():
    return workers_path().with_name('queue-order.json')


def lead_order(ts=None):
    """The order the lead agent wrote down, {} without one or once it has ended."""
    try:
        kept = json.loads(order_path().read_text())
        if (now_ts() if ts is None else ts) >= float(kept['until']):
            return {}
        return dict(kept, repo=str(kept['repo']), prs=[str(n) for n in kept['prs']])
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def values_path():
    return workers_path().with_name('item-values.json')


def written_values():
    """{repository: {'steps': {step name: {'n', 'why'}}, 'items': {number or label: {'n', 'why'}}}}: the estimates a lead wrote down."""
    try:
        kept = json.loads(values_path().read_text())
        return kept if isinstance(kept, dict) else {}
    except (OSError, ValueError):
        return {}


def sales_effect(job, pr, number, repo, values):
    """(kind, number, words) of one open item. measured: its own Effect line, with proof. estimate: a lead wrote it with a source.
    step: it touches a step people buy through; the number is who passes that step in a week, never a lift. none: no sales effect.
    With the same spend and price, buyers a week move LTV:CAC and revenue per user alike, so one number ranks for both."""
    if pr.get('effect'):
        n = pr['effect']
        return 'measured', n, '%s%g buyers a week' % ('loses ' if n < 0 else 'expects +', abs(n))
    mine = values.get(repo) or {}
    said = (mine.get('items') or {}).get(number) or (mine.get('items') or {}).get(job.get('label') or '')
    if said:
        n = said['n']
        return ('estimate', n, 'estimate: %s%g buyers a week' % ('loses ' if n < 0 else 'expects +', abs(n))) if n else ('none', 0, 'no sales effect')
    ours = CONFIG_WORK.search('%s %s' % (job.get('label') or '', job.get('cwd') or '')) or repo_name(job.get('cwd') or '') in ('.agents', 'dotagents')
    place = len(STEP_NAMES) if ours else pr_status.effect_rank({'title': pr.get('title') or job.get('label') or ''})[1]
    if place == len(STEP_NAMES):
        return 'none', 0, 'no sales effect'
    step = STEP_NAMES[place]
    seen = (mine.get('steps') or {}).get(step)
    return 'step', seen['n'] if seen else 0, 'estimate: %s step%s' % (step, ', %g people pass it a week' % seen['n'] if seen else ', no number')


def cmd_value(args):
    """Write one estimate down, or show every open item with its number."""
    import monitoring_only
    root = args.root or os.getcwd()
    if not args.what:
        known, ts, values = known_prs(), now_ts(), written_values()
        jobs = [r for r in alloc.read_parked() if r.get('state', 'queued') in alloc.FILLABLE]
        named = {job_pr(r, known) for r in jobs}
        jobs += [dict(label='#%s %s' % (n, p.get('title') or ''), pr=n, cwd=got.get('folder') or repo, at=ts)
                 for repo, got in known.items() for n, p in got['prs'].items() if n not in named]
        kinds = []
        for job, _, why in by_value(jobs, ts, known):
            number = job_pr(job, known)
            repo = repo_at(job.get('cwd') or job.get('project_root'), known)
            pr = (prs_of(job.get('cwd') or job.get('project_root'), known) or {'prs': {}})['prs'].get(number) or {}
            kinds.append(sales_effect(job, pr, number, repo, values)[0])
            print('%s: %s' % ((job.get('label') or '')[:60], why))
        print('%d open: %d measured, %d estimated, %d on a sales step without a number, %d no sales effect' % (
            len(kinds), *(kinds.count(k) for k in ('measured', 'estimate', 'step', 'none'))))
        return 0
    if os.environ.get('AGENT_DELEGATED_WORKER') == '1':
        import agent_roles
        if ((agent_roles.area_seats() or {}).get('me') or {}).get('role') not in ('orchestrator', agent_roles.SUB):
            print('only a lead writes a value; ask your parent')
            return 2
    repo = monitoring_only.origin_slug(root).lower()
    try:
        n = 0.0 if args.number == 'none' else float(args.number)
    except (TypeError, ValueError):
        n = None
    if n is None or n != n or abs(n) == float('inf') or not (args.why or '').strip() or not repo or (args.step and (args.what not in STEP_NAMES or n <= 0)):
        print('value needs an item and its buyers a week (+6, -4 or none), or --step with one of %s and who passes it a week; '
              'and --why "<where the number comes from>"' % ', '.join(STEP_NAMES))
        return 2
    values = written_values()
    group = values.setdefault(repo, {}).setdefault('steps' if args.step else 'items', {})
    group[args.what.lstrip('#') if not args.step else args.what] = dict(n=n, why=' '.join(args.why.split())[:300], at=now_ts(),
                                                                       by=os.environ.get('HC_TERMINAL_ID') or 'a session')
    atomic_file.write_text(values_path(), json.dumps(values, indent=1))
    log_line('value %s %s: %s' % (args.what, args.number, args.why))
    print('%s: %s' % (args.what, args.number))
    return 0


def order_line(order):
    got = (known_prs().get(order.get('repo')) or {}) if order else {}
    def named(number):
        state = (got.get('order_states') or {}).get(number, 'unread')
        note = (f' (omitted: {state})' if state in ('merged', 'closed') else ' (retained: unread)' if state == 'unread' else '')
        return '#' + number + (note if number not in (got.get('prs') or {}) else '')
    return "the lead's order until %s: %s (%s, by %s)" % (
        time.strftime('%d %b %H:%M %z', time.localtime(order['until'])), ' '.join(named(n) for n in order['prs']),
        order['reason'], order['by']) if order else ''


def first_items(ts=None, known=None):
    """The up to three open pull requests that go before all other work, best first: [{pr, branch, head, why}], with ordered when his
    merge word for it is logged. A production break or money fault, then his one list (bin/priorities.py). While no list can be read: the lead's
    written order, then the largest known effect on buyers. One without a number is never first by itself."""
    ts = now_ts() if ts is None else ts
    known, order, found = known_prs() if known is None else known, lead_order(ts), []
    said, roots, parked = {}, {}, alloc.read_parked()
    def add(number, pr, why, root):
        if number and len(found) < 3 and all(x['pr'] != number for x in found):
            if root and root not in said:
                said[root] = alloc.merge_order_prs(root)
            found.append(dict(pr=number, branch=str(pr.get('headRefName') or ''), head=str(pr.get('headRefOid') or ''), why=why,
                              **({'ordered': True} if number in said.get(root, ()) else {})))
    for root in [order.get('root'), *(r.get('project_root') for r in parked)]:
        if root:
            roots.setdefault(repo_at(root, known), root)
    places = listed_places()
    for row in parked:
        if row.get('past_queue') in BREAKS:
            number = job_pr(row, known)
            pr = (prs_of(row.get('cwd') or row.get('project_root'), known) or {'prs': {}})['prs'].get(number)
            if pr:
                add(number, pr, str(row['past_queue']), row.get('project_root'))
    if places:   # his one list has the order; what is written below stands in for it only while no list can be read
        for n, repo, number in sorted((n, repo, ref[1:]) for repo, got in places.items() for ref, n in got.items() if ref[:1] == '#'):
            pr = (known.get(repo) or {'prs': {}})['prs'].get(number)
            if pr:
                add(number, pr, 'number %d of all open work' % n, roots.get(repo))
        return found
    got = known.get('') or known.get(order.get('repo')) or {'at': 0, 'prs': {}}
    for number in order.get('prs', ()):
        pr = got['prs'].get(number)
        if pr is None and fresh(got, ts):
            if (got.get('order_states') or {}).get(number) in ('merged', 'closed'):
                continue
            pr = (got.get('order_prs') or {}).get(number)
        add(number, pr or {}, 'the written order', order.get('root'))
    values, ranked = written_values(), []
    for repo, r in known.items():
        for number, p in r['prs'].items():
            kind, n, words = sales_effect({}, p, number, repo, values)
            if kind in ('measured', 'estimate'):
                ranked.append((n >= 0, -abs(n), number, p, words, roots.get(repo)))
    for _, _, number, pr, words, root in sorted(ranked, key=lambda x: x[:3]):
        add(number, pr, words, root)
    return found


def tell_machines():
    """The new order reaches every machine now, not at the next turn. Only for this machine's own registry, never a test's."""
    if alloc.registry_path() == Path.home() / '.config/agents/machines.json' and not os.environ.get('AGENT_ALLOCATOR_PROBE_FIXTURE'):
        subprocess.Popen([sys.executable, str(Path(__file__).with_name('machine_allocator.py')), 'hold-sync'], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def held_first_line(hold, ts):
    """The first items a machine's hold file names, '' without any: what a machine knows of an order written elsewhere."""
    items = (hold or {}).get('first') or ()
    if not items or (hold.get('first_until') or 0) <= ts:
        return ''
    return 'no order written here; the hold file%s puts first until %s: %s' % (
        ' sent from %s' % hold['first_from'] if hold.get('first_from') else '',
        time.strftime('%d %b %H:%M %z', time.localtime(hold['first_until'])),
        ', '.join('#%s (%s)' % (x['pr'], x.get('why') or 'the written order') for x in items))


def cmd_order(args):
    import monitoring_only
    if not args.prs and not args.clear:
        print(order_line(lead_order()) or held_first_line(alloc.read_hold(), now_ts())
              or 'no written order; the computed value decides')
        return 0
    if os.environ.get('AGENT_DELEGATED_WORKER') == '1':
        import agent_roles
        if ((agent_roles.area_seats() or {}).get('me') or {}).get('role') not in ('orchestrator', agent_roles.SUB):
            print('only the lead agent writes the order; ask your parent')
            return 2
    if args.clear:
        order_path().unlink(missing_ok=True)
        log_line('queue order cleared by ' + (os.environ.get('HC_TERMINAL_ID') or 'a session'))
        tell_machines()
        print('order cleared; the computed value decides')
        return 0
    root = args.root or os.getcwd()
    prs, repo = [n.lstrip('#') for n in args.prs], monitoring_only.origin_slug(root).lower()
    if not all(n.isdigit() for n in prs) or not (args.reason or '').strip() or not repo:
        print('order needs pull request numbers, --reason "<why>" and a checkout of their repository (--root)')
        return 2
    atomic_file.write_text(order_path(), json.dumps(dict(
        prs=list(dict.fromkeys(prs)), repo=repo, root=str(Path(root).resolve()), folder=repo_name(Path(root).resolve()).lower(),
        reason=' '.join(args.reason.split())[:200], at=now_ts(), until=now_ts() + ORDER_H * 3600, by=os.environ.get('HC_TERMINAL_ID') or 'a session')))
    log_line(order_line(lead_order()))
    tell_machines()
    print(order_line(lead_order()) + '. Everything else keeps its place and runs where a slot is free: an order empties no machine.')
    return 0


def nearly_merged(pr):
    """In the merge queue, armed to merge, or green with at most one check still open."""
    if pr_status.github_wait(pr):
        return True
    checks = pr_status.latest_checks(pr.get('statusCheckRollup') or [], pr.get('headRefOid'))
    waiting = [c for c in checks if c.get('status', 'COMPLETED') != 'COMPLETED' or c.get('state') in ('PENDING', 'EXPECTED')]
    return bool(checks) and not pr.get('isDraft') and not pr_status.failed_checks(pr) and len(waiting) <= 1


LIST_FRESH_S = 300  # a write from this machine is seen at once (bin/priorities.py call), one from another machine after this long


def listed_places():
    """{repository: {'#12' or a row's label: n}}: the one order of all open work (bin/priorities.py), {} while there is none."""
    import config_db
    import priorities
    if config_db.of_a_test():
        return {}
    try:
        return priorities.ranks(Path(__file__).resolve().parent.parent, LIST_FRESH_S)
    except Exception:  # noqa: BLE001 - without the list the queue still has its own order
        return {}


def place_of(job, number, repo, places):
    """Where the list puts this row, None when it does not know it. A row about a pull request has that one's place, unless it stands there itself."""
    own = [got[label] for name, got in places.items() for label in (job.get('label'), f"ob {job.get('typed')}") if label in got and (name == repo or repo not in places)]
    return min(own) if own else (places.get(repo) or {}).get('#' + number) if number else None


def value_of(job, known, order, ts, aged=True, values=None, places=None):
    """(sort key, why in a few words). Key: a production break or money fault; the lead's written order, then his other words (a
    merge word, a test he waits for, a date); a known effect on buyers; a sales step without one; no sales effect. Within each:
    (effect on buyers + time pressure + risk + waiting) / work left, then age. aged False leaves the waiting out."""
    import agent_roles
    number = job_pr(job, known)
    got = prs_of(job.get('cwd') or job.get('project_root'), known) or {'prs': {}}
    pr = got['prs'].get(number) or {}
    values = written_values() if values is None else values
    kind, n, words = sales_effect(job, pr, number, repo_at(job.get('cwd') or job.get('project_root'), known), values)
    why, losing = [words], kind in ('measured', 'estimate') and n < 0
    if kind in ('measured', 'estimate'):
        points = 4 + min(16, abs(n) / 2)
    else:
        place = pr_status.effect_rank({'title': pr.get('title') or job.get('label') or ''})[1] if kind == 'step' else len(STEP_NAMES)
        points = (len(STEP_NAMES) + 1 - place) / 2 + min(3, n / 1000)
    level, text = job.get('priority'), '%s. %s' % (job.get('label') or '', (job.get('brief') or '')[:400])
    waited = max(0, ts - (job.get('at') or 0)) / 3600
    for more, holds, words in ((5, losing, ''), (8, job.get('merge_lane'), 'his merge word'),
                               (8, agent_roles.walk_setup(text), 'a test he waits for'),
                               (8, job.get('past_queue') in ('his-word', 'deadline'), str(job.get('past_queue'))),
                               (5, level == 'high' and not job.get('merge_lane'), 'high priority')):
        if holds:
            points += more
            why += [words] if words else []
    if level == 'low':
        points, why = 0, why + ['low priority']
    rests = job.get('rested') and not job.get('discovery_hold')   # unfinished, and only room was missing (session_park.py rest)
    begun = pr or job.get('lost') or rests or job.get('state') == 'paused' and job.get('worker')
    left = 1 if pr and nearly_merged(pr) else 2 if pr and not pr.get('isDraft') else 3 if begun else 4   # started work before new
    why.append('nearly merged' if left == 1 else 'open' if left == 2 else 'draft' if pr else 'no open PR')
    if waited >= 24 and job.get('at'):
        why.append('waits %d days' % (waited / 24))
    score = round((points + (min(10, waited / 12) if aged else 0)) / left, 2)
    his = job.get('merge_lane') or job.get('past_queue') in ('his-word', 'deadline') or agent_roles.walk_setup(text)
    lane, spot = (4 if level == 'low' else 1 if his else 2 if kind in ('measured', 'estimate') else 3 if kind == 'step' else 4), 99 if his else 0
    place = place_of(job, number, repo_at(job.get('cwd') or job.get('project_root'), known), listed_places() if places is None else places)
    if level == 'live':
        lane, why = 0, [str(job.get('past_queue') or 'live')] + why
    elif rests:
        lane, spot, why = 1, 0, ['unfinished work that rested for lack of room'] + why
    elif place:
        lane, spot, why = 1, place, ['number %d of all open work' % place] + why
    elif number in order.get('prs', ()) and repo_at(
            job.get('cwd') or job.get('project_root'), {order['repo']: order}) == order['repo']:
        lane, spot = 1, order['prs'].index(number)
        why = ["place %d in the lead's order" % (spot + 1)] + why
    return (lane, spot, -score, job.get('at') or 0), ', '.join(why)


def by_value(rows, ts, known=None):
    """[(row, key, why)], what goes first on top: the one order every start, reminder and status line uses."""
    known, order, values, places = known_prs() if known is None else known, lead_order(ts), written_values(), listed_places()
    return sorted(((r, *value_of(r, known, order, ts, values=values, places=places)) for r in rows), key=lambda item: item[1])


def at_work(term):
    """A turn runs, or a background job it started; an idle or blocked worker waits, for him, for CI or for a message."""
    return term.get('status') not in ('done', 'idle', 'blocked') or any(
        r.get('state') == 'working' for r in term.get('records') or () if isinstance(r, dict))


def refresh_prs(job, root, ts, timeout):
    """What is known about the pull requests, read again when a job that may be about one has no fresh list."""
    known = known_prs()
    name = '%s %s' % (job.get('label') or '', job.get('name') or '')
    if fresh(prs_of(root, known), ts) or not (PR_IN_NAME.search(name) or NAMES_PR.search(job.get('brief') or '')
                                              or checkouts(job.get('brief'), job.get('cwd'))):
        return known
    open_prs(root, timeout=timeout)
    return known_prs()


# --- What each worker works on now
# 25 Dec 2026: a worker gets its next task under its old name. The names said 3 pull requests in work, two of them wrong; the
# folders said six. So the folder a chat's last commands ran in decides, and the name only where no folder can be read.
FOLDERS_S = 5 * 60      # the machines are asked again after this long
FOLDER_SPAN_S = 45 * 60 # the last part of a chat's work that says which folder is its own
ACTIVE_S = 15 * 60      # a worker between two turns is still at work
OWNED_S = 3 * 3600      # an idle worker keeps the pull request it worked on last this long against a second worker
TOLD_S = 24 * 3600      # a pull request a lead sent a live worker a message about is that worker's this long
TOLD_TAIL = 150_000_000 # bytes of a lead's chat that hold such a day
RUNS_IN = re.compile(r"""(?:\bcd|\bgit\s+-C)\s+["']?(~?/[^\s"';&|)]+)""")
MAIN_BRANCH = re.compile(r'(?:main|master|dev|develop)$')


def checkout_at(path, seen):
    """(folder, repository's name, branch or '', head or '') of the checkout a path lies in, or None. Files only, no git. The
    name is the origin's: a clone of its own may have any folder name."""
    path = Path(os.path.expanduser(path))
    for folder in (path, *path.parents):
        if folder in seen:
            return seen[folder]
        try:
            mark = folder / '.git'
            if mark.is_file():
                home = Path(folder, mark.read_text().split('gitdir:', 1)[1].strip())
                common = home.parent.parent
            elif mark.is_dir():
                home = common = mark
            else:
                continue
            origin = re.search(r'\[remote "origin"\][^\[]*?\burl\s*=\s*(\S+)', (common / 'config').read_text())
            repo = re.sub(r'\.git$', '', re.split(r'[/:]', origin[1].rstrip('/'))[-1]) if origin else common.parent.name
            head = (home / 'HEAD').read_text().strip()
        except (OSError, IndexError):
            return None
        branch = head[16:] if head.startswith('ref: refs/heads/') else ''
        seen[folder] = (str(folder), repo, branch, '' if branch else head)
        return seen[folder]
    return None


def pushed_in(folder):
    """The pushed branches a checkout's history holds and the default branch does not, newest first: a worker that goes on with a pull request
    under a branch name of its own is on that pull request. 31 Dec 2026, #3368: the queue saw nobody on it."""
    git = ['git', '-C', folder, 'for-each-ref', '--sort=-committerdate', '--merged', 'HEAD', '--no-merged', 'origin/HEAD', '--format=%(refname:lstrip=3)', 'refs/remotes/origin']
    with suppress(OSError, subprocess.SubprocessError):
        return subprocess.run(git, capture_output=True, text=True, timeout=10, check=True).stdout.split()
    return []


def told_in(path, now):
    """{terminal: {pull request: messages}} a lead's chat sent within the last day. 25 Dec 2026: a worker holds several pull
    requests at once, and its folder names one; of ten held ones the folders and reports knew seven, the leads' messages all."""
    from datetime import datetime
    import agent_sends
    out = {}
    with suppress(OSError), open(path, 'rb') as text:
        text.seek(max(0, path.stat().st_size - TOLD_TAIL))
        for raw in text:
            if b'hc send' not in raw or b'"tool_use"' not in raw:
                continue
            with suppress(ValueError, KeyError, TypeError, AttributeError):   # one torn entry hides no other
                entry = json.loads(raw)
                if now - datetime.fromisoformat(entry['timestamp'].replace('Z', '+00:00')).timestamp() > TOLD_S:
                    continue
                for block in entry['message']['content']:
                    command = str((block.get('input') or {}).get('command') or '') if block.get('type') == 'tool_use' else ''
                    if 'hc send' not in command:
                        continue
                    sent, others = agent_sends.sends_in(command, entry.get('cwd') or '')
                    for to, said in sent:
                        said = ' '.join([said, *others]) if len(sent) == 1 else said   # a heredoc's text is told apart from its send
                        for number in set(re.findall(r'#(\d{3,5})\b', said)):
                            got = out.setdefault(to, {})
                            got[number] = got.get(number, 0) + 1
    return out


def seats_here():
    """{terminal: its role} of this machine's leads and reviewers, from their labels: a role given after the chat began stands
    nowhere else. An unread one is {}: then the chat's own record says it."""
    import agent_roles
    out = {}
    with suppress(OSError, ValueError, KeyError, SystemExit, subprocess.SubprocessError):
        for seat in SEATS:
            out.update({t['address']: seat for t in agent_roles._terminals('role=' + seat) if '/' not in t['address']})
    return out


def working_on(home=None, seats=None):
    """{terminal: where its live chat works} on this machine: the checkout most of its last commands ran in, a main checkout
    left out, and when it last ran one."""
    import rules_reread
    from datetime import datetime
    seats = seats_here() if home is None else dict(seats or {})
    home, out, seen, told = Path(home or Path.home()), {}, {}, {}
    for kept in rules_reread.state().glob('*.json'):
        chat = rules_reread.load(kept)
        if not chat or not chat.get('terminal') or not chat.get('pid') or not rules_reread.alive(chat['pid']):
            continue
        role = seats.get(chat['terminal']) or chat.get('role')
        for path in home.glob('.claude*/projects/*/%s.jsonl' % chat['session']):
            if role in SEATS:
                told[chat['terminal']] = told_in(path, now_ts())
            calls = []
            with suppress(OSError), open(path, 'rb') as text:
                text.seek(max(0, path.stat().st_size - SESSION_TAIL))
                text.readline()   # the rest of a cut line, or the chat's first entry, which is no command
                for raw in text:
                    if b'"tool_use"' not in raw:
                        continue
                    with suppress(ValueError, KeyError, TypeError, AttributeError):
                        entry = json.loads(raw)
                        at = datetime.fromisoformat(entry['timestamp'].replace('Z', '+00:00')).timestamp()
                        for block in entry['message']['content']:
                            if block.get('type') == 'tool_use':
                                given = block.get('input') or {}
                                calls.append((at, [str(entry.get('cwd') or ''), str(given.get('file_path') or ''),
                                                   *RUNS_IN.findall(str(given.get('command') or ''))]))
            if not calls:
                continue
            last, places = calls[-1][0], Counter()
            for at, paths in calls:
                if last - at <= FOLDER_SPAN_S:
                    places.update({place for place in (checkout_at(p, seen) for p in paths if p)
                                   if place and not MAIN_BRANCH.match(place[2])})
            row = dict(at=last, role=role)
            if places:
                row.update(zip(('folder', 'repo', 'branch', 'head'), places.most_common(1)[0][0]))
                row['builds_on'] = pushed_in(row['folder'])
            if last >= out.get(chat['terminal'], row)['at']:
                out[chat['terminal']] = row
    for lead in told.keys() & out.keys():
        out[lead]['told'] = told[lead]
    return out


def cmd_working_on(args):
    print(json.dumps(working_on()))
    return 0


def folders_path():
    return workers_path().with_name('worker-folders.json')


def folders(ts):
    """{address: where it works} from the machines' last answers. An answer older than READING_S counts for nothing."""
    try:
        kept = json.loads(folders_path().read_text())
        return {address: row for got in kept.values() if ts - got['at'] <= READING_S for address, row in got['rows'].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def holders(ts, known, root):
    """{pull request: address} of each live worker that holds one of this repository's: the folder it works in says so, else the
    lead that sent it the most messages about it. It stays the holder however long both are silent: until the pull request is
    merged or closed, another worker gets it, or its machine answers without it. Only the queue's own picks ask this; a start by
    name is somebody's word."""
    places, out, told, on_branch = folders(ts), {}, {}, {}
    for address, place in places.items():
        if place.get('role') in SEATS:
            machine = address.rpartition('/')[0]
            for to, numbers in (place.get('told') or {}).items():
                to = to if '/' in to or not machine else machine + '/' + to
                if to in places and places[to].get('role') not in SEATS:
                    for number, n in numbers.items():
                        told.setdefault(number, Counter())[to] += n
        elif ts - place.get('at', 0) <= OWNED_S and repo_at(place.get('repo') or '', known) == repo_at(root, known):
            kind, what = folder_work(place, known) or (None, None)
            if kind == 'pr':
                out.setdefault(what, address)
                if place.get('branch') and place['branch'] == ((prs_of(place['repo'], known) or {'prs': {}})['prs'].get(what) or {}).get('headRefName'):
                    on_branch.setdefault(what, address)
    now = {**{number: sent.most_common(1)[0][0] for number, sent in told.items()}, **out}
    path, repo, own = folders_path().with_name('pr-holders.json'), repo_at(root, known), prs_of(root, known)
    try:
        kept = json.loads(path.read_text())
        kept = kept if isinstance(kept, dict) else {}
        answered = {name for name, got in json.loads(folders_path().read_text()).items() if ts - got['at'] <= READING_S}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        kept, answered = {}, set()
    machines = machines_by_name()
    ended = lambda address: address not in places and machine_of(address, machines) in answered
    was = kept.get(repo) or {}
    held = {number: address for number, address in {**was, **now}.items()
            if not ended(address) and (number in own['prs'] or not fresh(own, ts))} if own else {**was, **now}
    # Who sat in the folder of its branch, and which of them ended. One a lead only told about it did not open it.
    open_ = lambda number: not own or number in own['prs'] or not fresh(own, ts)
    had, gone = kept.get(repo + BRANCH_SEEN) or {}, kept.get(repo + ENDED) or {}
    seen = {n: a for n, a in {**had, **on_branch}.items() if open_(n)}
    left = {n: a for n, a in {**gone, **{n: a for n, a in seen.items() if ended(a)}}.items() if n not in held and open_(n)}
    if (held, seen, left) != (was, had, gone):
        with suppress(OSError):
            atomic_file.write_text(path, json.dumps({**kept, repo: held, repo + BRANCH_SEEN: seen, repo + ENDED: left}))
    return held


BRANCH_SEEN, ENDED = ' on its branch', ' ended'


def owner_gone(number, known, root):
    """Whether the worker in the folder of this pull request's branch was seen here and has ended. One nobody saw (in the cloud, on a machine that is not
    asked) is not known to be gone."""
    try:
        return str(number) in json.loads(folders_path().with_name('pr-holders.json').read_text()).get(repo_at(root, known) + ENDED, {})
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def last_folders(name):
    """What a machine's workers said last about where they work, however old: for a machine nobody may ask now."""
    try:
        return json.loads(folders_path().read_text())[name]['rows']
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def read_folders(terms, ts, run=subprocess.run):
    """Ask every machine with a live worker where its chats work, at most once per FOLDERS_S and all at the same time. A machine
    that gives no answer keeps its last one, then its workers count by name."""
    import worker_launch
    try:
        kept = json.loads(folders_path().read_text())
    except (OSError, ValueError):
        kept = {}
    kept, machines = kept if isinstance(kept, dict) else {}, machines_by_name()
    if os.environ.get('WORK_QUEUE_NOW') and run is subprocess.run:
        return   # a test's clock: no machine is asked
    due = {name for name in {machine_of(t.get('address'), machines) for t in terms or () if t.get('address')}
           if ts - (kept.get(name) or {}).get('tried', 0) > FOLDERS_S}
    def ask(name):
        m = alloc.machine_alias({'machines': list(machines.values())}, name) or {'local': name == 'local'}
        if alloc.left_alone({'machines': [m]}):
            return name, None   # its last answer stands: this very read reached a machine he had ordered quiet (25 Dec 2026)
        here = bool(m.get('local'))
        try:
            got = worker_launch.on_machine(None if here else m.get('ssh') or name, 'python3 -B ~/.agents/bin/work_queue.py working-on',
                                           lambda *a, **k: run(*a, **dict(k, timeout=8)))
            rows = json.loads(got.stdout)
            return name, {address if here else '%s/%s' % (name, address): row for address, row in rows.items()}
        except (AttributeError, ValueError, TypeError):
            return name, None
    if not due:
        return
    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, rows in pool.map(ask, sorted(due)):
            kept[name] = dict(kept.get(name) or dict(at=0, rows={}), tried=ts) if rows is None else dict(at=ts, tried=ts, rows=rows)
            if rows is None:
                log_line('%s did not say where its workers work; they count by name' % name)
    with suppress(OSError):
        atomic_file.write_text(folders_path(), json.dumps(kept))


def with_unlisted(terms, places):
    """The workers, and each live chat the terminal list leaves out: after a restart of 25 Dec 2026 two of fourteen had no agent
    name there, one of them at work on a pull request."""
    listed = {t.get('address') for t in terms or ()}
    return [*(terms or ()), *(dict(address=address, name='', status='done', state='live', cwd='/' + str(place.get('repo') or ''),
                                   labels=dict(role=place.get('role')))
                              for address, place in places.items() if address not in listed)]


def folder_work(place, known):
    """('pr', number), ('branch', name) or None: what the folder a worker works in is about."""
    if not place or not place.get('folder') or HELPER_NAME.match(Path(place['folder']).name):
        return None
    numbers = (prs_of(place['repo'], known) or {'prs': {}})['prs']
    branch, head = str(place.get('branch') or ''), place.get('head')
    for number, pr in numbers.items():
        if branch and pr.get('headRefName') == branch or head and pr.get('headRefOid') == head:
            return 'pr', number
    named = next((n for n in re.findall(r'(?<!\d)\d{3,5}(?!\d)', Path(place['folder']).name) if n in numbers), None)
    by_name = {pr.get('headRefName'): number for number, pr in numbers.items()}
    named = named or next((by_name[b] for b in place.get('builds_on') or () if b in by_name), None)
    return ('pr', named) if named else ('branch', branch) if branch else None


def in_work(terms, rows, ts, root, known, own_label=None):
    """({(repository, number): who}, what could not be read) for every open pull request a live worker works on now, on any
    machine, and every start under way. A branch without a pull request yet counts as one: it will be one. Left out: one that
    only waits in GitHub's merge queue, read-only helpers, and the place the job of `own_label` booked itself. `terms` None = the
    worker list could not be read."""
    read_folders(terms, ts)
    out, own, places = {}, prs_of(root, known), folders(ts)
    unread = 'the worker list' if terms is None else '' if fresh(own, ts) else 'the pull request list'
    def add(path, number, who):
        got = prs_of(path, known)
        if fresh(got, ts) and (number not in got['prs'] or got['prs'][number].get('landing') == 'queued'):
            return
        out.setdefault((repo_at(path, known), number), who)
    for t in with_unlisted(terms, places) if terms is not None else ():
        labels = t.get('labels') if isinstance(t.get('labels'), dict) else {}
        place = places.get(t.get('address')) or {}
        if not t.get('address') or holds_no_branch(t) or labels.get('role') in SEATS \
                or not at_work(t) and ts - place.get('at', 0) > ACTIVE_S:
            continue
        if place.get('folder'):
            if place['repo'] in ('.agents', repo_name(alloc.agents_home())):
                continue   # the config repository has no pull requests to finish
            kind, what = folder_work(place, known) or (None, None)
            if kind == 'pr':
                add(place['repo'], what, t['address'])
            elif kind:
                out.setdefault((repo_at(place['repo'], known), what), t['address'])
            continue
        held = [str(labels['queue.pr'])] if labels.get('queue.pr') else named_prs(t.get('name'))
        if not held:
            held = [job_pr(dict(label=t.get('name'), brief=launch_receipt_brief(t['address']), cwd=t.get('cwd')), known)]
        for number in filter(None, held):
            add(t.get('cwd'), number, t['address'])
    for r in rows:
        if r.get('state') == 'running' and not r.get('worker') and ts - r.get('started_at', 0) < READING_S:
            number = job_pr(r, known)
            if number:
                add(r.get('cwd') or r.get('project_root'), number, 'starting')
    for booked in alloc._reserved(ts):
        name, label = (booked.get('task') or {}).get('worker_name'), booked.get('label')
        if name and not (own_label and label == own_label):
            number = job_pr(dict(label=label or name, name=name, cwd=root), known)
            if number:
                add(root, number, 'starting')
    return out, unread


def work_line(prs, unread):
    return '%d pull requests are in work%s%s' % (
        len(prs), ': ' + ', '.join('%s%s %s' % ('#' * n.isdigit(), n, who) for (_, n), who in prs.items()) if prs else '',
        ' (%s is unread, so there may be more)' % unread if unread else '')


def worth_more(job, rows, ts, known, leads=()):
    """[(row, why)] of the waiting rows of this project that are worth more than the job, best first. Waiting time counts in the
    queue, not here: one old row without a number once stood before 10 of 22 starts that were worth the same."""
    repo, order = repo_at(job.get('cwd') or job.get('project_root'), known), lead_order(ts)
    key = value_of(job, known, order, ts, aged=False)[0][:3]
    return [(r, why) for r, _, why in by_value(
                [r for r in rows if r.get('state', 'queued') == 'queued' and repo_at(r.get('cwd') or r.get('project_root'), known) == repo
                 and not r.get('discovery_hold') and not follows_up(r, leads) and r.get('label') != job.get('label')], ts, known)
            if value_of(r, known, order, ts, aged=False)[0][:3] < key]


def start_by_name(job, terms, reason=None, claim=None):
    """(the evidence its log row carries, the reason it goes before other work, a line for who started it or ''). It never waits:
    the line names a waiting row that is worth more."""
    ts, root = now_ts(), job['cwd']
    rows = alloc.read_parked()
    own = next((r for r in rows if claim and (r.get('hand_claim') or {}).get('token') == claim), None) or {}
    known = refresh_prs(job, root, ts, 10)
    reason = reason or own.get('past_queue')
    job = {**own, 'at': own.get('at', ts), **{k: v for k, v in job.items() if v}, 'state': 'queued', 'past_queue': reason,
           **({'priority': 'live'} if reason in BREAKS else {})}
    number = job_pr(job, known)
    job['merge_lane'] = bool(number and number in alloc.merge_order_prs(root))
    others = [r for r in rows if r is not own]
    ahead, why = worth_more(job, others, ts, known, leads_in(terms)), value_of(job, known, lead_order(ts), ts)[1]
    prs, unread = in_work(terms, others, ts, root, known, job.get('label'))
    evidence = dict(prs_in_work=None if unread else len(prs), value=why, past_queue=reason, in_value_order=not ahead)
    if not ahead or reason:
        return evidence, reason, ''
    return evidence, reason, '"%s" waits and is worth more (%s); this one: %s' % (ahead[0][0]['label'], ahead[0][1], why)


def trial_counts():
    """From the event log: starts in value order and the reasons given for the others, pull requests in work at each start, and
    refusals by kind."""
    out = dict(starts=0, ordered=0, in_order=0, in_work=Counter(), past_queue=Counter(), refused=Counter())
    for r in logged(('"start-refused"', '"in_value_order"')):
        if r.get('t') == 'start-refused':
            out['refused'][str(r.get('kind'))] += 1
        elif r.get('t') == 'placement' and r.get('phase') == 'started':
            if r.get('prs_in_work') is not None:
                out['in_work'][r['prs_in_work']] += 1
            out['starts'] += 1
            out['ordered'] += r.get('in_value_order') is not None
            out['in_order'] += r.get('in_value_order') is True
            if r.get('past_queue'):
                out['past_queue'][r['past_queue']] += 1
    return out


def counts_lines(got):
    def listed(counter):
        return ', '.join('%s: %d' % pair for pair in sorted(counter.items())) or 'none'
    return ['starts in value order: %d of %d%s' % (got['in_order'], got['ordered'], ', %d%%' % (100 * got['in_order'] / got['ordered']) if got['ordered'] else ''),
            'pull requests in work at a start: ' + listed(got['in_work']),
            'before work worth more, by reason: %s; refused: %s' % (listed(got['past_queue']), listed(got['refused']))]


# ---------- counts per task and per role ----------
# His words of 24 Dec 2026: see false starts, stopped work, what goes over its time, and which roles are overloaded or slow to
# answer. Read from logs that exist. A figure no log holds is named as not logged and is never a 0.
TASK_KINDS = ('queue-started', 'queue-requeued', 'queue-report', 'queue-retired', 'queue-dropped', 'queue-removed', 'queue-reconcile-result',
              'rebalance-decision', 'placement', 'cap')
FINISHED = re.compile(r'^(?:obligation closed|done)\b|\bmerged\b', re.I)   # a row taken off because its work was done
BY_ITSELF = 'settled by its pull request since it was written'             # obligations.py closed the message; nobody answered
SAME_START_S = 15 * 60                                                     # a hand launch and the queue row it was bound to


def log_epoch(row):
    import calendar
    import orchestrator_log
    try:
        return calendar.timegm(time.strptime(orchestrator_log._iso_at(row.get('at'))[:19], '%Y-%m-%dT%H:%M:%S'))
    except ValueError:
        return None


def task_name(label):
    """The pull request a queue label names, else the label without its claim."""
    numbers = set(named_prs(label))
    return '#' + numbers.pop() if len(numbers) == 1 else CLAIM_SUFFIX.sub('', str(label or '').strip())


def launch_names(since):
    """{launch id: (worker name, address)} of the workers launched from this machine since then."""
    import worker_launch
    out = {}
    for path in worker_launch.receipt_path('x').parent.glob('*.json'):
        with suppress(OSError, ValueError, AttributeError):
            if path.stat().st_mtime >= since:
                kept = json.loads(path.read_text())
                out[kept.get('launch_id')] = (kept.get('name') or '', kept.get('address'))
    return out


def task_counts(hours=24, ts=None, launched=None, promises=None, landed=None):
    """{tasks: {name: counts}, machines: {name: most agents at once}, missing: [what no log holds]} of the last hours.
    Raises OSError when the event log cannot be read. An event counts when it happened inside the window."""
    ts = now_ts() if ts is None else ts
    since = ts - hours * 3600
    tasks, claims, waiting, starts, finishes, launches, machines = {}, {}, {}, [], [], [], {}
    missing = Counter()

    def task(label):
        return tasks.setdefault(task_name(label), dict(starts=0, false_starts=0, stopped=[], rework=0, over_min=None, waited_min=None))

    def add(label, field, seconds):
        row = task(label)
        row[field] = (row[field] or 0) + max(0, seconds) / 60

    def seen_waiting(label, at):
        waiting.setdefault(label, [at, at])[1] = at

    for r in logged(tuple('"%s"' % k for k in TASK_KINDS), strict=True, picks_since=since):
        kind, at, label, claim = r.get('t'), log_epoch(r), str(r.get('label') or ''), r.get('decision_id')
        if at is None or at > ts or kind not in TASK_KINDS:
            continue
        inside = at >= since
        if kind == 'cap':
            if inside and r.get('agents') is not None:
                machines[str(r.get('machine'))] = max(machines.get(str(r.get('machine')), 0), r['agents'])
        elif kind == 'placement':
            if inside and r.get('phase') == 'started':
                launches.append((at, r))
        elif kind == 'queue-reconcile-result':
            for name in r.get('added') or ():
                seen_waiting(str(name), at)
        elif kind == 'rebalance-decision':
            if r.get('to') is None and label:
                seen_waiting(label, at)
        elif kind == 'queue-started':
            if (claims.get(claim) or {}).get('started'):
                continue
            claims[claim] = dict(label=label, started=at, worker=r.get('worker'))
            starts.append((at, label))
            since_when = waiting.pop(label, None)
            if inside:
                if since_when:
                    add(label, 'waited_min', at - max(since_when[0], since))
                else:
                    missing['when %d started tasks joined the queue'] += 1
        else:
            held = claims.get(claim) if claim else next((c for c in reversed(list(claims.values())) if c['label'] == label and not c.get('ended')), None)
            if held is None and claim and r.get('worker'):   # it ran, but its start is older than the log
                held = claims[claim] = dict(label=label, started=None, worker=r['worker'])
            if kind == 'queue-report':
                held = held or claims.setdefault(claim, dict(label=label, started=None, worker=r.get('worker')))
                held.update(report=r.get('status'), reported=at, actual_s=r.get('actual_s'))
                if r.get('status') in ('done', 'ready'):
                    finishes.append((at, label))
            elif held and not held.get('ended'):
                held.update(ended=at, why=str(r.get('reason') or 'no reason logged'))
            waiting.pop(label, None)
            if kind == 'queue-requeued':
                seen_waiting(label, at)

    for label, (first, last) in waiting.items():
        if last >= since:   # it still waits: up to the last time the log saw it in the queue
            add(label, 'waited_min', last - max(first, since))

    names = launch_names(since) if launched is None else launched
    for at, r in launches:
        name, address = names.get(r.get('launch_id')) or ('', None)
        held = next((c for key, c in claims.items() if key and name.endswith('-' + str(key)[:10])
                     or address and c['worker'] == address and abs((c['started'] or 0) - at) <= SAME_START_S), None)
        if held:
            held['expected_s'] = r.get('finish_s')
        else:   # a launch by hand
            missing['how %d starts by hand ended'] += 1
            starts.append((at, name or 'a start by hand without a name'))

    for c in claims.values():
        label, report, ended = c['label'], c.get('report'), c.get('ended')
        if report == 'blocked' and c['reported'] >= since:
            task(label)['stopped'].append('its worker reported it blocked')
        if report and c['reported'] >= since:
            if c.get('expected_s') and c.get('actual_s') is not None:
                add(label, 'over_min', c['actual_s'] - c['expected_s'])
            else:
                missing['the expected finish of %d reported tasks'] += 1
        if ended and ended >= since and not report and not FINISHED.search(c['why']):
            task(label)['false_starts'] += 1
            task(label)['stopped'].append(c['why'])
        if c['started'] and c['started'] >= since and not ended and not report:
            missing['the end of %d queue starts (they may still run)'] += 1

    for at, label in starts:
        if at >= since:
            row, name = task(label), task_name(label)
            row['starts'] += 1
            before = max((a for a, other in starts if task_name(other) == name and a < at), default=0)
            row['rework'] += any(task_name(other) == name and before <= a < at for a, other in finishes)

    if promises is None:
        import finish_time
        promises = finish_time.step_rows()
    first = {}
    for r in promises:
        if r.get('step') == 'promise' and r.get('due') and (r.get('time') or 0) <= ts:
            first.setdefault(str(r.get('key')), r['due'])
    for number, due in first.items():
        done = (landed or {}).get(number)
        if done and since <= done <= ts:
            add('#' + number, 'over_min', done - due)
        elif not done and since <= due <= ts:
            missing['when %d promised pull requests landed'] += 1
    return dict(hours=hours, tasks=tasks, machines=machines, missing=[text % n for text, n in missing.items()])


def role_counts(hours=24, ts=None, ledgers=None):
    """({role or terminal: counts}, {pull request: when it landed}, [what no log holds]) from the ledgers of messages between agents.
    A message is a report handed over to its owner; its answer is the first time that row is closed or gets its next step.
    Stored times and ids only. A role is named as the messages or its own mark name it. Open work leaves out rows nobody touched
    in the window: the ledger keeps hundreds of old ones. Raises OSError when a ledger cannot be read."""
    import obligations
    ts = now_ts() if ts is None else ts
    since = ts - hours * 3600
    ledgers = [str(root / obligations.STORE) for root in obligations.store_roots()] if ledgers is None else ledgers
    roles, names, landed, slow_s = {}, {}, {}, obligations.OVERDUE_MIN * 60
    marks = Path(os.environ.get('AGENT_ROLE_STATE_DIR') or Path.home() / '.agents/state/agent-role')

    def role(owner):
        return roles.setdefault(owner, dict(most_open=0, answers=[], unanswered=[]))

    for path in ledgers:
        owners, counted, asked, load = {}, {}, {}, Counter()
        for line in record_sync.lines(Path(path).parent.parent, 'obligations', errors='replace'):  # the roles of this machine
            try:
                r = json.loads(line)
                kind, key, at = r.get('t'), r.get('id'), float(r.get('ts'))
            except (ValueError, TypeError, AttributeError):
                continue
            if not key or at > ts:
                continue
            if r.get('landed_at') and r.get('pr'):
                landed.setdefault(str(r['pr']), float(r['landed_at']))
            address, _, name = str(r.get('from') or '').partition(' ')
            if name:
                names[address] = name
            changes = r.get('changes') if isinstance(r.get('changes'), dict) else {}
            owner = str(r.get('owner') or changes.get('owner') or owners.get(key) or '')
            if kind == 'close':
                owners.pop(key, None)
                load[counted.pop(key, None)] -= 1
            elif kind == 'open' or key in owners:
                owners[key] = owner
                if at >= since:
                    load[counted.get(key)] -= 1
                    load[owner] += 1
                    counted[key] = owner
                    role(owner)['most_open'] = max(role(owner)['most_open'], load[owner])
            if kind == 'open' and r.get('source') == 'handoff':
                asked.setdefault(key, (at, owner))
                if owner not in names and (marks / str(r.get('session') or '-')).is_file():
                    names[owner] = 'orchestrator'
            elif kind in ('close', 'block', 'answer') and key in asked:
                sent, to = asked.pop(key)
                if sent >= since and not str(r.get('evidence') or '').startswith(BY_ITSELF):
                    role(to)['answers'].append(at - sent)
        for sent, to in asked.values():
            if sent >= since:
                role(to)['unanswered'].append(ts - sent)
    out = {}
    for owner, r in roles.items():
        times = sorted(r['answers'])
        out[(owner + ' ' + names.get(owner, '')).strip() or 'nobody named'] = dict(
            most_open=r['most_open'], messages=len(times) + len(r['unanswered']), unanswered=len(r['unanswered']),
            median_min=round(statistics.median(times) / 60, 1) if times else None, slowest_min=round(times[-1] / 60, 1) if times else None,
            slow=sum(s > slow_s for s in times + r['unanswered']))
    return out, landed, [] if ledgers else ['messages between agents: no ledger of them is registered on this machine']


def task_report(hours=24, ts=None):
    """Everything `starts --tasks`, `starts --counts` and the daily line show, from one read of each log."""
    out = dict(hours=hours)
    try:
        out['roles'], landed, missing = role_counts(hours, ts)
    except OSError as e:
        landed, missing, out['roles_unread'] = {}, [], type(e).__name__
    try:
        out.update(task_counts(hours, ts, landed=landed))
        out['missing'] += missing
    except OSError as e:
        out.update(unread=type(e).__name__, missing=missing)
    return out


def task_totals(got):
    """The total of each count: a number, or None for what is unread or not logged."""
    tasks, roles = list((got.get('tasks') or {}).values()), got.get('roles') or {}

    def minutes(field):
        known = [t[field] for t in tasks if t[field] is not None]
        return round(sum(known)) if known else None
    out = {k: None for k in ('starts', 'false_starts', 'stopped', 'rework')}
    if 'unread' not in got:
        out = dict(starts=sum(t['starts'] for t in tasks), false_starts=sum(t['false_starts'] for t in tasks),
                   stopped=sum(len(t['stopped']) for t in tasks), rework=sum(t['rework'] for t in tasks))
    messages = sum(r['messages'] for r in roles.values())
    slowest = max(((r['slowest_min'], name) for name, r in roles.items() if r['slowest_min'] is not None), default=None)
    return dict(out, over_min=minutes('over_min'), waited_min=minutes('waited_min'),
                slow_replies=sum(r['slow'] for r in roles.values()) if messages else None, messages=messages or None, slowest=slowest)


def totals_lines(got):
    import obligations
    t, why = task_totals(got), 'unread' if 'unread' in got else 'not logged'
    replies = 'unread' if 'roles_unread' in got else 'not logged'

    def said(value, unit='', none=why):
        return none if value is None else '%d%s' % (value, unit)
    return ['tasks, last %g h: %s starts, %s false starts, %s stopped, %s started again after done or ready' % (
                got['hours'], said(t['starts']), said(t['false_starts']), said(t['stopped']), said(t['rework'])),
            'over the expected finish: %s; waited before the start: %s' % (said(t['over_min'], ' min'), said(t['waited_min'], ' min')),
            'messages that waited over %d min for an answer: %s%s' % (
                obligations.OVERDUE_MIN, said(t['slow_replies'], none=replies), ' of %d' % t['messages'] if t['messages'] else '')]


def task_lines(got, most=15):
    """The worst tasks first (stops and second starts, then lost minutes), then roles, totals and what no log holds."""
    def lost(t):
        return (t['over_min'] or 0) + (t['waited_min'] or 0)
    rows = sorted((got.get('tasks') or {}).items(), key=lambda kv: (-kv[1]['false_starts'] - kv[1]['rework'] - len(kv[1]['stopped']), -lost(kv[1]), kv[0]))
    lines = []
    for name, t in rows[:most]:
        parts = ['%d %s' % (t[k], words) for k, words in (
            ('starts', 'started'), ('false_starts', 'false start'), ('rework', 'started again after done or ready')) if t[k]]
        parts += ['%d min %s' % (round(t[k]), words) for k, words in (('over_min', 'over its expected finish'), ('waited_min', 'waited')) if t[k] is not None]
        lines.append('%s: %s' % (name[:70], ', '.join(parts)) + ''.join('; stopped: ' + why[:100] for why in t['stopped'][:3]))
    if len(rows) > most:
        lines.append('and %d more tasks' % (len(rows) - most))
    roles = sorted((got.get('roles') or {}).items(), key=lambda kv: (-kv[1]['slow'], -kv[1]['most_open'], kv[0]))
    for name, r in roles[:most]:
        answers = 'no answer yet' if r['median_min'] is None else 'answers after %g min (median), %g at the slowest' % (r['median_min'], r['slowest_min'])
        lines.append('role %s: at most %d open at once; ' % (name, r['most_open']) + (
            '%d messages, %s, %d not answered' % (r['messages'], answers, r['unanswered']) if r['messages'] else 'no message to it'))
    lines += ['workers on %s: at most %d at once' % (name, n) for name, n in sorted((got.get('machines') or {}).items())]
    lines += totals_lines(got)
    missing = got['missing'] + (['a cap on the open work of one role'] if got.get('roles') else [])
    return lines + ['not logged: ' + text for text in missing]


def own_hold(r, ts):
    """(the task, the agent the row must keep or None, the agent it is placed as first, why the row's own record holds it or
    None). One owner for the queue's pick and for the count of what waits (waits_for), so nothing is counted that no pick
    would ever start. A row that keeps none starts on the first of the balance (worker_launch.row_pin)."""
    import worker_launch
    clean_generated_source(r)
    task = dict(r)
    pinned = worker_launch.row_pin(task)[0]
    reason, agent = None, pinned
    if not agent:
        try:
            listed = worker_launch.agent_setup.worker_provider_order() or [worker_launch.agent_setup.current_provider() or 'openai']
            agent = worker_launch.AGENT_KIND[listed[0]]
        except ValueError as exc:
            reason = str(exc)
    task['agent'] = agent
    # The CLI validates a requested pin before parking it. A durable queue constraint remains binding
    # during selection; do not reinterpret it as a new, unsupported CLI preference.
    task['platform'] = (task.get('platform') or ('macos' if task.get('where') == 'mac' else None)
                        or worker_launch.platform_need(argparse.Namespace(
                            needs=None, brief=task.get('brief') or task['label'])))
    if obsolete_refresh(task) or cached_repair_hold(task):
        reason = 'generated assignment awaits current discovery'
    elif brief_hold(task, ts):
        reason = brief_hold(task, ts)
    elif task.get('discovery_hold'):
        reason = task['discovery_hold']
    elif task.get('constraints_pending'):
        reason = task['constraints_pending']
    elif not task.get('boundary'):
        reason = 'missing project boundary; set this row’s boundary'
    return task, pinned, agent, reason


def other_agents(pinned, agent):
    """The next providers for a row that keeps none, in the order of the workers."""
    import worker_launch
    if pinned:
        return []
    order = (worker_launch.AGENT_KIND.get(p) for p in worker_launch.agent_setup.worker_provider_order() or [])
    return [other for other in order if other not in (None, agent)]


def waits_for(machines, loads, ts):
    """judge(row) -> (the machines it could start on if they stood empty, what holds the row itself or ''). The same holds as
    automatic selection; an agent's pause and the quota are causes, not reasons to leave the row out."""
    spent, fleet = lru_cache(maxsize=None)(provider_hold), list(machines.values())
    stopped = bool(paused())

    def judge(row):
        if not automatic_start(row) or not alloc.startable(row):
            return set(), ''
        row = dict(row)
        task, pinned, agent, reason = own_hold(row, ts)
        if reason:
            return set(), ''
        fits = {a: alloc.takers(dict(task, agent=a), fleet, loads) for a in [agent, *other_agents(pinned, agent)]}
        names = set().union(*fits.values())
        if stopped and not passes_pause(row):
            return (set(), '') if pause_owner() == HIS_PAUSE else (names, pause_owner())
        if all(spent(a) for a in fits):   # as select() decides: a provider at its stop hands the row to the next
            return names, 'quota: the login it starts on is at its stop'
        open_to = set().union(*(on for a, on in fits.items() if not spent(a)))
        return open_to, ''
    return judge


def select(rows, machines, loads, ts, record=False, require_headroom=False, *, holds=None, provider_check=None):
    """The first row by value that can start now. `provider_check`: a pass that asks for several rows gives its one answer per provider."""
    import worker_launch
    reasons, held, first, slow = [], [], None, []
    provider_check = provider_check or lru_cache(maxsize=None)(provider_hold)   # about a second each, the same for every row
    known = known_prs()
    ordered = by_value([r for r in rows if r.get('state', 'queued') in alloc.FILLABLE], ts, known)
    pending = [r for r, _, _ in ordered]
    for r in pending:
        task, pinned, agent, reason = own_hold(r, ts)
        usable = [] if reason else [a for a in [agent, *other_agents(pinned, agent)] if not provider_check(a)]
        if usable:
            task['agent'] = agent = usable[0]
        elif not reason:
            reason = f'{agent} subscription quota holds this row'
        if reason:
            reasons.append(f'{r["label"]}: {reason}')
            if record:
                held.append(reason)
            continue
        if r.get('state') == 'paused':
            name = r.get('to') or r.get('machine') or (machine_of(r['worker'], machines) if r.get('worker') else None)
            if name:
                resolved = alloc.machine_alias({'machines': list(machines.values())}, name)
                name = resolved['name'] if resolved else None
            if not name:
                reasons.append(f'{r["label"]}: paused worker location unknown')
                continue
            task['machine'] = name
        fast = set()
        def not_now(kind):   # what keeps an automatic start away: a full machine, or a plan used too fast
            out = {}
            for name, machine in machines.items():
                if loads.get(name) and machine.get('audit'):
                    busy = (require_headroom or task.get('event_headroom')) and alloc.start_refusal(machine, loads[name])
                    if not busy and not goes_first(r) and (busy := alloc.plan_ahead(loads[name], kind, ts)):
                        fast.add(busy)
                    if busy:
                        out[name] = busy
            return out
        task['_not_now'] = not_now(task.get('agent'))
        result = alloc.queued_placement(task, list(machines.values()), loads, alloc._held(ts) if holds is None else holds)
        if not result['placements']:
            # No room for this provider anywhere: the next one in the worker order may have both room and quota.
            for other in usable[1:]:
                retry = alloc.queued_placement(dict(task, agent=other, _not_now=not_now(other)), list(machines.values()), loads,
                                               alloc._held(ts) if holds is None else holds)
                if retry['placements']:
                    result, agent = retry, other
                    break
        if result['placements']:
            log_held(held)
            return r, dict(result, agent=agent, platform=task['platform']), ''
        if fast:   # one line for all of them, below
            slow.append(fast)
            continue
        why = dict(result['refused'], **result['busy'])
        if record and refusal_changed(r['label'], why):
            logged = alloc.log_queued_placement(task, result, list(machines.values()), loads, first=first)
            first = logged if 'load_before' in logged else first
        reasons.append(f'{r["label"]}: ' + ', '.join(f'{m} {reason}' for m, reason in why.items()))
    log_held(held)
    if slow:
        reasons.insert(0, '%d wait for the plan (%s); high priority, money or access, and what he ordered start' % (len(slow), ', '.join(sorted(set().union(*slow)))))
    return None, None, ('held: ' + '; '.join(reasons)) if pending else 'idle: queue is empty'


QUOTA_HOLDS = 'subscription quota holds queued work'


def session_agent(address):
    """The agent a session runs on, from the record its launch left here; None without one."""
    import worker_launch
    try:
        saved = json.loads(worker_launch.receipt_path(address).read_text())
    except (OSError, ValueError):
        return None
    return worker_launch.AGENT_KIND.get(saved.get('provider')) if saved.get('address') == address else None


def left_claim(row, ts=None):
    """A claim whose chat did not start it within HAND_CLAIM_S."""
    return (row.get('state') == 'running' and bool(row.get('decision_id')) and not row.get('worker') and not row.get('launch_attempted')
            and (now_ts() if ts is None else ts) - (row.get('started_at') or 0) >= HAND_CLAIM_S)


def automatic_start(row):
    """A project pass can start this row; a stalled follow-up stays for its worker. Manual selection is separate."""
    return not row.get('stalled_followup')


def pass_starts(watched):
    """row -> True when the watch's own pass starts it: a new start in the project it watches (`watched`, '' for no watch). A pass never offers
    a stalled worker's follow-up, so that one is still handed out."""
    if not watched:
        return None
    project = project_key(watched)
    return lambda row: automatic_start(row) and (row_project(row) or (project_key(row['cwd']) if row.get('cwd') else None)) == project


def take_next(rows, workers, machine_name, worker=None, ts=None, machines=None, loads=None, hold=None, reserve=True, candidates=None,
              agent=None, provider_check=None, looks=None, to_pass=None):
    """Claim the first row that can start. `to_pass`: pass_starts(); such a row stays queued, for a claim in a chat that ends is no start.
    `hold`: None asks quota_hold(), a text is the reason itself. `agent`: what Herdr says `worker` runs on. `provider_check`: see select()."""
    ts = now_ts() if ts is None else ts
    machines = machines_by_name() if machines is None else machines
    if worker:
        workers.setdefault(worker, {'machine': machine_name, 'idle_since': ts})
    if not any(r.get('state', 'queued') in alloc.FILLABLE for r in rows):
        return None, 'idle: queue is empty', rows, workers
    if hold is None and quota_hold() and (free := excepted()) and not quota_hold(asked=True):
        candidates = [r for r in (rows if candidates is None else candidates) if row_pr(r) in free and r.get('state', 'queued') in alloc.FILLABLE]
        hold = not candidates
    if (quota_hold() if hold is None else hold):
        return None, 'held: ' + (hold if isinstance(hold, str) else paused() or QUOTA_HOLDS), rows, workers
    if loads is None and reserve:
        path = alloc.reservations_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path) + '.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return take_next(rows, workers, machine_name, worker, ts, machines,
                             fleet_loads(machines, rows, ts, looks), False, reserve, candidates, agent, provider_check, None, to_pass)
    if loads is None:
        loads = fleet_loads(machines, rows, ts, looks)
    offered = rows if candidates is None else candidates
    import agent_roles
    own = worker if worker and any(r.get('owner') == worker for r in offered) and agent_roles.role_of(worker) not in SEATS else None   # a lead's row goes to a new worker
    for r in offered:   # what a live session would go on with is checked as the provider that session runs on
        who = r.get('worker') if r.get('state') == 'paused' else own if own and r.get('owner') == own else None
        if kind := who and (who == worker and agent or session_agent(who)):
            r['session_agent'] = kind
    row, placement, reason = select(offered, machines, loads, ts, record=reserve, require_headroom=candidates is not None, provider_check=provider_check)
    import worker_launch
    pinned, why = worker_launch.row_pin(row) if row else (None, '')   # while the session mark is still on it
    for r in offered:
        r.pop('session_agent', None)
    if row is None:
        return None, reason, rows, workers
    picked, placement = placement, placement['placements'][0]
    target = placement['name']
    machine = machines[target]
    bound = row.get('worker') if row.get('state') == 'paused' else None
    worker_machine = machine_of(worker, machines) if worker else None
    worker_host = alloc.machine_alias({'machines': list(machines.values())}, worker_machine) if worker else None
    if not bound and own and own == row.get('owner') and worker_host == machine:
        bound = worker
    if to_pass and (not bound or row.get('rested')) and to_pass(row):   # a chat that rested for room is woken by the pass (wake), once
        if (owner := agent_roles.terminal_of(row.get('owner'))) and agent_roles.role_of(owner) not in SEATS:
            row.pop('owner')   # its worker's machine has no room for it, so it is a new start
        return None, 'next: "%s" (%s) stays queued; the queue\'s own pass is asked for and starts what fits' % (row['label'], row['priority']), rows, workers
    row.update(agent=picked['agent'], platform=picked['platform'])
    if reserve:
        decision = alloc.log_queued_placement(row, picked, list(machines.values()), loads)
        row['decision_id'] = decision['decision_id']
    line = action_line(row, machine, bound)
    if reserve and bound:
        alloc.reserve([placement], ts, dict(row, worker_name=alloc.listed_as(bound)), row['label'])
    alloc.charge(loads[target], machine['audit']['hardware'])
    row.update(state='running', to=target, started_at=ts, worker=bound)
    if bound and why == worker_launch.CONTINUES:
        row['agent_why'] = why   # only the row handed to that session keeps its provider, for as long as it has it
    elif bound and not pinned:
        row.pop('agent', None)   # nobody knows what that session runs on: none is stored beside it
    if worker and (target == machine_name or worker_host == machine):
        workers.pop(worker, None)
    return row, line, rows, workers


def ready_machine(name):
    with queue_lock():
        rows, workers = alloc.read_parked(), read_workers()
        row, line, rows, workers = take_next(rows, workers, name)
        if row:
            write(rows, workers)
        return 'QUEUE NEXT: ' + line


def apply_report(rows, workers, worker, status, label=None, on=None, machine=None, ts=None, machines=None,
                 worker_alive=True, defer=False, agent=None, watched=''):
    """Record a done/ready/blocked report. What only a live chat goes on with (a paused one, this worker's own follow-up) is handed out; a new
    start is left to the pass of `watched`, scheduled_tasks.watched_root(). Without a watch it is handed out too. Returns (lines, rows, workers)."""
    ts = now_ts() if ts is None else ts
    machines = machines_by_name() if machines is None else machines
    hit = [r for r in rows if r.get('state') == 'running'
           and ((label and r.get('label') == label and r.get('worker') in (None, worker))
                or (not label and worker and r.get('worker') == worker))]
    # Its terminal ended first, so settle_rows requeued the row and a newer claim can already hold it. A worker with a
    # running row of its own reports on that one: Herdr reuses addresses.
    own = any(worker and r.get('worker') == worker for r in hit)
    late = {id(r): r['last_claim'] for r in rows if worker and not own and r.get('state') in ('queued', 'running') and not r.get('worker')
            and label in (None, r.get('label')) and (r.get('last_claim') or {}).get('worker') == worker}
    if len(late) > 1:   # one report answers one claim: the last one that address held
        late = dict([max(late.items(), key=lambda kv: kv[1].get('started_at') or 0)])
    hit += [r for r in rows if id(r) in late and r not in hit]
    if status == 'done' and not hit and (worker in workers or not worker_alive):
        if not worker_alive:
            workers.pop(worker, None)
        return [], rows, workers  # Its completion was already consumed.
    if status in ('ready', 'blocked') and not hit:
        return ['no running row of %s; nothing recorded' % worker], rows, workers   # and nothing new claimed for it
    lines = []
    for row in hit:
        r = dict(row, **late.get(id(row), {}))   # the claim this report answers, not a newer source generation
        machine = machine or r.get('to') or r.get('machine')
        if r.get('decision_id'):
            loads = None
            if not defer and machine in machines:
                loads = alloc.load_snapshot({machine: alloc.probe_load(machines[machine])})
            with alloc.migration_log(history=False) as (_, append):
                append(dict(t='queue-report', decision_id=r['decision_id'], at=alloc.now(), label=r['label'], source_id=r.get('source_id'), source_generation=r.get('source_generation'),
                            status=status, actual_machine=r.get('to'), worker=worker, load_observed=loads,
                            claim=claim_key(r), actual_s=max(0, ts - r.get('started_at', ts))))
        if r.get('source_generation') != row.get('source_generation'):
            continue    # the source has moved on since that worker's claim, so the row is new work
        if status == 'done':
            rows = [x for x in rows if x is not row]
        else:
            row.update(state='waiting-human', on=on, waiting_since=ts)
            lines.append('waiting: %s on Simon: %s' % (r['label'], on))
    machine = machine or machine_of(worker, machines)
    if not worker_alive:
        workers.pop(worker, None)
    if defer:
        if worker_alive:
            workers.setdefault(worker, {'machine': machine, 'idle_since': ts})
        if watched and not any(r.get('state') == 'paused' and not r.get('rested') or worker_alive and worker and r.get('owner') == worker for r in rows
                               if r.get('state', 'queued') in alloc.FILLABLE):
            return lines, rows, workers
        command = 'python3 ~/.agents/bin/work_queue.py next --machine ' + shlex.quote(machine)
        if worker_alive:
            command += ' --worker ' + shlex.quote(worker)
        return lines + [command], rows, workers
    row, line, rows, workers = take_next(rows, workers, machine, worker if worker_alive else None, ts, machines, agent=agent,
                                         to_pass=pass_starts(watched))
    if row is not None or worker_alive:
        lines.append(line)
    if row is None and line.startswith('idle:') and status == 'done' and worker and worker_alive:
        lines.append('end: %s is done with nothing queued for %s; end it after its learning check' % (worker, machine))
    return lines, rows, workers


# The UserPromptSubmit hook runs under a 10 s timeout (settings.json); past it the host blocks the prompt before any
# tool runs. Its slow reads (gh, hc send) share PROMPT_BUDGET_S, and a read that misses it fails open for this prompt
# and is logged, never retried in the same prompt. The fix for a Codex server whose PAT cannot read check statuses:
# every `gh pr list` there failed after 7-11 s, so three prompts in a row ended "Blocked by hook" (2026-12-11).
PROMPT_BUDGET_S = 5.0
LOCK_TELL_S = 3
LOCK_WAIT_S = 45        # longest a typed queue command waits for the lock before it says so (exit 75, retry)
PR_REST_S = 120         # a pass this soon after the last good answer reads none: a read costs 6 s of its 15 to 20 s of processor
PR_READ_S = 15          # the deferred reconcile's PR read: one read takes 4-6 s and that job owns 55 s
PR_UNREAD = 'fresh project PR read unavailable'
PR_CACHE_TTL_S = 300    # one gh read per repo per 5 minutes, success or failure, across every hook and check
PR_LAST_S = PR_CACHE_TTL_S  # a pass picks by the last answer this young and reads the next one meanwhile: the read took 12 of its 26 s, and
#                             with 180 s every second pass waited again, as they come three minutes apart (31 Dec 2026)


def log_line(text):
    """Append one timestamped line to the queue's hook log beside its state; never raises."""
    try:
        with open(workers_path().with_name('work-queue-hook.log'), 'a') as f:
            f.write('%s %s\n' % (time.strftime('%Y-%m-%dT%H:%M:%S%z'), text))
    except OSError:
        pass


def _pr_cache(root):
    import hashlib
    return workers_path().with_name('queue-prs-%s.json' % hashlib.sha1(str(Path(root).resolve()).encode()).hexdigest()[:12])


def read_pr_cache(root, repo):
    try:
        cache = json.loads(_pr_cache(root).read_text())
        if (isinstance(cache,dict) and isinstance(cache.get('prs'),list) and repo and cache.get('repo','').casefold() == repo.casefold()
                and (not cache.get('prs') or cache.get('viewer'))
                and all(pr_status.matches_repo(p, repo) for p in cache.get('prs',[]))):
            return cache
    except (OSError, ValueError, KeyError, TypeError,AttributeError):
        pass
    return {}


def open_prs(root, timeout=20, fresh=False):
    """This account's open PRs in the session's repo: WORK_QUEUE_PRS (JSON) in tests, else the authenticated head rollups, cached
    PR_CACHE_TTL_S per repo on success or failure. A failed refresh retains the previous snapshot for diagnostics
    and presents no actionable PRs until a successful read."""
    fixture = os.environ.get('WORK_QUEUE_PRS')
    if fixture is not None:
        return json.loads(fixture) if fixture.strip() else []
    import guarded_rollback
    import monitoring_only
    deadline = time.monotonic() + timeout
    repo = monitoring_only.origin_slug(root)
    cache = _pr_cache(root)
    held = read_pr_cache(root, repo)
    # A hook's 4 s read that timed out says nothing about a caller with more time (one read takes 5-8 s; 23 Dec 2026: 25
    # such failures by 07:18, each hiding every PR from the queue check for minutes).
    more_time = not held.get('ok') and timeout >= 2 * held.get('budget', timeout)
    if not fresh and held and not more_time and 0 <= time.time() - held.get('at', 0) < PR_CACHE_TTL_S:
        if held.get('ok'):
            import ship_evidence
            try:
                generation = ship_evidence.ask_generation(root, repo)
                if generation != held.get('review_ask_generation'):
                    ship_evidence.invalidate_after_read(root, repo, held.get('prs', []), held.get('read_at') or held['at'])
                    held['review_ask_generation'] = generation
                    atomic_file.write_text(cache, json.dumps(held))
            except Exception:
                for pr in held.get('prs', []):
                    pr['reviewCurrent'] = ['newer relevant asks could not be read']
                    pr['reviewRefresh'] = False
        return held.get('prs', []) if held.get('ok') else []
    why, failed, budget = '', 0 if held.get('ok', True) else held.get('failures', 1), {}
    try:
        if not repo:
            raise ValueError("no verified GitHub origin")
        route = guarded_rollback.github(root, 'github.read', deadline=deadline)
        if held.get('viewer') != route.login:
            held = {}
        prs = route.authored_prs(repo)
        import ship_evidence
        ship_evidence.annotate(root, repo, prs, route)
        if not all(pr_status.matches_repo(p,repo) for p in prs):
            raise ValueError("PR list contains rows outside the verified origin")
        old = {p.get('number'):p for p in held.get('prs',[])}
        unresolved = []
        for p in prs:
            prior = old.get(p.get('number'),{})
            failures = pr_status.failed_checks(p)
            ids = {c.get('detailsUrl') for c in failures}
            if (prior.get('baseFailureChecks') and p.get('headRefOid') and prior.get('headRefOid') == p['headRefOid'] and
                    all(pr_status.select_work(c) for c in failures) and set(prior['baseFailureChecks']) == ids):
                p['baseFailureChecks'] = prior['baseFailureChecks']
            else:
                unresolved.append(p)
        pr_status.observe_base_failures(route,unresolved,deadline-time.monotonic(),repo=repo)
        try:
            observe_merge_waits(route, prs, repo, deadline)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            log_line('merge queue wait read unavailable: %s; retry on the next inventory read' % type(error).__name__)
        order, states, ordered = lead_order(), {}, {}
        for number in order.get('prs', ()) if order.get('repo') == repo.lower() else ():
            if any(str(p.get('number')) == number for p in prs):
                continue
            states[number] = 'unread'
            if time.monotonic() >= deadline-1:
                continue
            try:
                pull = route(['api', f'repos/{repo}/pulls/{number}'])
                state = str(pull.get('state') or '').lower()
                states[number] = 'merged' if state == 'closed' and pull.get('merged') else state if state in ('open', 'closed') else 'unread'
                if state == 'open':
                    ordered[number] = dict(headRefName=(pull.get('head') or {}).get('ref'), headRefOid=(pull.get('head') or {}).get('sha'))
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                pass  # One unread answer per refresh; priority reads keep its place without retrying.
        held = {'at': time.time(), 'read_at': time.time(), 'ok': True, 'folder': repo_name(Path(root).resolve()).lower(),
                'prs': prs, 'repo':repo,'viewer':route.login, 'order_states': states, 'order_prs': ordered}
    except subprocess.TimeoutExpired:
        why, budget = 'timed out after %.1f s' % timeout, {'budget': timeout}
    except (OSError, ValueError, RuntimeError) as e:
        why = str(e)[:160]
    if why:
        if not failed:   # one line per outage; the recovery line counts the rest
            log_line('open_prs %s: GitHub PR inventory %s; holding cached facts (%d PRs), PR rows wait and each '
                     'later read retries' % (root, why, len(held.get('prs', []))))
        held = dict({k: v for k, v in held.items() if k != 'budget'}, at=time.time(), ok=False, prs=held.get('prs', []),
                    read_at=held.get('read_at') or (held.get('at', 0) if held.get('ok') else 0), repo=repo, failures=failed + 1, **budget)
    elif failed:
        log_line('open_prs %s: GitHub PR inventory readable again after %d failed read(s)' % (root, failed))
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(held))
        if not why:
            overview.share(root)  # the same read, for the overview on every machine
    except OSError:
        pass
    return held['prs'] if held['ok'] else (None if fresh else [])


def last_prs(root, age=None):
    """The last good read of the open pull requests, or None when it is older than `age` (PR_LAST_S) or failed. For a choice whose start reads its own
    pull request again."""
    import monitoring_only
    held = {} if os.environ.get('WORK_QUEUE_PRS') is not None else read_pr_cache(root, monitoring_only.origin_slug(root))
    return held['prs'] if held.get('ok') and 0 <= time.time() - held.get('at', 0) < (age or PR_LAST_S) else None


def prs_unread(root):
    """True when the last PR read failed: open_prs then answers a turn boundary with [], which is not an empty repo."""
    import monitoring_only
    return os.environ.get('WORK_QUEUE_PRS') is None and not read_pr_cache(
        root, monitoring_only.origin_slug(root)).get('ok')


def observe_merge_waits(route, prs, repo, deadline):
    """Read queue removal events and merge-group runs separately from the PR-head check rollup."""
    owner, name = repo.split('/')
    for start in range(0, len(prs), 100):
        batch = prs[start:start+100]
        fields = ' '.join('p%d:pullRequest(number:%d){timelineItems(last:10,itemTypes:[ADDED_TO_MERGE_QUEUE_EVENT,REMOVED_FROM_MERGE_QUEUE_EVENT]){nodes{__typename ... on AddedToMergeQueueEvent{createdAt} ... on RemovedFromMergeQueueEvent{createdAt reason actor{__typename} beforeCommit{oid}}}}}' % (p['number'],p['number']) for p in batch)
        query = 'query {repository(owner:%s,name:%s){%s}}' % (json.dumps(owner),json.dumps(name),fields)
        data = route.graphql(query, timeout=max(.001, deadline-time.monotonic()))['data']['repository']
        for pr in batch:
            pr['mergeQueueEvents'] = data['p%d' % pr['number']]['timelineItems']['nodes']
    if not any(pr_status.github_wait(p) == 'queued' or p.get('mergeQueueEvents') for p in prs):
        return
    left=deadline-time.monotonic()
    if left<1:
        log_line('merge_group read skipped: less than one second remains in the caller budget')
        return
    data = route(['api', 'repos/%s/actions/runs?event=merge_group&per_page=100' % repo],timeout=left)
    for pr in prs:
        added = max((e.get('createdAt') or '' for e in pr.get('mergeQueueEvents', [])
                     if e.get('__typename') == 'AddedToMergeQueueEvent'), default='')
        pattern = r'gh-readonly-queue/.+/pr-%d(?:-|$)' % pr['number']
        pr['mergeGroupRuns'] = [r for r in data.get('workflow_runs', []) if r.get('event') == 'merge_group'
                                and re.fullmatch(pattern + r'.*', r.get('head_branch') or '')
                                and (not added or r.get('created_at', '') >= added)]


def latest_queue_removal(pr):
    events = sorted((e for e in pr.get('mergeQueueEvents') or [] if isinstance(e, dict)),
                    key=lambda e:e.get('createdAt') or '')
    if pr_status.github_wait(pr) == 'queued' or not events or events[-1].get('__typename') != 'RemovedFromMergeQueueEvent':
        return None
    event = events[-1]
    before = (event.get('beforeCommit') or {}).get('oid')
    return None if before and before != pr.get('headRefOid') else event


def automatic_queue_failure(event):
    return (event.get('reason') in ('failed_checks','merge_conflict')
            and (event.get('actor') or {}).get('__typename') == 'Bot')


def merge_wait_notice(pr):
    event = latest_queue_removal(pr)
    if event and not automatic_queue_failure(event):
        reason = str(event.get('reason') or 'missing reason').replace('\n',' ')[:100]
        actor = (event.get('actor') or {}).get('__typename') or 'missing actor'
        return 'merge queue removal: %s; actor %s; left unchanged, inspect before any repair' % (reason, actor)
    return None


def merge_wait_repair(pr):
    """Only an identified automation failure starts removal repair; other removals are shown and left alone."""
    if pr.get('isDraft'):
        return None
    removed = latest_queue_removal(pr)
    if removed:
        if automatic_queue_failure(removed):
            return 'removed from merge queue (%s): inspect the failed merge attempt, repair, rerun existing gates and follow the merge_group run' % removed['reason']
        return None
    waits = pr_status.github_wait(pr)
    if waits and pr.get('mergeStateStatus') == 'DIRTY':
        return 'merge-queue conflict: merge the base once at merge prep, resolve and rerun the existing gates'
    if waits == 'queued':
        latest = {}
        for run in pr.get('mergeGroupRuns') or []:
            key = run.get('workflow_id') or run.get('name') or run.get('id')
            rank = lambda r:(r.get('created_at') or '', r.get('run_attempt') or 1, r.get('id') or 0)
            if key not in latest or rank(run) > rank(latest[key]):
                latest[key] = run
        failed = [r for r in latest.values() if r.get('status') == 'completed'
                  and r.get('conclusion') in ('failure','timed_out','action_required','startup_failure')]
        if failed:
            return 'merge_group failed (%s): inspect that queue run, repair and rerun existing gates before requeueing' % ', '.join(str(r.get('id')) for r in failed)
    return None


def check_window(prs):
    """Compare the queue's selected failures to GitHub's own state on the very same commit."""
    heads = []
    mismatches = 0
    for pr in prs:
        head = pr.get('headRefOid') or ''
        native = pr.get('checkRollupState')
        if (not re.fullmatch(r'[0-9a-f]{40}', head) or pr.get('checkRollupHead') != head or
                native not in ('SUCCESS', 'FAILURE', 'ERROR')):
            continue
        selected = ci_checks.latest_checks(pr.get('statusCheckRollup') or [], head)
        attempts = []
        for check in selected:
            stamp = ci_checks.check_time(check)
            terminal = (check.get('state') in ('SUCCESS', 'FAILURE', 'ERROR') or
                        (check.get('status') == 'COMPLETED' and check.get('conclusion')))
            if stamp is None or not terminal or not check.get('id'):
                break
            attempts.append(dict(id=check['id'], at=stamp.isoformat().replace('+00:00', 'Z')))
        if not attempts or len(attempts) != len(selected):
            continue
        failures = pr_status.failed_checks(pr)
        mismatch = bool(failures) != (native != 'SUCCESS')
        mismatches += int(mismatch)
        heads.append(dict(pr=pr['number'], head=head, native=native,
                          selected=attempts,
                          failed=[c['id'] for c in failures]))
    if not heads:
        return None
    row = dict(t='queue-check-window', source='github-head-rollup', at=alloc.now(), heads=heads)
    # An incomplete window can expose a disagreement but cannot verify the whole read.
    if mismatches or len(heads) == len(prs):
        row['mismatches'] = mismatches
    return row


def write_once(heads, day):
    """The heads whose reading differs from the one journalled today: every pass wrote every head again, 18,078 rows
    and 50 MB of which 511 said something new (24 Dec 2026)."""
    import orchestrator_log
    path = Path(orchestrator_log.log_path() + '.heads.json')
    try:
        seen = json.loads(path.read_text())
        known = seen['heads'] if seen['day'] == day else {}
    except (OSError, ValueError, KeyError, TypeError):
        known = {}
    read = {f"{h['pr']}:{h['head']}": hashlib.sha256(json.dumps([h['native'], h['selected'], h['failed']]).encode()).hexdigest()
            for h in heads}
    out = [h for h in heads if known.get(f"{h['pr']}:{h['head']}") != read[f"{h['pr']}:{h['head']}"]]
    with suppress(OSError):  # an unwritten memory means the heads are journalled again
        atomic_file.write_text(path, json.dumps({'day': day, 'heads': {**known, **read}}))
    return out


def pr_repair(pr):
    """Base drift remains a final-step concern. Only independent failures need a worker."""
    failures = pr_status.failed_checks(pr)
    confirmed = set(pr.get('baseFailureChecks') or [])
    failures = [c for c in failures if not (pr_status.select_work(c) and c.get('detailsUrl') in confirmed)]
    if not failures:
        return None
    if any(pr_status.select_work(c) for c in failures):
        names = ', '.join(c.get('name') or c.get('context') or '?' for c in failures)
        return (f'Inspect failing checks ({names}); fix substantive failures. If Select work only reports '
                'main is not an ancestor, defer it to merge prep. Do not merge main during triage')
    # "secrets: fix it" reads like a password with its value: seven rows of the queue never left their machine for it (28 Dec 2026)
    named = [re.sub(r'(?i)\b(secrets?|tokens?|passwords?|keys?)$', r'\1 check', c.get('name') or c.get('context') or '?') for c in failures[:3]]
    return 'failing check %s: fix it and push' % ', '.join(named)


def pr_work(pr):
    waiting = merge_wait_repair(pr)
    if waiting:
        return waiting
    repair = pr_repair(pr)
    if repair:
        return repair
    if pr.get('isDraft') and not pr.get('baseFailureChecks'):
        return 'still draft: finish its unfinished gates and evidence'
    return None


def human_pr_actions(items):
    """Only an explicit, structured handback limits a human wait to review or a merge word."""
    import obligations
    holds = {}
    for item in items:
        if not item.get('pr') or not (item.get('kind') == 'simon' or item.get('status') == 'simon'
                                      or obligations.waits_on_simon(item)):
            continue
        handback = item.get('needs_you')
        wait = ' '.join(str(item.get(k) or '') for k in ('on', 'reason', 'next'))
        whole_work = re.search(r'\b(?:hold|pause|stop|suspend|freeze)\s+(?:all|work|this PR|this task)|'
                              r"\b(?:do not|don't)\s+(?:work|touch|change|fix|push)|\bno further work", wait, re.I)
        scoped = (not whole_work and isinstance(handback, dict) and handback.get('kind') in ('feedback', 'merge')
                  and item.get('state') != 'blocked' and item.get('status') != 'blocked')
        key = str(item['pr'])
        holds[key] = 'repair' if scoped and holds.get(key) != 'hold' else 'hold'
    return holds


def flag_waits(items, prs):
    """A merge order of a flagged or unjudged pull request waits, as a recorded block; every other ask about it goes on."""
    held = {str(p['number']) for p in prs if (p.get('finishLineSafety') or {}).get('state') in ('hold', 'review')}
    return [dict(o, status='blocked') if o.get('merge_order') and str(o.get('pr')) in held else o for o in items]


HIS_ANSWER = 'waits for his answer'
PAUSED_OWNER = 'a paused session owns its branch'
LISTED_OWNER = 'its owner has it, in the list of open questions'
OTHER_AUTHOR = 'another person opened it'
YOUNG_PULL = 'opened less than a day ago, and nobody here can see whether its agent still works on it'
LIVE_BRANCH = 'an agent may still be on its branch'
HELD_PULL = 'a live worker holds it: '
AFTER_PULL = 'its brief starts it after a merge that is open: '
MERGE_WORD = 'ready, waits for his merge word'
LEAD_ASKED = "its area's lead says whether it starts: "
START_WAITS = (HIS_ANSWER, MERGE_WORD, PAUSED_OWNER, LISTED_OWNER, OTHER_AUTHOR, YOUNG_PULL, LIVE_BRANCH, HELD_PULL, AFTER_PULL, LEAD_ASKED)
# Only the sentence that says when the work starts; a wait in the middle of the work is the worker's own.
BRIEF_WAITS = re.compile(r"\bstart(?:s|ed)?(?: it| this| work)?(?: only)? (?:after|once|when)\b[^\n]{0,160}?\b(?:merge(?:d|s)?(?: of (?:#|PR )\d+)?|landed|lands|live|deployed|on main)\b"
                         r"|\b(?:do not|don't|never) start(?: it| this| work)? (?:before|until)\b[^\n]{0,160}?\b(?:merge(?:d|s)?(?: of (?:#|PR )\d+)?|landed|lands|live|deployed|on main)\b", re.I)
OWNER_WINDOW_H = 24
SESSION_TAIL = 4_000_000  # bytes of a chat's end that say where it works now
CODEX_QUIET_H = 3         # Codex keeps no list of its live chats: one that wrote nothing for this long is over


def questions_dir():
    return Path(os.environ.get('AGENT_QUESTIONS_DIR') or Path.home() / '.local/state/agents/worker-reports')


def his_questions(root):
    """{PR: why it waits} from the newest questions-*.md of the last week, the one list the Orchestrator keeps. A line is
    about the PRs in its reply words, else about the first one it names. A PR listed
    without a question is its owner's."""
    import monitoring_only
    files = sorted(questions_dir().glob('questions-*.md'), key=lambda p: p.stat().st_mtime)
    if not files or now_ts() - files[-1].stat().st_mtime > 7 * 86400:
        return {}
    text, slug, out = files[-1].read_text(encoding='utf-8', errors='replace'), monitoring_only.origin_slug(root), {}
    if not slug or slug.lower() not in text.lower():
        return {}
    for line in text.splitlines():
        named = re.findall(r'(?:#|/pull/)(\d{1,6})\b', line)
        words = ' / '.join(a or b for a, b in re.findall(r'\*\*(.+?)\*\*|`([^`/]+)`', line))[:120]
        owner = re.search(r'\bOwner ([\w/-]+)', line)
        why = f'{HIS_ANSWER}: {words}' if words else f"{LISTED_OWNER}: {owner[1] if owner else 'see ' + files[-1].name}"
        for number in ([n for n in dict.fromkeys(named) if re.search(r'\b' + n + r'\b', words)] or named[:1]):
            if words and not out.get(number, why).startswith(HIS_ANSWER):
                out.pop(number)
            out.setdefault(number, why)
    return out


def paused_owners(numbers, strict=False):
    """{PR: address} of a session parked with its worktree: it ended, but the branch is still its own until it is
    resumed or its terminal is removed. One whose labels cannot be read counts; strict (a start) counts an unreadable list too."""
    import session_park
    import worker_liveness
    listed = worker_liveness.hc_json(['ls', '--all'], timeout=5).get('terminals')
    if not isinstance(listed, list):
        return dict.fromkeys(numbers, 'unknown, the list of ended sessions cannot be read') if strict else {}
    ended = [t for t in listed if t.get('state', 'live') != 'live' and set(named_prs(t.get('name'))) & set(numbers)]
    deadline = time.monotonic() + RECONCILE_LABEL_BUDGET_S
    with ThreadPoolExecutor(max_workers=8) as pool:
        labels = list(pool.map(lambda t: terminal_labels(t, deadline, strict=True), ended))
    return {n: t['address'] for t, kept in zip(ended, labels) if kept is None or kept.get(session_park.ENDED) == 'parked'
            for n in named_prs(t.get('name')) if n in numbers}


def row_about(row):
    """The PR a row is about: its own, the one its label names, else the first one in its brief. None when it names none."""
    said = re.search(r'(?:#|/pull/|\bPR ?)(\d{3,5})\b', f"{row.get('label') or ''} {row.get('brief') or ''}")
    return row_pr(row) or next(iter(named_prs(row.get('label'))), None) or (said and said[1])


def pr_waits(root, numbers, own=(), strict=False):
    """{PR: why} for what no automatic start may take, a repair neither: a PR that waits for his answer, whose owner is paused
    or stands in the Orchestrator's list, or that another person opened. own numbers are this account's."""
    import obligations
    numbers = {str(n) for n in numbers}
    out = {n: wait for n, wait in his_questions(root).items() if n in numbers}
    out.update({n: f'{PAUSED_OWNER}: {address}; resume it, or remove its terminal' for n, address in
                (paused_owners(numbers, strict) if numbers else {}).items()})
    asked = numbers - {str(n) for n in own}
    by = obligations.pr_authors(root, asked) if asked else {}
    out.update({n: f'{OTHER_AUTHOR}: {by[n]}' if n in by else f'{OTHER_AUTHOR}, or its author cannot be read'
                for n in asked if by.get(n) or strict and n not in by})
    return out


def wants_word(root, prs):
    """The pull requests that only wait for his merge word: a landing gate passed at this very head, which his overview reads too, and no
    merge order of his is live. A new commit, his order or a failed merge queue makes one work again; a row somebody asked for never waits here.
    31 Dec 2026: 20 of 38 rows said to be next were ready."""
    import monitoring_only
    import pr_status
    passed = pr_status.gate_passes(monitoring_only.origin_slug(root) or '')
    ready = {str(p['number']) for p in prs if pr_status.ready_at_head(passed, p['number'], p.get('headRefOid')) and not merge_wait_repair(p)}
    return ready and ready - alloc.merge_order_prs(root)


def own_pick(row):
    """True for a pull request the queue chose by itself; an order, a handoff or an ask that names one is somebody's word."""
    return bool(re.search(r'/pr/\d+$', str(row.get('source_id') or ''))) or row['label'].startswith('Repair prerequisites')


def young(pr, ts=None):
    """A pull request opened within the window. 24 Dec 2026: the queue sent a second worker to one a minute after its own
    agent had opened it."""
    from datetime import datetime
    try:
        opened = datetime.fromisoformat(str(pr.get('createdAt')).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return False
    return (now_ts() if ts is None else ts) - opened < OWNER_WINDOW_H * 3600


def branch_users(slug, branch, home=None, ts=None):
    """The live chats on this machine that work on the branch: each entry of a Claude chat names its branch and folder; a Codex
    chat that still writes names its folder. 24 Dec 2026: 39 of 39 folders had a commit within a day, so a folder's age says nothing."""
    import repo_freshness
    home, ts, out = Path(home or Path.home()), now_ts() if ts is None else ts, []
    folder = subprocess.run(['git', '-C', str(repo_freshness.locate(slug)), 'for-each-ref', '--format=%(worktreepath)', 'refs/heads/' + branch],
                            capture_output=True, text=True, timeout=10, check=True).stdout.strip()
    said = [b'"gitBranch":' + json.dumps(branch).encode(), *([b'"cwd":"' + folder.encode() + end for end in (b'"', b'/')] if folder else [])]
    chats = []
    for kept in home.glob('.claude*/sessions/*.json'):
        with suppress(OSError, ValueError, KeyError, TypeError):
            session = json.loads(kept.read_text())
            os.kill(int(session['pid']), 0)
            chats += [(path, said) for path in kept.parent.parent.glob('projects/*/%s.jsonl' % session['sessionId'])]
    there = [('%s%s%s:%s%s%s' % (q, key, q, q, folder, end)).encode() for q in ('"', '\\"') for key in ('cwd', 'workdir') for end in (q, '/')]
    chats += [(path, there) for path in home.glob('.codex*/sessions/*/*/*/rollout-*.jsonl')
              if folder and ts - path.stat().st_mtime < CODEX_QUIET_H * 3600]
    for path, words in chats:
        with suppress(OSError), open(path, 'rb') as text:
            text.seek(max(0, path.stat().st_size - SESSION_TAIL))
            tail = text.read()
            if any(word in tail for word in words):
                out.append('chat %s in %s' % (path.stem[-36:], folder or branch))
    return out


def cmd_branch_users(args):
    print('\n'.join(branch_users(args.repo, args.branch)))
    return 0


def branch_in_use(root, branch, terms, machines, run=subprocess.run):
    """Why a second worker must stay off this branch, or None: on a machine with a live agent on this repository, a live chat
    works on it (branch_users there). A machine that cannot answer counts as in use."""
    import monitoring_only
    import worker_launch
    slug = monitoring_only.origin_slug(root)
    if not branch or not slug:
        return None
    if not terms:   # an unreadable list looks the same as nobody, and one agent at least runs while the queue starts work
        return LIVE_BRANCH + ': the list of live agents cannot be read'
    where = {machine_of(t.get('address'), machines) for t in terms
             if t.get('address') and t.get('state', 'live') in ('live', None) and not other_repo(root, t.get('cwd'))}
    command = 'python3 -B ~/.agents/bin/work_queue.py branch-users %s %s' % (shlex.quote(slug), shlex.quote(branch))
    def look(name):
        m = alloc.machine_alias({'machines': list(machines.values())}, name) or {'local': name == 'local'}
        if alloc.is_ruled_out(m):
            return None
        if alloc.left_alone({'machines': [m]}):   # quiet on his order: what its chats said last, never a new question
            used = [address for address, place in last_folders(name).items()
                    if place.get('branch') == branch and str(place.get('repo') or '').lower() == slug.rsplit('/', 1)[-1].lower()]
            return f'{LIVE_BRANCH}: {name} is quiet, {used[0]} worked on it last' if used else None
        reply = worker_launch.on_machine(None if m.get('local') else m.get('ssh') or name, command, run)
        if reply is None:
            return f'{LIVE_BRANCH}: {name} cannot say who works on it'
        used = (reply.stdout or '').strip().splitlines()
        return used and f'{LIVE_BRANCH}: {name}, {used[0]}'
    with ThreadPoolExecutor(max_workers=8) as pool:
        return next(filter(None, pool.map(look, sorted(where))), None)


JUDGE_HEAD = 'Judge this current head through the finish-line flow and record its verdict'


def waits_after(row, open_numbers):
    """The open pull requests this row's own brief waits for ("Start only after #12 and #15 are merged"). 25 Dec 2026: nothing read that
    line, and the row would have been the first start after a pause."""
    named = {int(n) for m in BRIEF_WAITS.finditer(str(row.get('brief') or '')) for n in re.findall(r'(?:#|\bPR |/pull/)(\d+)', m[0])}
    own = {int(n) for n in (row_pr(row), *named_prs(row.get('label'))) if n}   # its own pull request is the work, not the wait
    return sorted((named - own) & set(open_numbers))


def hold_waiting(rows, root, prs, waits=None):
    """The waits of this pass. Every row of such a PR says what it waits for; the hold goes when its reason does. A
    lead sends a repair by name meanwhile."""
    mine = project_rows(root)
    rows = [r for r in rows if r.get('state', 'queued') in alloc.FILLABLE and mine(r)]
    own = [p['number'] for p in prs]
    waits = pr_waits(root, {*own, *filter(None, map(row_about, rows))}, own) if waits is None else waits
    held = holders(now_ts(), known_prs(), str(root))
    ready = wants_word(root, prs)
    unseen = {n for p in prs if young(p) and not owner_gone(n := str(p['number']), known_prs(), str(root))}
    for r in rows:
        if str(r.get('discovery_hold')).startswith(START_WAITS) and (own or not r['discovery_hold'].startswith(AFTER_PULL)):   # an empty list may be a failed read
            r.pop('discovery_hold')
        why = waits.get(str(row_about(r))) or own_pick(r) and str(row_about(r)) in ready and MERGE_WORD
        after = waits_after(r, own)
        if after and not r.get('discovery_hold'):
            r['discovery_hold'] = AFTER_PULL + ', '.join(f'#{n}' for n in after)
        # A hold a later step of the same pass takes off again would leave the row free although his question is open.
        if why and (not r.get('discovery_hold') or str(r['discovery_hold']).startswith(REDONE_HOLDS)):
            r['discovery_hold'] = why
        elif own_pick(r) and str(row_about(r)) in held and not r.get('discovery_hold'):
            r['discovery_hold'] = HELD_PULL + held[str(row_about(r))]
        elif own_pick(r) and str(row_about(r)) in unseen and not r.get('discovery_hold'):
            r['discovery_hold'] = YOUNG_PULL
    return waits


def ask_leads(rows, picks, root, prs, shared):
    """A pull request the queue chose by itself starts on the word of its area's live lead, who knows the worker, the saved work and the hold
    that no record names: told once per head, it starts it with its own brief. Without a live lead the launch's own checks decide.
    31 Dec 2026: all 16 of these that looked free had somebody."""
    import agent_roles
    import boundaries
    import lost_machine
    ordered, heads, due = lead_order().get('prs') or (), {str(p['number']): p.get('headRefOid') for p in prs}, {}
    picks = [r for r in picks if re.search(r'/pr/\d+$', str(r.get('source_id') or '')) and not r.get('discovery_hold')
             and not asked_by_name(r) and str(row_about(r)) not in ordered]
    if picks and 'leads' not in shared:
        shared['leads'] = agent_roles.seats(me='', timeout=5)
    for r in picks:
        lead = report_to(r, rows, shared['leads'], boundaries.profile_of(boundaries.origin(root), root), None)
        if lead or not shared['leads']:
            r['discovery_hold'] = LEAD_ASKED + (lead['address'] if lead else 'the live leads cannot be read')
        if lead and r.get('lead_asked') != heads.get(str(row_about(r))):
            due.setdefault(lead['address'], []).append(r)
    for address, asked in due.items():
        if lost_machine.tell(address, '[from work-queue] %s. No live worker is seen on %s, and the queue starts none without you. Yes: start it with your '
                'brief (worker_launch.py). No: do nothing, it is asked again only with a new commit.'
                % ('; '.join(r['label'][:70] for r in asked), 'it' if len(asked) == 1 else 'them')):
            for r in asked:
                r['lead_asked'] = heads.get(str(row_about(r)))


def finish_line_holds(root,prs,items,waits=None):
    """Read the shared verdict owner once for each open PR; never grant a human merge word."""
    import finish_line_ledger
    import monitoring_only
    holds=human_pr_actions(items)
    holds.update(dict.fromkeys(waits or {}, 'hold'))
    repo=monitoring_only.origin_slug(root)
    ready=wants_word(root,prs)
    for pr in prs:
        pr['wantsWord']=str(pr['number']) in ready
        status=finish_line_ledger.merge_status(root,repo,str(pr['number']),pr.get('headRefOid') or '')
        pr['finishLineSafety']=status
        if status['state']=='hold':
            holds[str(pr['number'])]='hold'
        elif status['state']=='review' and holds.get(str(pr['number']))!='hold':
            holds[str(pr['number'])]='repair'
    return holds


def pr_assignment(pr, holds):
    number = str(pr['number'])
    action = holds.get(number)
    if action == 'hold' or (pr.get('finishLineSafety') or {}).get('state') == 'hold' or pr.get('state', 'OPEN') != 'OPEN':
        return None
    if pr.get('reviewRefresh') and pr.get('reviewCurrent'):
        import ship_evidence
        why = ship_evidence.refresh_reason(pr['reviewCurrent'])
        return (f'Refresh review proof for #{number}',
                f'Repair PR {pr.get("url") or "#" + number} in its isolated checkout. {why}. '
                'Finish the requested changes, push the proposed head, replace stale hosted media and rewrite the body. '
                'Reuse unchanged points only with source and fixture equivalence. Read the hosted result, then report '
                'the exact head. Keep existing holds and approvals; no merge or close is authorized.', why)
    if pr.get('wantsWord'):
        return None
    safety=pr.get('finishLineSafety') or {}
    why = (JUDGE_HEAD + '; ' + safety['reason'] if safety.get('state')=='review' else
           (merge_wait_repair(pr) or pr_repair(pr)) if action == 'repair' else pr_work(pr))
    if not why:
        return None
    if action == 'repair' or merge_wait_notice(pr):
        return (f'Repair prerequisites for #{number}', f'Repair PR {pr.get("url") or "#" + number} in its isolated '
                f'checkout: {why}. Return the repaired head for review. Leave merge and close pending.', why)
    return (('#%s %s' % (number, (pr.get('title') or '')[:60])).strip(),
            f'Continue PR {pr.get("url") or "#" + number} ({pr.get("title", "")}) in its isolated checkout. {why}.', why)


ASKER_HOLD = 'the worker that wrote this is live: its parent answers it, no second worker does'
ANSWERED_HOLD = 'its worker got an answer after it wrote this'
CHECK_HOLD = 'a timed check runs in the chat that set it'
BLOCKED_HOLD = 'somebody has its next step: '


TYPED_HOLD = 'his typed words without a next step: the chat he typed them in has them, or the Orchestrator'
SAID_HOLD = 'a promise from an agent\'s own reply: that agent keeps it, or its lead once it is gone'
READER_HOLD = 'a reply watch needs a reader, not a worker'
AFTER_MERGE_HOLD = "a step after a merge: the after-merge Sub-orchestrator holds it, and it may need him or a message in his name"
ORDER_HOLD = "his merge order: the lead of the pull requests carries it out, with whoever built it"
CONFIG_HOLD = "work on this agent config: it is on the config Sub-orchestrator's list, no product worker starts on it"
CUT_HOLD = 'its text is cut off: a worker would guess the rest; the Orchestrator reads the whole report'
NAMELESS_HOLD = 'its text names no pull request, ticket, file or alert: the Orchestrator writes the next step first'
CONFIG_SENDER = re.compile(r'(?:^|\s)(?:cfg|config)-[\w-]+')
CONFIG_WORK = re.compile(r'\bconfig-update/|~/\.agents\b|/\.agents/')
# A thing a new worker can open without the chat before it.
NAMED = re.compile(r'#\d{2,6}\b|\bPR[ -]?\d{2,6}\b|\b[A-Z][A-Z0-9]{1,9}-\d+\b|https?://\S+/\S|'
                   r'(?:^|[\s`(\'"])[\w.@~/-]*\w\.(?:tsx?|jsx?|mjs|py|sh|md|sql|swift|kt|css|html|json|ya?ml|toml)\b')


def unclear(o):
    """Why its text is not enough to start on, else None. 24 Dec 2026: a report of a config worker, cut in the middle of its sentence,
    started a product worker on another machine."""
    if o.get('merge_order') or o.get('source') == 'product':
        return None
    text, report = (' '.join(str(o.get(k) or '').split()) for k in ('item', 'report'))
    if CONFIG_SENDER.search(str(o.get('from') or '')) or CONFIG_WORK.search(text + ' ' + report) and not o.get('pr'):
        return CONFIG_HOLD
    if report and report not in text or text.endswith(('…', '...')):
        return CUT_HOLD
    step = re.sub(r'\breferences/\S+', '', str(o.get('next') or ''))   # the standard steps name the how-to they follow
    return None if o.get('pr') or o.get('url') or NAMED.search(text + ' ' + step) else NAMELESS_HOLD


def area_lead(terms, area):
    """True while a live lead has this area. `hc ls` leaves the labels out, so its name counts too."""
    return any(t.get('state', 'live') in ('live', None) and (
        t.get('name') in (area, 'sub-orchestrator-' + area) or isinstance(t.get('labels'), dict) and t['labels'].get('area') == area)
        for t in terms or ())


def after_merge_lead(terms):
    """True while a live lead has the checks after a merge."""
    import obligations
    return area_lead(terms, obligations.AFTER_MERGE_AREA)


def starts_nobody(o, terms=None):
    """Why nobody starts on his bare words, a reply watch, or a worker's own report or question; None when a worker may. 24 Dec 2026, 10:03: a second worker was started on a
    question whose worker was live on the same ticket and had been answered minutes before."""
    import agent_roles
    import agent_sends
    import obligations
    if obligations.only_typed(o):
        return TYPED_HOLD
    if o.get('source') == obligations.AFTER_MERGE or o.get('source') == 'product' and after_merge_lead(
            obligations.live_terminals() if terms is None else terms):   # production is read by that lead alone
        return AFTER_MERGE_HOLD
    if o.get('merge_order') and area_lead(obligations.live_terminals() if terms is None else terms, agent_roles.load()[agent_roles.SUB]['standing_area']):
        return ORDER_HOLD   # 31 Dec 2026: a second worker was started on a pull request its lead was already landing
    if o.get('source') == 'scheduled':
        return CHECK_HOLD
    if o.get('said'):
        return SAID_HOLD
    if o.get('source') == 'reply-watch':
        return READER_HOLD
    if o.get('source') == 'handoff' and o.get('from'):
        if agent_sends.sent_since(o['from'], float(o.get('ts') or 0)):
            return ANSWERED_HOLD
        if obligations.owner_alive(o['from'], obligations.live_terminals() if terms is None else terms):
            return ASKER_HOLD
    return unclear(o)


def item_hold(o, terms, ts):
    """Why no worker is started on this open ask right now, else None: the one answer for every path that hands out rows. 24 Dec
    2026: `check --apply` had only the age limit, so rows blocked under a named owner stood there free to start."""
    import obligations
    if o.get('state') == 'blocked':
        return BLOCKED_HOLD + ' '.join(str(o.get('next') or o.get('reason') or 'see the row').split())[:120]
    if chat_reply(o):
        return CHAT_HOLD
    if o.get('worker_request') and o.get('from') and obligations.owner_alive(o['from'], terms) is False:
        return SENDER_HOLD
    return starts_nobody(o, terms) or (TRIAGE_HOLD if needs_triage(o, ts) else None)


def at_github(prs):
    """The pull requests GitHub merges by itself. No worker is started on his order of one: what stops it there is offered as the pull request."""
    return {str(p['number']) for p in prs if pr_status.github_wait(p)}


def open_work(root, sid='', prs=None, obligation_rows=None, waits=None):
    """[(label, brief)] an agent can do now, rebuilt from open work when the queue ran empty: open PRs with work
    left (pr_work) and open obligations whose owner is not Simon (bin/obligations.py collect)."""
    if obligation_rows is None:
        try:
            import obligations
            obligation_rows, _ = obligations.collect(root, obligations._ledger_text(root), sid)
        except Exception:  # noqa: BLE001 - a missing ledger or hc never hides the PR half
            obligation_rows = []
    prs=open_prs(root) if prs is None else prs
    holds = finish_line_holds(root,prs,obligation_rows,waits)
    out = []
    for pr in prs:
        assignment = pr_assignment(pr, holds)
        if assignment:
            out.append(assignment[:2])
    theirs = at_github(prs)
    for r in obligation_rows:
        if (r.get('kind') != 'simon' and str(r.get('pr')) not in holds and not (r.get('merge_order') and str(r.get('pr')) in theirs)
                and r.get('status') in ('overdue', 'worker') and not needs_triage(r, now_ts())):
            if not chat_reply(r) and not starts_nobody(r):
                out.append(('ob %s' % r['id'], ask_watch.ask_brief(r)))
    return out


def all_done(rows):
    """True when nothing is queued, paused or running: every worker is done or waiting on Simon."""
    return not any(r.get('state', 'queued') in alloc.FILLABLE + ('running',) for r in rows)


def needs_refill(rows):
    return all_done([r for r in rows if r.get('state', 'queued') != 'queued'
                     or (r.get('boundary') and not r.get('constraints_pending') and not obsolete_refresh(r) and not cached_repair_hold(r))])


def refreshable_repair(row):
    return (row.get('state') == 'queued' and row.get('refilled') and not row.get('source_id')
            and (obsolete_refresh(row) or cached_repair_hold(row)))


def refill(rows, work, ts, boundary=None):
    """Queue each open-work item not already in the queue; returns (rows, added labels)."""
    have = {r.get('label'):r for r in rows}
    added = []
    for label, brief in work:
        if label in have:
            old = have[label]
            if refreshable_repair(old):
                _, marker, original = old['brief'].partition('\nOriginal assignment:')
                old['brief'] = with_source_brief(brief, original) if marker else brief
            continue
        rows.append({'label': label, 'state': 'queued', 'priority': 'normal', 'machine': None, 'worker': None,
                     'at': ts, 'brief': brief, 'owner': None, 'where': 'any', 'boundary': boundary, 'refilled': True})
        added.append(label)
    return rows, added


PR_IN_NAME = re.compile(r'(?<!\d)(\d{3,5})(?!\d)')
NUDGE_EVERY = 30 * 60   # one nudge per stalled worker and PR per 30 minutes
LABEL_READ_BUDGET_S = 2  # aggregate added metadata time within the 10-second prompt hook
RECONCILE_LABEL_BUDGET_S = 20  # the deferred event owns 55 s, independent of the foreground hook


def agent_terminals(timeout=30, inventory=None, verify_bindings=False, every_label=False, unread=()):
    """Live Claude and Codex terminals on every Herdr machine (hc ls), or [] (`unread`) when hc fails or passes `timeout`."""
    if inventory is None:
        try:
            out = alloc.run_hc(['hc', 'ls', '--json'], capture_output=True, text=True, timeout=timeout)
            inventory = json.loads(out.stdout).get('terminals', []) if out.returncode == 0 else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            inventory = None
        if inventory is None:
            return None if unread is None else []
    terms = [t for t in inventory if t.get('agent') in ('claude-code', 'codex') and t.get('state', 'live') == 'live']
    # hc ls omits labels; get only the candidates stalled() can act on. Keep private argv/env out of results.
    # every_label: a launch asks who holds a branch, and a working terminal's role and PR live in its labels.
    candidates = [t for t in terms if (verify_bindings or every_label or t.get('status') in ('done', 'idle')) and not isinstance(t.get('labels'), dict)]
    deadline = time.monotonic() + (RECONCILE_LABEL_BUDGET_S if verify_bindings or every_label else LABEL_READ_BUDGET_S)
    with ThreadPoolExecutor(max_workers=8 if verify_bindings or every_label else 4) as pool:
        read = (lambda t: terminal_labels(t, deadline, strict=True)) if verify_bindings else (lambda t: terminal_labels(t, deadline))
        for terminal, labels in zip(candidates, pool.map(read, candidates)):
            terminal['labels'] = labels
    return terms


def terminal_labels(terminal, deadline=None, strict=False):
    """Bound all metadata reads together; expired queued reads preserve unknown-owner fallback."""
    remaining = 5 if deadline is None else min(5, deadline - time.monotonic())
    unknown = None if strict else {}
    if remaining <= 0:
        return unknown
    try:
        out = alloc.run_hc(['hc', 'get', terminal['address'], '--json'], capture_output=True, text=True,
                             timeout=remaining)
        detail = json.loads(out.stdout) if out.returncode == 0 else {}
        if not isinstance(detail, dict) or (strict and (
                detail.get('address') != terminal.get('address') or detail.get('name') != terminal.get('name') or
                (terminal.get('created_ms') and detail.get('created_ms') != terminal['created_ms']))):
            return unknown
        labels = detail.get('labels')
        terminal.setdefault('created_ms', detail.get('created_ms'))   # `hc ls` leaves it out
        terminal['records'] = detail.get('records')   # its background jobs: an idle prompt may still be at work
        return labels if isinstance(labels, dict) else unknown
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return unknown


def born_since(terminals, ts):
    """Can one of these terminals without a name be the worker of a claim made at `ts`? Yes when it is younger, or its age is unread."""
    deadline = time.monotonic() + 5
    for t in terminals:
        if not t.get('created_ms'):
            terminal_labels(t, deadline)
    return any(not t.get('created_ms') or t['created_ms'] / 1000 > ts - 60 for t in terminals)   # a minute between two machines' clocks


def stalled_prs(terminal):
    """Derive source escalation from native hc labels, the single explicit task binding.

    Bind with `hc label ADDR queue.pr=N queue.role=source|capture|verifier|reviewer|helper
    queue.state=active|waiting|paused|superseded queue.on="<event or hold reason>"`.
    These labels describe work only; they grant no human approval. The owner updates the binding when
    its role or wait changes. Unknown/unbound owners retain terminal-name fallback. Priority bindings
    govern capacity, parked rows govern dispatch, and queue-workers records free slots, not PR ownership.
    """
    labels = terminal.get('labels') or {}
    number = str(labels.get('queue.pr') or '')
    if number.isdigit():
        role = labels.get('queue.role')
        state = labels.get('queue.state')
        if role in ('capture', 'verifier', 'reviewer', 'helper'):
            return []
        if state == 'superseded' or (state in ('paused', 'waiting') and
                                     str(labels.get('queue.on') or '').strip()):
            return []
        return [number]
    return PR_IN_NAME.findall(terminal.get('name') or '')


WATCH_ROW = re.compile(r'ob product-(?:missing|watch)-(\d+)-')   # the production check of a merged PR
WATCH_HOLD = 'a live worker already watches this PR on production'
GITHUB_HOLD = 'GitHub merges it by itself; what stops it there is offered as the pull request'
WATCH_UNREAD = 'who watches this PR on production is unreadable'
SMOKE_FAILED = 'its smoke is recorded as failed, so the Orchestrator decides the next step'


def pr_watcher(number, terms, cwd=None):
    """Address of the live worker on this PR's production check, or None: one bound to the PR by queue.pr (or its name)
    that is working, or a queue.role=verifier waiting for the event its queue.on names. An idle merge worker is none."""
    for t in terms or ():
        labels = t.get('labels') or {}
        role, state = labels.get('queue.role'), labels.get('queue.state')
        numbers = [str(labels['queue.pr'])] if labels.get('queue.pr') else PR_IN_NAME.findall(t.get('name') or '')
        if (str(number) not in numbers or t.get('state', 'live') not in ('live', None) or state == 'superseded'
                or role in ('reviewer', 'helper', 'capture') or other_repo(cwd, t.get('cwd'))):
            continue
        if t.get('status') not in ('idle', 'done') or (
                role == 'verifier' and state == 'waiting' and str(labels.get('queue.on') or '').strip()):
            return t.get('address')
    return None


def given_to(item, terms):
    """Address of the live worker this PR check was handed to (`obligations.py block '#N' "<why>" --owner <terminal>`), or
    None. An owner that cannot be read counts as live; one that ended hands the check back to the queue."""
    import obligations
    owner = str((item or {}).get('owner') or '')
    if (item or {}).get('source') != 'product' or not owner or owner.lower() in (*obligations.SELF, *obligations.SIMON, obligations.AFTER_MERGE_OWNER):
        return None
    return None if obligations.owner_alive(owner, terms) is False else owner


def hold_watched(rows, terms, items=()):
    """Before a check hands anything out: a merged PR's row waits while a live worker watches it or that is unreadable."""
    checks = {'ob ' + str(o.get('id')): o for o in items}
    unread = not terms or any(not isinstance(t.get('labels'), dict) for t in terms)
    for r in rows:
        made = WATCH_ROW.match(r.get('label') or '')
        if not made or r.get('state', 'queued') not in alloc.FILLABLE:
            continue
        if str(r.get('discovery_hold')).startswith((WATCH_HOLD, WATCH_UNREAD)):
            r.pop('discovery_hold')
        watcher = given_to(checks.get(r['label']), terms) or (
            None if unread else pr_watcher(made[1], terms, r.get('project_root') or r.get('cwd')))
        if (unread or watcher) and not r.get('discovery_hold'):
            r['discovery_hold'] = WATCH_UNREAD if not watcher else f'{WATCH_HOLD} ({watcher})'


PLACEMENT_FIELDS = ('kind', 'size', 'stage', 'needs', 'platform', 'machine', 'where', 'priority',
                    'boundary', 'cwd', 'agent', 'agent_why', 'brief', 'project_root', 'source_cwd', 'source_machine')


def project_checkout(root):
    if not root:
        return None
    try:
        common = subprocess.run(['git', '-C', str(root), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                                capture_output=True, text=True, timeout=5, check=True)
        path = Path(common.stdout.strip())
        if path.is_absolute() and path.name == '.git':
            return str(path.parent)
    except (OSError, subprocess.SubprocessError):
        pass
    return str(root)


def source_constraints(terminal, rows, boundary, cwd):
    """Recover the actual source assignment. A terminal address alone grants no platform capability."""
    import worker_launch
    address = terminal['address']
    prior = [r for r in rows if r.get('worker') == address and r.get('state') in ('running', 'waiting-human')]
    if len(prior) == 1 and prior[0].get('boundary') and prior[0].get('where') in ('any', 'mac'):
        return {k: prior[0][k] for k in PLACEMENT_FIELDS if k in prior[0]}
    try:
        saved = json.loads(worker_launch.receipt_path(address).read_text())
    except (OSError, ValueError):
        saved = {}
    if saved and not terminal.get('created_ms'):
        import worker_liveness
        native = worker_liveness.hc_json(['get', address], timeout=3)
        if isinstance(native, dict) and native.get('name') == terminal.get('name'):
            terminal = dict(terminal, created_ms=native.get('created_ms'))
    if not (saved.get('created_ms') and saved['created_ms'] == terminal.get('created_ms')
            and saved.get('name') == terminal.get('name') and saved.get('address') == address
            and saved.get('needs') in ('any', 'macos', 'linux') and saved.get('cwd')
            and saved.get('provider') in worker_launch.AGENT_KIND):
        return {'constraints_pending': 'source placement requirements unverified for ' + address}
    base = {k: v for k, v in (saved.get('queue_constraints') or {}).items() if k in PLACEMENT_FIELDS}
    base.setdefault('platform', saved['needs'])
    base.setdefault('where', 'mac' if base['platform'] == 'macos' else 'any')
    base.setdefault('cwd', saved.get('project_cwd') or saved['cwd'])
    base.update(source_cwd=saved['cwd'], source_machine=machine_of(address, machines_by_name()))
    base.setdefault('agent', worker_launch.AGENT_KIND[saved['provider']])
    if saved.get('provider_why') == worker_launch.HIS_WORDS:
        base.setdefault('agent_why', worker_launch.HIS_WORDS)
    base.setdefault('boundary', saved.get('boundary') or boundary)
    base.setdefault('brief', saved.get('brief') or '')
    # An explicit override can designate a credential-bound host. A receipt's incidental "on" is no pin.
    if saved.get('placement_reason') and 'machine' not in base:
        if not saved.get('on'):
            return {'constraints_pending': 'explicit source placement requires a verified machine for ' + address}
        base['machine'] = saved['on']
    return base


def stalled(terms, prs, ts, apply=False, hold=False, deadline=None, rows=None, boundary=None, cwd=None, pr_holds=None):
    """Find idle/done PR sources with open work, honoring their explicit role and event hold.
    With apply each gets one nudge per NUDGE_EVERY. Unbound workers keep name-based escalation.
    """
    if hold:
        return []
    by_number = {str(p.get('number')): p for p in prs}
    seen_path = workers_path().with_name('queue-nudges.json')
    try:
        seen = json.loads(seen_path.read_text())
    except (OSError, ValueError):
        seen = {}
    out = []
    for t in terms:
        if t.get('status') not in ('done', 'idle'):
            continue
        for number in stalled_prs(t):
            pr = by_number.get(number)
            assignment = pr_assignment(pr, pr_holds or {}) if pr else None
            if not assignment:
                continue
            label, brief, why = assignment
            key = '%s#%s' % (t['address'], number)
            head = 'STALLED: %s (%s) is %s while PR #%s has open work: %s' % (
                t['address'], t.get('name'), t.get('status'), number, why)
            if apply:
                if key in seen and ts - seen[key] < NUDGE_EVERY:
                    continue
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left < 1:
                    # Out of the prompt's budget: report it, nudge on the next event (not marked seen).
                    log_line('stalled: nudge to %s for PR #%s deferred, hook budget spent' % (t['address'], number))
                    out.append(head + '; nudge deferred (hook budget)')
                    continue
                if rows is None:
                    out.append(head + '; next: ' + next_command())
                    continue
                existing = next((r for r in rows if r['label'] == label), None)
                if existing and not (existing.get('constraints_pending') and existing.get('owner') == t['address']
                                     and existing.get('state') == 'queued'):
                    continue
                constraints = source_constraints(t, rows, boundary, cwd)
                original = constraints.pop('brief', None)
                if original and not (pr_holds or {}).get(number):
                    brief = with_source_brief(brief,original)
                if existing is None:
                    refill(rows, [(label, brief)], ts, boundary)
                    existing = rows[-1]
                existing.pop('constraints_pending', None)
                existing.update(cwd=cwd, project_root=project_checkout(cwd), brief=brief, stalled_followup=True, owner=t['address'],
                                agent='claude' if t.get('agent') == 'claude-code' else 'codex')
                existing.update(constraints)
                if existing.get('constraints_pending'):
                    head += '; held: ' + existing['constraints_pending']
                else:
                    seen[key] = ts
                    head += '; queued for fleet placement'
            out.append(head)
    if apply and out and rows is not None:
        seen_path.write_text(json.dumps(seen))
    return out


def machine_activity(machines):
    """Working agents per machine name from `hc ls` (Claude or Codex, status working), or None when hc fails."""
    try:
        out = alloc.run_hc(['hc', 'ls', '--json'], capture_output=True, text=True, timeout=30)
        terms = json.loads(out.stdout).get('terminals', []) if out.returncode == 0 else None
    except Exception:  # noqa: BLE001
        return None
    if terms is None:
        return None
    counts = {name: 0 for name in machines}
    by_herdr = {m.get('herdr'): name for name, m in machines.items() if m.get('herdr')}
    for t in terms:
        if t.get('agent') in ('claude-code', 'codex') and t.get('status') == 'working':
            name = machine_of(t.get('address'), machines)
            name = by_herdr.get(name, name)          # an address carries the Herdr name, the registry its own
            if name in counts:
                counts[name] += 1
    return counts


def pause_path():
    return workers_path().with_name('queue-pause.json')


def paused():
    """Why nothing may start right now ('' when it may): `pause` set it, `resume` or its own end lifts it. A pause that
    cannot be read still holds."""
    try:
        kept = json.loads(pause_path().read_text())
        if now_ts() >= float(kept['until']):
            return ''
        until = time.strftime('%d %b %H:%M %z', time.localtime(kept['until']))
        but = '; except ' + ', '.join('#' + n for n in kept['except']) if kept.get('except') else ''
        return 'paused until %s by %s: %s%s' % (until, kept['by'], kept['reason'], but)
    except FileNotFoundError:
        return ''
    except (OSError, ValueError, KeyError, TypeError) as why:
        return 'paused: %s cannot be read (%s); `work_queue.py resume` lifts it' % (pause_path(), type(why).__name__)


HIS_PAUSE = 'a pause he ordered'


def pause_owner():
    """What holds a paused queue, for the alarm of a calm server: HIS_PAUSE for one set on his own words, else who set it."""
    try:
        kept = json.loads(pause_path().read_text())
        return HIS_PAUSE if kept.get('his') else 'pause by %s until %s' % (
            kept['by'], time.strftime('%d %b %H:%M %z', time.localtime(kept['until'])))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 'a pause that cannot be read'


def excepted():
    """The pull requests the pause of now lets start (`pause --except`), none without a pause. A row counts by its own number (row_pr), never
    by one its text names."""
    try:
        kept = json.loads(pause_path().read_text())
        return set(kept.get('except') or ()) if now_ts() < float(kept['until']) else set()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set()


def next_command():
    """What a line asks for when work waits: the command, or nothing while the queue is paused."""
    why = paused()
    return f'start nothing{" else" if excepted() else ""}, the queue is ' + why if why else 'work_queue.py check --apply'


def on_every_machine(*words):
    """The same command on each other machine of the list, side by side; the names of those that did not take it. The queue is one for all
    machines, and a pause that stood on one alone let another start its work (28 Dec 2026)."""
    def tell(m):
        try:
            return subprocess.run([*alloc.ssh_argv(m), 'python3 ~/.agents/bin/work_queue.py ' + ' '.join(map(shlex.quote, words)) + ' --here'],
                                  capture_output=True, stdin=subprocess.DEVNULL, timeout=20).returncode == 0
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
    others = [m for m in alloc.read_registry().get('machines', []) if not m.get('local') and not alloc.is_ruled_out(m)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        return [m['name'] for m, took in zip(others, pool.map(tell, others)) if not took]


def say_missed(missed, command):
    if missed:
        print(f'NOT on {", ".join(missed)}: no answer there; run `work_queue.py {command}` on it')
    return 1 if missed else 0


def pause_place(where):
    """'' when his words order a stop everywhere or on the servers, else what is wrong with a pause of every machine."""
    if not where or where & {'servers', 'all'}:
        return ''
    return 'his words name only %s, and a pause stops the queue of every machine; keep that one quiet with `machine_allocator.py sleep-order`' % ', '.join(sorted(where))


def home_machine():
    """The machine he types on when that is another one than this, '' here or when no list says so."""
    try:
        return next((m['name'] for m in alloc.read_registry().get('machines', []) if m.get('role') == 'orchestrator' and not m.get('local')), '')
    except (Exception, SystemExit):  # noqa: BLE001 - only a hint in a refusal
        return ''


def his_pause(his_words):
    """'' when he typed these words in the last 24 h and they order a stop by the whole sentence (decision_owner.his_order), else why
    this pause is not called his: only his own silences the alarm of a calm server."""
    import decision_owner
    why = 'these words order no stop'
    try:
        if decision_owner.his_stop(his_words) is not None:
            said = decision_owner.within(decision_owner.SEARCH_S, lambda: decision_owner.typed_by_him(his_words))
            order = said and decision_owner.his_order(his_words, said)
            if not said:
                home = home_machine()
                why = 'no message he typed in the last 24 h holds these words; only the messages of this machine were read' + (
                    f', so run it on {home}, where he types' if home else '')
            else:
                why = pause_place(order[0]) if order else 'the whole sentence he typed orders no stop'
    except (Exception, SystemExit):  # noqa: BLE001 - a record that cannot be read never refuses his order
        why = 'his messages cannot be read'
    return why


def cmd_pause(args):
    """Pause another's work only to protect something. Say what, and lift it when done."""
    if not args.reason.strip() or args.hours <= 0:
        print('pause needs a reason: what it protects')
        return 2
    named = [n.removeprefix('#') for n in re.split(r'[\s,]+', ' '.join(args.let or [])) if n]
    if args.let is not None and (not named or not all(re.fullmatch(r'[1-9]\d*', n) for n in named)):
        print('--except takes pull request numbers; nothing was changed')
        return 2
    named = list(dict.fromkeys(named))
    agent = bool(os.environ.get('HC_TERMINAL_ID') or os.environ.get('CLAUDECODE'))
    not_his = his_pause(args.his_words) if args.his_words else '' if args.is_his and not agent else 'nobody gave his words'
    if not_his and (args.his_words or args.is_his):
        print(f'It stands as a pause of {os.environ.get("HC_TERMINAL_ID") or "a session"}, not as his: {not_his}')
    reason = '; '.join(' '.join(t.split()) for t in (args.reason, args.protects and 'protects ' + args.protects, args.work and 'for ' + args.work,
                                                     args.lets and 'goes on: ' + args.lets) if t)[:400]
    atomic_file.write_text(pause_path(), json.dumps({'reason': reason, 'until': now_ts() + args.hours * 3600,
                                                     'by': os.environ.get('HC_TERMINAL_ID') or 'a session', 'at': now_ts(),
                                                     **({'except': named} if named else {}),
                                                     **({} if not_his else {'his': True, 'his_words': args.his_words or ''})}))
    log_line('queue ' + paused())
    print(paused())
    if named:
        mine = [r['label'] for r in alloc.read_parked() if r.get('state', 'queued') in alloc.FILLABLE and row_pr(r) in named]
        print('Queued rows it lets start now: ' + (', '.join(mine) or 'none. A row counts by its own pull request (merge-N or a row the queue made), not by a number in its name'))
    more = [] if not_his else ['--is-his']  # the mark, never his words
    return 0 if args.here else say_missed(on_every_machine('pause', '--hours', str(args.hours), reason, *more, *(['--except', *named] if named else [])), 'pause')


def cmd_resume(args):
    was = paused()
    pause_path().unlink(missing_ok=True)
    log_line('queue resumed by %s; it was %s' % (os.environ.get('HC_TERMINAL_ID') or 'a session', was or 'not paused'))
    print('the queue may start work again' + (f' (it was {was})' if was else ''))
    return 0 if args.here else say_missed(on_every_machine('resume'), 'resume')


def quota_hold(asked=False):
    """True while every subscription is at its stop: the one standing reason a machine may sit idle
    with work queued (Simon 2026-12-11: "keep working until they've done all what i asked ... except for the quota
    rules"). bin/subscription_balance.py and bin/quota_resume.py own those rules. A pause (above) holds through the same
    gate, so no path that starts work can miss it. asked: the start is a launch an agent asked for by name, which a
    pause does not hold; every other gate here does."""
    if not asked and paused():
        return True
    try:
        import quota_resume
        import session_rotate
        import subscription_balance
        if session_rotate.restart_running():
            return True  # restart-all owns every terminal now; a relaunch here would duplicate a worker
        if subscription_balance.load_subs():
            return not subscription_balance.decide()['order']
        return bool(quota_resume.soft_stop('claude')) and bool(quota_resume.soft_stop('codex'))
    except Exception:  # noqa: BLE001
        return False


def merge_lane(rows, merge_prs, cwd=None):
    """Promote every waiting row that names a PR with Simon's live merge order (machine_allocator.merge_order_prs)
    to the merge lane: priority 'high' and merge_lane set, so it sorts ahead of normal queue work and findings
    dispatches each one on any machine with a slot. Returns the promoted rows (2026-12-21: three merge-ordered PRs
    never started while unrelated queue items held the machines). This project's rows (cwd) leave the lane with their
    old priority once the order is carried out: "#2399 Mac captures" still went first a day after #2399 merged.
    merge_prs None = the ledger could not be read (machine_allocator.merge_orders): no row leaves on that."""
    lane = []
    for r in rows:
        if r.get('state', 'queued') not in alloc.FILLABLE:
            continue
        text = '%s %s' % (r.get('label') or '', (r.get('brief') or '')[:400])
        named = set(PR_IN_NAME.findall(r.get('label') or ''))  # queue labels read "merge-2072"
        if (named & set(merge_prs or ())) or alloc.classify_priority(text, merge_prs or ())[1].startswith('live merge order'):
            r.setdefault('lane_from', r.get('priority') or 'normal')
            if alloc.LEVEL_ORDER.get(r.get('priority'), 1) > alloc.LEVEL_ORDER['high']:
                r['priority'] = 'high'
            r['merge_lane'] = True
            lane.append(r)
        elif merge_prs is not None and r.get('merge_lane') and not r.get('ask_id') and cwd and r.get('cwd') == cwd:  # bin/ask_watch.py owns its rows
            r['priority'] = r.pop('lane_from', 'normal')
            del r['merge_lane']
    return lane


def findings(rows, workers, ts=None, machines=None, apply=False, work=None, loads=None, active=None, hold=False,
             boundary=None, cwd=None, merge_prs=None, ours=None, named=lambda row: True, watched=''):
    """(findings, rows, workers) at a turn boundary: a worker (its slot) idle IDLE_MIN+ minutes while an item fits
    its machine, a running row no worker took, a wait with no named step. With apply, each idle finding is fixed
    on the spot: the item is handed out (take_next) and its action line is part of the finding; a new start is left to the pass of `watched`."""
    to_pass = pass_starts(watched)
    ts = now_ts() if ts is None else ts
    machines = machines_by_name() if machines is None else machines
    out, spent = [], lru_cache(maxsize=None)(provider_hold)
    if work and needs_refill([r for r in rows if not r.get('stalled_followup')]):
        retained = {r.get('label') for r in rows if not refreshable_repair(r)}
        fresh = [offer for offer in work if offer[0] not in retained]
        if fresh:
            out.append('QUEUE EMPTY WITH OPEN WORK: every worker is done while %d item(s) need no human: %s; '
                       'the queue %s' % (len(fresh), ', '.join(w[0] for w in fresh[:6]),
                                         'is refilled with them' if apply else 'needs them: ' + next_command()))
            if apply:
                rows, added = refill(rows, fresh, ts, boundary)
                for r in rows:
                    if r['label'] in added:
                        r['cwd'] = cwd
    lane = merge_lane(rows, merge_prs, cwd)
    slots = [(addr, w['machine']) for addr, w in sorted(workers.items())
             if ts - w.get('idle_since', ts) >= IDLE_MIN * 60]
    slots += [(None, name) for name, count in sorted((active or {}).items()) if count == 0
              and name not in {machine for _, machine in slots}]
    capacity_only = not slots and (apply or active is not None)
    if capacity_only and machines:
        slots.append((None, next(iter(machines))))
    for addr, name in slots:
        offered = rows if apply else [r for r in rows if named(r)]   # a start takes any row, a report names its own
        if hold or not any(r.get('state', 'queued') in alloc.FILLABLE and not obsolete_refresh(r) for r in offered):
            break
        if apply:
            row, line, rows, workers = take_next(rows, workers, name, addr, ts, machines, loads, hold, provider_check=spent, to_pass=to_pass)
            if row is None:
                out.append('QUEUED: ' + line[6:] if line.startswith('next: ') else 'HELD: ' + line.removeprefix('held: '))
                break
            target = row['to']
            action = '; handed out, act on it now: ' + line
        else:
            if loads is None:
                loads = fleet_loads(machines, rows, ts)
            row, result, why = select(offered, machines, loads, ts, provider_check=spent)
            if row is None:
                out.append('HELD: ' + why.removeprefix('held: '))
                break
            target = result['placements'][0]['name']
            action = '; fix: work_queue.py next --machine ' + shlex.quote(name)
        head = (f'CAPACITY: {target}' if capacity_only else
                f'IDLE: {addr} on {name}' if addr else f'IDLE MACHINE: {name}')
        out.append(f'{head}; "{row["label"]}" fits {target}' + action)
    for r, _, _ in by_value(lane, ts):
        # The merge lane: every merge-ordered row launches now on any machine with headroom, idle slot or not.
        if hold or r.get('state', 'queued') not in alloc.FILLABLE:
            continue
        if apply:
            taken, line, rows, workers = take_next(rows, workers, None, None, ts, machines, loads, hold, candidates=[r], provider_check=spent, to_pass=to_pass)
            out.append(f'MERGE LANE: "{r["label"]}" ' + (f'handed out, act on it now: {line}' if taken else
                                                         line if line.startswith('next: ') else 'held: ' + line.removeprefix('held: ')))
        elif r.get('discovery_hold'):  # normalize_task refuses it, so the command would start nothing
            out.append(f'HELD IN THE MERGE LANE: "{r["label"]}": {r["discovery_hold"]}')
        else:
            out.append(f'MERGE LANE: "{r["label"]}" waits; fix: ' + next_command())
    elsewhere = {}
    for r in rows:
        if r.get('state') == 'running' and not r.get('worker') and (ts - r.get('started_at', ts)) / 60 >= IDLE_MIN:
            if ours and not ours(r):    # only a check in its own project can tell whether its source still stands
                home = r.get('project_root') or r.get('cwd') or 'an unnamed project'
                elsewhere[home] = elsewhere.get(home, 0) + 1
                continue
            if r.get('decision_id'):
                out.append(f'NOT LAUNCHED: {r["label"]}; run python3 ~/.agents/bin/work_queue.py '
                           f'launch --claim {shlex.quote(r["decision_id"])}')
                continue
            out.append('NOT LAUNCHED: %s was handed to %s %d min ago and no worker took it; launch it, then '
                       'work_queue.py started --label "%s" --worker <address>' % (
                           r['label'], r.get('to'), (ts - r['started_at']) / 60, r['label']))
        if r.get('state') == 'waiting-human' and not (r.get('on') or '').strip() and named(r):
            out.append('UNNAMED WAIT: %s waits with no named human-only step; name it (work_queue.py report '
                       '--label "%s" --status blocked --on "<step>") or requeue it' % (r['label'], r['label']))
    for r in rows:
        if r.get('state', 'queued') in alloc.FILLABLE and named(r) and brief_hold(r, ts):
            why = r['brief_refused']['reason'][:200]
            out.append('%s waits, retried within %d min: %s' % (r['label'], BRANCH_RETRY_S // 60, why))
    out += ['OTHER PROJECT: %d unlaunched row(s) belong to %s; run work_queue.py check there, launch none from here'
            % (n, home) for home, n in sorted(elsewhere.items())]
    queued = sum(1 for r in rows if r.get('state', 'queued') in alloc.FILLABLE and not obsolete_refresh(r))
    for machine in (machines or {}).values():
        line = alloc.setup_stall(machine, queued, ts)
        if line:
            out.append(line)
    return out, rows, workers


def summary(rows):
    count = {}
    for r in rows:
        count[r.get('state', 'queued')] = count.get(r.get('state', 'queued'), 0) + 1
    if not rows:
        return 'queue: empty (every item done or waiting on a named step)'
    return 'queue: ' + ', '.join('%d %s' % (n, s) for s, n in sorted(count.items()))


def parse_report(sender, text):
    """(status, on) for a worker report, or None: READY and BLOCKED wait on Simon (named by the report's first
    line), a plain done frees the worker."""
    first = ' '.join((text or '').strip().splitlines()[0].split())[:200] if text and text.strip() else ''
    if READY_RE.search(text or ''):
        return 'ready', "Simon's look: " + first
    if BLOCKED_RE.search(text or ''):
        return 'blocked', first
    if DONE_RE.search(text or ''):
        return 'done', None
    return None


def queue_report(sender, text, rows, workers):
    """parse_report for a sender that works for this queue: it holds or held a row, or it is a listed worker. A
    parent's or peer's message that says 'ready' is not a report (2026-12-22: a hook had a worker record one as
    waiting on Simon). `done, preserved:` always counts: it frees the machine of a worker launched by hand."""
    if sender in workers or any(sender in (r.get('worker'), (r.get('last_claim') or {}).get('worker')) for r in rows
                                ) or label_in(text, rows, sender) or 'done, preserved:' in (text or '').lower():
        return parse_report(sender, text)
    return None


def label_in(text, rows, worker):
    for r in rows:
        if r.get('state') == 'running' and r.get('worker') in (None, worker) and r.get('label') and r['label'].lower() in (text or '').lower():
            return r['label']
    return None


def uses_queue(payload):
    """True in a session that dispatches from the queue (its transcript calls work_queue.py or got a QUEUE NEXT line):
    the fleet-wide findings block only the orchestrator, never an unrelated session on the same machine."""
    path = str(payload.get('transcript_path') or '')
    try:
        with open(path, 'rb') as f:
            f.seek(max(0, os.path.getsize(path) - 4 * 1024 * 1024))
            tail = f.read().decode('utf-8', 'replace')
    except OSError:
        return False
    return any(m in tail for m in ('work_queue.py', 'QUEUE NEXT', 'machine_allocator.py', 'worker_launch.py'))


def queue_reminder(rows):
    """Keep priority-paused work visible without probing or dispatching inside a prompt hook."""
    # A held row is not next: `check` refuses to launch it and names it with what it waits for.
    if paused():
        return ''
    pending = by_value([r for r in rows if alloc.startable(r) and not obsolete_refresh(r)], now_ts())
    if not pending:
        return ''
    labels = '; '.join('%s (%s, %s%s): %s' % (r['label'], r.get('priority', 'normal'), r.get('state', 'queued'),
                                              ', up: ' + r['up'] if r.get('up') else '', why) for r, _, why in pending[:5])
    extra = f'; +{len(pending) - 5} queued items' if len(pending) > 5 else ''
    return ('QUEUE NEXT: ' + labels + extra + '. Run python3 ~/.agents/bin/work_queue.py check --apply now. '
            'Priority triage reorders authorized work: resume the next eligible paused item without asking '
            'Simon once higher-priority agent work drains. The command retains quota, capacity and named '
            'human-only holds.')


def home_row(r, owner):
    """A queue row as agent_roles.home reads it."""
    return dict(source='queue', owner=owner or '', pr=(named_prs(r.get('label')) or [''])[0], item=r.get('label') or '',
                next=r.get('on') or '', scope='config' if r.get('discovery_hold') == CONFIG_HOLD else '')


def report_to(row, rows, live, profile, parent):
    """{address, area} of who hears from a worker the queue starts by itself: the lead that asked for the row, else the live lead
    of its area, else the Orchestrator (`area` empty); None when there is none of them. The parent stays the verified one."""
    import agent_roles
    asked, top = row.get('asked_by') or '', parent and dict(address=parent, area='')
    if not live:
        return top
    owner = agent_roles.terminal_of(row.get('owner'))
    asked = asked or (owner if owner in live['tops'] or owner in live['subs'] else '')
    if asked in live['tops']:
        return top or dict(address=asked, area='')
    lead = asked if (live['subs'].get(asked) or {}).get('profile') == profile else ''
    if not lead:
        prs = agent_roles.pr_areas([home_row(r, r.get('worker') or r.get('owner')) for r in rows], live)
        lead = agent_roles.home(dict(home_row(row, asked), area=row.get('asked_area')), live, profile, prs)[0]
    held = live['subs'].get(lead) or {}
    return dict(address=lead, area=held['area']) if held and held['profile'] == profile else top


def handed_queue(rows):
    """(the queue rows this session is handed, its seat): bin/agent_roles.py handed decides, as for every other row. A worker
    without a seat is handed none: the queue is not its to work, and its writes are refused (2026-12-24: five workers tried)."""
    import agent_roles
    live = agent_roles.area_seats(timeout=1) if os.environ.get('HC_TERMINAL_ID') else None
    me = (live or {}).get('me') or {}
    if me.get('role') not in ('orchestrator', agent_roles.SUB):
        return [] if os.environ.get('AGENT_DELEGATED_WORKER') == '1' else rows, live
    shaped = []
    for i, r in enumerate(rows):
        bound = r.get('worker') or (r.get('owner') if agent_roles.area_of(r.get('owner'), live) else '')
        shaped.append(dict(home_row(r, bound), i=i))
    return [dict(rows[x['i']], up=x['up']) if x.get('up') else rows[x['i']]
            for x in agent_roles.handed(shaped, live)], live


def standing_elsewhere(live):
    """True when this session is the Orchestrator and the standing area is live, so the fleet steps are that area's."""
    import agent_roles
    me = (live or {}).get('me') or {}
    standing = agent_roles.load()[agent_roles.SUB].get('standing_area')
    return (me.get('role') == 'orchestrator'
            and any(s['area'] == standing and s['profile'] == me.get('profile') for s in live['subs'].values()))


def hook(payload):
    ev = payload.get('hook_event_name')
    if ev == 'UserPromptSubmit':
        deadline = time.monotonic() + PROMPT_BUDGET_S
        import obligations
        rows, workers = alloc.read_parked(), read_workers()
        out = []
        inventory = None
        checked_inventory = False
        consumed = False
        for sender, text in obligations.handoffs(str(payload.get('prompt') or '')):
            parsed = queue_report(sender, text, rows, workers)
            if not parsed:
                continue
            status, on = parsed
            if not checked_inventory:
                import worker_liveness
                result = worker_liveness.hc_json(['ls'], timeout=min(1, max(.1, deadline-time.monotonic())))
                inventory=result.get('terminals') if isinstance(result,dict) else None
                checked_inventory=True
            source = next((t for t in inventory or [] if t.get('address') == sender), {})
            alive = obligations.owner_alive(sender, inventory) is not False
            consumed = payload['asks_pass'] = True
            import scheduled_tasks
            lines, rows, workers = apply_report(rows, workers, sender, status, label_in(text, rows, sender), on,
                                                worker_alive=alive, defer=True, watched=scheduled_tasks.watched_root(),
                                                agent={'codex': 'codex', 'claude-code': 'claude'}.get(source.get('agent')))
            out += ['QUEUE NEXT (%s %s): %s' % (sender, status, ln) for ln in lines]
        prompt = str(payload.get('prompt') or '')
        if '<hc' in prompt and uses_queue(payload):     # Herdr's child-finished note is the event, not a clock
            root = obligations._root(payload.get('cwd'))
            hold = quota_hold()
            if not hold:  # a quota hold exempts every STALLED finding, so skip the slow reads behind them
                terms = agent_terminals(timeout=max(0.5, deadline - time.monotonic()),
                                        inventory=(inventory or []) if checked_inventory else None)
                idle = [t for t in terms if t.get('status') in ('done', 'idle') and stalled_prs(t)]
                prs = open_prs(root, timeout=deadline - time.monotonic()) if idle else []
                out += stalled(terms, prs, now_ts(), apply=True, deadline=deadline)
        if consumed or out:
            write(rows, workers)
        if out:
            out.append('Act on each QUEUE NEXT line in this turn (references/parallelization.md § Keep every machine '
                       'fed from one queue); relay each READY or BLOCKED report to Simon in this reply.')
        # Local queue reminders are guidance. Live refill remains an explicit check --apply action.
        mine, live = handed_queue(rows)
        lead = ((live or {}).get('me') or {}).get('role') == 'sub-orchestrator'
        if uses_queue(payload) or lead and mine:
            if (any(r.get('state', 'queued') in alloc.FILLABLE for r in mine)
                    and not consumed and not prompt.startswith('SESSION WAKE [')):
                out.append(queue_reminder(mine))
        text = obligations.quiet_context(obligations._root(payload.get('cwd')),
            str(payload.get('session_id') or ''), 'work-queue', out)
        if prompt.startswith('SESSION WAKE ['):
            # A wake is a fresh scheduling event. Never hide the same unfinished queue behind quiet_context.
            wake = ['Run python3 ~/.agents/bin/machine_allocator.py rebalance --event wake now.']
            if standing_elsewhere(live):
                wake = []  # the standing Sub-orchestrator reads the fleet and works the queue
            elif uses_queue(payload) or lead:
                # check --apply runs bin/ask_watch.py: every open ask of Simon's gets a live owner or a relaunch,
                # even with an empty queue (2026-12-21: a merge order sat ownerless for two hours between wakes).
                wake.append(paused() and 'The queue is ' + paused() + f'. Start nothing {"else " if excepted() else ""}from it.' or queue_reminder(mine) or 'Run python3 ~/.agents/bin/work_queue.py check --apply now: '
                            'it relaunches every open ask with no live owner (ORDER/ASK NOT MOVING lines).')
            text = '\n'.join(x for x in wake + [text] if x)
        return json.dumps({'hookSpecificOutput': {'hookEventName': ev, 'additionalContext': text}}) if text else ''
    return ''


def cmd_next(args):
    rows, workers = alloc.read_parked(), read_workers()
    pause = paused() if args.dry_run else ''  # a dry run looks past it; the subscription limit still holds
    read_folders(agent_terminals(timeout=10, every_label=True, unread=None), now_ts())   # who holds which branch, for the start that follows
    if pause and excepted() and take_next(copy.deepcopy(rows), copy.deepcopy(workers), args.machine, args.worker, reserve=False)[0]:
        pause = ''  # a row it lets start is next
    import scheduled_tasks
    row, line, rows, workers = take_next(rows, workers, args.machine, args.worker, reserve=not args.dry_run,
                                         hold=(quota_hold(asked=True) and QUOTA_HOLDS) if pause else None,
                                         to_pass=None if args.dry_run else pass_starts(scheduled_tasks.watched_root()))
    if not args.dry_run:
        write(rows, workers)
        args.after = scheduled_tasks.ask_pass
    if pause:
        line = f'The queue is {pause}. Nothing starts now; without the pause: {line}'
    print(json.dumps({'row': row, 'line': line, **({'paused': pause} if pause else {})}, indent=2) if args.json else line)
    return 0 if (row or line.startswith('next: ')) and not pause else 1


def claim_key(row):
    return [row.get(k) for k in ('decision_id','label','started_at')]


def owned_claims(address):
    with queue_lock():
        return [claim_key(row) for row in alloc.read_parked() if row.get('worker') == address
                and row.get('state') in ('running','waiting-human','paused')]


def transfer_owner(move):
    """Rebind the running claim under the same lock used by reports and launches."""
    source, successor = move['address'], move['successor']
    with queue_lock():
        rows, workers = alloc.read_parked(), read_workers()
        machine = alloc.machine_alias(alloc.read_registry(),move['destination'])
        if not machine:
            raise ValueError('successor queue machine unavailable')
        completed = []
        for claim in move['claims']:
            hits = [r for r in rows if claim_key(r) == claim and r.get('state') in ('running','waiting-human','paused')]
            if not hits and claim[0]:
                # report consumes the row under this same queue lock and journals
                # the exact claim before writing the queue. An absent row alone proves nothing.
                with alloc.migration_log(kinds=('queue-report',)) as (history, _):
                    done = any(event.get('t') == 'queue-report' and event.get('status') == 'done'
                               and event.get('claim') == claim and event.get('worker') == source for event in history)
                if done:
                    completed.append(claim)
                    continue
            if len(hits) != 1 or hits[0].get('worker') not in (source,successor):
                raise ValueError('original queue claim changed before successor release')
            row = hits[0]
            if row.get('worker') == successor:
                previous = row.get('handover') or {}
                if (previous.get('order'),previous.get('source_birth'),previous.get('successor_birth')) != (
                        move['sleep_order'],move['source_birth'],move['successor_birth']):
                    raise ValueError('queue claim belongs to a different handover')
            else:
                row.update(worker=successor,to=machine['name'],handover=dict(
                    order=move['sleep_order'],source=source,source_birth=move['source_birth'],
                    successor_birth=move['successor_birth'],source_supervisor=move['source_supervisor'],
                    source_supervisor_birth=move['source_supervisor_birth'],supervisor=move['native_parent'],
                    supervisor_birth=move['supervisor_birth']))
        if completed and len(completed) == len(move['claims']):
            return completed
        if not move.get('source_reused'):
            workers.pop(source,None)
        workers.pop(successor,None)
        write(rows,workers)
        return completed


def cmd_report(args):
    if args.status in ('ready', 'blocked') and not (args.on or '').strip():
        raise SystemExit('report --status %s needs --on "<the step only Simon can do>"; a block an agent can clear '
                         'is not a wait: requeue it with machine_allocator.py park --state queued' % args.status)
    rows, workers = alloc.read_parked(), read_workers()
    import scheduled_tasks
    lines, rows, workers = apply_report(rows, workers, args.worker, args.status, args.label, args.on, args.machine,
                                        watched=scheduled_tasks.watched_root())
    write(rows, workers)
    args.after = scheduled_tasks.ask_pass
    print('\n'.join(lines))
    return 0


def cmd_started(args):
    rows, workers = alloc.read_parked(), read_workers()
    hit = [r for r in rows if r.get('label') == args.label and r.get('state') == 'running'
           and (not getattr(args, 'claim', None) or r.get('decision_id') == args.claim)]
    if len(hit) > 1:
        print('ambiguous running label; bind the exact claim')
        return 1
    for r in hit:
        machines = machines_by_name()
        name = machine_of(args.worker, machines)
        actual = alloc.machine_alias({'machines': list(machines.values())}, name)
        r.update(worker=args.worker, state='running', to=(actual or {}).get('name', name))
        no_late_message(r)
        if r.get('decision_id'):
            with alloc.migration_log(history=False) as (_, append):
                append(dict(t='queue-started', decision_id=r['decision_id'], at=alloc.now(),
                            label=r['label'], actual_machine=r['to'], worker=args.worker))
    workers.pop(args.worker, None)
    write(rows, workers)
    print('started %s on %s' % (args.label, args.worker) if hit else 'no queue row labelled %s' % args.label)
    return 0 if hit else 1


def checkout_paths(row, machine, machines, translate):
    source = (alloc.machine_alias({'machines': list(machines.values())}, row['source_machine'])
              if row.get('source_machine') else None)
    exact = row.get('source_cwd') if source == machine else None
    exact = exact or translate(row.get('cwd') or os.getcwd())
    paths = [(exact, False)]
    if row.get('stalled_followup') and row.get('project_root'):
        root = translate(row['project_root'])
        if root != exact:
            paths.append((root, True))
    return paths


def verified_checkout(paths, expected, read_origin):
    import monitoring_only
    slug = monitoring_only.repo_slug(expected).lower()
    for cwd, use_root in paths:
        actual = read_origin(cwd)
        if actual and (actual == expected or slug and slug == monitoring_only.repo_slug(actual).lower()):
            return cwd, use_root
    return None


def checkout_candidate(row, machine, machines, expected_origin):
    import worker_launch
    target = None if machine.get('local') else machine['name']
    ssh_on = worker_launch.targets(target, subprocess.run)[0] if target else None
    paths = checkout_paths(row, machine, machines, lambda cwd:
                           worker_launch.destination_cwd(cwd, target, subprocess.run, ssh_on=ssh_on))
    checkout = verified_checkout(paths, expected_origin,
                                 lambda cwd: worker_launch.checkout_origin(cwd, ssh_on, subprocess.run))
    if checkout:
        return checkout
    raise ValueError('no verified checkout of the source project at ' + ', '.join(p for p, _ in paths))


# A single connection per endpoint reads distinct checkout paths using Git's own URL expansion.
# Input is JSON over stdin so queue data never becomes shell text or exceeds an argv limit.
ORIGIN_BATCH = """import json, os, signal, stat, subprocess, sys, time

class BatchExpired(BaseException):
    pass

def expired(signum, frame):
    raise BatchExpired

def read_origin(path, deadline):
    try:
        if not stat.S_ISDIR(os.stat(path).st_mode):
            return ''
    except (FileNotFoundError, NotADirectoryError):
        return ''
    except OSError:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BatchExpired
    # Let subprocess.run own the Git timeout, kill and wait without an alarm interrupting spawn.
    signal.setitimer(signal.ITIMER_REAL, 0)
    try:
        result = subprocess.run(['git', '-C', path, 'remote', 'get-url', 'origin'],
                                capture_output=True, text=True, timeout=min(3, remaining))
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    finally:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BatchExpired
        signal.setitimer(signal.ITIMER_REAL, remaining)

signal.signal(signal.SIGALRM, expired)
start = time.monotonic()
signal.setitimer(signal.ITIMER_REAL, 30)
try:
    request = json.load(sys.stdin)
    deadline = start + min(30, request['budget_seconds'])
    remaining = deadline - time.monotonic()
    if remaining > 0:
        signal.setitimer(signal.ITIMER_REAL, remaining)
        for index, path in enumerate(request['paths']):
            if time.monotonic() >= deadline:
                break
            print(json.dumps([index, read_origin(path, deadline)]), flush=True)
except BatchExpired:
    pass
except BrokenPipeError:
    os._exit(0)
finally:
    signal.setitimer(signal.ITIMER_REAL, 0)
"""


def checkout_origins(paths, ssh_on, run, deadline):
    argv = ['python3' if ssh_on else sys.executable, '-c', ORIGIN_BATCH]
    if ssh_on:
        argv = alloc.ssh_argv(ssh_on) + [shlex.join(argv)]
    paths = sorted(set(paths))
    origins = dict.fromkeys(paths)
    budget = min(30, deadline - time.monotonic())
    if budget <= 0 or not paths:
        return origins
    request = json.dumps(dict(paths=paths, budget_seconds=budget))
    try:
        result = run(argv, input=request, capture_output=True, text=True, timeout=budget)
        output = result.stdout or ''
    except subprocess.TimeoutExpired as exc:
        # communicate() retains complete output emitted before the caller lost its transport.
        output = exc.stdout or b''
        if isinstance(output, bytes):
            output = output.decode('ascii')
    for index, line in enumerate(output.splitlines(keepends=True)):
        if not line.endswith('\n'):
            break
        position, value = json.loads(line)
        if (type(position) is not int or position != index or index >= len(paths)
                or value is not None and not isinstance(value, str)):
            raise ValueError('invalid checkout origin response')
        origins[paths[index]] = value
    return origins


def folder_here(row):
    """This machine's folder for the repository of a row. A worktree that stands on another machine alone has no pull requests, author or
    origin to read here: the queue asked for one such row 210 times in a night and never started it (29 Dec 2026). The row's own folder
    comes back when nothing here has its origin, so what cannot be read still holds."""
    import boundaries
    import monitoring_only
    import obligations
    own = row.get('cwd') or row.get('project_root')
    for folder in (row.get('cwd'), row.get('project_root')):
        if folder and Path(folder).is_dir():
            return folder
    wanted = str(row.get('project_origin') or '')
    slug = monitoring_only.repo_slug(wanted).lower()
    for root in sorted(obligations.named_roots(), key=lambda p: (len(p.parts), str(p))) if own and wanted else ():
        origin = boundaries.origin(root) if root.is_dir() else ''
        if origin and (origin == wanted or slug and slug == monitoring_only.repo_slug(origin).lower()):
            return str(root)
    return own


def finish_line_launch_hold(row):
    """A previously queued merge cannot outlive its FLAG; an unflagged PR keeps the old path."""
    import finish_line_ledger
    import monitoring_only
    number=row_pr(row)
    if not number or not row.get('cwd'):
        return None
    root=Path(folder_here(row));repo=monitoring_only.origin_slug(root)
    status=finish_line_ledger.merge_status(root,repo,number,'')
    if status['state']=='clear':
        return None
    if not status.get('flag'):
        return status['reason']
    prs=open_prs(root,fresh=True)
    pr=next((p for p in prs or [] if str(p['number'])==number),None)
    if not pr:
        return 'FLAG head cannot be revalidated; keep the queued merge stopped'
    status=finish_line_ledger.merge_status(root,repo,number,pr.get('headRefOid') or '')
    if status['state']=='clear':
        return None
    if status['state']=='review' and 'Judge this current head through the finish-line flow' in (row.get('brief') or ''):
        return None
    return status['reason']


def start_reason(row, target, result):
    """Why this row goes out now and why to this machine, for whoever judges the start."""
    passed = {**result.get('refused', {}), **result.get('busy', {})}
    own = passed.pop(target, None)
    since = time.strftime('%d %b %H:%M UTC', time.gmtime(row['at'])) if row.get('at') else 'an unknown time'
    return '; '.join(['%s priority, queued since %s' % (row.get('priority') or 'normal', since),
                      f'{target} is the best ranked machine' + (f' although {own}' if own else ' and has room')]
                     + [f'not {name}: {why}' for name, why in passed.items()])


def logged(kinds, strict=False, picks_since=None):
    """Each event of the log whose line names one of these kinds, oldest first. Reads line by line: the log holds hundreds of
    megabytes. With `strict` a log that cannot be read raises. `picks_since` leaves older placement picks out unparsed."""
    import orchestrator_log
    try:
        log = open(orchestrator_log.log_path(), encoding='utf-8', errors='replace')
    except OSError:
        if strict:
            raise
        return
    pick = '{"t": "rebalance-decision", "at": "'
    oldest = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(picks_since)) if picks_since else ''
    with log:
        for line in log:
            if line.startswith(pick) and line[len(pick):len(pick) + 19] < oldest:
                continue
            if any(kind in line for kind in kinds):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row


def no_start(since):
    """Why the queue started nothing since then, as it logged it: the three most frequent reasons with their counts. '' when it started something."""
    why = Counter()
    for r in logged(('"queue-started"', '"queue-requeued"', '"queue-reconcile-result"')):
        if (log_epoch(r) or 0) >= since:
            if r['t'] == 'queue-started':
                return ''
            if (text := r.get('reason') or r.get('held')) not in (None, 'queue busy'):   # that one says only that another pass ran
                why[f"{str(r.get('label') or '')[:30]} {text[:110]}".strip()] += 1
    return '; '.join(f'{n} x {text}' for text, n in why.most_common(3)) or 'no pass gave a reason'


def automatic_starts():
    """Each worker the queue started without an agent's own command, oldest first, from the event log. A launch that was
    given back to the queue before any worker ran is none."""
    placed, workers, returned = {}, {}, set()
    for r in logged(('"queue-launch-placement"', '"queue-started"', '"queue-requeued"')):
        kind, claim = r.get('t'), r.get('decision_id')
        if not claim:
            continue
        if kind == 'queue-launch-placement' and r.get('path'):
            placed[claim] = r
        elif kind == 'queue-started':
            workers[claim] = r.get('worker')
        elif kind == 'queue-requeued':
            returned.add(claim)
    return [dict({k: r.get(k) for k in ('at', 'path', 'label', 'reason')}, machine=r.get('to'), worker=workers.get(claim))
            for claim, r in placed.items() if claim in workers or claim not in returned]


def cmd_starts(args):
    if args.tasks or args.counts:
        tasks = task_report(args.hours)
        trial = {} if args.tasks or 'unread' in tasks else trial_counts()
        if args.json:
            print(json.dumps(dict(tasks, totals=task_totals(tasks)) if args.tasks else dict(trial, tasks=task_totals(tasks)), indent=2))
        else:
            print('\n'.join(task_lines(tasks) if args.tasks else (counts_lines(trial) if trial else ['the event log is unread']) + totals_lines(tasks)))
        return 0
    rows, seen = automatic_starts(), Counter()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for r in rows:
        seen[r['path']] += 1
        print(' | '.join([r['at'], '%s #%d' % (r['path'], seen[r['path']]), r['label'], r['machine'],
                          r['worker'] or 'worker not confirmed', r['reason'] or 'no reason recorded']))
    if not rows:
        print('no automatic start on record')
    return 0


def prepare_launch(args):
    """Revalidate a claimed row and run its single reserved launch through the normal worker entry point."""
    import worker_launch
    rows = alloc.read_parked()
    row = next((r for r in rows if r.get('decision_id') == args.claim and r.get('state') == 'running'), None)
    if not row or row.get('worker'):
        print('claim is no longer awaiting launch')
        return 1
    flag_hold=finish_line_launch_hold(row)
    if flag_hold:
        if not row.get('launch_attempted'):
            return release_claim(rows,row,flag_hold)
        print(flag_hold)
        return 1
    parent = None
    if os.environ.get('AGENT_FLEET_CLOCK_EVENT') == '1':
        import scheduled_tasks
        parent = scheduled_tasks.observer_parent(Path.cwd(),row.get('event_session'))
        if not parent:
            if not row.get('launch_attempted'):
                return release_claim(rows,row,'clock-triggered claim has no verified native orchestrator parent')
            print('clock-triggered claim has no verified native orchestrator parent')
            return 1
    name = worker_name(row['label'], args.claim)
    address, why = terminal_for_row(row, getattr(args, 'terms', None) or (), {r.get('worker') for r in rows})
    if address:
        bind_row(row, address, why)
        write(rows)
        print('BOUND: "%s" to live worker %s (%s); no second launch' % (row['label'], address, why))
        return 0
    pr = PR_ROW.match(row['label'])
    near = folder_here(row) or os.getcwd()
    asked = ([pr.group(1)] if pr else named_prs(name), name, row.get('brief'), getattr(args, 'terms', None))
    ours = (parent, os.environ.get('HC_TERMINAL_ID'))
    # Its own folder names the worktree, the one here names the repository: a far folder alone took a live holder for another project's.
    held = writer_conflict(*asked, row.get('cwd'), ours) or near != row.get('cwd') and writer_conflict(*asked, near, ours)
    if held and not row.get('launch_attempted'):
        # Back to the queue until that worker ends; binding a busy worker to a second row would complete both rows.
        return release_claim(rows, row, 'Branch held: ' + held)
    if row.get('launch_attempted'):
        print(f'Check terminal {name} on {row.get("to")}. If live, bind its address with '
              f'work_queue.py started --label {shlex.quote(row["label"])} --worker ADDRESS. '
              f'After verifying it is absent, run work_queue.py reclaim --claim {args.claim} --confirmed-absent.')
        return 1
    clean_generated_source(row)
    machines = machines_by_name()
    ts = now_ts()
    by_itself, crowded = bool(getattr(args, 'path', None)), {}
    number = row_about(row)
    if by_itself and number and row.get('cwd'):
        prs = open_prs(near, timeout=4)
        wait = pr_waits(near, [number], [p['number'] for p in prs], strict=True).get(str(number))
        if not wait and own_pick(row):
            pr = next((p for p in prs if str(p['number']) == str(number)), {})
            wait = MERGE_WORD if pr and wants_word(near, [pr]) else YOUNG_PULL if young(pr) and not owner_gone(number, known_prs(), str(near)) else branch_in_use(near, pr.get('headRefName'), getattr(args, 'terms', None), machines)
        if wait:
            return release_claim(rows, row, wait)
    root = near
    known, others = refresh_prs(row, root, ts, 4), [r for r in rows if r is not row]
    prs, unread = in_work(getattr(args, 'terms', None), others, ts, root, known, row.get('label'))
    path = alloc.reservations_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        clear_claim_reservation(row)  # replace an interrupted pre-start reservation before scoring
        loads = fleet_loads(machines, [r for r in rows if r is not row], ts)
        pending = dict(row, state='queued')
        import boundaries
        expected = boundaries.origin(row.get('project_root') or near) or boundaries.origin(near)
        result, reason, excluded = None, 'source project origin unavailable', {}
        while expected:
            pending['_unavailable_checkouts'] = excluded
            _, result, reason = select([pending], machines, loads, ts)
            if not result:
                break
            p = result['placements'][0]
            try:
                launch_cwd, use_root = checkout_candidate(row, machines[p['name']], machines, expected)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                excluded[p['name']] = str(exc)
                continue
            row.update(to=p['name'], platform=result['platform'])
            alloc.reserve([p], ts, dict(row, worker_name=name), row['label'])
            break
    if not result:
        return release_claim(rows, row, '; '.join([reason or 'no machine takes it', *(f'{n}: {why}' for n, why in crowded.items())]))
    result['refused'] = {**result.get('refused', {}), **crowded}
    value = value_of(row, known, lead_order(ts), ts)[1]
    evidence = dict(prs_in_work=None if unread else len(prs), value=value, past_queue=row.get('past_queue'),
                    in_value_order=not worth_more(row, others, ts, known, leads_in(getattr(args, 'terms', None) or ())))
    with alloc.migration_log(history=False) as (_, append):
        append(dict(t='queue-launch-placement', decision_id=args.claim, at=alloc.now(), label=row['label'], far=bool(row.get('cwd')) and near != row['cwd'], waited_s=int(ts - (row.get('at') or ts)),
                    to=p['name'], unavailable_checkouts=excluded, load_before=alloc.load_snapshot(loads),
                    predicted_load_after=alloc.predicted_loads(list(machines.values()), loads, p['name']),
                    path=getattr(args, 'path', None), reason=start_reason(row, p['name'], result) + '; ' + value, **evidence))
    told = report_to(row, rows, getattr(args, 'live', None), boundaries.profile_of(expected, near), parent) if parent or by_itself and row.get('asked_by') else None
    if told:
        row['reports_to'] = told['address']
    write(rows)
    import worker_launch
    agent = result['agent']
    pinned, pinned_why = worker_launch.row_pin(row)
    listed = worker_launch.agent_setup.worker_provider_order()
    launch_args = argparse.Namespace(name=name, on='here' if p['local'] else p['name'],
                                     cwd=launch_cwd, boundary=row['boundary'],
                                     needs=row.get('platform') or ('macos' if row.get('where') == 'mac' else 'any'),
                                     priority=row['priority'], label=row['label'], reason=None, parent=parent, job=row.get('size'), role=row.get('role'), task_tier=row.get('task_tier'),
                                     wait=getattr(args, 'wait', 60), setup=False, brief=re.sub(r'^\s*Provider: \w+\s*\n', '', row.get('brief') or row['label']),
                                     queue_constraints={k: row[k] for k in PLACEMENT_FIELDS
                                                        if k in row and (pinned or k not in ('agent', 'agent_why'))})
    launch_args.box_stops = worker_launch.box_stops(list(machines.values()), loads, p['name'], pending)
    picked = next(p for p, kind in worker_launch.AGENT_KIND.items() if kind == agent)
    if pinned or not listed:   # the row keeps one, or no order stands: the pick is the start
        launch_args.required_provider = picked
        launch_args.provider_why = pinned_why or "no standing order: the chat's own provider"
    else:   # the launch tries the balance like a direct one, without those the pick found no room or quota for
        launch_args.passed_over = (listed[:listed.index(picked)] if picked in listed else []) + [
            p for p in listed if p != picked and provider_hold(worker_launch.AGENT_KIND[p])]
    launch_args.placement_evidence = dict(task={k: row.get(k) for k in ('boundary', 'kind', 'size', 'stage', 'priority')},
                                          load_before=alloc.load_snapshot(loads), refused=result.get('refused', {}), busy=result.get('busy', {}), **evidence)
    launch_args.report_to = told
    if parent:
        launch_args.observer_scope=(str(Path.cwd()),row.get('event_session'))
    if use_root:
        launch_args.brief += ('\nYou are in the verified project root. Before editing, prepare your own isolated '
                              'worktree for the named PR and verify its current branch and head.')
    return launch_args, p


@contextmanager
def launch_lock(claim):
    key = hashlib.sha256(claim.encode()).hexdigest()
    path = workers_path().with_name('queue-launch-locks')
    path.mkdir(parents=True, exist_ok=True)
    with (path / key).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def shut_path():
    return Path(str(workers_path()) + '.shut')


def machine_says(launch_args, claim):
    """('' or why the picked machine has no place, what ends its hold). bin/config_rooms.py asks the machine itself, once its profile is `on`;
    a machine that said no is left out of the next picks for 10 minutes."""
    nothing = lambda: None  # noqa: E731
    try:
        import boundaries
        import config_rooms
        row = next((r for r in alloc.read_parked() if r.get('decision_id') == claim), None)
        machine = machines_by_name().get((row or {}).get('to'))
        near = folder_here(row) if row and row.get('cwd') and config_rooms.on_for() else None
        profile = boundaries.profile_of(boundaries.origin(near), near) if near else None
        if not machine or not profile:
            return '', nothing
        why, done = config_rooms.place_for(claim, 'codex' if row.get('agent') == 'codex' else 'claude', profile, machine)
        if why:
            shut = {k: v for k, v in shut_machines().items() if v > now_ts()}
            atomic_file.write_text(shut_path(), json.dumps({**shut, machine['name']: now_ts() + 600}))
        return why, done
    except Exception:  # noqa: BLE001 - the second look never stops a start that the queue may make
        return '', nothing


def shut_machines():
    try:
        return json.loads(shut_path().read_text())
    except (OSError, ValueError):
        return {}


def cmd_launch(args):
    """Serialize a given native launch while letting unrelated queue writers proceed during startup."""
    import worker_launch
    if paused() and not any(r.get('decision_id') == args.claim and passes_pause(r) for r in alloc.read_parked()):
        print('not launched: the queue is ' + paused())
        return 75
    with launch_lock(args.claim):
        if not hasattr(args, 'terms'):
            args.terms = agent_terminals(timeout=10, every_label=True, unread=None)   # read before the queue lock: hc ls can take seconds
        if not hasattr(args, 'live'):   # by hand too: 31 Dec 2026 a config lead launched a PR's claim and stood as that worker's lead
            import agent_roles
            args.live = agent_roles.seats(timeout=5)   # and so are the leads, for who hears from the worker
        with queue_lock():
            prepared = prepare_launch(args)
        if isinstance(prepared, int):
            return prepared
        launch_args, placement = prepared
        attempted = []   # this launch's own: a refused start goes on to the next provider
        def before_start():
            with queue_lock():
                rows = alloc.read_parked()
                row = next((r for r in rows if r.get('decision_id') == args.claim), None)
                if not row or row.get('state') != 'running' or row.get('worker') or row.get('launch_attempted') and not attempted:
                    raise ValueError('claim changed before launch')
                attempted.append(True)
                row['launch_attempted'] = True
                row.pop('gone_since', None)   # the grace period restarts with the launch
                write(rows)
        refused, place_done = machine_says(launch_args, args.claim)
        try:
            if refused:
                raise ValueError(refused)
            options={'placement':placement,'before_start':before_start}
            if getattr(launch_args,'observer_scope',None):
                options['parent_scope']=launch_args.observer_scope
            rc, started = worker_launch.launch(launch_args, **options)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            rc, started = 1, {'error': str(exc)}
        place_done()
        with queue_lock():
            rows = alloc.read_parked()
            row = next((r for r in rows if r.get('decision_id') == args.claim), None)
            if not row or row.get('worker') or row.get('state') != 'running':
                print('claim has already changed; preserving the current queue state')
                return 1
            if rc == 0 and started.get('address'):
                if started.get('provider') in worker_launch.AGENT_KIND:
                    row['agent'] = worker_launch.AGENT_KIND[started['provider']]
                    write(rows)
                return cmd_started(argparse.Namespace(label=row['label'], worker=started['address'], claim=args.claim))
            if not row.get('launch_attempted'):
                return release_claim(rows, row, started.get('error') or str(started))
            print(f'Launch outcome needs verification for {launch_args.name}: {started}. '
                  f'Run work_queue.py launch --claim {args.claim} for recovery instructions.')
            return rc or 1


def clear_claim_reservation(row):
    """Caller owns the reservations lock and has established no native start for this claim."""
    key = row['decision_id']
    worker_name_ = worker_name(row['label'], key)
    held = alloc._rows(now_ts())
    kept = [r for r in held if not (r.get('label') == row['label'] and
            (r.get('task') or {}).get('decision_id') == key and (r.get('task') or {}).get('worker_name') == worker_name_)]
    if len(kept) != len(held):
        alloc._write_rows(alloc.reservations_path(), kept)


def release_claim(rows, row, reason, aside=True):
    decision_id = row['decision_id']
    drop_reservation(row)
    with alloc.migration_log(history=False) as (_, append):
        append(dict(t='queue-requeued', at=alloc.now(), decision_id=decision_id, label=row['label'], reason=reason))
    clear_claim(row)
    if asked_by_name(row):
        row['not_started'] = str(reason)[:300]
    if aside:
        # Whatever refused it: other rows use the free slot until it is asked again.
        prior = row.get('brief_refused') or {}
        same = prior.get('brief') == brief_digest(row)
        row['brief_refused'] = {'at': now_ts(), 'reason': str(reason)[:300], 'brief': brief_digest(row),
                                'tries': prior.get('tries', 1) + 1 if same else 1}
    write(rows)
    print(f'{row["label"]} returned to queue: {reason}')
    return 1


def clear_claim(row):
    row.update(state='queued', worker=None)
    for key in ('decision_id', 'started_at', 'to', 'launch_attempted', 'event_headroom', 'hand_claim', 'gone_since',
                'bound_at', 'bound_by', 'reports_to'):
        row.pop(key, None)


def brief_digest(row):
    return hashlib.sha256((row.get('brief') or '').encode()).hexdigest()[:16]


BRANCH_RETRY_S = 5 * 60  # a branch frees the moment its worker ends: never doubled


def brief_hold(row, ts):
    """The short time a refused start steps aside for the rows behind it."""
    refused = row.get('brief_refused') or {}
    if refused and refused.get('brief') in (None, '', brief_digest(row)) and ts - refused['at'] < BRANCH_RETRY_S:
        return refused['reason'][:160]
    return None


DEAD_TERMINAL = ('exited', 'ended', 'dead')


def target_inventory(target):
    """The live Herdr terminal list on a claim's target machine, or None when it cannot be read completely. A terminal a
    person opened has no name; it is read by its address and holds no claim, because every launch names its own."""
    if not target or not (target.get('local') or target.get('herdr')):
        return None
    cmd = ['hc', 'ls', '--json']
    if not target.get('local'):
        cmd = ['hc', 'exec', '--on', target['herdr'], *cmd]
    try:
        proc = alloc.run_hc(cmd, capture_output=True, text=True, timeout=10, check=True)
        terms = json.loads(proc.stdout)['terminals']
        if not isinstance(terms, list) or not all(isinstance(t, dict) and t.get('address') for t in terms):
            raise ValueError('incomplete terminal inventory')
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return None
    return terms


def claim_present(row, claim, terms):
    """True while a live terminal carries this claim's name, the current one or the pre-2026-12-21 slug name."""
    names = {worker_name(row['label'], claim), slug(row['label']) + '-' + claim[:10]}
    return any(t.get('name') in names and t.get('state') not in DEAD_TERMINAL for t in terms)


def unbound_attempts(rows):
    return [r for r in rows if r.get('state') == 'running' and not r.get('worker') and r.get('launch_attempted')
            and r.get('decision_id')]


# One live worker per queue row. A row is owned by a live terminal that carries its name (the hand name or the
# queue's <name>-<claim> name), its queue.label, its merge PR, or its brief (text or brief file). Every launch path
# asks this first: a worker_launch.py hand launch claims the row, and `launch --claim`, `check` and `reconcile`
# bind a found owner instead of starting a second copy (2026-12-21: team-testers-split parked, launched by hand as
# asus/t64 without claiming the row, then launched again from the row as t17d: #2624 and #2625 built the same
# change; #2561's claim sat unbound beside the hand relaunch merge-2561).
CLAIM_SUFFIX = re.compile(r'-[0-9a-f]{10}$')
BRIEF_KEY_CHARS = 200
BRIEF_KEY_MIN = 40      # shorter briefs ("Simon: \"pip tests\"") match too much; the name and label still match
HAND_CLAIM_S = IDLE_MIN * 60
OPEN_ROW_STATES = ('queued', 'paused', 'running', 'waiting-human', 'waiting-parent')
GENERATED_ROW = ('refilled', 'source_id', 'stalled_followup', 'ask_id')


def _collapse(text):
    return re.sub(r'\s+', ' ', text or '').strip()


@lru_cache(maxsize=1024)
def brief_key(brief):
    """The row brief's leading text, as a worker's launch brief carries it, or '' when too short to identify."""
    import agent_setup
    import worker_launch
    text = agent_setup.worker_task_text(worker_launch.task_brief(brief or ''))
    text = re.sub(r'^\s*Provider: \w+\s*\n', '', text)
    key = _collapse(text)[:BRIEF_KEY_CHARS]
    return key if len(key) >= BRIEF_KEY_MIN else ''


@lru_cache(maxsize=256)   # reads the files a brief names; bind_live_owners asks for every row and chat, and starts it afresh
def launch_brief_text(brief):
    """(collapsed text, brief-file stems) of a launch brief: its own text, inlined files and named local files."""
    import worker_launch
    head = worker_launch.task_brief(brief or '')
    stems = {slug(Path(p).stem) for p in worker_launch.BRIEF_FILE.findall(head)}
    try:
        files = [text for _, text in worker_launch.brief_files(head)]
    except ValueError:
        files = []
    return _collapse('\n'.join([head] + files)), stems


def owns_row(row, name='', labels=None, brief=None):
    """The reason a terminal or hand launch (name, native labels, launch brief) is this row's worker, or None."""
    label = row.get('label') or ''
    key = slug(label)
    name = str(name or '')
    if name and (slug(name) == key or (CLAIM_SUFFIX.search(name) and
                                       name[:-11] == worker_name(label, '0' * 10)[:-11])):
        return 'name %s' % name
    labels = labels if isinstance(labels, dict) else {}
    if labels.get('queue.label') and slug(str(labels['queue.label'])) == key:
        return 'label queue.label=%s' % labels['queue.label']
    if label.lower().startswith('merge') or re.search(r'\bmerge\b', label, re.I):
        pr = next(iter(ask_watch.PR_RE.findall(label)), '')
        if ask_watch.merge_terminal(pr, name, labels):
            return 'merge PR #%s' % pr
    # Generated rows share template text ("Inspect failing checks ...") and a stalled follow-up carries its source
    # worker's brief, so only a hand-written row (machine_allocator.py park, a pasted brief) matches by brief.
    if brief and not any(row.get(k) for k in GENERATED_ROW):
        text, stems = launch_brief_text(brief)
        if key in stems:
            return 'brief file %s' % key
        row_key = brief_key(row.get('brief'))
        if row_key and row_key in text:
            return 'brief text'
    return None


HELPER_NAME = re.compile(r'(?:sec|security|judge|review|reviewer|verify|check|audit|capture|shots?|watch|walk|ob)-'
                         r'(?!.*(?:fix|build|finish|rebase|merge))')  # by its first word: pr2589-review-fix writes
# The PR a writer's name claims: pr-N, #N, or a work verb beside N. Any other number is a year, a ticket or a count.
WORK = r'(?:finish|fix|merge|land|rebase|resume|ship|build|work|continue|repair|resolve|update|catchup|rework|address)'
WRITER_PR = re.compile(r'(?:\bpr-?|#)(\d{3,5})(?!\d)|\b' + WORK + r'-(?!20[23]\d\b)(\d{3,5})(?!\d)|'
                       r'(?<!\d)(?!20[23]\d\b)(\d{3,5})-' + WORK + r'\b')
PR_ROW = re.compile(r'(?:Repair prerequisites for )?#(\d{3,5})\b')


def repo_name(path) -> str:
    """The repository a checkout path belongs to: a worktree's own link when readable here, else the path's shape.
    One pass asks for the same few folders thousands of times, so an answer stands for a minute."""
    return repo_named(str(path or ''), int(time.monotonic() // 60))


@lru_cache(maxsize=4096)
def repo_named(path, _minute):
    path = re.sub(r'/\.claude/worktrees/.*', '', path.rstrip('/'))
    if not path:
        return ''
    try:  # a linked worktree's .git file reads "gitdir: <main>/.git/worktrees/<name>"
        path = re.sub(r'/\.git/worktrees/.*', '', (Path(path) / '.git').read_text().split('gitdir: ')[-1].strip())
    except (OSError, ValueError):
        pass
    return path.rsplit('/', 1)[-1]


def other_repo(a, b) -> bool:
    """True when two checkout paths clearly belong to different repositories, so equal PR numbers mean nothing."""
    a, b = repo_name(a), repo_name(b)
    return bool(a and b) and a not in b and b not in a


def named_prs(name) -> list:
    return [next(filter(None, m)) for m in WRITER_PR.findall(name or '')]


def holds_no_branch(term) -> bool:
    """A finished or superseded terminal, or a read-only helper by native queue.role or by name."""
    labels = term.get('labels') if isinstance(term.get('labels'), dict) else {}
    return bool(term.get('state', 'live') not in ('live', None) or HELPER_NAME.match(term.get('name') or '')
                or labels.get('queue.role') in ('verifier', 'reviewer', 'helper', 'capture')
                or labels.get('queue.state') == 'superseded')


def pr_holder(numbers, terms, cwd=None, skip=()):
    """(address, number) of the live worker whose branch a second writer on one of these PRs would edit, or None.
    Read-only helpers, by native queue.role or by name, and superseded workers hold no branch. WHY: 2026-12-22, seven
    seconds after finish-2630 was relaunched, the generated row "#2630 ..." started pr-2630-...; it edited the live
    worker's worktree and exited with uncommitted edits."""
    ts = now_ts()
    places, known = folders(ts) if terms else {}, known_prs() if terms else {}
    for t in with_unlisted(terms, places):
        address, labels, name = t.get('address'), t.get('labels'), t.get('name') or ''
        labels = labels if isinstance(labels, dict) else {}
        if not address or address in skip or holds_no_branch(t) or other_repo(cwd, t.get('cwd')):
            continue
        held = [str(labels['queue.pr'])] if labels.get('queue.pr') else list(named_prs(name))
        place = places.get(address) or {}
        if labels.get('role') not in SEATS and (at_work(t) or ts - place.get('at', 0) <= OWNED_S):   # the name says an older task
            held += [what for kind, what in filter(None, [folder_work(place, known)]) if kind == 'pr']
        for number in numbers:
            if number in held:
                return address, number
    return None


def reported_prs(root) -> dict:
    """{PR number: [addresses, newest report first]} from the workers' own hand-off reports in this project."""
    out = {}
    try:
        lines = record_sync.lines(root, 'obligations', errors='replace')  # this machine's workers
    except OSError:
        return out
    for line in reversed(lines):
        if '"handoff"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('t') == 'open' and row.get('source') == 'handoff' and row.get('pr') and row.get('from'):
            seen = out.setdefault(str(row['pr']), [])
            if row['from'] not in seen:
                seen.append(row['from'])
    return out


def worker_prs(name, labels, brief, address, numbers, reports) -> list:
    """Which of these PRs a worker holds, the one answer for a relayed order and a restart: every PR its label or name
    carries, every PR it reported on itself, and the only one its own brief names. Two or more in the brief alone is no
    proof of which it writes to. WHY: finish-2629 also held #2708, which only its report said (23 Dec 2026)."""
    import worker_launch
    labels = labels if isinstance(labels, dict) else {}
    numbers = [str(n) for n in numbers]
    named = [str(labels['queue.pr'])] if labels.get('queue.pr') else named_prs(name)
    said = re.compile(r'(?:#|/pull/|\bPR\s*)(\d+)', re.I).findall(worker_launch.task_brief(brief or ''))
    alone = {n for n in said if n in numbers}
    return [n for n in numbers if n in named or re.search(r'(?<!\d)%s(?!\d)' % n, name or '')
            or address in reports.get(n, ()) or alone == {n}]


def pr_worker(number, terms, root, skip=()):
    """The live worker that holds this PR, for work already under way: pr_holder's name or label, else its own newest
    report, else its brief. A launch check keeps pr_holder alone, so a mention never refuses a new writer."""
    held = pr_holder([str(number)], terms, str(root), skip)
    if held:
        return held[0]
    reports = reported_prs(root)
    order = {a: i for i, a in enumerate(reports.get(str(number), ()))}
    live = [t for t in terms or () if t.get('address') and t['address'] not in skip and not holds_no_branch(t)
            and not other_repo(str(root), t.get('cwd'))]
    for t in sorted(live, key=lambda t: order.get(t['address'], len(order))):
        if worker_prs(t.get('name'), t.get('labels'), launch_receipt_brief(t['address']), t['address'], [number], reports):
            return t['address']
    return None


CHECKOUT = re.compile(r'/\.claude/worktrees/([\w.-]+)')
ITS = r'(?:(?:the|your|this)\s+)?'
WORKS_IN = re.compile(r'^\W*(?:work(?:s|ing)?(?: only)? in|' + ITS + r'(?:worktree|checkout|repo))\b(?: is| at)?\s*:?\s*' + ITS
                      + r'(?:(?:worktree|checkout|repo)\b\s*:?\s*)?`?([^\s`,;]+)', re.I | re.M)
ON_BRANCH = re.compile(r'^\W*(?:work(?:s|ing)?(?: only)? on\s+)?' + ITS + r'branch\b(?: is)?\s*(:?)\s*`?([^\s`,;()]+)', re.I | re.M)


def checkouts(brief, cwd=None) -> set:
    """The worktree or branch a launch says it works in: its directory, and an explicit "Work in", "Worktree:",
    "Repo:" or "Branch:" line of the brief's own text. A path the brief only mentions ("do not edit ...") is not its checkout."""
    import worker_launch
    names, own = set(), worker_launch.task_brief(brief) if brief else ''
    for path in filter(None, map(CHECKOUT.search, WORKS_IN.findall(own))):
        names.add(path.group(1))
    for colon, text in ON_BRANCH.findall(own):
        # A name with a slash, or after "Branch:" one with a hyphen; "n/a", "w/o" and "none" are no branch.
        if (re.fullmatch(r'[\w.-]{2,}/[\w./-]{2,}', text) or colon and re.fullmatch(r'\w[\w.]*(?:-[\w.]+)+', text)) \
                and text.lower().rstrip('.') not in ('and/or', 'read-only'):
            names.add(text)
    path = CHECKOUT.search(str(cwd or ''))
    if path:
        names.add(path.group(1))
    elif cwd and (Path(cwd) / '.git').is_file():  # a linked worktree kept anywhere
        names.add(Path(cwd).name)
    names = {n.strip('.').lower() for n in names}
    return {n for n in names if n and not re.fullmatch(r'(?:origin/)?(?:main|master|dev|develop)', n)}


def checkout_holder(brief, terms, cwd=None, skip=()):
    """(address, checkout) of the live writer whose launch brief or directory is a worktree or branch this launch uses."""
    wanted, ts = checkouts(brief, cwd), now_ts()
    places = folders(ts) if wanted and terms else {}
    for t in with_unlisted(terms, places) if wanted else ():
        address = t.get('address')
        if not address or address in skip or holds_no_branch(t) or other_repo(cwd, t.get('cwd')):
            continue
        place, now_in = places.get(address) or {}, set()
        if place.get('folder') and (at_work(t) or ts - place['at'] <= OWNED_S):
            now_in = {Path(place['folder']).name.lower(), str(place.get('branch') or '').lower()}
        both = wanted & (checkouts(launch_receipt_brief(address), t.get('cwd')) | now_in)
        if both:
            return address, min(both)
    return None


def writer_conflict(numbers, name, brief, terms, cwd=None, skip=()):
    """Why starting this writer would put two on one branch, or None. A read-only helper is never one."""
    if HELPER_NAME.match(name or ''):
        return None
    holder = pr_holder(numbers, terms, cwd, skip)
    if holder:
        return ('live worker %s holds the branch of PR #%s; message it with hc send, or name a read-only helper '
                'verify-%s-<what>' % (holder[0], holder[1], holder[1]))
    holder = checkout_holder(brief, terms, cwd, skip)
    return holder and ('live worker %s works in %s, which this launch uses; message it with hc send, give this worker '
                       'its own worktree, or name a read-only helper verify-<what>' % holder)


def launch_receipt_brief(address):
    """The brief a worker_launch.py receipt recorded for this terminal address (local receipts only), or None."""
    import worker_launch
    try:
        return json.loads(worker_launch.receipt_path(address).read_text()).get('brief')
    except (OSError, ValueError, AttributeError):
        return None


def terminal_for_row(row, terms, taken=(), receipts=None):
    """(address, reason) of the live terminal already working this row, or (None, None)."""
    receipts = {} if receipts is None else receipts
    for t in terms or ():
        address = t.get('address') or t.get('name')
        if not address or address in taken or t.get('state', 'live') not in ('live', None):
            continue
        if address not in receipts:
            receipts[address] = launch_receipt_brief(address)
        why = owns_row(row, t.get('name'), t.get('labels'), receipts[address])
        if why:
            return address, why
    return None, None


MAYBE_STARTED = 'maybe started'


def bind_row(row, address, why, ts=None, machines=None):
    """Bind a row to the live worker already doing it, journalled like a started claim."""
    machines = machines_by_name() if machines is None else machines
    name = machine_of(address, machines)
    actual = alloc.machine_alias({'machines': list(machines.values())}, name)
    row.pop('hand_claim', None)
    no_late_message(row)
    if str(row.get('discovery_hold')).startswith(MAYBE_STARTED):
        row.pop('discovery_hold')   # the worker was found
    row.update(state='running', worker=address, to=(actual or {}).get('name', name), bound_at=now_ts() if ts is None else ts,
               bound_by=why)
    with alloc.migration_log(history=False) as (_, append):
        append(dict(t='queue-started' if row.get('decision_id') else 'queue-bound', decision_id=row.get('decision_id'),
                    at=alloc.now(), label=row['label'], actual_machine=row['to'], worker=address, bound_by=why))


def bind_live_owners(rows, terms, ts=None, apply=True, machines=None):
    """Bind every unowned row (queued, or a claim not yet launched) to the live terminal already doing it.
    Returns one line per row found; with apply False the rows are left as they are."""
    if not terms:
        return []
    launch_brief_text.cache_clear()   # a file may have changed since the last pass
    taken, leads = {r.get('worker') for r in rows if r.get('worker')}, leads_in(terms)
    receipts, out = {}, []
    for r in rows:
        # A row whose owner is a worker is a follow-up for it (take_next sends it there); a waiting-human
        # row's worker already reported and waits on Simon.
        if r.get('worker') or follows_up(r, leads) or r.get('state', 'queued') not in ('queued', 'running'):
            continue
        address, why = terminal_for_row(r, terms, taken, receipts)
        if not address:
            continue
        taken.add(address)
        if apply:
            bind_row(r, address, why, ts, machines)
            out.append('BOUND: "%s" to live worker %s (%s); no second launch' % (r['label'], address, why))
        else:
            out.append('OWNED: "%s" is worked by live worker %s (%s); bind it: %s'
                       % (r['label'], address, why, next_command()))
    return out



def asked_by_name(row):
    """A row a named launch left behind: a pause stops automatic starts, never this one. enqueue_busy_launch has always
    marked its rows auto_launch, so rows from before this rule carry the mark too."""
    return bool(row.get('auto_launch'))


def goes_first(row):
    """What starts on a plan that is used too fast (alloc.plan_ahead): live and high work, a fault on money or access and whatever else was put past the
    queue with its reason, and what he ordered: by name, with his merge word, or typed as an ask."""
    return asked_by_name(row) or row.get('priority') in ('live', 'high') or any(row.get(k) for k in ('past_queue', 'merge_lane', 'typed'))


def passes_pause(row):
    """What a pause lets start: a launch asked for by name, and a row of a pull request the pause excepts."""
    return asked_by_name(row) or row_pr(row) in excepted()


def no_late_message(row):
    """It has a worker, or may have one: "not started" would be false. Its caller stays on the row, for the report."""
    row.pop('asked_at', None)
    row.pop('told_late', None)


def _mark(row, job):
    if row.get('asked_by') != job.get('asked_by'):
        no_late_message(row)
        row.pop('asked_area', None)
    row.setdefault('asked_at', now_ts())
    row.update(auto_launch=True, asked_by=job.get('asked_by'), asked_area=job.get('asked_area') or row.get('asked_area') or '',
               not_started=job.get('not_started'))
    if job.get('agent_why'):
        row.update(agent=job['agent'], agent_why=job['agent_why'])
    if job.get('past_queue'):
        row.update(past_queue=job['past_queue'], **({'priority': 'live'} if job['past_queue'] in BREAKS else {}))


def mark_asked(label, job):
    """A named launch claimed this waiting row and found no room: the row is now one an agent asked for.
    Returns the row's state."""
    with queue_lock():
        rows = alloc.read_parked()
        row = next((r for r in rows if r.get('label') == label and r.get('state', 'queued') in ('queued', 'paused')), None)
        if not row:
            return 'queued'
        if row.get('state', 'queued') == 'queued':
            _mark(row, job)
            write(rows)
        return row.get('state', 'queued')


LATE_MIN = 30
LATE_HIGH_MIN = 10


def late_minutes(priority):
    return LATE_HIGH_MIN if alloc.urgent(priority) else LATE_MIN


def tell_late():
    """One message, once, to the caller of each named launch that still has no worker after late_minutes."""
    ts = now_ts()
    try:
        with queue_lock(wait=False):   # a clock tick never waits: the next event or tick tells it
            rows = alloc.read_parked()
            due = [r for r in rows if asked_by_name(r) and r.get('asked_by') and not r.get('told_late')
                   and not r.get('worker') and not r.get('hand_claim') and r.get('state', 'queued') in ('queued', 'running')
                   and ts - r.get('asked_at', ts) >= late_minutes(r.get('priority')) * 60]
            for row in due:
                row['told_late'] = ts
            if due:
                write(rows)
    except BlockingIOError:
        return
    for row in due:
        text = ('[from work-queue] NOT STARTED: "%s" has had no worker for %d min. Why: %s. The queue starts it by itself '
                'once its turn comes and a machine has room, also while the queue is paused.'
                % (row['label'], (ts - row['asked_at']) // 60, row.get('not_started') or 'no reason recorded'))
        try:
            sent = alloc.run_hc(['hc', 'send', row['asked_by'], text], capture_output=True, timeout=15).returncode == 0
        except (OSError, subprocess.SubprocessError):
            sent = False
        if not sent:
            log_line('late named launch not told, its caller %s is unreachable: %s' % (row['asked_by'], row['label']))


def enqueue_busy_launch(job):
    """Durably accept a capacity-blocked launch once. The existing fleet dispatcher starts it later.
    An existing queued, human-held or uncertain running row wins; no retry replaces that owner."""
    if not job.get('boundary') or not Path(job.get('cwd') or '').is_absolute():
        raise ValueError('automatic queueing needs the verified project path and boundary')
    key = project_key(job['cwd']) or origin_key(job.get('project_origin')) or str(Path(job['cwd']).resolve())
    with queue_lock():
        rows = alloc.read_parked()
        old = next((row for row in rows if row.get('state', 'queued') in OPEN_ROW_STATES
                    and row.get('label') == job['label']
                    and (project_key(row.get('cwd') or '') or row_project(row) or str(Path(row.get('cwd') or '').resolve())) == key), None)
        if old:
            if old.get('state', 'queued') == 'queued':
                _mark(old, job)
                write(rows)
            return dict(label=old['label'], state=old.get('state', 'queued'), created=False)
        row = dict(job, state='queued', at=now_ts(), asked_at=now_ts(), worker=None, owner=None,
                   project_key=key, auto_launch=True)
        rows.append(row)
        write(rows=rows)
        return dict(label=row['label'], state='queued', created=True)

def claim_for_hand_launch(name, label, brief, terms, ts=None, cwd=None, succeeds=None, parent=None):
    """worker_launch.py's claim on the queue row it duplicates: (token, row label) after claiming a queued row,
    (None, None) when no open row matches, or raises ValueError naming the existing owner. succeeds is the live
    terminal this launch replaces (subscription_switch.py starts the successor first), so it is no second writer."""
    ts = now_ts() if ts is None else ts
    live = {t.get('address') for t in terms or () if t.get('state', 'live') == 'live'}
    terms = [t for t in terms or () if t.get('address') != succeeds]
    held = writer_conflict(named_prs(name), name, brief, terms, cwd, (parent,))
    if held:
        raise ValueError(held)
    with queue_lock():
        rows = alloc.read_parked()
        matched = [r for r in rows if r.get('state', 'queued') in OPEN_ROW_STATES and
                   (owns_row(r, name, {'queue.label': label} if label else None, brief))]
        if not matched:
            return None, None
        r = matched[0]
        if succeeds and r.get('worker') == succeeds:
            return None, None
        address, why = terminal_for_row(r, terms, {x.get('worker') for x in rows if x is not r})
        if r.get('worker') and (r['worker'] in live or not terms):
            raise ValueError('already running as %s (queue row "%s"); message it with hc send instead'
                             % (r['worker'], r['label']))
        if address:
            bind_row(r, address, why, ts)
            write(rows)
            raise ValueError('already worked by live worker %s (%s); bound queue row "%s" to it'
                             % (address, why, r['label']))
        if r.get('state') == 'running' and r.get('decision_id') and not r.get('worker'):
            raise ValueError('already queued as "%s"; use work_queue.py launch --claim %s'
                             % (r['label'], r['decision_id']))
        held = r.get('hand_claim') or {}
        if held and ts - held.get('at', 0) < HAND_CLAIM_S:
            raise ValueError('queue row "%s" is being launched by hand as %s' % (r['label'], held.get('name')))
        token = hashlib.sha256(f'{name}/{ts}/{os.getpid()}'.encode()).hexdigest()[:16]
        r['hand_claim'] = {'token': token, 'name': name, 'at': ts, 'from': held.get('from') or r.get('state', 'queued'),
                           'worker': r.get('worker')}
        r.update(state='running', worker=None, started_at=ts)
        write(rows)
        return token, r['label']


def finish_hand_launch(token, address, maybe=None):
    """Bind the claimed row to the started worker, or return it to its earlier state when nothing started. With
    maybe, the worker may be running: the row is held, so nothing starts it until someone has looked."""
    with queue_lock():
        rows = alloc.read_parked()
        r = next((r for r in rows if (r.get('hand_claim') or {}).get('token') == token), None)
        if r is None:
            return None
        if address:
            bind_row(r, address, 'hand launch ' + r['hand_claim']['name'])
        else:
            held = r.pop('hand_claim')
            r.update(state=held['from'], worker=held.get('worker'))
            r.pop('started_at', None)
            if maybe:
                r['discovery_hold'] = str(maybe)[:300]
                no_late_message(r)   # its caller has the error; "not started" would be false
        write(rows)
        return r['label']


def cmd_reclaim(args):
    if getattr(args, 'all_absent', False):
        return reclaim_all_absent()
    if not getattr(args, 'claim', None) or not getattr(args, 'confirmed_absent', True):
        print('reclaim needs --claim C --confirmed-absent, or --all-absent')
        return 2
    rows = alloc.read_parked()
    row = next((r for r in unbound_attempts(rows) if r['decision_id'] == args.claim), None)
    if not row:
        print('no unbound attempted launch for this claim')
        return 1
    target = machines_by_name().get(row.get('to'))
    if not target or not (target.get('local') or target.get('herdr')):
        print('cannot verify target Herdr inventory; claim retained')
        return 1
    terms = target_inventory(target)
    if terms is None:
        print('native inventory unavailable; claim retained')
        return 1
    if claim_present(row, args.claim, terms):
        print(f'{worker_name(row["label"], args.claim)} is present; verify its address and bind it with work_queue.py started')
        return 1
    release_claim(rows, row, 'confirmed absent in native target inventory', aside=False)
    return 0


def reclaim_all_absent():
    """Requeue every unbound attempted launch whose terminal is absent from its target's live Herdr inventory. Each
    machine's inventory is read once; a claim whose machine cannot be read, or whose terminal is live, is kept."""
    machines = machines_by_name()
    inventories = {}
    counts = {'reclaimed': 0, 'present': 0, 'unverified': 0}
    with queue_lock():
        rows = alloc.read_parked()
        for row in unbound_attempts(rows):
            name = row.get('to')
            if name not in inventories:
                inventories[name] = target_inventory(machines.get(name))
            terms = inventories[name]
            if terms is None:
                counts['unverified'] += 1
            elif claim_present(row, row['decision_id'], terms):
                counts['present'] += 1
            else:
                try:
                    with launch_lock(row['decision_id']), redirect_stdout(io.StringIO()):
                        release_claim(rows, row, 'confirmed absent in native target inventory (bulk)', aside=False)
                except BlockingIOError:   # a launch of this claim is running right now
                    counts['present'] += 1
                    continue
                counts['reclaimed'] += 1
    unread = sorted(n or 'unknown' for n, t in inventories.items() if t is None)
    print('reclaimed %(reclaimed)d absent claim(s); kept %(present)d live, %(unverified)d unverified' % counts
          + (' (inventory unreadable: %s)' % ', '.join(unread) if unread else ''))
    return 0 if not counts['unverified'] else 1


# A row's state follows its source (Kubernetes owner references: a dependent goes when its owner is confirmed gone,
# and an unreadable owner deletes nothing) and its worker (a lease: a claim outlives its holder by one grace period).
# WHY: 2026-12-22, 694 rows: 73 named a merged or closed PR, 230 an ended obligation, and 386 of 389 running rows
# had no live worker, because a merged PR was only absent from the open list and an ended worker only a finding.
TRIAGE_S = ask_watch.WINDOW_S    # older work is triaged, never relaunched in bulk
TRIAGE_HOLD = 'over 24 h old; triage it in obligations.py open, an update there releases it'
SOURCE_GONE = 'source no longer confirmed actionable in this project'
OPEN_ASK = 'its ask is open, and a date, an answer or its owner comes first'
UNLISTED_HOLD = 'its ask is not in the open list; look it up with obligations.py open, an update there releases it'
RESULT_HOLD = 'no done report; check what it left, then machine_allocator.py unpark it, or park it again to run it'
PR_DONE_HOLD = 'its PR is merged or closed; check what is left, then unpark it, or park it again to run the rest'
LIMIT_HOLD = '%d workers ended without closing it; a new next step or PR head releases it' % ask_watch.LAUNCH_LIMIT
SENDER_HOLD = 'its sender is gone; nobody is left to answer'
CHAT_HOLD = 'a chat message that names no task on its own; answer it in your reply, then close it'
ITEM_HOLDS = (BLOCKED_HOLD, CHAT_HOLD, SENDER_HOLD, TYPED_HOLD, SAID_HOLD, CHECK_HOLD, READER_HOLD, ANSWERED_HOLD, ASKER_HOLD, CONFIG_HOLD, CUT_HOLD,
              NAMELESS_HOLD, TRIAGE_HOLD, UNLISTED_HOLD)  # item_hold()'s, and the row without an ask
# A row that keeps failing, is old or already has an owner goes to the lead with why; the lead decides and starts it by name.
LOOK_HOLDS = (CHAT_HOLD, CUT_HOLD, NAMELESS_HOLD, UNLISTED_HOLD, TRIAGE_HOLD, RESULT_HOLD, PR_DONE_HOLD, LIMIT_HOLD, SENDER_HOLD)
REDONE_HOLDS = (*ITEM_HOLDS, SOURCE_GONE, OPEN_ASK, PR_DONE_HOLD, PR_UNREAD, UNLISTED_HOLD, WATCH_HOLD, WATCH_UNREAD, GITHUB_HOLD)   # each pass sets these anew where they still hold
NAMES_PR = re.compile(r'#\d+|/pull/\d+|\b(?:PR|pull request)\s+\d+|^ob\s', re.I)
MERGE_ROW = re.compile(r'(?:merge|finish|catch-?up)-(\d{3,5})')   # the whole label: nothing is left once that PR ends
HAND_PR = re.compile(r'(?:#|pr[- ]?#?)(\d{3,5})(?!\d)', re.I)
AFTER_MERGE = re.compile(r'\b(?:verify|watch|smoke|re-?check|deploy|monitor(?:ing)?|after|post-?merge|revert|rollback)\b', re.I)


def needs_triage(item, ts):
    return bool(item.get('late') or item.get('dictated') or item.get('since') and ts - item['since'] > TRIAGE_S) and not item.get('merge_order')


def chat_reply(item):
    """A message Simon typed that only the session holding the conversation can answer."""
    return item.get('source') == 'request' and ask_watch.names_no_task(item)


def row_obligation(row):
    """The obligation id this row was made for, or None."""
    source = re.search(r'/ob/(.+)$', row.get('source_id') or '')
    label = re.match(r'ob (\S+)$', row.get('label') or '')
    return source[1] if source else label[1] if label else row.get('ask_id')


def ob_row(row):
    return bool(re.match(r'ob \S+$', row.get('label') or ''))


def row_pr(row):
    """The PR whose open work is this row's whole job, or None: a generated PR row or an exact merge-N label."""
    source = re.search(r'/(?:pr|repair)/(\d+)$', row.get('source_id') or '')
    made = generated_repair(row)
    named = MERGE_ROW.fullmatch(row.get('label') or '')
    return source[1] if source else made[2] if made else named[1] if named else None


def hand_pr(row):
    """The one PR a hand-written label starts with, or None. Its brief can hold more than that PR (a backfill, a
    second PR), so its end never retires the row. A label naming post-merge work (verify, watch, smoke) is exempt."""
    label = row.get('label') or ''
    named = HAND_PR.match(label)
    if row.get('source_id') or generated_repair(row) or row_obligation(row) or not named or len(set(PR_IN_NAME.findall(label))) != 1 \
            or AFTER_MERGE.search(label):
        return None
    return named[1]


def worker_gone(row, hc_state, machines):
    """True only when the machine that would hold this row's worker answered and the worker is not on it."""
    import obligations
    terms = hc_state.get('terminals')
    if not isinstance(terms, list):
        return False
    up = {m.get('name') for m in hc_state.get('machines') or [] if m.get('state') == 'connected'}
    worker = row.get('worker')
    if worker:
        if '/' in worker and worker.split('/', 1)[0] not in up:
            return False
        return obligations.owner_alive(worker, terms) is False
    if not row.get('launch_attempted'):
        return True     # never started; the grace period in settle_rows covers a launch in progress
    target = machines.get(row.get('to')) or {}
    host = target.get('herdr')
    if not target.get('local') and host not in up:
        return False
    here = [t for t in terms if ('/' not in (t.get('address') or '') if target.get('local')
                                 else (t.get('address') or '').startswith(host + '/'))]
    # Every queue launch is named, so an unnamed terminal is someone's own session, never this claim's worker.
    return not claim_present(row, row.get('decision_id') or '', [t for t in here if t.get('name')])


def names_pr(row):
    """True for work that needs a PR read before it goes out; an obligation row's own PR is read with its item."""
    return '/ob/' not in (row.get('source_id') or '') and bool(
        row_pr(row) or NAMES_PR.search(row['label'] + ' ' + (row.get('brief') or '')))


def launching(row):
    """True while this claim's own launcher runs: its terminal can be up before any inventory lists it."""
    if not row.get('decision_id') or row.get('worker'):
        return False
    try:
        with launch_lock(row['decision_id']):
            return False    # the caller holds the queue lock, so no launcher can start this claim meanwhile
    except BlockingIOError:
        return True


def project_rows(root):
    """A test for the rows of root's repository: another one can hold the same PR number and the same relayed ask."""
    root, project = str(root), project_key(root)
    common = project_checkout(root)
    return lambda row: row_project(row) == project if row_project(row) else (
        row.get('project_root') == common or bool(
            row.get('cwd') and {row['cwd'], str(Path(row['cwd']).resolve())} & {root, common}))


def reported_rows(root, boundary):
    """A test for the rows the check of root names: its project's, and at a product of the row's boundary those whose project nobody
    can tell. So each row has one reader; the config's check named five rows of a product, and both were told (30 Dec 2026)."""
    import obligations
    mine, config, name = project_rows(root), obligations.config_repo(root), repo_name(root)
    known = {name, *map(repo_name, (*obligations.named_roots(), alloc.agents_home()))}

    def named(row):
        key, folder = row_project(row), repo_name(row.get('cwd') or row.get('project_root'))
        if mine(row) or key and not key.startswith('/'):
            return mine(row)
        return folder == name if folder in known else not config and row.get('boundary') in (None, boundary)
    return named


def asks_of(home):
    """The ids in the list of asks of this project, None when it can't be read whole."""
    import record_sync
    try:
        record_sync.lines(home, 'obligations')   # says so when the database was never read here
        return {row.get('id') for _, row in record_sync.load(home, 'obligations')}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None


def settle_rows(rows, root, hc_state, prs, items, ts, record=True):
    """(rows, notes): retire each row whose source is confirmed finished, and requeue each running row whose worker
    is confirmed gone while its source is still open. prs is the open list just read, or None; items are this
    project's open obligations by id. Only this project's rows are matched to its PRs and journal. Confirmed means the
    PR itself reads MERGED or CLOSED, or the obligation journal ended the item; absence, a failed read and an
    unreachable machine all change nothing. Every change is journalled (queue-retired, queue-requeued), unless
    record is off: the read-only check previews the same result on a copy."""
    import monitoring_only
    import obligations
    root = str(root)
    machines = machines_by_name()
    ended, reports = obligations.settled(root)
    parked = ' '.join(r['label'] for r in rows if r.get('kind') == 'resume')
    open_now = {str(p['number']) for p in prs or []}
    slug = monitoring_only.origin_slug(root).lower()

    mine = project_rows(root)
    live = []

    def held(item):   # the list of terminals is read once, and only when a row needs it
        live[:] = live or [obligations.live_terminals()]
        return item_hold(item, live[0], ts)

    def journalled_here(row):   # worktrees of one repository keep separate journals that can hold the same relayed ask
        home = row.get('journal') or row.get('cwd')
        return mine(row) and (not home or str(Path(home).resolve()) == str(Path(root).resolve())
                              or not (Path(home) / obligations.STORE).exists())

    lists = {}

    def ended_in_its_list(row, ident):
        """How the ask ended in the one list that holds it, which can be another project's than the row's folder. An ask in no
        list or in two changes nothing, and neither does any while a list can't be read: it can hold the ask too."""
        if not ob_row(row) or not mine(row) and (row_project(row) or row.get('cwd') or row.get('project_root')):
            return None
        if not lists:
            lists.update({home: (obligations.settled(home)[0], asks_of(home)) for home in obligations.store_roots()})
        if any(ids is None for _, ids in lists.values()):
            return None
        holding = [done for done, ids in lists.values() if ident in ids]
        return holding[0].get(ident) if len(holding) == 1 else None

    def source_pr(row):
        made = generated_repair(row)
        if not mine(row) or made and made[1] and made[1].lower() != slug:
            return None
        ident = row_obligation(row) if journalled_here(row) else None
        order = re.match(r"Open obligation o-\S+: Simon's merge order #(\d+)", row.get('brief') or '')
        return (reports.get(ident) if ident else None) or (order[1] if order else None) or row_pr(row) or hand_pr(row)

    numbers = {id(r): source_pr(r) for r in rows}
    states = obligations.pr_states(root, sorted({n for n in numbers.values() if n and n not in open_now}), complete=True)
    kept, journal, retired, requeued = [], [], 0, 0
    for row in rows:
        ident, number = row_obligation(row), numbers[id(row)]
        # The open list is read fresh, a state can be 10 minutes old: with no list, a reopened PR would look finished.
        over = prs is not None and bool(number) and number not in open_now and states.get(number) in ('MERGED', 'CLOSED')
        by_hand = number is not None and number == hand_pr(row) or row.get('state') == 'waiting-human'
        item = items.get(ident) if mine(row) else None
        why = ((journalled_here(row) and ended.get(ident) or ended_in_its_list(row, ident)) if ident and not item else None) or (
            row.get('typed') and journalled_here(row) and ended.get(row['typed'])) or (
            'PR #%s %s' % (number, states[number].lower()) if over and not by_hand else None) or (
            SMOKE_FAILED if item and item.get('smoke_failed') else None)
        running = row.get('state') == 'running'
        rests = row.get('state') == 'paused' and row.get('rested') and row.get('worker') and row.get('brief')   # its chat ended while it rested for room: the task starts again from the note
        started = row.get('started_at') or row.get('at') or ts
        gone = ((running or rests) and ts - started >= HAND_CLAIM_S and not (
            row.get('worker') and re.search(r'\bresume %s\b' % re.escape(row['worker']), parked))
            and worker_gone(row, hc_state, machines) and not launching(row))
        fact = dict(at=alloc.now(), label=row['label'], decision_id=row.get('decision_id'),
                    source_id=row.get('source_id'), worker=row.get('worker'), brief=row.get('brief'), on=row.get('on'))
        if why and (gone or not running):
            journal.append(dict(fact, t='queue-retired', reason=why))
            retired += 1
            drop_reservation(row)
            continue
        kept.append(row)
        if by_hand and number:
            # A row parked after its PR ended is new work: only one that saw the PR open, or is over a day old, waits.
            if number in open_now or states.get(number) == 'OPEN':
                row['pr_seen_open'] = True
                if row.get('discovery_hold') == PR_DONE_HOLD:
                    row.pop('discovery_hold')
            elif over and not running and (row.get('pr_seen_open') or ts - (row.get('at') or ts) > TRIAGE_S):
                row['discovery_hold'] = PR_DONE_HOLD
        if row.get('state') == 'queued' and mine(row):   # check --apply dispatches with no discovery pass
            hold = held(item) if item else None
            if hold:
                row['discovery_hold'] = hold
            elif ident and not item:
                row.setdefault('discovery_hold', UNLISTED_HOLD)   # the list covers 48 h, so this is old or not actionable
            elif not ident and prs is None and names_pr(row):
                row.setdefault('discovery_hold', PR_UNREAD)
            elif item and str(row.get('discovery_hold')).startswith(ITEM_HOLDS) or not item and prs is not None and row.get('discovery_hold') == PR_UNREAD:
                row.pop('discovery_hold', None)
        if not gone:
            row.pop('gone_since', None)
        elif ts - row.setdefault('gone_since', ts) >= (60 if rests else HAND_CLAIM_S):   # a done report can still be on its way
            reason = 'no live worker' + (' (%s ended)' % row['worker'] if row.get('worker') else ' ever started')
            journal.append(dict(fact, t='queue-requeued', reason=reason))
            requeued += 1
            drop_reservation(row)
            claim = dict({k: row.get(k) for k in ('worker', 'decision_id', 'to', 'source_generation')}, started_at=started)
            ran = not rests and (row.get('worker') or row.get('launch_attempted'))
            # The ask's age: a relaunch does not make it new.
            old = not rests and (needs_triage(item, ts) if item else ts - (row.get('at') or started) > TRIAGE_S)
            clear_claim(row)
            if rests:
                row.pop('agent', None), row.pop('agent_why', None)   # a new chat, so the balance picks its provider
            elif claim['worker']:
                row['last_claim'] = claim
            if ran:
                row['attempts'] = row.get('attempts', 0) + 1
            hold = ((PR_DONE_HOLD if over and by_hand else RESULT_HOLD if ran or old else None)
                    if not row.get('source_id') and not ident else
                    LIMIT_HOLD if row.get('attempts', 0) >= ask_watch.LAUNCH_LIMIT and not old else held(item) if item else TRIAGE_HOLD if old else None)
            if hold:
                row['discovery_hold'] = hold
    if record:
        alloc.log_rows(journal)
    return kept, ([f'SETTLED: {retired} finished row(s) retired, {requeued} row(s) without a live worker requeued'
                   ] if journal else []) + [f"ended asks of other projects take no row away: the list of asks in {home} can't be read whole"
                                            for home, (_, ids) in lists.items() if ids is None]


def restart_from_lost_machines(rows, root, hc_state, prs, terms, ts):
    """(rows, notes) of bin/lost_machine.py for this project: high priority is the worker's recorded class or
    Simon's merge order on the PR. A failure here never stops the queue."""
    try:
        import login_ends
        import lost_machine
        ordered = alloc.merge_order_prs(root)
        recorded = {r.get('worker'): r['priority'] for r in alloc.read_worker_priorities(ts)}

        def priority_of(worker, number):
            return 'high' if number in ordered else recorded.get(worker['address'])

        def holder_of(number, lost):
            return pr_worker(number, terms, root, skip=(lost,))

        return lost_machine.step(rows, hc_state, prs, ts, str(root), priority_of, holder_of, reports=reported_prs(root), signed_out=login_ends.signed_out())
    except Exception as exc:  # noqa: BLE001
        return rows, ['lost-machine pass skipped: ' + type(exc).__name__]


def restart_ownerless(rows, root, hc_state, prs, terms, holds, ts):
    """(rows, notes) of lost_machine.ownerless for this project. A failure here never stops the queue."""
    try:
        import lost_machine
        return lost_machine.ownerless(rows, hc_state, prs, alloc.merge_order_prs(root), {str(n) for n in holds}, ts, str(root),
                                      lambda number: pr_worker(number, terms, root), reported_prs(root),
                                      ruled_out=alloc.ruled_out())
    except Exception as exc:  # noqa: BLE001
        return rows, ['ordered-PR pass skipped: ' + type(exc).__name__]


def held_line(rows):
    """One line for the lead with the rows that wait for a judgement rather than a machine, or None."""
    held = {}
    for r in rows:
        if r.get('state') in ('queued', 'waiting-human') and r.get('discovery_hold') in LOOK_HOLDS:
            held.setdefault(r['discovery_hold'], []).append(r['label'])
    return held and 'WAITS FOR A LOOK: %d row(s), you decide; start one by name or take it off: %s' % (sum(map(len, held.values())), '; '.join(
        '%s [%s%s]' % (hold, ', '.join(labels[:8]), ' and %d more' % (len(labels) - 8) if labels[8:] else '') for hold, labels in held.items())) or None


def waits_line(rows):
    """One line that names the rows no automatic start takes, by what each waits for, or None. For reading, not to act on."""
    held = {}
    for r in rows:
        reason = next((w for w in START_WAITS if str(r.get('discovery_hold')).startswith(w)), None)
        if reason:
            held.setdefault(reason, []).append(r['label'][:40])
    return '; '.join(f"{why}: {', '.join(labels[:8])}{f' and {len(labels) - 8} more' if labels[8:] else ''}" for why, labels in held.items()).join(('NOT STARTED BY ITSELF: ', '')) if held else None


def drop_reservation(row):
    if not row.get('decision_id'):
        return
    path = alloc.reservations_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        clear_claim_reservation(row)


def origin_key(origin):
    import monitoring_only
    if not origin:
        return None
    return hashlib.sha256((monitoring_only.repo_slug(origin).lower() or origin).encode()).hexdigest()


def project_key(root):
    import boundaries
    return origin_key(boundaries.origin(root))


def row_project(row):
    """The project a row belongs to, or None: what it was given, else its origin. A folder that stands on another machine alone has no
    origin here, so such a row carried its path and belonged to no project of any pass (29 Dec 2026)."""
    kept = str(row.get('project_key') or '')
    return kept if kept and not kept.startswith('/') else origin_key(row.get('project_origin')) or kept or None


def discover_event_work(rows, root, project, boundary, prs, obligations_rows, terms, ts, completed=(), notes=None, waits=None):
    """Refresh this project's actionable sources without replacing receipts, running claims or human waits.
    prs None means the PR read failed: rows that depend on a PR wait, everything else goes on."""
    unread, prs = prs is None, prs or []
    waiting = {}    # source id -> why its row waits this pass
    import obligations
    root = str(root)
    common = project_checkout(root)
    notes = [] if notes is None else notes
    notes.extend('PR #%s: %s' % (pr['number'], notice) for pr in prs if (notice := merge_wait_notice(pr)))
    def local_row(row):
        return row_project(row) == project or (
            not row_project(row) and (row.get('project_root') == common or row.get('cwd') in (root, common)
                or (row.get('cwd') and str(Path(row['cwd']).resolve()) in (root, common))))
    existing, leads = [r for r in rows if local_row(r)], leads_in(terms)
    at_rest = {t.get('address') for t in terms if t.get('status') in ('idle', 'done')}
    eligible = [r for r in existing if r.get('boundary') in (None, boundary) and (
                r.get('state') == 'paused' and r.get('rested') and r.get('worker') in at_rest and ts - r['rested'] >= HAND_CLAIM_S or
                r.get('state') == 'queued' and not r.get('refilled')
                and not r.get('source_id') and not follows_up(r, leads) and automatic_start(r)
                and not ob_row(r))]
    added = []
    def offer(key, label, brief, generation, constraints, owner=None):
        source_id = project + '/' + key
        prefix = ('#' + key[3:] + ' ') if key.startswith('pr/') else None
        generation = hashlib.sha256(generation.encode()).hexdigest()
        if (source_id, generation) in completed:
            return
        matches = [r for r in existing if r.get('source_id') == source_id or
                   r['label'] == label or (prefix and (r['label'] + ' ').startswith(prefix))]
        if len(matches) > 1:
            return
        if matches:
            row = matches[0]
            if row.get('state') != 'queued' or (row.get('owner') and row['owner'] != owner):
                return
            if (not row.get('refilled') and not row.get('source_id') and not row.get('stalled_followup')
                    and not row_obligation(row)):
                return
            if row.get('source_generation') not in (None, generation):
                row.pop('attempts', None)   # a new head or next step is new work
            elif row.get('attempts', 0) >= ask_watch.LAUNCH_LIMIT:
                row['source_generation'] = generation   # what a later next step is compared with
                waiting[source_id] = LIMIT_HOLD
                return
        else:
            row = dict(label=label, state='queued', priority='normal', at=ts, worker=None,
                       boundary=boundary, cwd=root, project_root=common, where='any', refilled=True)
            rows.append(row)
            existing.append(row)
            added.append(label)
        row.pop('discovery_hold', None)
        row.update(source_id=source_id, source_generation=generation, project_key=project, brief=brief, owner=owner,
                   journal=root)
        if constraints:
            if constraints.get('brief'):
                row['brief'] = with_source_brief(row['brief'],constraints['brief'])
            row.update({k: v for k, v in constraints.items() if k != 'brief'})
            if 'constraints_pending' not in constraints:
                row.pop('constraints_pending', None)
        if row not in eligible:
            eligible.append(row)

    sources = {}
    for t in terms:
        labels = t.get('labels') or {}
        if labels.get('queue.role') in ('verifier', 'reviewer', 'helper', 'capture'):
            continue
        numbers = [str(labels['queue.pr'])] if labels.get('queue.pr') else PR_IN_NAME.findall(t.get('name') or '')
        for number in numbers:
            sources.setdefault(number, []).append(t)
    holds = finish_line_holds(root,prs,obligations_rows,waits)
    human_prs, taken = set(holds), holders(ts, known_prs(), root)
    for pr in prs:
        number = str(pr['number'])
        assignment = pr_assignment(pr, holds)
        if not assignment:
            if pr.get('wantsWord'):
                waiting[project + '/pr/' + number] = MERGE_WORD
            continue
        label, brief, why = assignment
        repair = holds.get(number) == 'repair' or bool(merge_wait_notice(pr))
        if repair and any(r.get('state') in ('running', 'paused') and
                          (r.get('source_id') == project + '/pr/' + number or
                           ('#' + number) in re.findall(r'#\d+', r['label'])) for r in existing):
            continue
        constraints, owner = {}, None
        matches = sources.get(number, [])
        if number in taken and not matches:
            waiting[project + ('/repair/' if repair else '/pr/') + number] = HELD_PULL + taken[number]
            continue
        if matches:
            if len(matches) != 1:
                continue
            source = matches[0]
            if source.get('status') not in ('idle', 'done') or number not in stalled_prs(source):
                continue
            constraints = source_constraints(source, rows, boundary, root)
            owner = source['address']
            if not constraints.get('cwd') or constraints.get('boundary') != boundary or project_key(constraints['cwd']) != project:
                notes.append(f'PR #{number}: source project or placement requirements unverified for {owner}')
                continue
        if repair:
            # A previously recorded assignment may include a request to land. Carry its
            # placement constraints only. The new row owns just the observed prerequisite.
            constraints.pop('brief', None)
        source = ('repair/' if repair else 'pr/') + number
        offer(source, label, brief, str(pr.get('headRefOid') or '') + '/' + why, constraints, owner)
    # A merged PR's due watch check waits only for a terminal still working on it, never for its idle merge worker.
    watched = {n for n, held in sources.items() if any(t.get('status') not in ('idle', 'done') for t in held)}
    theirs = at_github(prs)
    for o in obligations_rows:
        if o.get('merge_order') and str(o.get('pr')) in theirs:
            waiting[project + '/ob/' + str(o['id'])] = GITHUB_HOLD
            continue
        watcher = o.get('source') == 'product' and o.get('pr') and (given_to(o, terms) or pr_watcher(o['pr'], terms, root))
        if watcher or o.get('smoke_failed'):
            waiting[project + '/ob/' + str(o['id'])] = f'{WATCH_HOLD} ({watcher})' if watcher else SMOKE_FAILED
            continue
        if o.get('source') == 'product':
            o = dict(o, owner='orchestrator', kind='self')  # whoever had it ended
        owner = o.get('owner')
        own = o.get('kind') == 'self' or obligations.owner_kind(owner) == 'self'
        actionable = o.get('status') in ('worker', 'overdue') or (
            own and o.get('status') == 'waiting' and o.get('state') == 'open' and not o.get('when'))
        if (o.get('kind') == 'simon' or not actionable
                or o.get('state') == 'blocked' or obligations.waits_on_simon(o)
                or (o.get('pr') and str(o['pr']) in (watched if o.get('watch_due') else set(sources)) | human_prs)):
            waiting[project + '/ob/' + str(o.get('id'))] = item_hold(o, terms, ts) or OPEN_ASK
            continue
        hold = PR_UNREAD if unread and o.get('pr') else item_hold(o, terms, ts)
        if hold:
            waiting[project + '/ob/' + str(o['id'])] = hold
            continue
        # obligations.collect uses kind for the owner class (self, worker, simon).
        constraints = {k: o[k] for k in PLACEMENT_FIELDS if k != 'kind' and k in o}
        constraints.update({k: v for k, v in (o.get('queue_constraints') or {}).items() if k in PLACEMENT_FIELDS})
        if owner and not own and o.get('kind') == 'worker':
            # A departed worker can have platform, provider or credential restrictions. Recover
            # them only from its recorded assignment; a missing owner never grants fleet-wide scope.
            if obligations.owner_alive(owner, terms) is not False:
                continue
            prior = [r for r in existing if r.get('worker') == owner and r.get('boundary') == boundary]
            if len(prior) != 1 or prior[0].get('state') in ('running', 'waiting-human', 'paused'):
                notes.append(f'obligation {o["id"]}: source placement requirements unverified for {owner}')
                continue
            constraints.update({k: prior[0][k] for k in PLACEMENT_FIELDS if k in prior[0]})
        if constraints.get('boundary', boundary) != boundary or (
                constraints.get('cwd') and project_key(constraints['cwd']) != project):
            notes.append(f'obligation {o["id"]}: recorded project or credential boundary differs')
            continue
        offer('ob/' + str(o['id']), 'ob ' + str(o['id']),
              ask_watch.ask_brief(o),
              str(o.get('item', '')).replace(o.get('extra') or obligations.merge_commit(o), '') + '/' + str(o.get('next', '')), constraints, owner)
    # Native active and human holds apply equally to matching previously parked PR rows.
    # One that rested is that work itself: only a hold keeps it, or another live chat on the same pull request.
    held_numbers, stops = human_prs | set(sources), {n for n, why in holds.items() if why == 'hold'}
    eligible = [r for r in eligible if r.get('source_id') or
                not any((r['label'] + ' ').startswith('#' + n + ' ') for n in (held_numbers if not r.get('rested') else stops | {
                    n for n, chats in sources.items() if any(t.get('address') != r.get('worker') for t in chats)}))]
    if unread:
        eligible = [r for r in eligible if not names_pr(r)]
    for r in existing:
        source = r.get('source_id') or (project + '/ob/' + row_obligation(r) if ob_row(r) else None)
        if source and r.get('state') == 'queued' and r not in eligible:
            r['discovery_hold'] = (waiting.get(source) or
                                   (PR_UNREAD if unread and '/ob/' not in source else
                                    SOURCE_GONE))
    hold_waiting(rows, root, prs, waits)   # last: offer() took off what this pass had just held, and the launch refused that row 208 times in 30 h (31 Dec 2026)
    return eligible, added


def prepare_reconcile(args):
    import obligations
    import worker_launch
    import worker_liveness
    root = Path(args.root).resolve()
    project = project_key(root)
    if not project:
        return {'held': 'project origin unavailable', 'retryable': True}
    try:
        boundary = worker_launch.repo_boundary(str(root), None, worker_launch.identity(), subprocess.run, strict=True)
    except ValueError as exc:
        return {'held': str(exc)}
    event_id = getattr(args, 'event_id', None)
    event_key = hashlib.sha256(f'{project}/{args.session}/{event_id}'.encode()).hexdigest() if event_id else None
    stage = getattr(args, 'stage', lambda name: None)
    stage('history')
    with alloc.migration_log(kinds=('queue-reconcile', 'queue-started', 'queue-report', 'queue-requeued',
                                    'rebalance-decision'), empty_picks=False) as (history, append):
        previous = {r.get('decision_id') for r in history if event_key and r.get('event_key') == event_key
                    and r.get('t') == 'queue-reconcile'}
        if previous and any(r.get('decision_id') in previous and r.get('t') in ('queue-started', 'queue-report')
                            for r in history):
            return {'duplicate': True}
        completed = {(r.get('source_id'), r.get('source_generation')) for r in history
                     if r.get('t') == 'queue-report' and r.get('status') == 'done'}
    stage('quota')
    stop = paused()
    asked = bool(stop) and any(passes_pause(r) and r.get('state', 'queued') in ('queued', 'running')
                               and not r.get('worker') for r in alloc.read_parked())
    if quota_hold(asked):
        return {'held': paused() or 'subscription quota'}
    shared = getattr(args, 'pass_facts', None)
    shared = {} if shared is None else shared   # one read serves every claim of a drain; the launch reads its own pull request again
    # What waits for a network runs beside the rest: the machines' loads, the open pull requests, the workers' folders. 31 Dec 2026: 12 to 18
    # of a round's 26 s, one after the other.
    machines, ahead = machines_by_name(), ThreadPoolExecutor(3)
    looks = ahead.submit(alloc.live_loads, dict(alloc.read_registry(), machines=list(machines.values()))) if machines else None
    stage('chats')
    hc_state = worker_liveness.hc_json(['ls'], timeout=10)   # it waits 3 s for a machine that needs its login, so 3 s failed all of 31 Dec's noon
    inventory = hc_state.get('terminals')
    if not isinstance(inventory, list) or not all(isinstance(t, dict) for t in inventory):
        return {'held': 'native ownership inventory unavailable', 'retryable': True}
    terms = agent_terminals(inventory=inventory, verify_bindings=True)
    unknown = 'native source bindings unavailable' if any(not isinstance(t.get('labels'), dict) for t in terms) else ''
    if not unknown and 'prs' not in shared:
        last = last_prs(root)
        rests = last is not None and last_prs(root, PR_REST_S) is not None
        shared.update(last=last, prs=ahead.submit(lambda: last if rests else open_prs(root, timeout=PR_READ_S, fresh=True)))
    seen = ahead.submit(read_folders, terms, now_ts())   # who holds which branch, for the holds and the start
    ahead.shutdown(wait=False)
    stage('asks')
    ledger = obligations._ledger_text(root)
    obligation_rows, _ = obligations.collect(root, ledger, args.session)
    stage('pull requests')
    prs = None if unknown else shared['last'] if shared.get('last') is not None and not shared['prs'].done() else shared['prs'].result()
    seen.result()
    # The background reconciler already journals its result. Retain only its actual
    # fresh read for comparison after the queue lock and dispatch have finished.
    if (prs is not None and prs is not shared.get('last') and hasattr(args, 'check_snapshot') and 'WORK_QUEUE_PRS' not in os.environ):
        args.check_snapshot[:] = prs
    notes = [unknown] if unknown else [PR_UNREAD] if prs is None else []
    rows, workers = alloc.read_parked(), read_workers()   # after the wait: what is written back is as young as can be
    stage('settle')
    notes += bind_live_owners(rows, terms, now_ts())
    if not stop and not shared.get('settled'):
        rows, settled = settle_rows(rows, root, hc_state, prs, {str(o['id']): o for o in obligation_rows}, now_ts())
        shared['settled'] = True
        stage('restart')
        rows, restarts = restart_from_lost_machines(rows, root, hc_state, prs, terms, now_ts())
        notes += settled + restarts
        write(rows)   # every return below keeps what this pass settled
    # Only queue-pick receipts identify unstarted manual claims. A native name or completed
    # receipt excludes recovery even if a queue writer missed the worker-address update.
    picked = {(r.get('decision_id'), r.get('label'), r.get('to')) for r in history
              if r.get('t') == 'rebalance-decision' and r.get('event') == 'queue-pick' and r.get('to')}
    finished = {r.get('decision_id') for r in history if r.get('t') in ('queue-started', 'queue-report', 'queue-requeued')}
    names = {t.get('name') for t in inventory}
    def known_claim(row):
        claim = row.get('decision_id')
        if not claim or claim in finished or worker_name(row['label'], claim) in names:
            return False
        if row.get('event_headroom'):
            return True
        # 31 Dec 2026: four old terminals without a name, two of them leads, kept every such claim standing.
        return ((claim, row['label'], row.get('to')) in picked and row.get('boundary') == boundary
                and not born_since([t for t in inventory if not t.get('name')], row.get('started_at') or 0))
    pending = [r for r in rows if r.get('state') == 'running' and not r.get('worker') and known_claim(r)
               and ((r.get('event_project') or row_project(r)) == project
                    or (not r.get('event_project') and not row_project(r) and r.get('cwd')
                        and project_key(r['cwd']) == project))]
    if any(r.get('decision_id') in previous and r.get('launch_attempted') for r in pending):
        return {'held': 'prior native launch requires receipt verification'}
    # Revalidate the original source against this event. The persisted row remains running until
    # a native receipt arrives. A running sibling or an uncertain attempted launch is never copied.
    probes = {r['decision_id']: dict(r, state='queued') for r in pending if not r.get('launch_attempted')}
    view = [probes.get(r.get('decision_id'), r) for r in rows]
    if stop:   # nothing is settled, restarted or discovered; the only candidates are what the pause lets start
        eligible, added = [r for r in view if passes_pause(r) and r.get('state') == 'queued'
                           and r.get('boundary') == boundary], []
    elif unknown:
        # A parked assignment can itself authorize work even when PR ownership is unreadable.
        # Only accept independently identified, unowned work with recorded project and placement constraints.
        eligible, added = [], []
        for r in view:
            if (r.get('source_id') and r.get('project_key') == project and r.get('state') == 'queued'):
                r['discovery_hold'] = unknown
            if (r.get('state') != 'queued' or any(r.get(key) for key in
                    ('worker', 'on', 'refilled', 'source_id', 'stalled_followup', 'constraints_pending', 'discovery_hold'))
                    or follows_up(r, leads_in(terms)) or r.get('boundary') != boundary
                    or not (r.get('where') in alloc.WHERE or r.get('platform') in ('any', 'linux', 'macos'))
                    or not r.get('cwd') or (project_key(r['cwd']) or row_project(r)) != project):
                continue
            assignment = r['label'] + ' ' + (r.get('brief') or '')
            if NAMES_PR.search(assignment):
                continue
            eligible.append(r)
    else:
        prior_ids = {}
        for r in pending:
            sid = r.get('event_session')
            source = r.get('source_id') or ''
            if sid and sid != args.session and not r.get('launch_attempted') and source.startswith(project + '/ob/'):
                prior_ids.setdefault(sid, set()).add(source.split('/ob/', 1)[1])
        for sid, ids in prior_ids.items():
            prior, _ = obligations.collect(root, ledger, sid)
            obligation_rows.extend(o for o in prior if str(o['id']) in ids)
        stage('holds')
        shared['waits'] = hold_waiting(view, root, prs or [], shared.get('waits'))
        stage('sources')
        eligible, added = discover_event_work(view, root, project, boundary, prs, obligation_rows, terms, now_ts(), completed, notes, shared['waits'])
        stage('leads')
        shared['left_out'] = left_out(view, eligible, lambda r: (row_project(r) or (r.get('cwd') and project_key(r['cwd']))) == project, boundary, leads_in(terms))
        ask_leads(view, [r for r in eligible if r.get('decision_id') not in probes], root, prs or [], shared)
    rows.extend(view[len(rows):])  # discovery only appends new rows to the projected view
    resume = next((r for r in pending if r.get('decision_id') in probes and
                   any(candidate is probes[r['decision_id']] for candidate in eligible)), None)
    if resume:
        claim = resume['decision_id']
        resume.update(probes[claim], state='running', event_project=project, event_session=args.session, event_headroom=True)
        write(rows)
    else:
        eligible = [r for r in eligible if r.get('decision_id') not in probes]
        if not eligible:
            write(rows)
            return {'added': added, 'held': '; '.join(notes) or stop or 'no eligible project work', 'retryable': bool(unknown) or prs is None}
        if not machines:
            write(rows)
            return {'added': added, 'held': 'no registered machine'}
        stage('pick')
        chosen, reason, rows, workers = take_next(rows, workers, next(iter(machines)), machines=machines, candidates=eligible,
                                                  hold=False if stop else None, looks=looks)   # quota_hold passed above
        if not chosen:
            for row in filter(asked_by_name, eligible):
                row['not_started'] = str(reason)[:300]
        if chosen:
            chosen.update(event_headroom=True, event_project=project, event_session=args.session)
        write(rows, workers)
        if not chosen:
            return {'added': added, 'held': reason}
        claim = chosen['decision_id']
    if event_key:
        with alloc.migration_log(history=False) as (_, append):
            append(dict(t='queue-reconcile', at=alloc.now(), event_key=event_key, decision_id=claim))
    return {'added': added, 'claim': claim, 'discovery_notes': notes, **({'wakes': chosen['worker']} if not resume and chosen.get('worker') else {})}


def wake(claim, worker):
    """Tell a chat that rested for lack of room to go on; its row is running again. One that can't be told rests on and steps aside, and once it
    has ended its task starts again from the note (settle_rows)."""
    import lost_machine
    told = lost_machine.tell(worker, 'resume heavy: there is room again. Go on with your task from your note.')
    with queue_lock(), redirect_stdout(io.StringIO()):
        rows = alloc.read_parked()
        row = next((r for r in rows if r.get('decision_id') == claim), None)
        if told and row:
            cmd_started(argparse.Namespace(label=row['label'], worker=worker, claim=claim))
        elif row:
            release_claim(rows, row, 'the resting chat %s could not be told' % worker)
            row.update(state='paused', worker=worker)
            write(rows)
    return {'launched': told, 'given_back': not told, 'worker': worker, 'machine': (row or {}).get('to')}


def reconcile_event(args):
    with queue_lock(wait=False):
        decision = prepare_reconcile(args)
    claim = decision.get('claim')
    if not claim:
        return decision
    asked = now_ts()
    getattr(args, 'stage', lambda name: None)('start')
    getattr(args, 'renew', lambda seconds: None)(START_S)
    if decision.get('wakes'):
        return {**decision, **wake(claim, decision['wakes'])}
    with redirect_stdout(io.StringIO()) as output:
        path = ('clock' if os.environ.get('AGENT_FLEET_CLOCK_EVENT') == '1' else
                'worker event' if getattr(args, 'drain_capacity', False) else None)
        rc = cmd_launch(argparse.Namespace(claim=claim, wait=5, path=path))
    actual = next((r for r in alloc.read_parked() if r.get('decision_id') == claim), {})
    bound = bool(actual.get('bound_by')) and actual.get('bound_at', 0) >= asked
    return {**decision, 'launched': rc == 0 and not bound, 'bound': bound, 'given_back': rc != 0 and not actual, 'retryable': rc != 0 and not actual.get('launch_attempted'), 'result': output.getvalue().strip(),
            'worker': actual.get('worker'), 'machine': actual.get('to')}


# For one row's reads, and then for its start: before it claimed a row a pass took 26 s on a calm Mac and over 55 at a load of 100, where the
# limit of 55 s cut 38 of the 97 passes that got the queue between 15:00 and 17:11 on 31 Dec 2026; a start took 44 to 51 s. No further row after GO_ON_S; the three
# together stay under machine_allocator.PASS_LIMIT_S, which ends a hang.
PASS_S, START_S, GO_ON_S = 90, 90, 150


class ReconcileDeadline(BaseException):
    pass


def cmd_reconcile(args):
    def deadline(*_):
        raise ReconcileDeadline()
    started_at = time.monotonic()
    passes = []
    args.check_snapshot = []
    args.pass_facts = {}
    sleep_pending = False
    previous = signal.signal(signal.SIGALRM, deadline)
    args.renew = lambda seconds: signal.setitimer(signal.ITIMER_REAL, seconds)
    stages = []   # [name, seconds, processor seconds of it and what it started]; the last one is where a cut pass stood
    def stage(name, at=[None]):
        clock = (time.monotonic(), sum(os.times()[:4]))
        if at[0]:
            stages[-1][1:] = [round(now - then, 1) for now, then in zip(clock, at[0])]
        stages.append([name, 0, 0])
        at[0] = clock
    args.stage = stage
    try:
        args.renew(PASS_S)
        stage('begin')
        if getattr(args, 'drain_capacity', False):
            alloc.recover_sleep_references()
            data = alloc.read_registry()
            order = alloc.read_quiet(alloc.quiet_order_path())
            if order and alloc.this_role(data) == 'orchestrator':
                alloc.retry_quiet_delivery(data)
                import subscription_switch
                if subscription_switch.pending_sleep_handover(order):
                    sleep_pending = bool(subscription_switch.cmd_sleep_handover(args))
                sleep_pending = sleep_pending or bool(alloc.read_quiet(alloc.quiet_order_path()).get('delivery_pending'))
            result = {'held': 'no registered machine'}
            capacity = 0
            for machine in machines_by_name().values():
                hardware = (machine.get('audit') or {}).get('hardware') or {}
                if machine.get('state') == 'ready' and hardware.get('cores'):
                    capacity += alloc.slots(hardware, machine)  # the starts of one wake; the next wake goes on
            starts = 0
            while starts < capacity and time.monotonic() - started_at < GO_ON_S:
                args.renew(PASS_S)
                event_id = hashlib.sha256(f'capacity/{starts}/{args.event_id}'.encode()).hexdigest()
                result = reconcile_event(argparse.Namespace(**dict(vars(args), event_id=event_id)))
                passes.append(dict(result, event_id=event_id))
                if not (result.get('launched') or result.get('duplicate') or result.get('bound') or result.get('given_back')):
                    break
                starts += not result.get('given_back')   # that row stepped aside: the next one gets its turn, as long as the pass has time
        else:
            result = reconcile_event(args)
        tell_late()   # after this pass's starts: only what still has no worker is told
    except BlockingIOError:
        result = {'held': 'queue busy', 'retryable': True}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result = {'held': str(exc), 'retryable': True}
    except ReconcileDeadline:
        result = {'held': 'event deadline; next event checks the existing claim', 'retryable': True}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        stage('end')
    if getattr(args, 'drain_capacity', False):
        if sleep_pending:
            result.update(retryable=True, sleep_handover='pending; see native census and retained owners')
        result.update(passes=passes, launched_count=sum(bool(r.get('launched')) for r in passes))
    journal = [dict(t='queue-reconcile-result', at=alloc.now(), event_id=args.event_id, session=args.session,
                    elapsed_s=round(time.monotonic() - started_at, 2), stages=stages[:-1],
                    **({'left_out': left} if (left := args.pass_facts.get('left_out')) else {}), **result)]
    if passes and result.get('held'):  # the last pass repeats the result's own reason, 20 KB on a full queue
        journal[0]['passes'] = [{k: v for k, v in p.items() if k != 'held' or v != result['held']} for p in passes]
    try:
        read = args.pass_facts.get('prs')   # it ran on while the pass went by the last answer; the next pass goes by this one
        if read and not args.check_snapshot and 'WORK_QUEUE_PRS' not in os.environ:
            args.check_snapshot[:] = read.result() or []
        observation = check_window(args.check_snapshot)
        if observation:
            for head in write_once(observation.pop('heads'), observation['at'][:10]):
                journal.append(dict(t='queue-check-head', event_id=args.event_id, at=observation['at'], **head))
            journal.append(dict(observation, event_id=args.event_id))
    except (KeyError, TypeError, ValueError, AttributeError):
        pass  # Missing observation metadata leaves the acceptance window unknown.
    alloc.log_rows(journal)
    print(json.dumps(result) if args.json else result.get('result') or json.dumps(result))
    return 75 if result.get('retryable') else 0


ACTIONABLE_FINDINGS = ('ORDER NOT MOVING ', 'QUEUE EMPTY WITH OPEN WORK:', 'CAPACITY:', 'IDLE:', 'IDLE MACHINE:',
                       'MERGE LANE:', 'NOT LAUNCHED:', 'UNNAMED WAIT:', 'BRIEF REFUSED:', 'STALLED:', 'WAITS FOR A LOOK:')


def actionable_findings(lines):
    """The existing check's fitting-work and stuck-work findings; named human/quota waits stay quiet."""
    return [line for line in lines if line.startswith(ACTIONABLE_FINDINGS)]


def actionable_keys(lines,rows,machines,workers):
    """Identify a finding by its rule and known entities, never its elapsed time or aggregate counts."""
    keys=[]
    for line in lines:
        rule=line.partition(':')[0]
        labels=sorted({r['label'] for r in rows if r.get('label') and r['label'] in line})
        hosts=sorted({name for name in machines if re.search(r'(?<![\w.-])'+re.escape(name)+r'(?![\w.-])',line)})
        agents=sorted({address for address in workers if address in line})
        prs=sorted(set(re.findall(r'(?:#|/pull/)([1-9]\d*)',line)))
        keys.append([rule,hosts,agents,labels,prs])
    return sorted(keys)


def order_lines(rows, terms, root):
    """The order the queue goes in, why, and what is in work, for whoever reads the check."""
    ts, known = now_ts(), known_prs()
    first = by_value([r for r in rows if r.get('state', 'queued') in alloc.FILLABLE and not r.get('discovery_hold')], ts, known)[:5]
    out = ['IN WORK: ' + work_line(*in_work(terms, rows, ts, str(root), known))]
    out += ['ORDER: ' + order_line(lead_order(ts))] if lead_order(ts) else []
    return out + (['NEXT BY VALUE: ' + '; '.join('%s (%s)' % (r['label'], why) for r, _, why in first)] if first else [])


def cmd_check(args):
    stop = paused()
    asked = args.apply
    if stop:  # a look: --apply would add, reopen and start rows behind the pause
        args.apply = False
        print('PAUSED: the queue is ' + stop + '. Nothing is started' + (', only rows whose ask is closed leave.' if asked else ' or changed.'), file=sys.stderr if args.json else sys.stdout)
    rows, workers = alloc.read_parked(), read_workers()
    work = None
    import obligations
    import scheduled_tasks
    import worker_launch
    root = Path(args.root).resolve() if args.root else obligations._root(None)
    items, _ = obligations.collect(root, obligations._ledger_text(root), '')
    left = []
    if stop and asked:   # judged on copies, so that no hold or claim of the paused queue changes
        looked = [(copy.deepcopy(r), r) for r in rows if ob_row(r)]
        kept, left = settle_rows([c for c, _ in looked], root, {}, None, {str(o['id']): dict(o, smoke_failed=False) for o in items}, now_ts())
        gone = {id(r) for c, r in looked if not any(c is k for k in kept)}
        if gone:
            rows = [r for r in rows if id(r) not in gone]
            write(rows)
    prs = open_prs(root)
    waits = hold_waiting(rows, root, prs)
    holds = finish_line_holds(root,prs,items,waits)
    if needs_refill(rows):
        work = open_work(root, '', prs=prs, obligation_rows=items, waits=waits)
    hold = quota_hold()
    try:
        boundary = worker_launch.repo_boundary(str(root), None, worker_launch.identity(), subprocess.run, strict=True)
    except ValueError:
        boundary = None
    import worker_liveness
    hc_state = worker_liveness.hc_json(['ls'], timeout=30)
    terms = agent_terminals(inventory=hc_state.get('terminals') or [],
                            verify_bindings=any(WATCH_ROW.match(r.get('label') or '') and
                                                r.get('state', 'queued') in alloc.FILLABLE for r in rows),
                            every_label=not hold and any(r.get('state', 'queued') in alloc.FILLABLE for r in rows))
    seen = terms if isinstance(hc_state.get('terminals'), list) else None   # unread is not "nobody works"
    hold_watched(rows, terms, items)
    # A live worker already doing a row owns it before anything is handed out (no second copy).
    bound = bind_live_owners(rows, terms, now_ts(), apply=args.apply)
    # A read-only check previews the settled rows, so it never prints a launch command for finished work.
    rows, settled = settle_rows(rows if args.apply else copy.deepcopy(rows), root, {} if hold else hc_state,
                                None if prs_unread(root) else prs, {str(o['id']): o for o in items}, now_ts(),
                                record=args.apply)
    bound += left + settled if args.apply else left + [('after the pause: ' if paused() else 'check --apply will do this: ') + line for line in settled]
    if args.apply:
        rows, restarts = restart_from_lost_machines(rows, root, hc_state, None if prs_unread(root) else prs, terms, now_ts())
        bound += restarts
        if terms:
            rows, restarts = restart_ownerless(rows, root, hc_state, None if prs_unread(root) else prs, terms, holds, now_ts())
            bound += restarts
    found = ['FINISH LINE: #%s %s' % (p['number'],p['finishLineSafety']['reason']) for p in prs if (p.get('finishLineSafety') or {}).get('state') in ('hold','review')]
    found += ['MERGE WAIT: #%s %s' % (pr['number'], notice) for pr in prs if (notice := merge_wait_notice(pr))]
    found += stalled(terms, prs, now_ts(), apply=args.apply, hold=hold,
                    rows=rows, boundary=boundary, cwd=str(root), pr_holds=holds)
    orders, named = alloc.merge_orders(root), reported_rows(root, boundary)
    queue_findings, rows, workers = findings(rows, workers, apply=args.apply, work=work,
                                            active=machine_activity(machines_by_name()), hold=hold, boundary=boundary, cwd=str(root),
                                            merge_prs=orders, ours=project_rows(root), named=named,
                                            watched=scheduled_tasks.watched_root() if args.apply else '')
    if args.apply:
        args.after = scheduled_tasks.ask_pass
    found = bound + found + queue_findings + [line for tell in (held_line, waits_line) if (line := tell([r for r in rows if named(r)]))]
    found += [line] if (line := left_out_line(rows)) else []
    # Every open ask of Simon's is checked for a live owner and movement; its lines lead the output so they are
    # never buried under IDLE and NOT LAUNCHED lines (bin/ask_watch.py).
    watch_state = ask_watch.read_state()
    ask_lines, launches, reclaims, rows, watch_state = ask_watch.watch(
        flag_waits(items, prs), rows, prs, now_ts(), lambda w: obligations.owner_alive(w, terms) if terms else None, watch_state,
        apply=args.apply and not hold, ctx={'boundary': boundary, 'cwd': str(root)}, terms=terms)
    found = ask_lines + found
    ask_watch.write_state(watch_state)
    if args.apply:
        write(rows, workers)
        ask_watch.run_actions(launches, reclaims)
    if asked:  # a pause holds the queue's starts, not the fleet cleanup pass: detached and debounced
        alloc.kick_cleanup('Wake')
    standing = order_lines(rows, seen, root)
    if args.json:
        print(json.dumps({'order': standing, 'findings': found,
                          'actionable': actionable_findings(found), 'actionable_keys': actionable_keys(actionable_findings(found),rows,machines_by_name(),workers), 'summary': summary(rows)}, indent=2))
    else:
        print('\n'.join(found + standing + [summary(rows)]))
    return 1 if found else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('next', help='place the next eligible item across the fleet; exit 1 when none fits')
    p.add_argument('--machine', required=True)
    p.add_argument('--worker', help='the hc address of the worker that just finished')
    p.add_argument('--json', action='store_true')
    p.add_argument('--dry-run', action='store_true')
    p.set_defaults(fn=cmd_next)
    p = sub.add_parser('report', help="record a worker's done, ready or blocked report, then run next")
    p.add_argument('--worker', required=True)
    p.add_argument('--status', required=True, choices=('done', 'ready', 'blocked'))
    p.add_argument('--label')
    p.add_argument('--on', help='the named step only Simon can do (required for ready and blocked)')
    p.add_argument('--machine')
    p.set_defaults(fn=cmd_report)
    p = sub.add_parser('launch', help='revalidate and launch one claimed queue row, then bind its address')
    p.add_argument('--claim', required=True)
    p.add_argument('--path', help='set by a caller that launches by itself, never by hand: its name for `starts`')
    p.set_defaults(fn=cmd_launch)
    p = sub.add_parser('starts', help='read-only: every start the queue made by itself, oldest first: time, path (clock, '
                       'worker event: a finished worker or another session event, check --apply), row, machine, worker, reason')
    p.add_argument('--json', action='store_true')
    p.add_argument('--counts', action='store_true', help='starts in value order and the reasons given for others, then the totals of --tasks')
    p.add_argument('--tasks', action='store_true', help='per task, the worst first: false starts, stopped work, minutes over and waited, work '
                   'started again; per role: open work and answer times; then the totals and what no log holds')
    p.add_argument('--hours', type=float, default=24, help='the window of --tasks (default 24)')
    p.set_defaults(fn=cmd_starts)
    p = sub.add_parser('reclaim', help='requeue an uncertain launch after verifying terminal absence')
    p.add_argument('--claim')
    p.add_argument('--confirmed-absent', action='store_true')
    p.add_argument('--all-absent', action='store_true',
                   help='every unbound attempted launch: read each target machine\'s live Herdr inventory once and '
                        'requeue each claim whose terminal is absent; live or unreadable ones are kept')
    p.set_defaults(fn=cmd_reclaim)
    p = sub.add_parser('started', help='bind the worker a launch: line started')
    p.add_argument('--label', required=True)
    p.add_argument('--worker', required=True)
    p.set_defaults(fn=cmd_started)
    p = sub.add_parser('reconcile', help='discover project work and launch at most one fresh claim on this event')
    p.add_argument('--root', required=True)
    p.add_argument('--session', required=True)
    p.add_argument('--event-id', help='stable native event identity for delivery retries')
    p.add_argument('--drain-capacity', action='store_true',
                   help='native events: revalidate one claim at a time up to registered worker-slot capacity within the shared deadline')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=cmd_reconcile)
    p = sub.add_parser('check', help='idle workers beside fitting items, unlaunched and unnamed rows; exit 1 on any')
    p.add_argument('--json', action='store_true')
    p.add_argument('--apply', action='store_true', help='place queued work across the fleet using current capacity')
    p.add_argument('--root', help='the repo whose open PRs and obligations refill an empty queue (default: cwd)')
    p.set_defaults(fn=cmd_check)
    p = sub.add_parser('pause', help='start nothing from the queue on any path, and ask nobody to, until `resume` or the end')
    p.add_argument('reason')
    p.add_argument('--hours', type=float, default=4, help='it ends by itself after this (default 4)')
    p.add_argument('--except', dest='let', nargs='+', metavar='PR', help='after the reason: the rows of these pull requests may start; a new pause replaces the list')
    p.add_argument('--protects', help='what the pause keeps safe')
    p.add_argument('--for', dest='work', help='the work it is for')
    p.add_argument('--lets', help='what goes on all the same')
    p.add_argument('--his-words', help='Simon ordered this pause: his words as he typed them; only then a calm server beside waiting work raises no alarm')
    p.add_argument('--is-his', action='store_true', help=argparse.SUPPRESS)  # on_every_machine() alone gives it, after his words were found
    p.add_argument('--here', action='store_true', help='this machine alone; without it every machine of the list')
    p.set_defaults(fn=cmd_pause)
    p = sub.add_parser('resume', help='lift a pause')
    p.add_argument('--here', action='store_true', help='this machine alone; without it every machine of the list')
    p.set_defaults(fn=cmd_resume)
    p = sub.add_parser('order', help=f"the lead agent's order for named pull requests; it ends after {ORDER_H} h. Without numbers: show it")
    p.add_argument('prs', nargs='*')
    p.add_argument('--reason')
    p.add_argument('--root', help='a checkout of their repository (default: cwd)')
    p.add_argument('--clear', action='store_true')
    p.set_defaults(fn=cmd_order)
    p = sub.add_parser('value', help='every open item with its number; or write one estimate: value <PR or label> +6 --why "<source>"')
    p.add_argument('what', nargs='?')
    p.add_argument('number', nargs='?')
    p.add_argument('--step', action='store_true', help='the number is who passes this sales step in a week')
    p.add_argument('--why')
    p.add_argument('--root')
    p.set_defaults(fn=cmd_value)
    p = sub.add_parser('branch-users', help='read-only: the live chats on this machine that work on a branch')
    p.add_argument('repo')
    p.add_argument('branch')
    p.set_defaults(fn=cmd_branch_users)
    sub.add_parser('working-on', help='read-only: the checkout each live chat on this machine works in').set_defaults(fn=cmd_working_on)
    sub.add_parser('hook', help='UserPromptSubmit and Stop hook (stdin payload)')
    args = ap.parse_args(argv)
    if args.cmd == 'reconcile':
        if args.drain_capacity and not args.event_id:
            ap.error('--drain-capacity requires a stable --event-id')
        return args.fn(args)
    # what only reads, which a running pass itself asks for, and a stop that must not wait for one
    if args.cmd in ('starts', 'working-on', 'branch-users', 'pause', 'resume', 'order', 'value'):
        return args.fn(args)
    if args.cmd in ('launch', 'reclaim'):
        try:
            if args.cmd == 'launch':
                return cmd_launch(args)
            if args.all_absent:   # takes the queue lock and each claim's launch lock itself
                return cmd_reclaim(args)
            if not args.claim:
                ap.error('reclaim needs --claim C --confirmed-absent, or --all-absent')
            with launch_lock(args.claim), queue_lock():
                return cmd_reclaim(args)
        except BlockingIOError:
            print('a native launch is already in progress; the claim is preserved')
            return 1
    if args.cmd == 'hook':
        try:
            payload = json.load(sys.stdin)
        except ValueError:
            return 0
        try:
            with queue_lock(wait=False):
                out = hook(payload)
            if payload.get('asks_pass'):
                import scheduled_tasks
                scheduled_tasks.ask_pass()
        except BlockingIOError:
            prompt = str(payload.get('prompt') or '')
            import obligations
            mine, live = handed_queue(alloc.read_parked())
            wake = prompt.startswith('SESSION WAKE [') and not standing_elsewhere(live)
            commands = ['python3 ~/.agents/bin/machine_allocator.py rebalance --event wake'] if wake else []
            if wake and uses_queue(payload):
                reminder = queue_reminder(mine)
                if reminder:
                    commands.append(reminder)
            rows, workers = alloc.read_parked(), read_workers()
            for sender, message in obligations.handoffs(prompt):
                report = queue_report(sender, message, rows, workers)
                if report:
                    status, on = report
                    commands.append('python3 ~/.agents/bin/work_queue.py report --worker ' + shlex.quote(sender)
                                    + ' --status ' + status + (' --on ' + shlex.quote(on) if on else ''))
            out = json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit',
                              'additionalContext': '\n'.join(commands)}}) if commands else ''
        if out:
            print(out)
        return 0
    lock = queue_lock(timeout=LOCK_WAIT_S)
    try:
        lock.__enter__()
    except BlockingIOError:
        print(f'QUEUE BUSY: another queue command held the lock for {LOCK_WAIT_S} s; nothing was changed, run this again',
              file=sys.stderr)
        return 75
    try:
        code = args.fn(args)
    finally:
        lock.__exit__(None, None, None)
    if hasattr(args, 'after'):   # a pass that finds the lock held starts nothing
        args.after()
    return code


if __name__ == '__main__':
    sys.exit(main())
