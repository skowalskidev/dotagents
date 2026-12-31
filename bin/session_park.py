#!/usr/bin/env python3
"""Park finished or idle agent sessions automatically under memory pressure, and resume them on demand.

Simon, 2026-12-02: "do what you think is best, then analyze the situation after you've done that. And if it was
the wrong choice, then go back, if it was the right choice, then update the config". Measured the same day: the
Orchestrator parked 12 done or idle sessions on the thrashing Mac; free + inactive memory went 7.5 -> 10.0 GB,
swap used 13.3 -> 11.1 GB and claude processes 32 -> 20 within 20 s. So parking is the memory lever; CPU was not.

  session_park.py candidates [--json]   who would be parked now, oldest idle first, and why each other is kept
  session_park.py auto                  under memory pressure: park up to park_batch candidates, measure after
                                        park_settle_s, record the experiment and tune (no pressure: does nothing)
  session_park.py auto --room --for high   a step of that level finds no room on the Mac he works at: also ask the chats of
                                        lower work that needs no Mac to go on on a server (ask_to_move)
  session_park.py give-way --note FILE  what such a chat runs when its step is done and all of it is pushed: it is parked when its turn
                                        has ended, and its queue row starts it again on a server, from its branch and this note
  session_park.py rest <worker>         a lead makes room on a full machine: the worker saves its place, and its queue row wakes it when there is room
                                        again, or starts its task from its note once the chat has ended. A message alone leaves nothing that does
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
import re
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
    out = machine_allocator.run_hc(['hc', *args, '--json'], capture_output=True, text=True, timeout=20, check=False)
    if out.returncode:
        raise RuntimeError('hc %s failed (exit %d)' % (args[0], out.returncode))
    return json.loads(out.stdout)


PARENTS = [-60.0, {}]


def parents():
    """{pid: its parent's pid}, from one `ps` for five seconds: a pass asks for the programs of every chat."""
    if time.monotonic() - PARENTS[0] > 5:
        out = subprocess.run(['ps', '-axo', 'pid=,ppid='], capture_output=True, text=True, timeout=10, check=False).stdout
        PARENTS[:] = time.monotonic(), dict(map(int, row.split()) for row in out.split('\n') if len(row.split()) == 2)
    return PARENTS[1]


def descendants(pid):
    """Every descendant pid of `pid`."""
    children = {}
    for child, parent in parents().items():
        children.setdefault(parent, []).append(child)
    seen, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            seen.append(child)
            todo.append(child)
    return seen


def ancestors(pid):
    out, table = [], parents()
    while pid > 1 and pid in table:
        pid = table[pid]
        out.append(pid)
    return out


def claude_session(pids, homes=()):
    """(session id, cwd) from ~/.claude/sessions/<pid>.json for the first claude pid among `pids`. HOMES are the session
    folders of other logins to look through too; AGENT_CLAUDE_SESSIONS names the only one."""
    own = os.environ.get('AGENT_CLAUDE_SESSIONS')
    folders = [Path(own)] if own else [Path.home() / '.claude' / 'sessions', *homes]
    for pid in pids:
        for home in folders:
            try:
                data = json.loads((home / ('%d.json' % pid)).read_text())
                return data['sessionId'], data.get('cwd')
            except (OSError, ValueError, KeyError):
                continue
    return None, None


def _capacity():
    spec = importlib.util.spec_from_file_location('local_capacity', HERE / 'local-capacity.py')
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate, gate.root_path(os.environ.get('LOCAL_CAPACITY_ROOT'))


def line_rows():
    """The records of all heavy runs that wait in the line or run now; raises when unreadable."""
    gate, root = _capacity()

    def read():
        with gate.locked(root):
            return gate.rooms(root)
    return gate.retry_state_lock(read, time.monotonic() + 5) if root.exists() else []


def capacity_holds():
    """(pids of leases and of runs in the line, held workspaces) from local-capacity state; raises when unreadable, so callers keep all."""
    gate, root = _capacity()
    if not root.exists():
        return set(), set()
    pids = {lease['pid'] for lease in (gate.read_state(root, slot=s) for s in gate.slots(root)) if lease} | {row['pid'] for row in line_rows()}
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


def owner_reason(info):
    """Why this terminal is never ended or asked to give way: a role or pin (protected_reason), a protected address, or the
    terminal that runs this. '' for any other worker."""
    if protected_reason(info, (info.get('labels') or {}).get('where') or ''):
        return 'protected role or pinned terminal'
    protected = set(filter(None, os.environ.get('AGENT_SESSION_REAPER_PROTECT', '').split(',')))
    return 'protected terminal' if info.get('address') in protected | {os.environ.get('HC_TERMINAL_ID') or None} else ''


ENDED = 'cleanup.ended'    # labels an ended terminal keeps: parked|closed, why, its resume note, and told=no until its
WHY = 'cleanup.why'        # parent has the one message (bin/session-reaper.py relay_ended)
NOTE = 'cleanup.note'
RESUME = 'cleanup.resume'
TOLD = 'cleanup.told'
FINAL = 'done, preserved:'  # a worker's closing report: it asks for nothing


def turns(path):
    """(kind, text) of a Claude or Codex transcript, newest first: 'said' to the agent, or 'ran' by it."""
    import transcript_index
    for line in transcript_index.reverse_lines(str(path), max_bytes=8 * 1024 * 1024):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        body = e.get('payload') if e.get('type') == 'response_item' else e.get('message')
        if not isinstance(body, dict):
            continue
        if body.get('type') in ('function_call', 'custom_tool_call'):
            text = str(body.get('arguments') or body.get('input') or '')
            try:
                command = json.loads(text)
                command = command.get('command') or command.get('cmd') or text if isinstance(command, dict) else text
                text = ' '.join(command) if isinstance(command, list) else str(command)
            except ValueError:
                pass
            yield 'ran', text
            continue
        content = body.get('content')
        parts = [{'type': 'text', 'text': content}] if isinstance(content, str) else content or []
        for part in reversed(parts):
            if not isinstance(part, dict):
                continue
            if part.get('type') == 'tool_use':
                yield 'ran', str((part.get('input') or {}).get('command') or '')
            elif body.get('role') == 'user' and part.get('type') in ('text', 'input_text'):
                yield 'said', str(part.get('text') or '')


def unanswered_report(paths, parent):
    """The worker's last report to its parent when nobody has written to it since, '' when there is none. A closing
    report (FINAL) asks for nothing. A hook's or a task's own note is not an answer."""
    if not parent:
        return ''
    report = re.compile(r'\bhc\s+send\s+["\']?(?:[\w.-]+/)?%s\b(.*)' % re.escape(str(parent).rsplit('/', 1)[-1]), re.S)
    for path in paths:
        for kind, text in turns(path):
            if kind == 'said' and ('<hc from=' in text or not text.lstrip().startswith(('<', '['))):
                break
            sent = report.search(text) if kind == 'ran' else None
            if sent:
                if FINAL in sent.group(1):
                    break
                return ' '.join(sent.group(1).strip(' "\'').split())[:160] or 'a report'
    return ''


TIMER_DAYS = 30  # a recurring session timer ends itself then ("Auto-expires after 30 days", CronCreate's own receipt)


def pending_timers(paths, at=None):
    """[line] for each timer a Claude session set for itself (CronCreate, ScheduleWakeup) that has still to run. They live
    only in that program: ending it drops them without a word (23 Dec 2026: t1b3 held daily checks to 28 Dec)."""
    import scheduled_tasks
    at = at or dt.datetime.now()
    out = []
    for path in paths:
        asked, made, wake = {}, {}, None
        for line in Path(path).open(encoding='utf-8', errors='replace'):
            if 'Cron' not in line and 'ScheduleWakeup' not in line and not any(k in line for k in asked):
                continue
            try:
                e = json.loads(line)
                when = dt.datetime.fromisoformat(e['timestamp'].replace('Z', '+00:00')).astimezone().replace(tzinfo=None)
                parts = e['message']['content']
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            for part in parts if isinstance(parts, list) else []:
                kind, data = part.get('type'), part.get('input') or {}
                if kind == 'tool_use' and part.get('name') == 'CronCreate':
                    asked[part['id']] = dict(data, at=when)
                elif kind == 'tool_use' and part.get('name') == 'CronDelete':
                    made.pop(str(data.get('id')), None)
                elif kind == 'tool_use' and part.get('name') == 'ScheduleWakeup':
                    wake = None if data.get('stop') else (when + dt.timedelta(seconds=float(data.get('delaySeconds') or 0)), data)
                elif kind == 'tool_result' and part.get('tool_use_id') in asked:
                    found = re.search(r'(?:job|task) ([0-9a-f]{8})\b', json.dumps(part.get('content')))
                    if found:
                        made[found.group(1)] = asked.pop(part['tool_use_id'])
        for data in made.values():
            repeats = data.get('recurring') is not False
            due = scheduled_tasks.next_fire(str(data.get('cron')), at if repeats else data['at'])
            if due and due > at and (not repeats or at - data['at'] < dt.timedelta(days=TIMER_DAYS)):
                out.append('%s "%s": %s' % ('repeats' if repeats else 'once', data.get('cron'),
                                             ' '.join(str(data.get('prompt')).split())[:120]))
        if wake and wake[0] > at:
            out.append('wakes %s: %s' % (wake[0].strftime('%H:%M'), ' '.join(str(wake[1].get('prompt')).split())[:120]))
    return out


def open_step(address, info, paths, root=None):
    """Why a finished-looking worker still has something open that someone must answer or do, '' when it has not. Such a
    worker is never parked as idle (Orchestrator, 23 Dec 2026: t19p was parked with its report unread). Raises when the
    obligations cannot be read, so callers keep it."""
    if root:
        import obligations
        rows, _ = obligations.collect(root, obligations._ledger_text(root))
        owners = {address, *(Path(p).stem[-36:] for p in paths)}
        if any(str(r.get('owner') or '') in owners for r in rows):
            return 'has an open obligation'
    timers = pending_timers(paths)
    if timers:
        return 'has %d timer(s) still to run: %s' % (len(timers), timers[0])
    said = unanswered_report(paths, info.get('parent'))
    return 'its report to %s is unanswered: %s' % (info['parent'], said) if said else ''


NOTICE = ("[from cleanup] Cleanup notice. This is what an 'exited (signal 9)' line about these workers means: our cleanup, not a crash. No "
          "answer is needed; resume a parked one when its work goes on:\n")


def notice_line(who, name, how, why, resume='', note=''):
    pr = None if '#' in why else re.search(r'(?:^|[^0-9A-Za-z])pr-?([0-9]{2,6})(?![0-9])', str(name), re.I)
    return '- %s (%s) was %s by cleanup: %s.%s%s%s' % (
        who, name or 'unnamed', how, why, ' PR #%s.' % pr.group(1) if pr else '',
        ' Resume it on its machine with: %s' % resume if resume else '', ' Note: %s' % note if note else '')


def mark_ended(address, how, why, note='', resume='', name='', parent=''):
    """Tell the parent now, and say on the terminal itself that our cleanup ended it, so `hc ls --all` shows that beside
    the bare `signal 9`. A parent this machine cannot reach stays told=no for the home machine's pass. Labels outlive the
    program."""
    def call(*args):
        try:
            return machine_allocator.run_hc(['hc', *args], capture_output=True, text=True, timeout=20, check=False).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    why = ' '.join(why.split())[:200]
    who = '%s on %s' % (address, os.uname().nodename)
    told = bool(parent) and call('send', parent, NOTICE + notice_line(who, name, how, why, resume, note))
    call('label', address, '%s=%s' % (ENDED, how), '%s=%s' % (WHY, why), '%s=%s' % (NOTE, note),
         '%s=%s' % (RESUME, resume), '%s=%s' % (TOLD, int(time.time()) if told else 'no'), 'where=%s by cleanup' % how)


def candidates(terminals, details, holds, own_pids, now_ms, idle_min, priorities=None, steps=None):
    """Pure decision: (parkable rows, lowest queue priority first then longest idle, {address: why kept}). steps(address,
    info, cwd) names an open step, which keeps the worker."""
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
        elif steps and (step := steps(address, info, cwd)):
            kept[address] = step
        else:
            park.append({'address': address, 'where': where, 'cwd': cwd, 'idle_s': int(idle_s),
                         'agent': term.get('agent'), 'tree': tree, 'priority': priorities.get(address, 'normal'),
                         'parent': info.get('parent') or ''})
    park.sort(key=lambda row: (-machine_allocator.LEVEL_ORDER.get(row['priority'], 1), -row['idle_s']))
    return park, kept


def running_priorities():
    """{worker address: priority} from the queue's `running` rows; {} when the queue is unreadable."""
    try:
        return {str(r['worker']): r.get('priority') or 'normal' for r in machine_allocator.read_parked()
                if r.get('state') == 'running' and r.get('worker')}
    except Exception:  # noqa: BLE001 - no priority is read as normal, never as a reason to park first
        return {}


def local_step(address, info, cwd):
    """open_step for a terminal of this machine; an unreadable transcript or obligation list keeps it."""
    try:
        spec = importlib.util.spec_from_file_location('_park_reaper', HERE / 'session-reaper.py')
        reaper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reaper)
        import obligations
        paths = reaper.worker_transcripts(info, str(info.get('agent')))
        return open_step(address, info, paths, obligations._root(cwd) if cwd else None)
    except Exception as exc:  # noqa: BLE001 - unknown is kept, never parked
        return 'open steps unreadable (%s)' % type(exc).__name__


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
        holds, waits = capacity_holds(), {row.get('chat') for row in line_rows()}  # a run started detached is no child of its chat
    except Exception as exc:  # noqa: BLE001 - any unreadable capacity state keeps every session
        raise RuntimeError('capacity state unreadable (%s); nothing parked' % type(exc).__name__)
    own = [os.getpid()] + ancestors(os.getpid())
    return candidates(terminals, details, holds, own, time.time() * 1000, machine_allocator.thresholds()['park_idle_min'],
                      running_priorities(), lambda address, *more: 'a heavy run of it waits or runs' if address in waits else local_step(address, *more))


