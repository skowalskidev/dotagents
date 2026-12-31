#!/usr/bin/env python3
"""Bounded periodic fleet health pass on existing heartbeat/nightly events, with owner-safe cleanup."""
from __future__ import annotations
import argparse
import fcntl
import hashlib
import math
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import machine_status as status
import host_platform  # noqa: E402

CADENCE_S = 2 * 3600
RUN_BUDGET_S = 15 * 60
OBLIGATION_ID = 'machine-health'


def _disk_used_max():
    """Used % at which disk headroom is a finding: the same floor that makes the reaper sweep at once
    (bin/state_retention.py FLOOR_FREE, 15% free), so one threshold drives both."""
    try:
        import state_retention
        return 100 - state_retention.FLOOR_FREE * 100
    except Exception:  # noqa: BLE001
        return 85


DISK_USED_MAX = _disk_used_max()


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def lasting_zombies(row, before):
    """The ended processes nobody collected that the reading before this one saw too: a busy parent collects its own a little later, and
    how long one has been ended is written nowhere (its age counts from its start)."""
    def names(r):
        return {(z.get('pid'), z.get('birth')) for z in (r or {}).get('zombie_processes') or []}
    return len(names(row) & names(before))


def findings(rows, before=None):
    out = []
    for name, row in rows.items():
        def add(kind, evidence):
            out.append({'machine': name, 'kind': kind, 'evidence': evidence})
        if row.get('left_alone'):
            continue  # not contacted on his word: that is no fault of the machine
        if row.get('unknown'):
            add('unknown', row['unknown'])
            continue
        mem = row.get('memory') or {}
        total, available = mem.get('ram_gib'), mem.get('mem_available_gib')
        if available is not None and available < max(1, (total or 0) * 0.1):
            add('memory-headroom', 'available %.2f GiB' % available)
        if (mem.get('memory_pressure_level') or 0) >= 2 or (row.get('load_probe', {}).get('psi_memory_some10') or 0) >= 20:
            add('memory-pressure', 'native pressure or PSI at admission warning')
        if available is not None and available < max(1, (total or 0) * 0.1) and (row.get('swap_percent') or 0) >= 95:
            add('swap-headroom', 'swap %.1f%% used' % row['swap_percent'])
        if (row.get('disk_percent') or 0) >= DISK_USED_MAX or (row.get('inode_percent') or 0) >= 95:
            add('disk-headroom', 'disk or inode reserve below its threshold')
        logs = row.get('logs') or {}
        if logs.get('new_oom_events'):
            add('oom', '%d new kernel/systemd events' % logs['new_oom_events'])
        if logs.get('jetsam_reports'):
            add('jetsam', '%d reports; cause requires triage' % logs['jetsam_reports'])
        if logs.get('journal_errors') and 'jetsam_reports' not in logs:  # a Mac writes tens of thousands of such lines in a quiet hour: only counted
            add('journal-errors', '%d errors since previous sample' % logs['journal_errors'])
        if any(logs.get('failed_units', {}).values()):
            add('failed-units', 'systemd units failed; see latest.json metadata')
        # A Mac's error count takes longer to read than its limit and nothing acts on it: no finding each pass, the gap stays in the
        # reading and in the status table (31 Dec 2026).
        gaps = [g for g in logs.get('unknown') or [] if g != 'unified-log-timeout']
        if gaps:
            add('unknown-logs', ', '.join(gaps))
        if not row.get('herdr_available'):
            add('unknown-terminals', 'Herdr liveness unavailable')
        if row.get('stale_candidates'):
            add('idle-candidates', '%d idle >=2h; reaper must prove ownership/completion' % row['stale_candidates'])
        lasting = lasting_zombies(row, (before or {}).get(name))
        if lasting:
            add('zombies', '%d zombie processes, in two readings; inspect parent' % lasting)
        for alert in row.get('auth', {}).get('alerts', []):
            add('subscription-auth', alert)
        if unprotected(row):
            add('docker-firewall', 'host firewall %s and %d container port(s) bound on all interfaces'
                % (row['docker_firewall'], row['docker_public_binds']))
        update = row.get('herdr_update')
        if update is not None:
            if update.get('status') == 'failed':
                add('herdr-update-failed', update.get('reason') or 'Herdr update failed')
            if update.get('stale'):
                add('herdr-update-stale', 'no verified Herdr release check in 3 days; ' + update.get('reason', ''))
    return out


