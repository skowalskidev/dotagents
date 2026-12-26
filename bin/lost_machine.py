#!/usr/bin/env python3
"""A machine that stops answering strands the pull requests its workers held; after 5 minutes they restart elsewhere.

WHY: 22 Dec 2026, a server stopped answering with five PR workers on it and nothing moved the PRs Simon had ordered
merged. It came back 25 minutes later with every worker alive, so a restart elsewhere also needs the way back: two
workers must never write to one PR.

Kubernetes does the same with the pods of an unreachable node: they stay bound for 300 seconds, are then evicted and
start elsewhere, and the old ones are ended when the node answers again
(https://kubernetes.io/docs/concepts/scheduling-eviction/taint-and-toleration/).

step() runs in the queue's own passes (bin/work_queue.py check --apply and reconcile), under the queue lock:
  answering    remember which workers were working there; drop a restart that has not started; tell a worker whose PR
               was restarted to stop, never end it (its disk may hold work nobody else has)
  login ended  (bin/login_ends.py signed_out) the same as silent, for the workers of that agent alone; it may be noticed up to
               LOGIN_SEEN_S late, so a worker counts as unfinished that long
  silent       remember since when; from DOWN_S on, queue one restart per open PR held by a high-priority worker that
               was working when last seen, unless a live worker elsewhere already holds that PR
Only a PR has a pushed head to restart from, so a worker with no open PR is named, not restarted.

Standard library only. State: state/lost-machines.json.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

DOWN_S = 300          # the machine must be silent this long, seen on two passes: one lost read moves nothing
SEEN_WORKING_S = 900  # a worker counts as unfinished when it was seen working this recently before the silence
LOGIN_SEEN_S = 2 * 3600  # the health pass reads the logins about once an hour
KIND = 'lost-machine'


def path() -> Path:
    import machine_allocator as alloc
    return alloc.worker_priorities_path().with_name('lost-machines.json')


def read() -> dict:
    try:
        data = json.loads(path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write(state: dict) -> None:
    import atomic_file
    path().parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path(), json.dumps(state, indent=1), mode=0o600)


def receipt(address: str) -> dict:
    import worker_launch
    try:
        data = json.loads(worker_launch.receipt_path(address).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def names(text, number) -> bool:
    return bool(re.search(r'(?<!\d)%s(?!\d)' % re.escape(str(number)), text or ''))


def held_prs(worker, saved, prs, reports=None) -> list:
    """The open PRs a worker holds, by work_queue.worker_prs: its name, its own reports, else its brief."""
    import work_queue
    held = work_queue.worker_prs(worker['name'], saved.get('labels'), saved.get('brief'), worker.get('address'),
                                 [p['number'] for p in prs], reports or {})
    return [p for p in prs if str(p['number']) in held]


def tell(address: str, text: str) -> bool:
    try:
        import machine_allocator
        return machine_allocator.run_hc(['hc', 'send', address, text], capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def restart_row(machine, worker, pr, saved, cwd, ts) -> dict:
    """One queue row that starts the worker's own brief again from what was pushed."""
    import worker_launch
    number, branch = str(pr['number']), pr.get('headRefName') or ''
    return {'label': 'restart #%s from its pushed head (%s was on %s)' % (number, worker['name'], machine),
            'state': 'queued', 'priority': 'high', 'machine': None, 'worker': None, 'at': ts, 'owner': None,
            'where': 'mac' if saved.get('needs') == 'macos' else 'any', 'boundary': saved.get('boundary'), 'cwd': cwd,
            'kind': KIND, 'lost': {'machine': machine, 'address': worker['address'], 'pr': number},
            'brief': worker_launch.task_brief(saved['brief']) + (
                '\n\nRestart: %s stopped answering while worker %s held PR #%s, so this copy takes over. Start from the '
                "pushed head: fetch origin and check out %s in your own worktree. Nothing on that machine's disk is "
                'available. Read what the pushed commits already do and do only the rest. Before each push, fetch: when '
                'the branch moved, merge it, never force.' % (machine, worker['name'], number,
                                                              'branch ' + branch if branch else 'the PR branch'))}


