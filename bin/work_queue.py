#!/usr/bin/env python3
"""Keep every machine fed: when a worker finishes, the next queued item that fits its machine goes out at once.

The queue is machine_allocator.py's parked.json (one store, no second queue): `park --state queued --label L
--priority P --where mac|any --brief "<brief>" [--owner <hc address>]` adds an item. This engine moves rows through
the states the allocator's `fill` leaves alone:

  queued | paused  -> running        `next` hands it to the freed machine (a fresh worker, or its owner)
  running          -> waiting-human  a worker reported it READY for Simon or BLOCKED on a step only he can do
  running          -> (removed)      a worker reported it done

  work_queue.py next --machine M [--worker ADDR] [--json] [--dry-run]
        the highest-priority, then oldest, queued or paused row that fits M (bin/machine_allocator.py queue_fits:
        Mac-only rows only on a macOS machine, pins, boundary). No capacity window: the finishing worker freed the
        slot the item takes. Prints one line to act on: `send:` (its owner's follow-up), `resume:` (a paused worker)
        or `launch:` (a fresh worker through worker_launch.py). Exit 1 when nothing fits.
  work_queue.py report --worker ADDR --status done|ready|blocked [--label L] [--on "<human-only step>"] [--machine M]
        record a worker's report and run `next` for its machine. ready and blocked need --on (the named step only
        Simon can do); anything else is not a block: requeue it with `park --state queued`.
  work_queue.py started --label L --worker ADDR      bind the worker a `launch:` line started
  work_queue.py check [--json] [--apply] [--root DIR]
        findings at a turn boundary: a worker idle IDLE_MIN+ minutes while an item fits its machine (with the
        `next` line that fixes it; --apply hands the item out), a machine running no agent at all while an item fits
        it (IDLE MACHINE; held only by the quota rules, quota_hold), a worker at done or idle whose PR still has
        open work (STALLED; --apply nudges it once per 30 min), a running row with no worker after IDLE_MIN, a
        waiting row with no named step. A queue that ran empty is not the end: with nothing queued or running,
        open work is rebuilt (open_work: this account's open PRs that are DIRTY (ready only), failing a check or still
        draft, and open obligations not owned by Simon) and "every worker done" beside it is a finding
        (QUEUE EMPTY WITH OPEN WORK); --apply queues it and hands it to idle workers whose machine is under its
        core count. Exit 1 on any finding.
  work_queue.py hook
        UserPromptSubmit: every worker report in an <hc>/<task-notification> block (bin/obligations.py handoffs)
        runs `report` + `next` and injects the QUEUE NEXT line, so nothing waits for the orchestrator to remember.
        Stop: in a session that uses the queue, runs `check --apply` and blocks once per finding set with the
        handed-out action lines.

Practice: a work queue whose idle consumers pull the next job when they finish (Celery prefetch / worker pull,
https://docs.celeryq.dev/en/stable/userguide/optimizing.html#prefetch-limits; Kubernetes Job work queue,
https://kubernetes.io/docs/tasks/job/fine-parallel-processing-work-queue/). Event-driven plus a turn-boundary
check: no daemon, no polling loop. The fix for workers that sat at 'done' for hours with items left (2026-12-10).

Standard library only; Python 3.9+.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import machine_allocator as alloc  # noqa: E402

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


def pick(rows, machine, worker=None):
    """The row `next` hands out: the worker's own follow-up first (owner == worker), then highest priority, oldest."""
    open_rows = [r for r in rows if r.get('state', 'queued') in alloc.FILLABLE and not alloc.queue_fits(r, machine)]
    if not open_rows:
        return None
    return sorted(open_rows, key=lambda r: (not (worker and r.get('owner') == worker),
                                            alloc.LEVEL_ORDER.get(r.get('priority'), 1), r.get('at', 0)))[0]


def slug(label):
    return re.sub(r'[^a-z0-9]+', '-', (label or 'task').lower()).strip('-')[:40] or 'task'


