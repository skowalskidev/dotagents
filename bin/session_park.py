#!/usr/bin/env python3
"""Park finished or idle agent sessions automatically under memory pressure, and resume them on demand.

Simon, 2026-12-02: "do what you think is best, then analyze the situation after you've done that. And if it was
the wrong choice, then go back, if it was the right choice, then update the config". Measured the same day: the
Orchestrator parked 12 done or idle sessions on the thrashing Mac; free + inactive memory went 7.5 -> 10.0 GB,
swap used 13.3 -> 11.1 GB and claude processes 32 -> 20 within 20 s. So parking is the memory lever; CPU was not.

  session_park.py candidates [--json]   who would be parked now, oldest idle first, and why each other is kept
  session_park.py auto                  under memory pressure: park up to park_batch candidates, measure after
                                        park_settle_s, record the experiment and tune (no pressure: does nothing)
  session_park.py list                  parked sessions with their resume command
  session_park.py resume <terminal>     print the resume command (cd <cwd> && claude --resume <id>) and mark it

A candidate is a LOCAL `hc` terminal running claude-code or codex whose status is done or idle and unchanged for
park_idle_min, that is not the Orchestrator or Reviewer (protected_reason: its role label, name or pin, or a
top-level terminal in a space of that name; a child launched into their tab is a worker, not the role), not this
session's own terminal, and holds no local-capacity heavy lease, simulator claim or dev stack lease in its workspace.
Candidates go lowest queue priority first (its `running` row in parked.json; none counts as normal), then longest
idle. Any unknown fails closed (kept).
Parking is `hc kill`: the transcript stays on disk and `claude --resume <session id>` brings it back.
Thresholds live in bin/machine_allocator.py THRESHOLDS and are tuned by evidence (orchestrator_log.py
set-threshold). Wired on events only: a local-capacity pressure deferral and SessionStart call `auto`. No daemon.
"""
import argparse
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import host_platform  # noqa: E402
import machine_allocator  # noqa: E402
import orchestrator_log  # noqa: E402

AGENT_APPS = ('claude-code', 'codex')
PARKABLE = ('done', 'idle')
PROTECTED_ROLES = ('Orchestrator', 'Reviewer')


def state_dir():
    return machine_allocator.agents_home() / 'state'


def ledger_path():
    return Path(os.environ.get('AGENT_PARK_LEDGER') or state_dir() / 'parked-sessions.jsonl')


def now_iso():
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def hc_json(*args):
    out = subprocess.run(['hc', *args, '--json'], capture_output=True, text=True, timeout=20, check=False)
    if out.returncode:
        raise RuntimeError('hc %s failed (exit %d)' % (args[0], out.returncode))
    return json.loads(out.stdout)


def descendants(pid):
    """Every descendant pid of `pid` from one `ps` snapshot."""
    rows = subprocess.run(['ps', '-axo', 'pid=,ppid='], capture_output=True, text=True, timeout=10,
                          check=False).stdout.split('\n')
    children = {}
    for row in rows:
        parts = row.split()
        if len(parts) == 2:
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    seen, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            seen.append(child)
            todo.append(child)
    return seen


def ancestors(pid):
    out = []
    while pid > 1:
        ppid = subprocess.run(['ps', '-o', 'ppid=', '-p', str(pid)], capture_output=True, text=True,
                              timeout=5, check=False).stdout.strip()
        if not ppid.isdigit():
            break
        pid = int(ppid)
        out.append(pid)
    return out


def claude_session(pids):
    """(session id, cwd) from ~/.claude/sessions/<pid>.json for the first claude pid among `pids`."""
    home = Path(os.environ.get('AGENT_CLAUDE_SESSIONS') or Path.home() / '.claude' / 'sessions')
    for pid in pids:
        try:
            data = json.loads((home / ('%d.json' % pid)).read_text())
            return data['sessionId'], data.get('cwd')
        except (OSError, ValueError, KeyError):
            continue
    return None, None


def capacity_holds():
    """(lease pids, held workspaces) from local-capacity state; raises when unreadable, so callers keep all."""
    spec = importlib.util.spec_from_file_location('local_capacity', HERE / 'local-capacity.py')
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    root = gate.root_path(os.environ.get('LOCAL_CAPACITY_ROOT'))
    if not root.exists():
        return set(), set()
    pids = {lease['pid'] for lease in (gate.read_state(root, slot=s) for s in gate.SLOTS) if lease}
    workspaces = {r.get('workspace') for r in gate.read_claim_records(root).values() if isinstance(r, dict)}
    workspaces |= set(gate.read_stack_leases(root))
    return pids, {w for w in workspaces if w}