def step(rows, hc_state, prs, ts, cwd, priority_of, holder_of, send=tell, receipt_of=receipt, reports=None, signed_out=None):
    """(rows, notes) after one look at the fleet. signed_out: {machine: agents whose login there has ended}. prs: the open PRs just read, or None (then nothing is queued).
    priority_of(worker, number) -> 'high' ...; holder_of(number, skip) -> a live worker elsewhere on that PR, or None."""
    machines, terminals = hc_state.get('machines'), hc_state.get('terminals')
    if not isinstance(machines, list) or not isinstance(terminals, list):
        return rows, []
    state, notes, rows = read(), [], list(rows)
    before = json.dumps(state, sort_keys=True)
    for name, up in ((m.get('name'), m.get('state') == 'connected') for m in machines if m.get('name')):
        here = state.setdefault(name, {})
        out = set((signed_out or {}).get(name) or ()) if up else set()
        if up:
            if not out:
                here.pop('down_since', None)
            live = {t['address']: t for t in terminals if (t.get('address') or '').startswith(name + '/')
                    and t.get('state', 'live') in ('live', None)}
            for address, moved in list((here.get('moved') or {}).items()):
                row = next((r for r in rows if (r.get('lost') or {}).get('address') == address
                            and r['lost']['pr'] == moved['pr']), None)
                if out and moved.get('agent') in out:
                    continue  # it cannot work here until somebody signs in again
                if address in live and row and row.get('state') == 'queued' and not row.get('launch_attempted'):
                    rows.remove(row)
                    rows.extend([moved['row']] if moved.get('row') else [])
                    notes.append('%s answers again: %s carries on with #%s, its restart is cancelled'
                                 % (name, moved['name'], moved['pr']))
                elif address in live and not send(address, (
                        'STOP work on PR #%s: %s did not answer for over 5 minutes, so that PR was restarted by %s. Do not '
                        'push to its branch. Commit what you have here, then report to %s which of your commits the PR '
                        'does not have.') % (moved['pr'], name, (row or {}).get('worker') or 'another worker',
                                             moved.get('parent') or 'your parent')):
                    continue  # not delivered: the next pass tries again
                elif address in live:
                    notes.append('%s answers again: told %s to stop, #%s was restarted elsewhere; compare their commits'
                                 % (name, address, moved['pr']))
                here['moved'].pop(address)
            seen = {a: w for a, w in (here.get('working') or {}).items() if a in live and ts - w['at'] < LOGIN_SEEN_S}
            seen.update({a: {'name': t.get('name') or a, 'at': ts, 'agent': str(t.get('agent') or '').partition('-')[0]} for a, t in live.items() if t.get('status') == 'working'})
            here['working'] = seen
            if not out:
                continue
        since = here.setdefault('down_since', ts)
        if ts - since < DOWN_S or prs is None:
            continue
        for address, worker in (here.get('working') or {}).items():
            if address in (here.get('moved') or {}) or since - worker['at'] > (LOGIN_SEEN_S if out else SEEN_WORKING_S) or (
                    out and (worker.get('agent') not in out or worker['at'] == ts)):  # still at work: its login holds for now
                continue
            worker, saved = dict(worker, address=address), receipt_of(address)
            for pr in held_prs(worker, saved, prs, reports) if saved.get('brief') else ():
                number = str(pr['number'])
                if priority_of(worker, number) not in ('live', 'high') or holder_of(number, address) or any(
                        names(r['label'], number) for r in rows
                        if r.get('state') in ('queued', 'running') and r.get('worker') != address):
                    continue
                own = next((r for r in rows if r.get('worker') == address), None)
                if own:  # kept with the move: back in the queue if the worker carries on, never run a second time
                    rows.remove(own)
                rows.append(restart_row(name, worker, pr, saved, cwd, ts))
                here.setdefault('moved', {})[address] = {'pr': number, 'name': worker['name'], 'at': ts, 'agent': worker.get('agent') or '',
                                                         'parent': saved.get('parent'), 'row': own}
                notes.append('%s %s for %d min: #%s (%s) is queued to restart from its pushed head'
                             % (name, 'signed out' if out else 'silent', (ts - since) // 60, number, worker['name']))
    if json.dumps(state, sort_keys=True) != before:
        write(state)
    return rows, notes


ORDERED = '_ordered'  # state key: {PR number: when it was first seen with a merge order and no live worker}
OWNERLESS_S = 600     # a relaunch or a report in flight gets this long before the PR counts as left alone


def ownerless(rows, hc_state, prs, ordered, holds, ts, cwd, holder_of, reports=None, receipt_of=receipt, ruled_out=()):
    """(rows, notes): each open PR Simon ordered merged that has had no live worker and no queue row for OWNERLESS_S gets one
    high-priority row that carries on from its pushed head. WHY: a parked or ended worker left its ordered PR standing until
    he asked again (#2417, 22 Dec 2026). Quiet while a machine that may hold the worker is unreachable (step owns that),
    and for a PR that waits on Simon. A PR that is ready to merge needs no worker: it is only named."""
    down = [m['name'] for m in hc_state.get('machines') or [] if m.get('name') and m.get('state') != 'connected'
            and m['name'] not in ruled_out]
    if prs is None or down or not isinstance(hc_state.get('terminals'), list):
        return rows, []
    state, rows, notes = read(), list(rows), []
    before, now_seen = state.get(ORDERED) or {}, {}
    for pr in prs:
        number = str(pr.get('number'))
        if number not in ordered or number in holds or holder_of(number) or any(
                names(r.get('label'), number) for r in rows if r.get('state', 'queued') in ('queued', 'running', 'paused')):
            continue
        since = now_seen[number] = before.get(number, ts)
        if ts - since < OWNERLESS_S:
            continue
        if not pr.get('isDraft') and pr.get('mergeStateStatus') == 'CLEAN':
            notes.append('ORDERED AND READY: #%s has his merge order, green checks and no worker; merge it now' % number)
            continue
        last = next((a for a in (reports or {}).get(number, ()) if receipt_of(a).get('brief')), None)
        saved = receipt_of(last) if last else {}
        rows.append(ordered_row(pr, last, saved, cwd, ts))
        del now_seen[number]
        log_unowned(number, (ts - since) // 60, ts)
        notes.append('ORDERED, NO WORKER: #%s had none for %d min; queued first, from its pushed head'
                     % (number, (ts - since) // 60))
    if now_seen != before:
        write(dict(read(), **{ORDERED: now_seen}))
    return rows, notes


def log_unowned(number, minutes, ts) -> None:
    """One row for KPIS.md § Units, "Merge orders". A failed write never stops the restart."""
    try:
        import orchestrator_log
        orchestrator_log._append([{'t': 'ordered-unowned', 'at': orchestrator_log._iso_at(ts), 'pr': number,
                                   'minutes': int(minutes)}], orchestrator_log.log_path())
    except OSError:
        pass


def unowned_now(ts) -> list:
    """The ordered PRs that have no live worker and no queue row right now, past OWNERLESS_S."""
    return sorted(n for n, since in (read().get(ORDERED) or {}).items() if ts - since >= OWNERLESS_S)


def ordered_row(pr, last, saved, cwd, ts) -> dict:
    import worker_launch
    number, branch = str(pr['number']), pr.get('headRefName') or ''
    brief = ('Carry PR #%s to its merge. Simon ordered it merged (the order is in this project\'s decision ledger) and no live '
             'worker holds it%s. Start from the pushed head: fetch origin and check out %s in your own worktree. Read what the '
             'pushed commits and the PR\'s feedback already settle, do only the rest, pass the landing gate, then report to your '
             'parent. Before each push, fetch: when the branch moved, merge it, never force.'
             % (number, '; %s worked on it last' % last if last else '', 'branch ' + branch if branch else 'the PR branch'))
    if saved.get('brief'):
        brief += '\n\nThe last worker\'s own brief:\n' + worker_launch.task_brief(saved['brief'])
    return {'label': 'merge-%s carry on' % number, 'state': 'queued', 'priority': 'high', 'machine': None, 'worker': None,
            'at': ts, 'owner': None, 'where': 'mac' if saved.get('needs') == 'macos' else 'any',
            'boundary': saved.get('boundary'), 'cwd': cwd, 'kind': 'ordered-pr', 'brief': brief}