def action_line(row, machine, worker=None):
    brief = (row.get('brief') or row['label']).replace('"', '\\"')
    if row.get('state') == 'paused' and row.get('worker'):
        return 'resume: %s on %s (%s): hc send %s "resume heavy"' % (row['label'], machine['name'], row['priority'],
                                                                      row['worker'])
    if worker and row.get('owner') == worker:
        return 'send: %s (%s) to its owner: hc send %s "%s"' % (row['label'], row['priority'], worker, brief)
    on = '' if machine.get('local') else ' --on %s' % machine['name']
    boundary = ' --boundary %s' % row['boundary'] if row.get('boundary') else ''
    return ('launch: %s (%s) on %s: python3 ~/.agents/bin/worker_launch.py --name %s%s%s "%s"; then work_queue.py '
            'started --label "%s" --worker <its address>' % (row['label'], row['priority'], machine['name'],
                                                            slug(row['label']), on, boundary, brief, row['label']))


def take_next(rows, workers, machine_name, worker=None, ts=None, machines=None):
    """(row or None, line, rows, workers): mark the picked row running on the machine; a worker with nothing to take
    is recorded idle so `check` can find it."""
    ts = now_ts() if ts is None else ts
    machines = machines_by_name() if machines is None else machines
    machine = machines.get(machine_name) or {'name': machine_name, 'audit': {}}
    row = pick(rows, machine, worker)
    if row is None:
        if worker:
            workers[worker] = {'machine': machine_name, 'idle_since': workers.get(worker, {}).get('idle_since', ts)}
        return None, 'idle: %s has nothing queued that fits it' % machine_name, rows, workers
    line = action_line(row, machine, worker)
    bound = row.get('worker') if row.get('state') == 'paused' else (worker if row.get('owner') == worker else None)
    row.update(state='running', to=machine_name, started_at=ts, worker=bound)
    if worker:
        workers.pop(worker, None)  # its slot is taken again: by its own follow-up, or by the fresh worker launched
    return row, line, rows, workers


def apply_report(rows, workers, worker, status, label=None, on=None, machine=None, ts=None, machines=None, worker_alive=True):
    """Record a done/ready/blocked report, then hand the freed machine its next item. Returns (lines, rows, workers)."""
    ts = now_ts() if ts is None else ts
    machines = machines_by_name() if machines is None else machines
    hit = [r for r in rows if (label and r.get('label') == label) or (not label and worker and r.get('worker') == worker
                                                                      and r.get('state') == 'running')]
    if status == 'done' and not hit and (worker in workers or not worker_alive):
        if not worker_alive:
            workers.pop(worker, None)
        return [], rows, workers  # Its completion was already consumed.
    lines = []
    for r in hit:
        machine = machine or r.get('to') or r.get('machine')
        if status == 'done':
            rows = [x for x in rows if x is not r]
        else:
            r.update(state='waiting-human', on=on, waiting_since=ts)
            lines.append('waiting: %s on Simon: %s' % (r['label'], on))
    machine = machine or machine_of(worker, machines)
    if not worker_alive:
        workers.pop(worker,None)
    row, line, rows, workers = take_next(rows, workers, machine, worker if worker_alive else None, ts, machines)
    if row is not None or worker_alive:
        lines.append(line)
    if row is None and status == 'done' and worker and worker_alive:
        lines.append('end: %s is done with nothing queued for %s; end it after its learning check' % (worker, machine))
    return lines, rows, workers


# The UserPromptSubmit hook runs under a 10 s timeout (settings.json); past it the host blocks the prompt before any
# tool runs. Its slow reads (gh, hc send) share PROMPT_BUDGET_S, and a read that misses it fails open for this prompt
# and is logged, never retried in the same prompt. The fix for a Codex server whose PAT cannot read check statuses:
# every `gh pr list` there failed after 7-11 s, so three prompts in a row ended "Blocked by hook" (2026-12-11).
PROMPT_BUDGET_S = 5.0
PR_CACHE_TTL_S = 300    # one gh read per repo per 5 minutes, success or failure, across every hook and check


def log_line(text):
    """Append one timestamped line to the queue's hook log beside its state; never raises."""
    try:
        with open(workers_path().with_name('work-queue-hook.log'), 'a') as f:
            f.write('%s %s\n' % (time.strftime('%Y-%m-%dT%H:%M:%S%z'), text))
    except OSError:
        pass


def _pr_cache(root):
    import hashlib
    return workers_path().with_name('queue-prs-%s.json' % hashlib.sha1(str(root).encode()).hexdigest()[:12])