def stack_holds(now=None):
    """{workspace: {'owner', 'kept', 'quiet_min'}} for every stack lease of this machine, quiet from local-capacity's
    workspace_activity (the watchdog's own measure); raises when unreadable, so callers keep all."""
    spec = importlib.util.spec_from_file_location('local_capacity', HERE / 'local-capacity.py')
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    root = gate.root_path(os.environ.get('LOCAL_CAPACITY_ROOT'))
    if not root.exists():
        return {}
    now = time.time() if now is None else now
    out = {}
    for workspace, lease in gate.read_stack_leases(root).items():
        out[workspace] = {'owner': lease.get('owner'), 'kept': lease.get('keep_until', 0) > now,
                          'quiet_min': int((now - gate.workspace_activity(workspace)) / 60),
                          'quiet_line_min': gate.STACK_HELD_QUIET_MIN}
    return out


def inside(path, roots):
    return any(path == r or path.startswith(r.rstrip('/') + '/') for r in roots)


def protected_reason(info, where=''):
    """Why a terminal is a protected role that is never parked or ended, '' when it is not. The one owner of this
    rule (bin/session-reaper.py worker_owner_reason uses it): the role label, the name or a pin, or a TOP-LEVEL
    terminal in a space or tab of that name. A child inherits its parent's `where`, so `where` alone protected
    every worker the Reviewer launched (2026-12-21: two Reviewer children idle 90 h on a swapping server)."""
    labels = info.get('labels') or {}
    if labels.get('herdr.pinned') == '1':
        return 'pinned terminal'
    roles = ' '.join(str(x) for x in (labels.get('role'), labels.get('queue.role')) if x).lower()
    name = str(info.get('name') or '').lower()
    for role in PROTECTED_ROLES:
        if role.lower() in roles or name.startswith(role.lower()) or \
                (not info.get('parent') and role.lower() in str(where).lower()):
            return 'role %s is never parked' % role
    return ''