def admission_findings(at=None):
    """Allocator state against queued work: a machine held in setup beside queued items is idle capacity the
    resource checks above never see (machine_allocator.setup_stall owns the rule and its resume line)."""
    try:
        import machine_allocator as alloc
        machines = alloc.read_registry().get('machines', [])
        queued = sum(1 for r in alloc.read_parked() if r.get('state', 'queued') in alloc.FILLABLE)
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        return [{'machine': 'fleet', 'kind': 'unknown-admission', 'evidence': 'registry or queue unreadable: %s' % exc}]
    out = []
    for machine in machines:
        line = alloc.setup_stall(machine, queued, at)
        if line:
            out.append({'machine': machine['name'], 'kind': 'setup-stalled', 'evidence': line})
    return out


def link_findings():
    """The machines whose key only he can open, now or after the next restart (bin/tab_resume.py; it also brings a machine back, every five minutes).
    It is read on this Mac alone, so a machine that rests on his order is named too: that costs it nothing. One whose key could not be read now
    stays as it was: that is no finding, and no end of one."""
    try:
        import tab_resume
        waits, unseen = tab_resume.shut(ahead=True)
        waits = {**{name: why for name, why in tab_resume.asked().items() if name in unseen}, **waits}
    except Exception as exc:  # noqa: BLE001
        return [{'machine': 'fleet', 'kind': 'unknown-links', 'evidence': type(exc).__name__}]
    return [{'machine': name, 'kind': 'locked-key', 'evidence': why} for name, why in sorted(waits.items())]


# Only reviewed owner-retention diagnostics can be silenced. Incidents and unknown
# probes always reach the obligation, even if a hand-edited state file names them.
REVIEW_KINDS = ('idle-candidates', 'zombies')
MAX_REVIEW_S = 24 * 3600


def evidence_key(row, kind):
    if row.get('unknown') or kind not in REVIEW_KINDS:
        return None
    if kind == 'idle-candidates':
        if not row.get('herdr_available'):
            return None
        items = [{k: t.get(k) for k in ('address', 'agent', 'status', 'pid', 'status_ms', 'birth')}
                 for t in row.get('terminals', []) if t.get('stale_candidate')]
        if len(items) != row.get('stale_candidates') or not items or any(
                not t['address'] or not t['pid'] or not t['status_ms'] or not t['birth'] for t in items):
            return None
    else:
        if not row.get('processes_available'):
            return None
        items = row.get('zombie_processes') or []
        if len(items) != row.get('zombies') or not items or any(
                not all(t.get(k) for k in ('pid', 'ppid', 'birth', 'parent_birth', 'parent_live')) for t in items):
            return None
    data = sorted(items, key=lambda t: json.dumps(t, sort_keys=True))
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def reviewed_findings(rows, issues, records, now=None):
    now = time.time() if now is None else now
    pending, suppressed = [], []
    for issue in issues:
        key = evidence_key(rows.get(issue['machine'], {}), issue['kind'])
        record = records.get(issue['machine'] + '/' + issue['kind'], {}) if isinstance(records, dict) else {}
        if not isinstance(record, dict):
            record = {}
        try:
            at, expiry = float(record['at']), float(record['expires_at'])
            valid = (key and key == record.get('key') and at <= now < expiry and
                     0 < expiry - at <= MAX_REVIEW_S and record.get('evidence') and
                     record.get('reason') and record.get('verdict') in ('benign', 'retained'))
        except (KeyError, TypeError, ValueError):
            valid = False
        if valid:
            suppressed.append(dict(issue, review=record))
        else:
            pending.append(issue)
    return pending, suppressed


