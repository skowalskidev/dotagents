#!/usr/bin/env python3
"""Bounded periodic fleet health pass on existing heartbeat/nightly events, with owner-safe cleanup."""
from __future__ import annotations
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import machine_status as status

CADENCE_S = 2 * 3600
RUN_BUDGET_S = 15 * 60
OBLIGATION_ID = 'machine-health'


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def findings(rows):
    out = []
    for name, row in rows.items():
        def add(kind, evidence):
            out.append({'machine': name, 'kind': kind, 'evidence': evidence})
        if row.get('unknown'):
            add('unknown', row['unknown'])
            continue
        mem = row.get('memory') or {}
        total, available = mem.get('ram_gib'), mem.get('mem_available_gib')
        if available is not None and available < max(1, (total or 0) * 0.1):
            add('memory-headroom', 'available %.2f GiB' % available)
        if (mem.get('memory_pressure_level') or 0) >= 2 or (row.get('load_probe', {}).get('psi_memory_some10') or 0) >= 20:
            add('memory-pressure', 'native pressure or PSI at admission warning')
        if (row.get('swap_percent') or 0) >= 95:
            add('swap-headroom', 'swap %.1f%% used' % row['swap_percent'])
        if (row.get('disk_percent') or 0) >= 90 or (row.get('inode_percent') or 0) >= 95:
            add('disk-headroom', 'disk or inode reserve below its threshold')
        logs = row.get('logs') or {}
        if logs.get('new_oom_events'):
            add('oom', '%d new kernel/systemd events' % logs['new_oom_events'])
        if logs.get('jetsam_reports'):
            add('jetsam', '%d reports; cause requires triage' % logs['jetsam_reports'])
        if logs.get('journal_errors'):
            add('journal-errors', '%d errors since previous sample' % logs['journal_errors'])
        if any(logs.get('failed_units', {}).values()):
            add('failed-units', 'systemd units failed; see latest.json metadata')
        if logs.get('unknown'):
            add('unknown-logs', ', '.join(logs['unknown']))
        if not row.get('herdr_available'):
            add('unknown-terminals', 'Herdr liveness unavailable')
        if row.get('stale_candidates'):
            add('idle-candidates', '%d idle >=2h; reaper must prove ownership/completion' % row['stale_candidates'])
        if row.get('zombies'):
            add('zombies', '%d zombie processes; inspect parent' % row['zombies'])
        for alert in row.get('auth', {}).get('alerts', []):
            add('subscription-auth', alert)
    return out


def owner_terminal():
    try:
        import agent_roles
        term = agent_roles.find(agent_roles.load(), 'orchestrator')
        return term.get('address') if term else 'orchestrator'
    except (Exception, SystemExit):
        return 'orchestrator'


def obligation(root, owner, issues):
    """One fleet incident item, updated without duplicating it; owner closes it after triage."""
    import obligations
    items, _ = obligations.store_state(root)
    previous = items.get(OBLIGATION_ID)
    if not issues:
        return previous['id'] if previous and previous.get('state') != 'closed' else None
    summary = '; '.join('%s %s' % (r['machine'], r['kind']) for r in issues[:6])
    item = 'Machine health: ' + summary
    if previous and previous.get('state') != 'closed' and previous.get('item') == item:
        return OBLIGATION_ID
    obligations.store_add(root, {'t': 'open', 'id': OBLIGATION_ID, 'source': 'machine-health',
                                'owner': owner or owner_terminal(), 'item': item, 'pr': '',
                                'next': 'Inspect private state/machine-health/latest.json and events.json; '
                                        'triage unknowns and recurring causes, then config-update/config-sync.'})
    return OBLIGATION_ID


def cleanup_machines(rows):
    """Only delegate to the reaper's existing gates. No name/age matching or direct signals."""
    results = {}
    for name, row in rows.items():
        if row.get('unknown'):
            results[name] = 'skipped: machine not measured'
            continue
        if name == 'local':
            cmd = [sys.executable, str(HERE / 'session-reaper.py'), 'tick', '--event', 'MachineHealth']
        else:
            code = "import pathlib,runpy,sys; sys.argv=['session-reaper.py','tick','--event','MachineHealth']; runpy.run_path(str(pathlib.Path.home()/'.agents/bin/session-reaper.py'),run_name='__main__')"
            cmd = ['hc', 'exec', '--on', name, '--timeout', '120', 'python3', '-c', code]
        # run() never prints stderr, which could contain data from an external program.
        rc, _ = status.run(cmd, timeout=125)
        results[name] = 'reaper completed' if rc == 0 else 'reaper failed or timed out; inspect its private log'
    return results


def run_check(root, owner='', cleanup=False):
    root = str(Path(root).resolve())
    store = status.state_dir()
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (store / 'run.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'skipped': 'another health pass is running'}
        previous = read_json(store / 'latest.json', {})
        rows = status.fleet(previous)
        status.save(rows)
        issues = findings(rows)
        cleanup_result = cleanup_machines(rows) if cleanup else 'not requested'
        deltas = {}
        if cleanup:
            after = status.fleet(rows)
            status.save(after)
            for name, before in rows.items():
                current = after.get(name, {})
                def delta(field):
                    a, b = before.get(field), current.get(field)
                    return round(b - a, 3) if a is not None and b is not None else None
                a = before.get('memory', {}).get('mem_available_gib')
                b = current.get('memory', {}).get('mem_available_gib')
                deltas[name] = {'available_change_gib': round(b - a, 3) if a is not None and b is not None else None,
                                'swap_used_change_gib': delta('swap_used_gib'),
                                'agent_count_change': delta('agent_processes'),
                                'note': 'observed before/after delta, not isolated causal attribution'}
        report = {'at': time.time(), 'root': root, 'findings': issues,
                  'cleanup': cleanup_result, 'memory_change': deltas,
                  'obligation': obligation(root, owner, issues)}
        status.atomic_json(store / 'health.json', report)
        return report


def start_due(root, owner='', force=False, cleanup=False):
    """Heartbeat/nightly returns immediately; at most one bounded one-shot is started every two hours."""
    if os.environ.get('AGENT_MACHINE_HEALTH') == 'off':
        return {'skipped': 'disabled'}
    store = status.state_dir()
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (store / 'due.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'skipped': 'another trigger is scheduling'}
        now = time.time()
        mark = read_json(store / 'schedule.json', {})
        if now - mark.get('at', 0) < CADENCE_S and not force:
            return {'skipped': 'not due', 'next_at': mark['at'] + CADENCE_S}
        # Native run.lock prevents a forced nightly and a heartbeat pass from overlapping.
        args = [sys.executable, str(Path(__file__).resolve()), 'run', '--root', str(Path(root).resolve()), '--owner', owner]
        if cleanup:
            args.append('--cleanup')
        with (store / 'run.log').open('w') as output:
            child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                     start_new_session=True, close_fds=True)
        mark = {'at': now, 'pid': child.pid, 'deadline': now + RUN_BUDGET_S, 'root': str(root)}
        status.atomic_json(store / 'schedule.json', mark)
        return mark


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('command', choices=('run', 'due', 'status'))
    ap.add_argument('--root', default=str(Path.home() / '.agents'))
    ap.add_argument('--owner', default='')
    ap.add_argument('--cleanup', action='store_true')
    a = ap.parse_args(argv)
    if a.command == 'status':
        result = read_json(status.state_dir() / 'health.json', {'unknown': 'no completed health pass'})
    elif a.command == 'due':
        result = start_due(a.root, a.owner, cleanup=a.cleanup)
    else:
        result = run_check(a.root, a.owner, a.cleanup)
    print(json.dumps(result, indent=1))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