def mac_free_gib():
    """free + inactive + speculative + purgeable pages, the memory macOS hands out without paging."""
    out = subprocess.run(['/usr/bin/vm_stat'], capture_output=True, text=True, timeout=5, check=False).stdout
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
    BUSY_LOAD_PER_CORE per core, unless the allocator reads that queue as disk waits (load_counts_io: macOS counts them, up to
    390 at half the CPU idle on 24 Dec 2026). Unknown readings are ''."""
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
        if (load.get('load_per_core') or 0) >= limit and not machine_allocator.load_counts_io(local, load):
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


def record_pass(out, cpu_s=0.0):
    """One `idle-agents` row in state/orchestrator-log.jsonl per reaper worker pass, the native signal the landing's
    acceptance check reads (park_failed must stay 0), with the processor seconds the pass took. Telemetry: a failed write
    never stops the pass."""
    try:
        import socket
        kept = (out.get('kept') or {}).values()
        orchestrator_log._append([{
            't': 'idle-agents', 'at': now_iso(), 'host': socket.gethostname(), 'ended': len(out.get('ended') or []),
            'parked': len(out.get('parked') or []), 'kept': len(out.get('kept') or {}),
            'park_failed': sum(1 for why in kept if str(why).startswith('park failed')), 'cpu_s': round(cpu_s, 1)}],
            orchestrator_log.log_path())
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
            # Its parent resumes it, never a person: the state is neither fillable nor one that waits on Simon.
            rows.append({'label': label.strip(), 'state': 'waiting-parent', 'on': row['item'], 'priority': row.get('priority') or 'normal',
                         'machine': None, 'worker': None, 'kind': 'resume', 'at': time.time(),
                         'agent': row.get('agent'), 'cwd': row['cwd'], 'owner': row.get('parent') or 'Orchestrator',
                         'where': row.get('where') or '',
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
        if not unchanged(row) or machine_allocator.run_hc(['hc', 'kill', row['address']], capture_output=True,
                                                          text=True, timeout=20, check=False).returncode:
            Path(note).unlink(missing_ok=True)
            queue_row(row, resume, note, remove=True)
            continue
        mark_ended(row['address'], 'parked', row.get('why') or row.get('item') or 'idle %d min on a full machine' % (row['idle_s'] // 60), note, resume,
                   row.get('where') or '', row.get('parent') or '')
        entry = {'t': 'parked', 'at': now_iso(), 'address': row['address'], 'where': row['where'], 'cwd': cwd,
                 'session': session, 'resume': resume, 'idle_s': row['idle_s'], 'note': note,
                 'item': row.get('item') or ''}
        orchestrator_log._append([entry], str(path))
        parked.append(entry)
    return parked


MOVE = 'give-way.asked'  # the label of a chat that was asked, so it is asked once
NOTE_MAX = 6000  # it goes whole into the brief of the one after it
GIVE_WAY = (
    "[from capacity] Work that goes first needs room on this Mac, and your task needs no Mac, so it goes on by itself on a server. Finish your current "
    "step. Commit all you changed (unfinished work as a commit that starts with wip) and push it to your branch. Write a note under your checkout's "
    ".context: what is done, what is next, what to know. Then run: python3 ~/.agents/bin/session_park.py give-way --note <absolute path of the note> "
    "and end your turn. Stay as you are when a landing, a deploy or a paid call runs, when your work does need this Mac, or when something can't be "
    "committed: nothing ends you.")
ASK_AT_ONCE = 2  # a server takes them one after the other


def movable(rows, details, own, level, takes):
    """Pure decision: the running queue rows whose chats are asked to go on on a server. Only lower work than `level`, on this machine, of
    the profile that asks, that needs no Mac and that a server would take now (`takes`); never a lead, a pin or one already asked."""
    order, me, out = machine_allocator.LEVEL_ORDER, details.get(own) or {}, []
    profile = (me.get('labels') or {}).get('profile')
    for row in sorted(rows, key=lambda r: -order.get(r.get('priority') or 'normal', 1)):
        address = str(row.get('worker') or '')
        info = details.get(address) or {}
        labels, state = info.get('labels') or {}, info.get('status')
        if (info and row.get('state') == 'running' and profile and labels.get('profile') == profile and address != own
                and order.get(row.get('priority') or 'normal', 1) > order[level]
                and not protected_reason(info, labels.get('where') or '') and not labels.get('mac-only') and not labels.get(MOVE)
                and row.get('platform') != 'macos' and row.get('where') != 'mac' and not row.get('machine')
                and (state.get('state') if isinstance(state, dict) else state) in (*PARKABLE, 'working') and takes(row)):
            out.append(address)
    return out[:ASK_AT_ONCE]


def lower(priority, address, cwd, level, same=False):
    """Whether a chat's work comes after `level` (`same`: or beside it): by its queue row and by what its next heavy step would get,
    whichever is higher."""
    order = machine_allocator.LEVEL_ORDER
    now, source = machine_allocator.step_priority(None, machine_allocator.read_hold() or {}, cwd, address, {})
    return min(order.get(priority, 1), order[now] if source != 'default' else 9) > order[level] - same


def ask_to_move(level):
    """Ask them, once each. Returns the addresses. Nothing is ended here: a chat that can't stays."""
    own = str(os.environ.get('HC_TERMINAL_ID') or '').rsplit('/', 1)[-1]
    data = machine_allocator.read_registry()
    machines = data.get('machines', [])
    here = next((m for m in machines if m.get('local')), None)
    if not own or not here or (here.get('audit') or {}).get('os') != 'macos' or not machine_allocator.is_orchestrator(here, machines):
        return []
    rows = [r for r in machine_allocator.read_parked() if r.get('state') == 'running' and r.get('worker') and '/' not in str(r['worker'])]
    details = {}
    for address in {own, *(str(r['worker']) for r in rows)}:
        try:
            details[address] = hc_json('get', address)
        except RuntimeError:
            pass  # it has ended; its row says so later
    loads, waits = machine_allocator.live_loads(data)[0], {row.get('chat') for row in line_rows()}

    def takes(row):
        if row['worker'] in waits or not lower(row.get('priority') or 'normal', row['worker'], (details.get(row['worker']) or {}).get('cwd') or '', level):
            return False  # a run of it stands in the line, or it goes first itself
        placed = machine_allocator.queued_placement(dict(row, state='queued', machine=None), machines, loads)['placements']
        return bool(placed) and placed[0]['name'] != here['name']
    asked = []
    for address in movable(rows, details, own, level, takes):
        if not machine_allocator.run_hc(['hc', 'send', address, GIVE_WAY], capture_output=True, text=True, timeout=20, check=False).returncode:
            machine_allocator.run_hc(['hc', 'label', address, '%s=%d' % (MOVE, time.time())], capture_output=True, text=True, timeout=20, check=False)
            asked.append(address)
    return asked