def open_prs(root, timeout=20):
    """This account's open PRs in the session's repo: WORK_QUEUE_PRS (JSON) in tests, else one `gh pr list`, cached
    PR_CACHE_TTL_S per repo whether it succeeded or failed (a failure keeps the last good list). A read that fails or
    passes `timeout` returns that last good list, or [], and logs why."""
    fixture = os.environ.get('WORK_QUEUE_PRS')
    if fixture is not None:
        return json.loads(fixture) if fixture.strip() else []
    cache = _pr_cache(root)
    try:
        held = json.loads(cache.read_text())
    except (OSError, ValueError):
        held = {}
    if held and time.time() - held.get('at', 0) < PR_CACHE_TTL_S:
        return held.get('prs', [])
    why = ''
    try:
        out = subprocess.run(['gh', 'pr', 'list', '--author', '@me', '--state', 'open', '--limit', '50', '--json',
                              'number,title,isDraft,mergeStateStatus,url,statusCheckRollup'], cwd=str(root),
                             capture_output=True, text=True, timeout=max(0.5, timeout))
        if out.returncode == 0 and out.stdout.strip():
            prs = json.loads(out.stdout)
            held = {'at': time.time(), 'ok': True, 'prs': prs}
        else:
            why = 'exit %s: %s' % (out.returncode, (out.stderr or '').strip()[:160])
    except subprocess.TimeoutExpired:
        why = 'timed out after %.1f s' % timeout
    except (OSError, ValueError) as e:
        why = str(e)[:160]
    if why:
        log_line('open_prs %s: gh pr list %s; using the last good list (%d PRs) for %d s'
                 % (root, why, len(held.get('prs', [])), PR_CACHE_TTL_S))
        held = {'at': time.time(), 'ok': False, 'prs': held.get('prs', [])}
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(held))
    except OSError:
        pass
    return held['prs']


def pr_work(pr):
    """What an agent still has to do on an open PR, or None: conflicts at merge prep, a failing check, still draft.
    The base merges in once, at merge prep (references/git-pr-deploy.md § CI runs once, at merge prep): BEHIND is
    never work (the merge queue tests the combination), and a draft's conflict waits for its merge prep. Queuing
    both put 22 'Merge main' commits on one PR branch, 12 in two days (2026-12-13)."""
    state = (pr.get('mergeStateStatus') or '').upper()
    if state == 'DIRTY' and not pr.get('isDraft'):
        return 'merge conflicts (DIRTY): merge origin/main, resolve, rerun its gates'
    failing = [c.get('name') or c.get('context') or '?' for c in pr.get('statusCheckRollup') or []
               if (c.get('conclusion') or c.get('state') or '').upper() in ('FAILURE', 'ERROR', 'TIMED_OUT')]
    if failing:
        return 'failing check %s: fix it and push' % ', '.join(failing[:3])
    if pr.get('isDraft'):
        return 'still draft: finish its unfinished gates and evidence'
    return None


def open_work(root, sid='', prs=None, obligation_rows=None):
    """[(label, brief)] an agent can do now, rebuilt from open work when the queue ran empty: open PRs with work
    left (pr_work) and open obligations whose owner is not Simon (bin/obligations.py collect)."""
    out = []
    for pr in (open_prs(root) if prs is None else prs):
        why = pr_work(pr)
        if why:
            out.append((('#%s %s' % (pr['number'], (pr.get('title') or '')[:60])).strip(),
                        'Finish PR #%s (%s): %s. Report to your parent with hc send; never address Simon.'
                        % (pr['number'], pr.get('url', ''), why)))
    if obligation_rows is None:
        try:
            import obligations
            obligation_rows, _ = obligations.collect(root, obligations._ledger_text(root), sid)
        except Exception:  # noqa: BLE001 - a missing ledger or hc never hides the PR half
            obligation_rows = []
    for r in obligation_rows:
        if r.get('kind') != 'simon' and r.get('status') in ('overdue', 'worker'):
            out.append(('ob %s' % r['id'], 'Open obligation %s: %s. Next: %s. Report to your parent with hc send; '
                        'never address Simon.' % (r['id'], r.get('item', ''), r.get('next', ''))))
    return out