def acknowledge(machine, kind, evidence, reason, verdict='benign', hours=6):
    if kind not in REVIEW_KINDS or not math.isfinite(hours) or not 0 < hours <= 24:
        raise ValueError('review requires an owner-retention kind and expiry within 24 hours')
    proof = Path(evidence).expanduser().resolve()
    if not proof.is_file() or not proof.stat().st_size or not reason.strip() or verdict not in ('benign', 'retained'):
        raise ValueError('review requires a nonempty evidence file, reason and benign/retained verdict')
    store = status.state_dir()
    row = read_json(store / 'latest.json', {}).get(machine, {})
    key = evidence_key(row, kind)
    if not key:
        raise ValueError('complete current process/owner identities required; collect a fresh snapshot')
    # A stale cached identity cannot grant a fresh silence.
    now = time.time()
    if not 0 <= now - row.get('at', 0) <= 15 * 60:
        raise ValueError('snapshot must be at most 15 minutes old')
    record = dict(key=key, at=now, expires_at=now + hours * 3600,
                  evidence=str(proof), reason=reason.strip(), verdict=verdict)
    with (store / 'reviews.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        records = read_json(store / 'reviews.json', {})
        records[machine + '/' + kind] = record
        status.atomic_json(store / 'reviews.json', records)
    return record


def owner_terminal():
    try:
        import agent_roles
        term = agent_roles.find(agent_roles.load(), 'orchestrator')
        return term.get('address') if term else 'orchestrator'
    except (Exception, SystemExit):
        return 'orchestrator'


def obligation(root, owner, issues):
    """One fleet incident item, updated without duplicating it; whoever owns it closes it after triage."""
    import obligations
    items, _ = obligations.store_state(root)
    previous = items.get(OBLIGATION_ID)
    if not issues:
        return previous['id'] if previous and previous.get('state') not in obligations.SETTLED else None
    summary = '; '.join('%s %s' % (r['machine'], r['kind']) for r in issues[:6])
    item = 'Machine health: ' + summary
    if previous and previous.get('state') not in obligations.SETTLED and previous.get('item') == item:
        return OBLIGATION_ID
    kept = previous.get('owner') if previous and previous.get('state') not in obligations.SETTLED else ''  # who took it keeps it
    stalls = [r['evidence'] if r['kind'] == 'setup-stalled' else '%s: %s.' % (r['machine'], r['evidence'])
              for r in issues if r['kind'] in ('setup-stalled', 'locked-key')]
    obligations.store_add(root, {'t': 'open', 'id': OBLIGATION_ID, 'source': 'machine-health',
                                'owner': kept or owner or owner_terminal(), 'item': item, 'pr': '',
                                'next': ' '.join(stalls) + (' ' if stalls else '') +
                                        'Inspect private state/machine-health/latest.json and events.json; '
                                        'triage unknowns and recurring causes, then config-update/config-sync.'})
    return OBLIGATION_ID


def cleanup_machines(rows):
    """Only delegate to the reaper's existing gates. No name/age matching or direct signals."""
    import machine_allocator
    results, out_of_bounds = {}, machine_allocator.left_alone()
    for name, row in rows.items():
        if name in out_of_bounds:
            results[name] = 'skipped: ' + out_of_bounds[name]
            continue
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


def unprotected(row):
    """A Docker box with a container port on all interfaces and no confirmed host rule (an unknown count counts)."""
    return row.get('docker_firewall') not in (None, 'active') and row.get('docker_public_binds') != 0


def record_docker_firewall(rows):
    """One `docker-firewall` row in state/orchestrator-log.jsonl per pass that saw a Docker box: how many run
    Docker and how many expose a port with no host rule. Telemetry: any failure is swallowed."""
    try:
        import orchestrator_log
        boxes = [r for r in rows.values() if r.get('docker_firewall') is not None]
        if not boxes:
            return
        orchestrator_log._append([{'t': 'docker-firewall', 'at': orchestrator_log._now(), 'docker_machines': len(boxes),
                                   'unprotected': sum(map(unprotected, boxes))}], orchestrator_log.log_path())
    except Exception:  # noqa: BLE001 - side telemetry never fails the health pass
        pass


def record_pass(before, report):
    """One row per finished pass with the hours since the one before, so a silent stretch can be counted."""
    try:
        import orchestrator_log
        orchestrator_log._append([{'t': 'health-pass', 'at': report['at'], 'findings': len(report['findings']),
                                   'gap_h': round((report['at'] - before) / 3600, 2) if before else None}], orchestrator_log.log_path())
    except Exception:  # noqa: BLE001 - side telemetry never fails the health pass
        pass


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
        observed = link_findings() + findings(rows, previous) + admission_findings()
        record_docker_firewall(rows)
        issues, suppressed = reviewed_findings(rows, observed, read_json(store / 'reviews.json', {}))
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
                  'observed_findings': observed, 'suppressed_findings': suppressed,
                  'cleanup': cleanup_result, 'memory_change': deltas,
                  'obligation': obligation(root, owner, issues)}
        before = read_json(store / 'health.json', {}).get('at')
        status.atomic_json(store / 'health.json', report)
        record_pass(before, report)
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
        # Cleanup keeps its own rhythm: the watch's read-only pass comes first nearly every time and would end it for good.
        last = mark.get('cleanup_at', 0) if cleanup else mark.get('at', 0)
        if now - last < CADENCE_S and not force:
            return {'skipped': 'not due', 'next_at': last + CADENCE_S}
        if cleanup and now < mark.get('deadline', 0) and not force:
            return {'skipped': 'another pass is running', 'next_at': mark['deadline']}
        # Native run.lock prevents a forced nightly and a heartbeat pass from overlapping.
        args = [sys.executable, str(Path(__file__).resolve()), 'run', '--root', str(Path(root).resolve()), '--owner', owner]
        if cleanup:
            args.append('--cleanup')
        with (store / 'run.log').open('w') as output:
            child = subprocess.Popen(host_platform.apart(args), stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                     start_new_session=True, close_fds=True)
        mark = {'at': now, 'cleanup_at': now if cleanup else mark.get('cleanup_at', 0), 'pid': child.pid,
                'deadline': now + RUN_BUDGET_S, 'root': str(root)}
        status.atomic_json(store / 'schedule.json', mark)
        return mark


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('command', choices=('run', 'due', 'status', 'acknowledge'),
                    help='run: one pass now. due: STARTS a pass when the last one is over 2 h old. status: only reads')
    ap.add_argument('--root', default=str(Path.home() / '.agents'))
    ap.add_argument('--owner', default='')
    ap.add_argument('--cleanup', action='store_true')
    ap.add_argument('--machine')
    ap.add_argument('--kind', choices=REVIEW_KINDS)
    ap.add_argument('--evidence')
    ap.add_argument('--reason')
    ap.add_argument('--verdict', choices=('benign', 'retained'), default='benign')
    ap.add_argument('--hours', type=float, default=6)
    a = ap.parse_args(argv)
    if a.command == 'acknowledge':
        if not all((a.machine, a.kind, a.evidence, a.reason)):
            ap.error('acknowledge requires --machine, --kind, --evidence and --reason')
        try:
            result = acknowledge(a.machine, a.kind, a.evidence, a.reason, a.verdict, a.hours)
        except ValueError as exc:
            ap.error(str(exc))
    elif a.command == 'status':
        result = read_json(status.state_dir() / 'health.json', {'unknown': 'no completed health pass'})
    elif a.command == 'due':
        result = start_due(a.root, a.owner, cleanup=a.cleanup)
    else:
        result = run_check(a.root, a.owner, a.cleanup)
    print(json.dumps(result, indent=1))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