def own_row(rows, address):
    return next((r for r in rows if r.get('state') == 'running' and r.get('worker') == address), None)


def saved_place(cwd, note):
    """The chat's branch, head and note, from its clean checkout whose commits are all pushed; ValueError says what is missing."""
    import subscription_switch
    place = subscription_switch.checkpoint_payload(cwd, note, 'give-way')
    if len(place['note']) > NOTE_MAX:
        raise ValueError('the note has %d characters and the next one gets %d: shorten it' % (len(place['note']), NOTE_MAX))
    return place


def cmd_give_way(args):
    """Run by the chat itself, in the turn that ends its step."""
    address = str(os.environ.get('HC_TERMINAL_ID') or '').rsplit('/', 1)[-1]
    info = hc_json('get', address) if address else {}
    if not own_row(machine_allocator.read_parked(), address):
        raise SystemExit('give-way: no running queue row names this terminal, so nothing would start it again; stay as you are')
    try:
        saved_place(info['cwd'], args.note)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
        raise SystemExit('give-way: %s; commit and push all of it with a short note, or stay as you are' % exc)
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'moved', '--terminal', address, '--birth', str(info['created_ms']),
                      '--turn', str(info['turn']), '--note', args.note], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    print('Saved. End your turn now and start nothing more here: this chat is then parked and your task starts again on a server by itself.')
    return 0