def all_done(rows):
    """True when nothing is queued, paused or running: every worker is done or waiting on Simon."""
    return not any(r.get('state', 'queued') in alloc.FILLABLE + ('running',) for r in rows)


def refill(rows, work, ts):
    """Queue each open-work item not already in the queue; returns (rows, added labels)."""
    have = {r.get('label') for r in rows}
    added = []
    for label, brief in work:
        if label in have:
            continue
        rows.append({'label': label, 'state': 'queued', 'priority': 'normal', 'machine': None, 'worker': None,
                     'at': ts, 'brief': brief, 'owner': None, 'where': 'any', 'boundary': None, 'refilled': True})
        added.append(label)
    return rows, added


PR_IN_NAME = re.compile(r'(?<!\d)(\d{3,5})(?!\d)')
NUDGE_EVERY = 30 * 60   # one nudge per stalled worker and PR per 30 minutes
LABEL_READ_BUDGET_S = 2  # aggregate added metadata time within the 10-second prompt hook


def agent_terminals(timeout=30, inventory=None):
    """Live Claude and Codex terminals on every Herdr machine (hc ls), or [] when hc fails or passes `timeout`."""
    if inventory is None:
        try:
            out = subprocess.run(['hc', 'ls', '--json'], capture_output=True, text=True, timeout=timeout)
            inventory = json.loads(out.stdout).get('terminals', []) if out.returncode == 0 else []
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return []
    terms = [t for t in inventory if t.get('agent') in ('claude-code', 'codex') and t.get('state', 'live') == 'live']
    # hc ls omits labels; get only the candidates stalled() can act on. Keep private argv/env out of results.
    candidates = [t for t in terms if t.get('status') in ('done', 'idle') and not isinstance(t.get('labels'), dict)]
    deadline = time.monotonic() + LABEL_READ_BUDGET_S
    with ThreadPoolExecutor(max_workers=4) as pool:
        for terminal, labels in zip(candidates, pool.map(lambda t: terminal_labels(t, deadline), candidates)):
            terminal['labels'] = labels
    return terms


def terminal_labels(terminal, deadline=None):
    """Bound all metadata reads together; expired queued reads preserve unknown-owner fallback."""
    remaining = 5 if deadline is None else min(5, deadline - time.monotonic())
    if remaining <= 0:
        return {}
    try:
        out = subprocess.run(['hc', 'get', terminal['address'], '--json'], capture_output=True, text=True,
                             timeout=remaining)
        labels = json.loads(out.stdout).get('labels') if out.returncode == 0 else None
        return labels if isinstance(labels, dict) else {}
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return {}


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


def stalled(terms, prs, ts, apply=False, hold=False, deadline=None):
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
            why = pr_work(pr) if pr else None
            if not why:
                continue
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
                from worker_liveness import dispatch
                result = dispatch(t['address'],
                                'Your PR #%s still has open work (%s). Continue it to merge-ready now. If you are '
                                'waiting on CI or a review, arm a background wait on it (gh pr checks %s --watch, run '
                                'in the background) and reply with what you wait on. Stop only for a step only Simon '
                                'can do, and name it.' % (number, why, number),
                                  budget_seconds=6 if left is None else min(6, left))
                if not result['delivered']:
                    out.append(head + '; delivery unconfirmed; next: ' + result['next'])
                    continue
                seen[key] = ts
                head += '; nudged'
            out.append(head)
    if apply and out:
        seen_path.write_text(json.dumps(seen))
    return out


def machine_activity(machines):
    """Working agents per machine name from `hc ls` (Claude or Codex, status working), or None when hc fails."""
    try:
        out = subprocess.run(['hc', 'ls', '--json'], capture_output=True, text=True, timeout=30)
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


def quota_hold():
    """True while every subscription is past its floor or soft stop: the one standing reason a machine may sit idle
    with work queued (Simon 2026-12-11: "keep working until they've done all what i asked ... except for the quota
    rules"). bin/subscription_balance.py and bin/quota_resume.py own those rules."""
    try:
        import quota_resume
        import subscription_balance
        if subscription_balance.load_subs():
            return not subscription_balance.decide()['order']
        return bool(quota_resume.soft_stop('claude')) and bool(quota_resume.soft_stop('codex'))
    except Exception:  # noqa: BLE001
        return False