def candidates(terminals, details, holds, own_pids, now_ms, idle_min, priorities=None):
    """Pure decision: (parkable rows, lowest queue priority first then longest idle, {address: why kept})."""
    lease_pids, held = holds
    priorities = priorities or {}
    park, kept = [], {}
    for term in terminals:
        address = term['address']
        if '/' in address or term.get('agent') not in AGENT_APPS:
            continue  # remote terminals are parked on their own machine; shells hold no agent memory
        info = details.get(address) or {}
        where = term.get('where') or ''
        status = (info.get('status') or {}).get('state') or term.get('status')
        fg = (info.get('foreground') or {})
        cwd = fg.get('cwd') or term.get('cwd') or ''
        pid = fg.get('pid')
        idle_s = (now_ms - info['status_ms']) / 1000.0 if info.get('status_ms') else None
        tree = ([pid] + descendants(pid)) if pid else []
        labels = info.get('labels') or {}
        protected = protected_reason(info, where)
        if protected:
            kept[address] = protected
        elif 'walk' in str(labels.get('role') or labels.get('queue.role') or '').lower():
            kept[address] = 'walk owner'
        elif status not in PARKABLE:
            kept[address] = 'status %s' % status
        elif idle_s is None or idle_s < idle_min * 60:
            kept[address] = 'idle %s min, under %s' % (None if idle_s is None else int(idle_s // 60), idle_min)
        elif pid is None:
            kept[address] = 'no foreground process'
        elif set(tree) & set(own_pids):
            kept[address] = 'this session'
        elif set(tree) & lease_pids or inside(cwd, held):
            kept[address] = 'holds a heavy lease, simulator claim or stack'
        else:
            park.append({'address': address, 'where': where, 'cwd': cwd, 'idle_s': int(idle_s),
                         'agent': term.get('agent'), 'tree': tree, 'priority': priorities.get(address, 'normal')})
    park.sort(key=lambda row: (-machine_allocator.LEVEL_ORDER.get(row['priority'], 1), -row['idle_s']))
    return park, kept


def running_priorities():
    """{worker address: priority} from the queue's `running` rows; {} when the queue is unreadable."""
    try:
        return {str(r['worker']): r.get('priority') or 'normal' for r in machine_allocator.read_parked()
                if r.get('state') == 'running' and r.get('worker')}
    except Exception:  # noqa: BLE001 - no priority is read as normal, never as a reason to park first
        return {}


def gather():
    listing = hc_json('ls')
    terminals = listing.get('terminals', [])
    details = {}
    for term in terminals:
        if '/' not in term['address'] and term.get('agent') in AGENT_APPS:
            try:
                details[term['address']] = hc_json('get', term['address'])
            except (RuntimeError, ValueError, subprocess.TimeoutExpired):
                details[term['address']] = {}
    try:
        holds = capacity_holds()
    except Exception as exc:  # noqa: BLE001 - any unreadable capacity state keeps every session
        raise RuntimeError('capacity state unreadable (%s); nothing parked' % type(exc).__name__)
    own = [os.getpid()] + ancestors(os.getpid())
    return candidates(terminals, details, holds, own, time.time() * 1000, machine_allocator.thresholds()['park_idle_min'],
                      running_priorities())


def mac_free_gib():
    """free + inactive + speculative + purgeable pages, the memory macOS hands out without paging."""
    out = subprocess.run(['/usr/bin/vm_stat'], capture_output=True, text=True, timeout=5, check=False).stdout
    import re
    size = int(re.search(r'page size of (\d+) bytes', out).group(1))
    pages = sum(int(n) for k, n in re.findall(r'^Pages (free|inactive|speculative|purgeable):\s+(\d+)\.', out, re.M))
    return round(pages * size / 1024 ** 3, 2)


def memory_reading():
    load = host_platform.load()
    free = load.get('mem_available_gib')
    if free is None:
        try:
            free = mac_free_gib()
        except (OSError, AttributeError, ValueError, subprocess.TimeoutExpired):
            free = None
    return {'free_gib': free, 'swap_io_mib_s': load.get('swap_io_mib_s'),
            'swap_used_percent': load.get('swap_used_percent'), 'psi_memory_some10': load.get('psi_memory_some10'),
            'cpu_idle_percent': load.get('cpu_idle_percent')}


def pressure_reason():
    """Why this machine is over the allocator's line for parking idle agents, '' when it is not: memory thrash
    (machine_allocator.thrash_reason: pressure level, PSI, swap paging, available RAM) or a run queue at or over
    BUSY_LOAD_PER_CORE per core. Unknown readings are ''."""
    try:
        data = machine_allocator.read_registry()
        local = next((m for m in data.get('machines', []) if m.get('local')), None)
        if not local:
            return ''
        load = machine_allocator.probe_load(local)
        if not load:
            return ''
        why = machine_allocator.thrash_reason(load, local)
        if why and 'refresh native load' not in why:
            return why
        limit = machine_allocator.BUSY_LOAD_PER_CORE.get((local.get('audit') or {}).get('os', 'linux'), 1.0)
        if (load.get('load_per_core') or 0) >= limit:
            return 'load %.2f per core at or over %.1f' % (load['load_per_core'], limit)
    except Exception:  # noqa: BLE001 - an unreadable machine is not proof of pressure
        return ''
    return ''


def under_pressure(reading, t):
    swap = reading.get('swap_io_mib_s')
    psi = reading.get('psi_memory_some10')
    return bool((swap is not None and swap >= t['busy_swap_mib_s']) or (psi is not None and psi >= t['busy_psi_memory']))


def verdict(before, after, parked):
    """keep when parking freed at least park_min_gain_gib per parked session or paging fell by half; else revert."""
    t = machine_allocator.thresholds()
    gained = (after.get('free_gib') or 0) - (before.get('free_gib') or 0)
    paging_fell = (before.get('swap_io_mib_s') or 0) > 0 and (after.get('swap_io_mib_s') or 0) <= before['swap_io_mib_s'] / 2
    ok = gained >= t['park_min_gain_gib'] * parked or paging_fell
    return ('keep' if ok else 'revert'), round(gained, 2)


RESUME_KEEP_S = 30 * 86400  # Claude Code deletes transcripts after 30 days by default (code.claude.com/docs/en/sessions)


def notes_dir():
    return Path(os.environ.get('AGENT_RESUME_NOTES') or state_dir() / 'resume-notes')


def resume_command(row, session):
    """The exact conversation: `claude --resume <id>` / `codex resume <id>` in its quoted cwd; the latest-session
    forms only when no id is known."""
    import shlex
    cwd = shlex.quote(row['cwd'] or '.')
    if row['agent'] == 'codex':
        return 'cd %s && codex resume %s' % (cwd, shlex.quote(session) if session else '--last')
    return 'cd %s && claude %s' % (cwd, '--resume ' + shlex.quote(session) if session else '--continue')


def record_pass(out):
    """One `idle-agents` row in state/orchestrator-log.jsonl per reaper worker pass, the native signal the landing's
    acceptance check reads (park_failed must stay 0). Telemetry: a failed write never stops the pass."""
    try:
        import socket
        kept = (out.get('kept') or {}).values()
        orchestrator_log._append([{
            't': 'idle-agents', 'at': now_iso(), 'host': socket.gethostname(), 'ended': len(out.get('ended') or []),
            'parked': len(out.get('parked') or []), 'kept': len(out.get('kept') or {}),
            'park_failed': sum(1 for why in kept if str(why).startswith('park failed'))}], orchestrator_log.log_path())
    except Exception:  # noqa: BLE001 - side telemetry
        pass


def resume_note(row, session, resume):
    """Write state/resume-notes/<address>-<session>.md (outside every repo, so no worktree turns dirty): what the
    parked agent waited on and how to bring it back. '' when it cannot be written."""
    note = notes_dir() / ('%s-%s.md' % (row['address'].replace('/', '-'), (session or 'unknown')[:36]))
    try:
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text('# Resume %s (%s)\n\n- Parked: %s, idle %d min\n- Waiting on: %s\n- Session: %s\n'
                        '- Folder: %s\n- Resume: `%s`\n- Pass again any launch flags it was started with '
                        '(--add-dir, --mcp-config, --settings); background commands are not restored.\n'
                        % (row['address'], row.get('where') or '', now_iso(), row['idle_s'] // 60,
                           row.get('item') or 'idle, no open item recorded', session or 'unknown', row['cwd'], resume))
    except OSError:
        return ''
    return str(note)


def queue_row(row, resume, note, remove=False):
    """One waiting row in the machine's work queue (parked.json), so the item stays visible and resumable; True once
    written (or nothing to write). remove=True takes the row back after a refused kill."""
    if not row.get('item'):
        return True
    try:
        import work_queue
        label = 'resume %s %s %s' % (row['address'], row.get('where') or '', (row.get('session') or '')[:8])
        cutoff = time.time() - RESUME_KEEP_S
        with work_queue.queue_lock():
            # A resume row outlives its transcript only as a dead link: rows past the retention window go.
            rows = [r for r in machine_allocator.read_parked() if r.get('label') != label.strip()
                    and not (r.get('kind') == 'resume' and (r.get('at') or 0) < cutoff)]
            if remove:
                machine_allocator._write_rows(machine_allocator.parked_path(), rows)
                return True
            rows.append({'label': label.strip(), 'state': 'waiting-human', 'on': row['item'], 'priority': row.get('priority') or 'normal',
                         'machine': None, 'worker': None, 'kind': 'resume', 'at': time.time(),
                         'agent': row.get('agent'), 'cwd': row['cwd'], 'owner': '', 'where': row.get('where') or '',
                         'brief': 'Resume from %s: %s' % (note or 'the transcript', resume)})
            machine_allocator._write_rows(machine_allocator.parked_path(), rows)
    except Exception:  # noqa: BLE001 - an unwritten row means no park
        return False
    return True


def unchanged(row):
    """True while the terminal still sits at the same finished turn the park was decided on (no row status_ms:
    the memory-pressure path, which re-reads nothing)."""
    if not row.get('status_ms'):
        return True
    try:
        info = hc_json('get', row['address'])
    except (RuntimeError, ValueError, subprocess.TimeoutExpired):
        return False
    state = (info.get('status') or {}).get('state') if isinstance(info.get('status'), dict) else info.get('status')
    return state in PARKABLE and info.get('status_ms') == row['status_ms']


def park(rows, path=None):
    """hc kill each row's terminal after writing its resume note; an open item (row['item']) also gets a waiting
    queue row. The transcript stays on disk; the ledger keeps the resume command."""
    path = path or ledger_path()
    parked = []
    for row in rows:
        session, cwd = claude_session(row['tree']) if row['agent'] == 'claude-code' else (None, None)
        session = row.get('session') or session  # the reaper passes the transcript's own id
        cwd = cwd or row['cwd']
        row = dict(row, cwd=cwd, session=session)
        resume = resume_command(row, session)
        # Checkpoint first, kill last: a park never reports success without its note and queue row, and a turn
        # that resumed meanwhile (a new prompt, a human reply) is never killed.
        note = resume_note(row, session, resume)
        if not note or not queue_row(row, resume, note):
            if note:
                Path(note).unlink(missing_ok=True)
            continue
        if not unchanged(row) or subprocess.run(['hc', 'kill', row['address']], capture_output=True, text=True,
                                                timeout=20, check=False).returncode:
            Path(note).unlink(missing_ok=True)
            queue_row(row, resume, note, remove=True)
            continue
        entry = {'t': 'parked', 'at': now_iso(), 'address': row['address'], 'where': row['where'], 'cwd': cwd,
                 'session': session, 'resume': resume, 'idle_s': row['idle_s'], 'note': note,
                 'item': row.get('item') or ''}
        orchestrator_log._append([entry], str(path))
        parked.append(entry)
    return parked


def parked_rows(path=None):
    rows = {}
    try:
        for line in (path or ledger_path()).read_text().splitlines():
            row = json.loads(line)
            if row.get('t') == 'parked':
                rows[row['address']] = row
            elif row.get('t') == 'resumed':
                rows.pop(row['address'], None)
    except (OSError, ValueError):
        pass
    return rows


def cmd_auto(_args):
    t = machine_allocator.thresholds()
    before = memory_reading()
    if not under_pressure(before, t) and not pressure_reason():
        print('no memory pressure (swap paging %s MiB/s); nothing parked' % before.get('swap_io_mib_s'))
        return 0
    try:
        rows, _ = gather()
    except RuntimeError as exc:
        print('park skipped: %s' % exc)
        return 0
    batch = rows[:int(t['park_batch'])]
    if not batch:
        print('memory pressure, but no parkable session (all working, protected, holding capacity or idle under %s min)'
              % t['park_idle_min'])
        return 0
    parked = park(batch)
    time.sleep(float(os.environ.get('AGENT_PARK_SETTLE_S', t['park_settle_s'])))
    after = memory_reading()
    decision, gained = verdict(before, after, len(parked))
    experiment = {'t': 'experiment', 'at': now_iso(), 'action': 'park', 'count': len(parked),
                  'before': before, 'after': after, 'gained_gib': gained, 'verdict': decision}
    orchestrator_log._append([experiment], str(ledger_path()))
    for entry in parked:
        print('parked %s (%s), idle %d min; resume: %s' % (entry['address'], entry['where'], entry['idle_s'] // 60,
                                                             entry['resume']))
    print('measured after %ss: free %s -> %s GiB, swap paging %s -> %s MiB/s: %s' % (
        t['park_settle_s'], before.get('free_gib'), after.get('free_gib'), before.get('swap_io_mib_s'),
        after.get('swap_io_mib_s'), decision))
    if decision == 'revert':
        # Go back on the POLICY, not the sessions: relaunching them under pressure would add the memory back.
        # Park less eagerly next time (double the idle bar); the parked sessions stay resumable on demand.
        new = int(t['park_idle_min']) * 2
        orchestrator_log.set_threshold('park_idle_min', new, 'park of %d sessions freed %.2f GiB, under %s GiB each; '
                                       'idle bar raised' % (len(parked), gained, t['park_min_gain_gib']))
        print('tuned park_idle_min %s -> %s' % (t['park_idle_min'], new))
    return 0


def cmd_candidates(args):
    rows, kept = gather()
    if args.json:
        print(json.dumps({'park': [{k: v for k, v in r.items() if k != 'tree'} for r in rows], 'kept': kept}, indent=1))
        return 0
    for row in rows:
        print('park %s (%s): idle %d min' % (row['address'], row['where'], row['idle_s'] // 60))
    for address, why in sorted(kept.items()):
        print('keep %s: %s' % (address, why))
    return 0


def cmd_list(_args):
    for address, row in sorted(parked_rows().items()):
        print('%s | %s | %s' % (address, row['where'], row['resume']))
    return 0


def cmd_resume(args):
    row = parked_rows().get(args.terminal)
    if not row:
        print('%s is not parked' % args.terminal, file=sys.stderr)
        return 1
    orchestrator_log._append([{'t': 'resumed', 'at': now_iso(), 'address': args.terminal}], str(ledger_path()))
    print(row['resume'])
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('candidates')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=cmd_candidates)
    sub.add_parser('auto').set_defaults(fn=cmd_auto)
    sub.add_parser('list').set_defaults(fn=cmd_list)
    p = sub.add_parser('resume')
    p.add_argument('terminal')
    p.set_defaults(fn=cmd_resume)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