def cmd_moved(args):
    """Wait up to 15 minutes until that turn has ended, park the chat, then give its row back to the queue. In this order one of the two always
    has the task: a row whose chat has ended starts again on its own (work_queue.worker_gone), and with the same text. When it doesn't
    move, it is told so."""
    try:
        why = moved(args)
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        why = '%s: %s' % (type(exc).__name__, exc)
    if why:
        for words in (['label', args.terminal, MOVE + '='], ['send', args.terminal, '[from capacity] Your task was not moved (%s). Go on with it here.' % why[:200]]):
            machine_allocator.run_hc(['hc', *words], capture_output=True, text=True, timeout=20, check=False)
    return 1 if why else 0


def moved(args):
    """'' once its task waits for a server, else why it stays."""
    import work_queue
    until, missed = time.monotonic() + 15 * 60, 0
    while True:
        try:
            info, missed = hc_json('get', args.terminal), 0
        except (RuntimeError, ValueError, subprocess.TimeoutExpired):
            info, missed = None, missed + 1  # one unread answer says nothing about the chat
            if missed > 20:
                raise
        state = (info or {}).get('status')
        state = state.get('state') if isinstance(state, dict) else state
        if info and (info.get('created_ms') != args.birth or info.get('turn') not in (args.turn, args.turn + 1)):
            return 'it went on with its work'
        if time.monotonic() > until:
            return 'its turn did not end within 15 minutes'
        if state in PARKABLE:
            break
        time.sleep(3)
    place = saved_place(info['cwd'], args.note)

    def write(change):
        with work_queue.queue_lock():
            rows = machine_allocator.read_parked()
            row = own_row(rows, args.terminal)
            if row:
                change(row)
                work_queue.write(rows)
            return row

    def free(row):
        work_queue.drop_reservation(row)
        work_queue.clear_claim(row)
    was = (own_row(machine_allocator.read_parked(), args.terminal) or {}).get('brief')
    brief = ('Go on with this task from branch %s at %s (pushed to origin): fetch it and work on that branch in a checkout of your own. It began on '
             'another machine and gave way there.\n\nNote of the one before you:\n%s\n\nThe task:\n%s')
    if not write(lambda row: row.update(brief=brief % (place['branch'], place['head'], place['note'].strip(), was or row['label']))):
        return 'no running queue row names it any more'
    foreground = (info.get('foreground') or {}).get('pid')
    if not park([{'address': args.terminal, 'where': (info.get('labels') or {}).get('where') or '', 'cwd': info['cwd'], 'idle_s': 0,
                  'agent': info.get('agent'), 'tree': [foreground] + descendants(foreground) if foreground else [], 'status_ms': info.get('status_ms'),
                  'parent': info.get('parent') or '', 'why': 'its task goes on on a server, from branch %s' % place['branch']}]):
        write(lambda row: row.update(brief=was))
        return 'it could not be closed'
    write(free)
    return ''