def findings(rows, workers, ts=None, machines=None, apply=False, work=None, loads=None, active=None, hold=False):
    """(findings, rows, workers) at a turn boundary: a worker (its slot) idle IDLE_MIN+ minutes while an item fits
    its machine, a running row no worker took, a wait with no named step. With apply, each idle finding is fixed
    on the spot: the item is handed out (take_next) and its action line is part of the finding."""
    ts = now_ts() if ts is None else ts
    machines = machines_by_name() if machines is None else machines
    out = []
    if work and all_done(rows):
        fresh = [w for w in work if w[0] not in {r.get('label') for r in rows}]
        if fresh:
            out.append('QUEUE EMPTY WITH OPEN WORK: every worker is done while %d item(s) need no human: %s; '
                       'the queue %s' % (len(fresh), ', '.join(w[0] for w in fresh[:6]),
                                         'is refilled with them' if apply else 'needs them: work_queue.py check --apply'))
            if apply:
                rows, _ = refill(rows, fresh, ts)
    for addr, w in sorted(workers.items()):
        idle_min = (ts - w.get('idle_since', ts)) / 60
        machine = machines.get(w.get('machine')) or {'name': w.get('machine'), 'audit': {}}
        row = pick(rows, machine, addr)
        load = (loads or {}).get(machine['name']) or {}
        if row is not None and load.get('load_per_core') is not None and load['load_per_core'] >= 1.0:
            out.append('HELD: %s has "%s" for it but its load is at its core count (%.2f per core)' % (
                machine['name'], row['label'], load['load_per_core']))
            continue
        if idle_min >= IDLE_MIN and row is not None:
            head = 'IDLE: %s on %s for %d min while "%s" (%s) fits it' % (addr, machine['name'], idle_min,
                                                                           row['label'], row.get('priority', 'normal'))
            if apply:
                _, line, rows, workers = take_next(rows, workers, machine['name'], addr, ts, machines)
                out.append(head + '; handed out, act on it now: ' + line)
            else:
                out.append(head + '; fix: work_queue.py next --machine %s --worker %s' % (machine['name'], addr))
    for name, count in sorted((active or {}).items()):   # a whole machine running no agent beside fitting work
        machine = machines.get(name)
        row = pick(rows, machine, None) if machine and count == 0 else None
        if row is None or hold:
            continue
        head = 'IDLE MACHINE: %s runs no agent while "%s" (%s) fits it' % (name, row['label'],
                                                                         row.get('priority', 'normal'))
        if apply:
            _, line, rows, workers = take_next(rows, workers, name, None, ts, machines)
            out.append(head + '; handed out, act on it now: ' + line)
        else:
            out.append(head + '; fix: work_queue.py next --machine %s' % name)
    for r in rows:
        if r.get('state') == 'running' and not r.get('worker') and (ts - r.get('started_at', ts)) / 60 >= IDLE_MIN:
            out.append('NOT LAUNCHED: %s was handed to %s %d min ago and no worker took it; launch it, then '
                       'work_queue.py started --label "%s" --worker <address>' % (
                           r['label'], r.get('to'), (ts - r['started_at']) / 60, r['label']))
        if r.get('state') == 'waiting-human' and not (r.get('on') or '').strip():
            out.append('UNNAMED WAIT: %s waits with no named human-only step; name it (work_queue.py report '
                       '--label "%s" --status blocked --on "<step>") or requeue it' % (r['label'], r['label']))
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