REST = (
    "[from capacity] This machine is full, so your task rests; it goes on by itself when there is room again. Finish your current step and start nothing "
    "more. Commit all you changed (unfinished work as a commit that starts with wip) and keep it: git update-ref refs/keep/{name} HEAD. Write the note "
    "{note}: the commit, what is done, what was never run, what is next. Then end your turn.")
REST_NOTE = '~/.local/state/agents/worker-reports/rest-%s.md'


def cmd_rest(args):
    """Its row first, then the words: a chat that was told and has no row is what this ends. 31 Dec 2026: four unfinished jobs rested by a message
    alone, and nothing knew of them when their machine stood 82 % idle."""
    import lost_machine
    import work_queue
    import worker_launch
    info, saved = hc_json('get', args.worker), lost_machine.receipt(args.worker)
    if not saved.get('brief') or str(saved.get('created_ms')) != str(info.get('created_ms')):
        raise SystemExit('rest: this machine has no brief of %s, so nothing could start its task again; let it work, or park its task with a brief of yours' % args.worker)
    name, now = info.get('name') or args.worker.rpartition('/')[2], time.time()
    note = REST_NOTE % name
    brief = ('Go on with this task. The one before you had to rest because the machine was full. Read its note first: %s on this machine. Its work is kept there '
             'as refs/keep/%s; take it into a checkout of your own.\n\nThe task:\n%s' % (note, name, worker_launch.task_brief(saved['brief'])))
    machine = work_queue.machine_of(args.worker, work_queue.machines_by_name())
    machine = (machine_allocator.machine_alias(machine_allocator.read_registry(), machine) or {}).get('name', machine)
    home = args.cwd or saved.get('project_cwd') or ''
    try:
        known = Path(home).is_dir() or machine_allocator.park_origin(home, machine)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SystemExit):
        known = ''
    if not known:  # a row of no known project is never started
        raise SystemExit('rest: no git origin read for %s on %s, so nothing would wake it; give --cwd <your own checkout of that project>' % (home or 'its folder', machine))
    rest = {'state': 'paused', 'machine': machine, 'brief': brief, 'rested': now}
    with work_queue.queue_lock():
        rows = machine_allocator.read_parked()
        before = json.loads(json.dumps(rows))
        row = own_row(rows, args.worker)
        if row:  # the lead's own word now, no longer a pick of the queue
            for key in work_queue.GENERATED_ROW:
                row.pop(key, None)
            row.update(rest)
            work_queue.write(rows)
    if not row:
        machine_allocator.cmd_park(argparse.Namespace(
            state='paused', label=args.label or name, priority=args.priority, machine=machine, worker=args.worker, boundary=saved.get('boundary'), kind=None,
            agent=worker_launch.AGENT_KIND.get(saved.get('provider')), his_words='', brief=brief, owner=None, where='mac' if saved.get('needs') == 'macos' else 'any',
            job=saved.get('job'), cwd=home))
        with work_queue.queue_lock():
            rows = machine_allocator.read_parked()
            next(r for r in rows if r.get('worker') == args.worker and r.get('state') == 'paused').update(rest)
            work_queue.write(rows)
    if machine_allocator.run_hc(['hc', 'send', args.worker, REST.format(name=name, note=note)], capture_output=True, text=True, timeout=20, check=False).returncode:
        with work_queue.queue_lock():  # only its own row goes back: others wrote theirs meanwhile
            rows = [r for r in machine_allocator.read_parked() if not (r.get('worker') == args.worker and r.get('rested') == now)]
            work_queue.write(rows + [r for r in before if r.get('worker') == args.worker])
        raise SystemExit('rest: %s was not reached, so it works on and its row is as it was' % args.worker)
    print('%s saves its place and rests. It goes on by itself before any new row, on %s.' % (args.worker, machine))
    return 0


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