def label_in(text, rows, worker):
    for r in rows:
        if r.get('label') and r['label'].lower() in (text or '').lower():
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
            parsed = parse_report(sender, text)
            if not parsed:
                continue
            status, on = parsed
            if not checked_inventory:
                import worker_liveness
                result = worker_liveness.hc_json(['ls'], timeout=min(1, max(.1, deadline-time.monotonic())))
                inventory=result.get('terminals') if isinstance(result,dict) else None
                checked_inventory=True
            alive = obligations.owner_alive(sender, inventory) is not False
            consumed = True
            lines, rows, workers = apply_report(rows, workers, sender, status, label_in(text, rows, sender), on,worker_alive=alive)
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
        return '\n'.join(out)
    if ev == 'Stop' and not payload.get('stop_hook_active') and uses_queue(payload):
        rows, workers = alloc.read_parked(), read_workers()
        work, loads = None, None
        if all_done(rows):  # the queue ran out: rebuild it from open work before calling the fleet done
            import obligations
            root = obligations._root(payload.get('cwd'))
            work = open_work(root, str(payload.get('session_id') or ''))
            if work and workers:
                try:
                    loads, _ = alloc.live_loads(alloc.read_registry())
                except Exception:  # noqa: BLE001 - an unreachable box never blocks the refill
                    loads = None
        hold = quota_hold()
        found, rows, workers = findings(rows, workers, apply=True, work=work, loads=loads,
                                        active=machine_activity(machines_by_name()), hold=hold)
        import obligations
        found += stalled(agent_terminals(), open_prs(obligations._root(payload.get('cwd'))), now_ts(), apply=True,
                         hold=hold)
        if found:
            write(rows, workers)
            import obligations
            if obligations._gate_once('work-queue', str(payload.get('session_id') or ''), '\n'.join(found)):
                return json.dumps({'decision': 'block', 'reason': '\n'.join(found) + '\nApply each fix now; the queue '
                                   'stays empty only when every item is done or waits on a named human-only step. '
                                   'Fires once per finding set.'})
    return ''


def cmd_next(args):
    rows, workers = alloc.read_parked(), read_workers()
    row, line, rows, workers = take_next(rows, workers, args.machine, args.worker)
    if not args.dry_run:
        write(rows, workers)
    print(json.dumps({'row': row, 'line': line}, indent=2) if args.json else line)
    return 0 if row else 1


def cmd_report(args):
    if args.status in ('ready', 'blocked') and not (args.on or '').strip():
        raise SystemExit('report --status %s needs --on "<the step only Simon can do>"; a block an agent can clear '
                         'is not a wait: requeue it with machine_allocator.py park --state queued' % args.status)
    rows, workers = alloc.read_parked(), read_workers()
    lines, rows, workers = apply_report(rows, workers, args.worker, args.status, args.label, args.on, args.machine)
    write(rows, workers)
    print('\n'.join(lines))
    return 0


def cmd_started(args):
    rows, workers = alloc.read_parked(), read_workers()
    hit = [r for r in rows if r.get('label') == args.label]
    for r in hit:
        r.update(worker=args.worker, state='running')
    workers.pop(args.worker, None)
    write(rows, workers)
    print('started %s on %s' % (args.label, args.worker) if hit else 'no queue row labelled %s' % args.label)
    return 0 if hit else 1


def cmd_check(args):
    rows, workers = alloc.read_parked(), read_workers()
    work = None
    if all_done(rows):
        import obligations
        work = open_work(obligations._root(args.root), '')
    hold = quota_hold()
    found, rows, workers = findings(rows, workers, apply=args.apply, work=work,
                                    active=machine_activity(machines_by_name()), hold=hold)
    import obligations
    found += stalled(agent_terminals(), open_prs(obligations._root(args.root)), now_ts(), apply=args.apply, hold=hold)
    if args.apply:
        write(rows, workers)
    if args.json:
        print(json.dumps({'findings': found, 'summary': summary(rows)}, indent=2))
    else:
        print('\n'.join(found + [summary(rows)]))
    return 1 if found else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('next', help='hand the freed machine its next fitting item; exit 1 when none fits')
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
    p = sub.add_parser('started', help='bind the worker a launch: line started')
    p.add_argument('--label', required=True)
    p.add_argument('--worker', required=True)
    p.set_defaults(fn=cmd_started)
    p = sub.add_parser('check', help='idle workers beside fitting items, unlaunched and unnamed rows; exit 1 on any')
    p.add_argument('--json', action='store_true')
    p.add_argument('--apply', action='store_true', help='hand each idle slot its fitting item now (the Stop hook does)')
    p.add_argument('--root', help='the repo whose open PRs and obligations refill an empty queue (default: cwd)')
    p.set_defaults(fn=cmd_check)
    sub.add_parser('hook', help='UserPromptSubmit and Stop hook (stdin payload)')
    args = ap.parse_args(argv)
    if args.cmd == 'hook':
        try:
            payload = json.load(sys.stdin)
        except ValueError:
            return 0
        out = hook(payload)
        if out:
            print(out)
        return 0
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