def cmd_auto(args):
    """Park idle chats, then ask lower ones to move: that asks the servers and may outlast the one who waits for this."""
    level, room = getattr(args, 'level', None), getattr(args, 'room', False)
    level = level if isinstance(level, str) else None
    if room or not level:  # a step that lacks processor time gets none from an idle chat
        park_idle(level, room)
    if level:
        try:
            print('asked to go on on a server: %s' % (', '.join(ask_to_move(level)) or 'nobody'))
        except Exception as exc:  # noqa: BLE001 - an unread list or machine asks nobody
            print('nobody asked to move (%s)' % type(exc).__name__)
    return 0


def park_idle(level, room):
    t = machine_allocator.thresholds()
    before = memory_reading()
    if not room and not under_pressure(before, t) and not pressure_reason():
        print('no memory pressure (swap paging %s MiB/s); nothing parked' % before.get('swap_io_mib_s'))
        return
    try:
        rows, _ = gather()
    except RuntimeError as exc:
        print('park skipped: %s' % exc)
        return
    batch = [row for row in rows if not level or lower(row['priority'], row['address'], row['cwd'], level, same=True)][:int(t['park_batch'])]
    if not batch:
        print('memory pressure, but no parkable session (all working, protected, holding capacity, of a higher priority or idle under %s min)'
              % t['park_idle_min'])
        return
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
    if decision == 'revert' and not room:  # a step without room says nothing about the pressure line
        # Go back on the POLICY, not the sessions: relaunching them under pressure would add the memory back.
        # Park less eagerly next time (double the idle bar); the parked sessions stay resumable on demand.
        new = int(t['park_idle_min']) * 2
        orchestrator_log.set_threshold('park_idle_min', new, 'park of %d sessions freed %.2f GiB, under %s GiB each; '
                                       'idle bar raised' % (len(parked), gained, t['park_min_gain_gib']))
        print('tuned park_idle_min %s -> %s' % (t['park_idle_min'], new))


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
    p = sub.add_parser('auto')
    p.add_argument('--room', action='store_true', help='a heavy step waits for room: park also when no pressure line is passed')
    p.add_argument('--for', dest='level', choices=sorted(machine_allocator.LEVEL_ORDER), help='the level of the work that needs the room; without --room only ask lower chats to move')
    p.set_defaults(fn=cmd_auto)
    p = sub.add_parser('give-way', help='this chat has pushed its work and goes on on a server')
    p.add_argument('--note', required=True)
    p.set_defaults(fn=cmd_give_way)
    p = sub.add_parser('moved', help='internal: what give-way starts')
    p.add_argument('--terminal', required=True)
    p.add_argument('--birth', required=True, type=int)
    p.add_argument('--turn', required=True, type=int)
    p.add_argument('--note', required=True)
    p.set_defaults(fn=cmd_moved)
    p = sub.add_parser('rest', help='make room: this worker saves its place and goes on by itself when there is room')
    p.add_argument('worker')
    p.add_argument('--label', help="its row's name, when the queue has none for it yet; one that names its pull request or list row gives it that place")
    p.add_argument('--priority', choices=('high', 'normal', 'low'), default='normal')
    p.add_argument('--cwd', help='a checkout of its project on this machine (default: the one it was started for)')
    p.set_defaults(fn=cmd_rest)
    sub.add_parser('list').set_defaults(fn=cmd_list)
    p = sub.add_parser('resume')
    p.add_argument('terminal')
    p.set_defaults(fn=cmd_resume)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
