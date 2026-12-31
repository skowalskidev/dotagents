#!/usr/bin/env python3
"""
A durable copy of every Claude Code scheduled task, so a timed resume promised to Simon survives a
session restart and a missed one is caught up once instead of vanishing.

WHY: CronCreate tasks are session-scoped. Claude Code's docs: "Closing the terminal or letting the
session exit stops them firing", a restored task "doesn't fire for the runs it missed", and a one-shot
whose time passed is not restored (code.claude.com/docs/en/scheduled-tasks). The `durable` flag is a
no-op in this build. On 27 Nov 2026 "pause and resume at 7am" was a CronCreate one-shot; the
session restarted overnight, the job vanished, and nothing told anyone until Simon asked at 9am.

WHAT IT DOES (missed-run catch-up, the anacron / systemd `Persistent=true` / Desktop scheduled tasks
semantics: one catch-up run for the most recent missed time, within 7 days):
  PostToolUse CronCreate  records cron, prompt, recurring, job id and session in
                          <project>/.context/scheduled-tasks.json (gitignored workspace state).
  PostToolUse CronDelete  marks the record cancelled.
  UserPromptSubmit        a prompt equal to a record's prompt is that task firing: a one-shot is done,
                          a recurring one stamps last_fired. Then it lists every OVERDUE task (run it
                          first, once) and every PENDING task not re-armed in this session.
  SessionStart            (startup or resume) session crons died with the old process: every pending
                          task is marked unarmed; it prints OVERDUE tasks to run now and PENDING tasks
                          to re-arm with CronCreate after a CronList check (no double arming).
  CLI                     list | done <id> | cancel <id> | due  [--root DIR]

LIMIT: a hook runs only when the session takes a turn. A restarted session with no prompt runs nothing
at the promised time; the next prompt catches it up. On-time runs across a restart need an external
waker (Claude Desktop local scheduled tasks or a launchd job), which is a persistent process and needs
Simon's yes (rules/process.md § Clean up after yourself).

Skips a delegated worker (AGENT_DELEGATED_WORKER=1). Fails open: any error prints nothing and exits 0.
SCHEDULED_TASKS_NOW (ISO local time) overrides the clock for tests.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import select
import subprocess
import sys
import threading
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402

STORE = Path(".context") / "scheduled-tasks.json"
CATCH_UP_DAYS = 7          # Desktop scheduled tasks and anacron look back a bounded window
RECURRING_EXPIRY_DAYS = 7  # CronCreate recurring tasks auto-expire after 7 days in this build
SCAN_DAYS = 400            # a pinned one-shot is at most a year out
WAKE_CRON = '*/30 * * * *'
FLEET_PERIOD = 300
FLEET_GRACE = 60
EVENT_GAP = 120   # s from one event reading to the next: each costs 12 to 34 s of a core, and they ran one after the other (31 Dec 2026)


def fleet_state(directory):
    try:
        return json.loads((directory/'observation.json').read_text())
    except FileNotFoundError:
        return {}


def record_fleet(event):
    import orchestrator_log
    orchestrator_log._append([event], orchestrator_log.log_path())


def native_parent(address, birth=None):
    import worker_liveness
    term = worker_liveness.hc_json(['get', address], timeout=2)
    if (term.get('address') == address and term.get('created_ms') and term.get('state') == 'live'
            and (birth is None or term['created_ms'] == birth)):
        return term
    return None


def fleet_owner_directory(directory):
    pointer=directory.parent/'observation-owner'
    if pointer.is_symlink() or pointer.stat().st_size!=64:
        raise ValueError('invalid observer owner pointer')
    name=pointer.read_text()
    if not re.fullmatch('[0-9a-f]{64}',name) or (directory.parent/name).is_symlink():
        raise ValueError('invalid observer owner directory')
    return directory.parent/name


def remember_subscription(root,sid,directory,owner):
    import decision_ledger
    import machine_allocator as alloc
    import work_queue
    parent=os.environ.get('HC_TERMINAL_ID')
    native_ids={os.environ.get(k) for k in ('CODEX_THREAD_ID','CODEX_SESSION_ID','CLAUDE_CODE_SESSION_ID')} - {None,''}
    marker=directory/'subscription'
    if (alloc.event_session(root,sid)!=(root,directory) or not owner or owner.get('address')!=parent
            or not owner.get('cwd') or (native_ids and sid not in native_ids) or directory.is_symlink()
            or marker.is_symlink() or not marker.is_file() or marker.read_text()!=str(root)):
        return
    project=work_queue.project_key(root)
    cwd=Path(owner['cwd']).resolve()
    if not project or not cwd.is_dir() or (cwd!=root and work_queue.project_key(cwd)!=project):
        return
    stat=marker.stat()
    data=dict(root=str(root),sid=sid,project=project,parent=parent,birth=owner['created_ms'],
              cwd=str(cwd),subscription=[stat.st_dev,stat.st_ino])
    data['sig']=decision_ledger._sig(data)
    path=directory/'observation-subscription.json'
    encoded=json.dumps(data,sort_keys=True)
    if path.is_symlink():
        return
    if not path.is_file() or path.stat().st_size!=len(encoded.encode()) or path.read_text()!=encoded:
        atomic_file.write_text(path,encoded,mode=0o600)


def subscription_binding(directory):
    import decision_ledger
    import hmac
    import machine_allocator as alloc
    try:
        path=directory/'observation-subscription.json'
        marker=directory/'subscription'
        if directory.is_symlink() or path.is_symlink() or marker.is_symlink() or path.stat().st_size>8192:
            return None
        row=json.loads(path.read_text())
        root=Path(row['root'])
        stat=marker.stat()
        if (not re.fullmatch('[0-9a-f]{64}',row.get('sig',''))
                or not hmac.compare_digest(row['sig'],decision_ledger._sig(row))
                or alloc.event_session(root,row['sid'])!=(root,directory)
                or [stat.st_dev,stat.st_ino]!=row['subscription'] or marker.read_text()!=str(root)):
            return None
        return row
    except (ValueError,KeyError,TypeError,OSError):
        return None


def arm_fleet(root, sid, directory):
    """Arm one parent-bound Herdr sampler for the fleet leader, shared by subscribed sessions."""
    import machine_allocator as alloc
    import prompt_hook
    parent = os.environ.get('HC_TERMINAL_ID', '')
    if (not re.fullmatch(r't[0-9a-z]+', parent) or alloc.event_worker({})
            or any(k.startswith('AGENT_ALLOCATOR_') and k.endswith('FIXTURE') for k in os.environ)):
        return
    owner=native_parent(parent)
    if not owner:
        return
    try:
        remember_subscription(root,sid,directory,owner)
    except (ValueError,OSError,subprocess.SubprocessError):
        pass  # A missing secondary binding cannot suppress sampling for the primary owner.
    fd = prompt_hook._locked(directory.parent/'observation-launch.lock')
    if fd is None:
        return
    try:
        run_fd = prompt_hook._locked(directory.parent/'observation-run.lock')
        if run_fd is None:
            return
        os.close(run_fd)
        state = fleet_state(directory)
        clock = time.time()
        if clock-state.get('last_launch',0) < 15:
            return
        pointer = directory.parent/'observation-owner'
        try:
            prior_dir = fleet_owner_directory(directory)
            previous = fleet_state(prior_dir)
            if not previous.get('started') and clock-previous.get('last_launch',0)<15:
                return
            if previous.get('started') and not previous.get('ended'):
                # Acquiring the fleet run lock proves the old sampler exited, even when
                # its parent was killed without a SessionEnd event.
                stop_fleet(prior_dir, reconciled=True)
                state = fleet_state(directory)
        except FileNotFoundError:
            pass
        except ValueError:
            return
        if state.get('birth') != owner['created_ms'] or state.get('ended'):
            if state and not state.get('ended'):
                stop_fleet(directory)
            parts = ['fleet', 'queue', 'workers', 'hooks', 'deploys', 'config-outcomes']
            parts.extend('balancer/'+m['name'] for m in alloc.read_registry()['machines'])
            state = dict(watch=uuid.uuid4().hex, parent=parent, birth=owner['created_ms'], epoch=int(clock),
                         parts=parts, interval_s=FLEET_PERIOD, grace_s=FLEET_GRACE)

        atomic_file.write_text(pointer,directory.name,mode=0o600)
        state['last_launch'] = clock
        atomic_file.write_text(directory/'observation.json', json.dumps(state), mode=0o600)
        # Native parent ownership couples lifetime; its completion note exposes an unexpected exit
        # to the existing event handler without adding a second monitor or blocking dispatch.
        cmd = ['hc','run','--bg','--parent',parent,'--rm','--name','obs-'+state['watch'][:16],
               sys.executable, str(Path(__file__).resolve()), 'fleet-watch', str(root), sid]
        try:
            import machine_allocator
            result = machine_allocator.run_hc(cmd,capture_output=True,timeout=5)
            code = result.returncode
        except (OSError,subprocess.TimeoutExpired):
            code = 'unknown'
        if code:
            record_fleet(dict(t='observation-unavailable',watch=state['watch'],epoch=clock,at=dt.datetime.now(dt.timezone.utc).isoformat(),reason='native launch failed'))
            atomic_file.write_text(directory/'observation-launch-error', str(code), mode=0o600)
    finally:
        os.close(fd)


def stop_fleet(directory,reconciled=False):
    if not (directory/'subscription').is_file():
        (directory/'observation-subscription.json').unlink(missing_ok=True)
    state = fleet_state(directory)
    if state and not state.get('ended'):
        state['ended'] = time.time()
        record_fleet(dict(t='observation-stop', watch=state.get('report_watch',state['watch']), epoch=state['ended'],end_unknown=reconciled,
                          at=dt.datetime.now(dt.timezone.utc).isoformat()))
        atomic_file.write_text(directory/'observation.json',json.dumps(state),mode=0o600)


def notify_fleet(root, sid, directory, key):
    if not re.fullmatch(r'[0-9a-f]{64}',key) or not os.environ.get('HC_TERMINAL_ID'):
        return
    arm_fleet(root,sid,directory)
    try:
        directory=fleet_owner_directory(directory)
    except (ValueError,OSError):
        return
    state = fleet_state(directory)
    if not state:
        return
    events = directory/'observation-events'
    events.mkdir(mode=0o700,exist_ok=True)
    marker = events/key
    if marker.exists():
        return
    if sum(1 for _ in events.iterdir())>=128:
        record_fleet(dict(t='observation-overflow',watch=state['watch'],event=key,epoch=time.time(),
                          at=dt.datetime.now(dt.timezone.utc).isoformat(),result='unknown'))
        return
    marker.touch(mode=0o600)
    try:
        fd = os.open(directory/'observation-wake',os.O_WRONLY|os.O_NONBLOCK)
        try:
            os.write(fd,b'1')
        finally:
            os.close(fd)
    except OSError:
        pass  # The durable event survives a launch race or full pipe.


def _poke(directory, mark=None):
    """Wake the fleet's watch; False when none listens: a pipe without a reader refuses the write end."""
    try:
        fd = os.open(directory/'observation-wake',os.O_WRONLY|os.O_NONBLOCK)
    except OSError:
        return False
    try:
        if mark:
            (directory/mark).touch(mode=0o600)
            os.write(fd,b'1')
    except OSError:
        pass  # The durable mark survives a full pipe.
    finally:
        os.close(fd)
    return True


def watched_root():
    """The project whose queue passes the fleet's watch starts, or '' when no watch runs on this machine."""
    import machine_allocator as alloc
    try:
        directory = fleet_owner_directory(alloc.registry_path().parent/'fleet-event-sessions'/'any')
        return (directory/'subscription').read_text() if _poke(directory) else ''
    except (ValueError,OSError):
        return ''


def ask_pass():
    """Ask the watch for one queue pass now. It starts the pass, so a worker gets the parent every clock start has."""
    import machine_allocator as alloc
    try:
        return _poke(fleet_owner_directory(alloc.registry_path().parent/'fleet-event-sessions'/'any'), 'queue-asked')
    except (ValueError,OSError):
        return False


def scheduled_slots(start, interval, alive, tick, clock=time.time, sleep=time.sleep):
    """Anchor to wall-clock slots, skip expired slots, and never backdate a missed sample."""
    slot = max(0, int((clock()-start)//interval))
    while alive():
        due = start + slot*interval
        delay = due-clock()
        if delay > 0:
            sleep(delay)
            continue
        tick(due)
        slot = max(slot+1, int((clock()-start)//interval))


PASS_LOG = Path(__file__).resolve().parent.parent / 'state' / 'fleet-pass.log'


def keep_error(said):
    """The last line a pass wrote to stderr, with its time: bin/config_health.py LOG_OUTCOMES tells a pass that keeps failing."""
    try:
        said.seek(0)
        last = said.read().decode('utf-8', 'replace').strip().rpartition('\n')[2]
        if last:
            old = PASS_LOG.read_text(encoding='utf-8').splitlines()[-500:] if PASS_LOG.exists() else []
            atomic_file.write_text(PASS_LOG, '\n'.join([*old, f'{time.strftime("%Y-%m-%dT%H:%M:%S%z")} {last[:300]}']) + '\n', mode=0o600)
    except (OSError, ValueError):
        pass


def in_turn(directory, collectors):
    """The parts of a look in their order. After a look that was ended at its 50 s, the next one begins with the part it was in, or behind
    that part when it had the whole look. In one fixed order it was always the last ones that nobody read (31 Dec 2026: 136 of 218 looks)."""
    mark = directory/'observation-turn'   # "part place" while it runs; gone once a look came to its end
    with contextlib.suppress(OSError,ValueError):
        part, place = mark.read_text().split()
        at = [name for name, _ in collectors].index(part)+(place=='0')
        collectors = collectors[at:]+collectors[:at]
    for place, (part, read) in enumerate(collectors):
        atomic_file.write_text(mark,f'{part} {place}',mode=0o600)
        yield part, read
    mark.unlink(missing_ok=True)


def fleet_tick(root, sid, state, due, event=None):
    import machine_allocator as alloc
    import prompt_hook
    import obligations
    directory = alloc.event_session(root, sid)[1]
    cmd = [sys.executable, str(Path(__file__).resolve()), 'fleet-event-sample' if event else 'fleet-sample', str(root), sid]
    readings, raw = {}, b''
    with tempfile.TemporaryFile() as said:  # a file, never a pipe: a program the pass left behind would hold it open
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=said, start_new_session=True)
            raw, _ = proc.communicate(timeout=50)
        except subprocess.TimeoutExpired as exc:
            raw = exc.output or b''
            prompt_hook._kill(proc)
            part = 'fleet'
            if not event:
                with contextlib.suppress(OSError,ValueError):
                    part = (directory/'observation-turn').read_text().split()[0]
            said.write(f'\nTimeoutError: the pass was ended after 50 s in {part}\n'.encode())
        except OSError:
            pass
        keep_error(said)
    for line in raw.splitlines(keepends=True):
        if not line.endswith(b'\n'):
            continue
        try:
            reading = json.loads(line)
            readings[reading['part']] = reading
        except (ValueError,TypeError,KeyError):
            continue
    observed = time.time()
    registered = readings.get('fleet-registry',{}).get('machines')
    if isinstance(registered,list) and registered and (directory/'subscription').is_file():
        parts = ['fleet']+[p for p in state['parts'] if p != 'fleet' and not p.startswith('balancer/')]
        parts.extend('balancer/'+name for name in registered)
        if set(parts)!=set(state['parts']):
            # Keep the same native owner and clock phase. Start a new accounting window so a
            # newly registered machine is expected and a removed machine stops acquiring misses.
            boundary = due if due is not None else state['epoch']+(
                int((observed-state['epoch'])//state['interval_s'])+1)*state['interval_s']
            stamp = dt.datetime.now(dt.timezone.utc).isoformat()
            record_fleet(dict(t='observation-stop',watch=state.get('report_watch',state['watch']),
                              epoch=boundary-1e-6,at=stamp))
            state.update(parts=parts,report_watch=uuid.uuid4().hex)
            record_fleet(dict(t='observation-start',watch=state['report_watch'],parts=parts,
                              epoch=boundary,interval_s=state['interval_s'],grace_s=state['grace_s'],lease_s=state.get('lease_s'),at=stamp))
            atomic_file.write_text(directory/'observation.json',json.dumps(state),mode=0o600)
    alarm_path = directory/'observation-incidents.json'
    try:
        previous = json.loads(alarm_path.read_text())
    except (OSError, ValueError):
        previous = {}
    notices = []
    for part in state['parts']:
        if event and part in ('hooks','deploys','config-outcomes'):
            continue
        reading = readings.get(part, dict(part=part,result='unknown',source=None,reason=UNREAD))
        record_fleet(dict(reading,policy_id='live-acceptance-v1',t='observation-event' if event else 'observation-sample',
                          event=event,watch=state.get('report_watch',state['watch']),due_at=due,
                          epoch=observed,at=dt.datetime.now(dt.timezone.utc).isoformat()))
        before = previous.get(part, {})
        incidents, note = fleet_incident(reading, before, observed)
        previous[part] = incidents
        calm, said = (stuck_alarm if part == 'fleet' else calm_alarm)(reading, before.get('calm') or {}, observed)
        if said and not (event and calm.get('tried')):   # who is not live is tried again on the five-minute reading, never on an event
            calm['tried'] = observed
            calm['told'] = calm.get('told', []) + tell_calm(root, said, calm.get('told', []), STUCK_TOLD if part == 'fleet' else CALM_TOLD)
            record_fleet(dict(t='calm-server',part=part,watch=state['watch'],epoch=observed,told=calm['told'],message=said,
                              at=dt.datetime.now(dt.timezone.utc).isoformat()))
        if calm:
            incidents['calm'] = calm
        if note and calm.get('told') and incidents.get('reason') == SPARE:
            note = None   # the same episode, told already
        if note and (part == 'fleet' or reading.get('reason') != UNREAD or 'fleet' in readings):   # nothing read at all is one alert
            record_fleet(dict(note,t='observation-alert',part=part,watch=state['watch'],epoch=observed,
                              at=dt.datetime.now(dt.timezone.utc).isoformat()))
            notices.append(note['message'])
    atomic_file.write_text(alarm_path,json.dumps(previous),mode=0o600)
    if notices:
        obligations.queue_context(root, sid, 'fleet-observation', notices)
    if not event:
        dispatch_subscribed_work(root,sid,state,due,directory,readings)


def dispatch_subscribed_work(root,sid,state,due,directory,readings):
    """Join the current eligible identities to the existing queue, without re-probing the machines."""
    import machine_allocator as alloc
    import work_queue
    work_queue.tell_late()   # a named launch with no room is told from the clock: no reconcile runs for it
    eligible={key for r in readings.values() for key in (r.get('values') or {}).get('eligible_ids',[]) }
    order = alloc.read_quiet(alloc.quiet_order_path())
    import subscription_switch
    sleep_pending = order.get('delivery_pending') or subscription_switch.pending_sleep_handover(order)
    rows=alloc.read_parked()
    # A claim whose chat never started it is no free row, so no reading counts it.
    left = any(isinstance(r,dict) and work_queue.left_claim(r) for r in (rows if isinstance(rows,list) else []))
    if not eligible and not sleep_pending and not left:
        return
    projects,paths=set(),set()
    for row in rows if isinstance(rows,list) else []:
        if not isinstance(row,dict) or row.get('state','queued')!='queued' or any(row.get(k) for k in ('worker','to','decision_id','launch_attempted')):
            continue
        # The allocator emits hashes of this immutable project/task pair, never its potentially private label.
        if alloc.observed_task_key(row) not in eligible:
            continue
        projects.update(x for x in (row.get('project_key'),row.get('event_project')) if x)
        paths.update(str(Path(x).resolve()) for x in (row.get('project_root'),row.get('cwd')) if x)
    targets=set()
    if sleep_pending or left or any((r.get('values') or {}).get('eligible_here',0)>0 for r in readings.values()):
        targets.add((str(root),sid))
    deadline=time.monotonic()+10
    directories=sorted(path for path in directory.parent.iterdir() if re.fullmatch('[0-9a-f]{64}',path.name))
    if directories:
        start=(int(due//FLEET_PERIOD)*128)%len(directories)
        for candidate in (directories[start:]+directories[:start])[:128]:
            if time.monotonic()>=deadline:
                break
            row=subscription_binding(candidate)
            if row and (sleep_pending or row['root'] in paths or row['project'] in projects):
                targets.add((row['root'],row['sid']))
    entries=sorted(targets)
    if entries:
        start=(int(due//FLEET_PERIOD)*4)%len(entries)
        dispatched=set()
        for target,session in (entries[start:]+entries[:start])[:4]:
            if time.monotonic()>=deadline:
                break
            if target not in dispatched and request_queued_placement(Path(target),session,state,due):
                dispatched.add(target)


def observer_parent(root,sid):
    """Validate the actual shared Herdr child, plus the independent native owner of a target scope."""
    import machine_allocator as alloc
    import worker_liveness
    import work_queue
    binding=alloc.event_session(root,sid)
    if not binding:
        return None
    root,directory=binding
    try:
        owner_dir=fleet_owner_directory(directory)
        state=fleet_state(owner_dir)
        if not state or state.get('ended') or (directory/'subscription').read_text()!=str(root):
            return None
        addr=os.environ.get('HC_TERMINAL_ID','')
        child=worker_liveness.hc_json(['get',addr],timeout=2) if addr else {}
        argv=child.get('argv') or []
        if (child.get('address')!=addr or child.get('state')!='live' or child.get('parent')!=state['parent']
                or child.get('name')!='obs-'+state['watch'][:16] or child.get('die_with_parent') is not True
                or len(argv)<4 or argv[-4]!=str(Path(__file__).resolve()) or argv[-3]!='fleet-watch'
                or alloc.event_session(argv[-2],argv[-1])!=(Path(argv[-2]),owner_dir)
                or (owner_dir/'subscription').read_text()!=argv[-2] or not native_parent(state['parent'],state['birth'])):
            return None
        if owner_dir==directory:
            return state['parent']
        row=subscription_binding(directory)
        if not row or row['root']!=str(root) or row['sid']!=sid or row['project']!=work_queue.project_key(root):
            return None
        target=native_parent(row['parent'],row['birth'])
        if target and target.get('cwd') and str(Path(target['cwd']).resolve())==row['cwd']:
            return row['parent']
    except (OSError,ValueError,KeyError,TypeError):
        return None
    return None


PLACEMENTS = []  # started and not waited for: collected before the watch starts itself in place


def request_queued_placement(root,sid,state,due):
    import hashlib
    import machine_allocator as alloc
    if not observer_parent(root,sid) or not alloc.event_leader():
        return
    root,directory = alloc.event_session(root,sid)
    key = hashlib.sha256(f"{state['watch']}/{sid}/{due}".encode()).hexdigest()
    # This timer never writes the foreground event mailbox. A live clock child is
    # bounded by the existing reconcile deadline and consumes only its own event ID.
    import prompt_hook
    fd = prompt_hook._locked(directory/'observation-placement.lock')
    if fd is None:
        return
    try:
        argv = [sys.executable, str(Path(alloc.__file__).with_name('work_queue.py')), 'reconcile',
                '--root',str(root),'--session',sid,'--event-id',key,'--drain-capacity','--json']
        child = subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=(fd,),
                                 env=dict(os.environ, AGENT_FLEET_CLOCK_EVENT='1', AGENT_PROMPT_BACKGROUND='1'))
        PLACEMENTS[:] = [c for c in PLACEMENTS if c.poll() is None]+[child]
        return True
    except OSError:
        return False  # A deleted target or failed queue spawn must not terminate the shared sampler.
    finally:
        os.close(fd)


UNREAD = 'native reading unavailable'
SPARE = 'spare capacity beside eligible work for over 15 minutes'
CALM_CPU_PERCENT, CALM_S = 30, 600
CALM_KNOWN = 0.9   # how much of those ten minutes has to be read before their mean says anything
CALM_TOLD = ('orchestrator', 'lead')   # who hears of a calm server: the Orchestrator and the standing area's lead


def calm_mean(seen, now):
    """The CPU mean of the last ten minutes, each reading counted for the time until the next, or None when too little was read.
    One reading says nothing: on the evening of 28 Dec 2026 13 of 59 readings of an almost idle server were over 30 percent."""
    known = total = 0
    for (at, cpu), (until, _) in zip(seen, [*seen[1:], (now, None)]):
        held = min(until, at+FLEET_PERIOD+FLEET_GRACE)-max(at, now-CALM_S)
        if held > 0:
            known, total = known+held, total+held*cpu
    return total/known if known >= CALM_KNOWN*CALM_S else None


def calm_alarm(row, previous, now):
    """(state, message or None) for a server that stands calm beside work it could take, whatever holds that work back. 28 Dec 2026: two
    servers stood at 7 and 1 percent for half an hour beside named work, behind an agent's own "nothing else runs" and a full agent
    count, and nothing said so. An episode starts when the ten-minute mean is under CALM_CPU_PERCENT and work waited all that time; it
    ends when for ten minutes on end that mean was not, or nothing waited: the mean swings around the line, and a count falls to 0 for a
    moment when room comes and goes. Each of CALM_TOLD hears one message in it. A reading that lacks the CPU, the agents or the count
    ends nothing and forgets nobody. A pause Simon ordered and a machine that is not ready raise none."""
    import work_queue
    values = row.get('values') or {}
    if not row['part'].startswith('balancer/'):
        return {}, None
    cpu, waiting, held = values.get('cpu_percent'), values.get('waiting'), values.get('held_by')
    if values.get('admission') not in (None, 'ready') or held == work_queue.HIS_PAUSE:
        return {}, None
    if cpu is None or values.get('active_tasks') is None or waiting is None:
        return previous, None
    seen = [pair for pair in [*previous.get('seen', ()), [now, cpu]] if pair[0] > now-CALM_S-FLEET_PERIOD-FLEET_GRACE]
    mean = calm_mean(seen, now)
    busy = mean is not None and mean >= CALM_CPU_PERCENT
    state = dict(previous, seen=seen, empty_since=None if waiting else previous.get('empty_since') or now,
                 over_since=(previous.get('over_since') or now) if busy or not waiting else None)
    state['waits_since'] = None if state['empty_since'] and now-state['empty_since'] >= CALM_S else previous.get('waits_since') or (now if waiting else None)
    if state['over_since']:
        if now-state['over_since'] >= CALM_S:
            state.pop('told', None), state.pop('tried', None)
        return state, None
    if mean is None or now-state['waits_since'] < CALM_S or not held or set(state.get('told', ())) >= set(CALM_TOLD):
        return state, None
    return state, ('[from fleet] CALM SERVER: %s had %.0f%% CPU over the last 10 min, while %d queued job%s it could take wait%s. Held by: %s. '
                   'Lift what holds them, or let the queue start them: `work_queue.py resume`, `pause --except <PR>`, `machine_allocator.py status`. '
                   'A pause Simon ordered carries `--his-words` and raises none of these.'
                   % (row['part'].split('/', 1)[1], mean, waiting, 's'*(waiting != 1), 's'*(waiting == 1), held))


STUCK_S, STUCK_TOLD = 3600, ('orchestrator', 'config')


def stuck_alarm(row, previous, now):
    """(state, message or None): once an hour, when for half of its readings work waited beside a machine with room and the queue started nothing.
    31 Dec 2026: one start in 3.2 hours without a word, because the machine that had room was over CALM_CPU_PERCENT."""
    import work_queue
    free = (row.get('values') or {}).get('room_beside_work')
    seen = [*(pair for pair in previous.get('seen', ()) if pair[0] > now-STUCK_S), [now, bool(free)]]
    if now-seen[0][0] < STUCK_S-2*(FLEET_PERIOD+FLEET_GRACE) or not free or 2*sum(had for _, had in seen) < len(seen):
        return dict(seen=seen), None
    why = work_queue.no_start(now-STUCK_S)
    return {}, why and ('[from fleet] QUEUE STARTS NOTHING: no start in the last hour, while work waits that %s could take now. The queue says: %s. '
                        'More: `work_queue.py starts --counts`.' % (', '.join(free), why))


def tell_calm(root, text, told, whom=CALM_TOLD):
    """Send it to each of `whom` not told yet; the ones it reached. Who is not live now is tried again at the next reading."""
    import agent_roles
    import lost_machine
    reached = []
    try:
        roles = agent_roles.load()
        profile, owner = agent_roles.profile_here(root)
        for who in whom:
            if who not in told:
                role, area = (agent_roles.SUB, roles[agent_roles.SUB].get('standing_area', '')) if who == 'lead' else (who, '')
                at = dict(cwd=str(Path.home()/'.agents'), scope='config') if who == 'config' else dict(profile=profile, owner=owner, cwd=root, area=area)
                target = agent_roles.find(roles, agent_roles.SUB if who == 'config' else role, **at)
                if target and lost_machine.tell(target['address'], text):
                    reached.append(who)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass   # an alarm never ends the clock; the next reading tries again
    return reached


def fleet_incident(row, previous, now):
    values = row.get('values', {})
    state = dict(last=now)
    reason, failure = None, None
    if (values.get('load_per_vcpu') or 0) > 1.5:
        reason = 'load exceeds 1.5 per vCPU'
        state['last_good'] = previous.get('last_good')
    elif row.get('result') == 'unknown':
        if row.get('reason') != UNREAD:
            return state, None
        state['unread_since'] = since = previous.get('unread_since', now)
        if now-since <= 900:
            return state, None
        reason, failure = 'no reading for over 15 minutes', since
    elif (values.get('eligible_ids') and values.get('active_tasks') == 0
          and values.get('assigned_tasks') == 0 and values.get('available')):
        continuous = now-previous.get('last',0) <= FLEET_PERIOD+FLEET_GRACE
        prior = previous.get('idle_tasks',{}) if continuous else {}
        state['idle_tasks'] = {key:prior.get(key,now) for key in values['eligible_ids']}
        since = min(state['idle_tasks'].values())
        if now-since > 900:
            reason, failure = SPARE, since+900
    elif row.get('result') == 'fail':
        reason, failure = row.get('reason') or 'criterion failed', row.get('failed_at')
    if not reason:
        state["last_good"] = now
        return state, None
    state['reason'] = reason
    if row['part'] == 'deploys' and row.get('incidents'):
        # The text names six PRs at most, so compare every open one: a new one alerts, a repaired one stays quiet.
        state['open'] = sorted(i['id'] for i in row['incidents'])
        if set(state['open']) <= set(previous.get('open') or ()):
            return state, None
    elif previous.get('reason') == reason:
        return state, None
    return state, dict(incident=uuid.uuid4().hex, source_incidents=row.get("incidents",[]), failed_at=failure, last_good_at=previous.get("last_good"), first_bad_at=now,
                       message=f"{row['part']} reported {reason}. Readings {json.dumps(values,sort_keys=True)}")


def hook_reading(now):
    import config_events
    import outcome_verification
    folder = outcome_verification.state_path().parent/'config-events'
    config_events.update(state=folder,budget_s=2)
    status = json.loads((folder/'status.json').read_text())
    now = time.time()
    fresh = status.get('lastRunComplete') and 0 <= now-status['lastRun'] <= FLEET_PERIOD+FLEET_GRACE
    latest = max(config_events.hook_ok(folder).values(),default=0)
    # Read only a bounded suffix. An unfinished tail, or a suffix with more recent records than fit,
    # cannot certify a clean interval.
    month = dt.datetime.fromtimestamp(now,dt.timezone.utc).strftime('%Y-%m')
    path = folder/('events-'+month+'.jsonl')
    if fresh and not path.exists():
        return dict(part='hooks',source='config-events',result='pass',heartbeat='pass',values=dict(recent_native_errors=0,last_clean_at=latest or None))
    with path.open('rb') as stream:
        size = stream.seek(0,2)
        stream.seek(max(0,size-65536))
        if size>65536:
            stream.readline()
        recent = [json.loads(line) for line in stream if line.endswith(b'\n')]
    failures = [(outcome_verification.event_time(e),str(e.get('component') or 'unnamed hook')) for e in recent
                if e.get('kind')=='hook_error' and e.get('source_ref')]
    failures = [(t,name) for t,name in failures if t is not None and now-FLEET_PERIOD<=t<=now]
    active = [t for t,_ in failures]
    # Names without counts: fleet_incident stays quiet while the reason is unchanged, so a count would re-alert.
    names = sorted({name for _,name in failures})
    reason = 'failures in '+', '.join(names[:5])+(' and %d more' % (len(names)-5) if len(names)>5 else '') if names else None
    covered = (size<=65536 or any((outcome_verification.event_time(e) or now)>0 and
                                  (outcome_verification.event_time(e) or now)<=now-FLEET_PERIOD for e in recent))
    result = 'fail' if active else 'pass' if fresh and covered else 'unknown'
    return dict(part='hooks',source='config-events',result=result,reason=reason,failed_at=min(active,default=None),
                values=dict(recent_native_errors=len(active),last_clean_at=latest or None))


def named_here(root):
    """Whether the samples may name that project's pull requests: this log lies in the config's own folder and goes to its own
    database, so only a project of the same profile is named there. Of any other only counts stand here."""
    import obligations
    try:
        return obligations.receiver_profile(root) == obligations.receiver_profile(Path(__file__).resolve().parent.parent)
    except Exception:  # noqa: BLE001 - an unknown side is never named
        return False


def deployed_reading():
    import obligations
    import outcome_verification
    # The merges are asked for in each look: taking turns with the deploys, a merge waited ten minutes, or for good (31 Dec 2026).
    limit, tick = time.monotonic()+15, int(time.time()//FLEET_PERIOD)
    refresh = obligations.refresh_product_inventories(time.monotonic()+8)
    limit = max(limit, time.monotonic()+12)   # a slow list of merges leaves the deploys their time
    from concurrent.futures import ThreadPoolExecutor
    readings = []
    latest = {}
    merged = {}
    for data in obligations.product_inventories(outcome_verification.state_path().parent):
        root = Path(data['root'])
        if not root.is_dir():
            continue
        candidates = merged.setdefault(root,{})
        for window in data['windows']:
            latest[root] = max(latest.get(root,0),window['through'])
            for pr in window['prs']:
                candidates[pr['url']] = pr
    roots = set(obligations.registered_product_roots(limit)) | set(merged)
    first = tick % (len(roots) or 1)   # the budget often ends early: each repository is first in turn
    red_until = max(limit,time.monotonic()+8)

    def red_of(root):
        try:
            return dict(red=obligations.red_deploys(root,red_until,time.time()))
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            return dict(red=None,errors=[f"main {type(error).__name__}: {' '.join(str(error).split())[:160]}"])
    # Each project with its own folder's login, side by side, and before the single merges: a red production comes first.
    with ThreadPoolExecutor(max(1,min(4,len(roots)))) as pool:
        reds = dict(zip(roots,pool.map(red_of,roots)))
    ordered = sorted(roots)[first:]+sorted(roots)[:first]
    for n,root in enumerate(ordered):  # with no time left a project is still judged, on what was read before
        try:
            if merged.get(root):
                seen = {(r['url'],r['headRefOid']) for r in obligations.product_known_merges(root)}
                missing = [r for r in merged[root].values() if (r['url'],r['headRefOid']) not in seen]
                # Repeated ticks resume any remaining backlog from the independent retained windows.
                if missing:
                    obligations.note_product_merges(root,missing[:16],blocking=False)
            obligations.product_inventory_gap(root,latest.get(root),time.time())
            # Each project may start readings for its share of the time left, so a project with many never takes another's turn.
            reading = obligations.observe_due_products(root,limit,time.monotonic()+max(0,limit-time.monotonic())/(len(ordered)-n))
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            reading = dict(result='unknown',values={'missing':1},tried=1,errors=[f"{type(error).__name__}: {' '.join(str(error).split())[:160]}"])
        reading.update(red=reds[root]['red'],errors=(reds[root].get('errors') or [])+(reading.get('errors') or []))
        try:
            obligations.deploy_rows(root,reading,time.time())
        except (OSError, ValueError, KeyError, TypeError) as error:
            reading['errors'].append(f'rows: {type(error).__name__}')
        reading['values'] = dict(reading.get('values') or {},red=len(reading['red'] or ()),failed_reads=len(reading['errors']))
        if not named_here(root):  # what it found stands as rows in that project
            reading.update(incidents=[],errors=[],skipped=[],failed_at=None,result='pass' if reading.get('result')=='fail' else reading.get('result'))
        readings.append(reading)
    values = {key:sum(r.get('values',{}).get(key,0) for r in readings) for key in ('due','observed','missing','real_use_verified','waiting','not_observed','planned','watched','unread','red','failed_reads','skipped')}
    result = ('fail' if any(r.get('incidents') or r.get('result')=='fail' for r in readings) else
              'pass' if not refresh.get('unknown') and time.monotonic()<limit and all(r.get('result')=='pass' for r in readings) else 'unknown')
    # Failures first, then the newest PR: only the first six are named, and a new one must change the text to alert.
    whys = sorted({i['why'] for r in readings for i in r.get('incidents',[]) if i.get('why')},
                  key=lambda why: (not why.endswith('revert it'), not why.endswith('failed'), -int((re.match(r'#(\d+)',why) or [0,0])[1])))
    return dict(part='deploys',result=result,source='product-observation',**({'reason':'; '.join(whys[:6])} if whys else {}),errors=[e for r in readings for e in r.get('errors') or []][:6],
                skipped=[pr for r in readings for pr in r.get('skipped') or []][:12],
                read=sum(r.get('read') or 0 for r in readings),heartbeat='unknown' if refresh.get('unknown') or any(r.get('result')=='unknown' for r in readings) else 'pass',
                incidents=[incident for r in readings for incident in r.get('incidents',[])],values=dict(scopes=len(readings),**values),
                failed_at=min((r['failed_at'] for r in readings if r.get('failed_at')),default=None))


def health_pass(root, owner):
    """Start the two-hourly health pass when it is due. It only reads, leaves a quiet machine alone and runs by itself.
    Until 25 Dec 2026 only an Orchestrator's typed heartbeat started it, and none ran for seven hours."""
    import machine_health
    machine_health.start_due(str(root), owner, cleanup=False)
    return ()


def lost_messages(root, sid):
    """Messages between agents that did not get through go out again (bin/session-reaper.py relay_lost). One that stays undelivered is
    told in the same words at each look; the staged context hands it out once, and tries again when it could not be staged."""
    import obligations
    reaper = obligations._sibling('_session_reaper','session-reaper.py')
    for text in reaper.relay_lost(time.time()).get('late') or ():  # a producer each: a later alert must not replace one that nobody has read yet
        obligations.queue_context(root,sid,'lost-messages '+text,[text])
    return ()


def relay_on_mark(alive=lambda: True, popen=subprocess.Popen, run=subprocess.run, clock=time.monotonic):
    """A text that did not get through is marked on its sender's terminal, and `hc events` names each new mark of every machine at once: the
    hand-over runs then, and again while a text waits for its reader. The mark only wakes it; the text is read where it lies, and the
    five-minute reading finds what a broken line missed."""
    import worker_liveness as wl
    events, line, seen, due = None, b'', {}, None
    try:
        while alive():
            if events is None:
                events = popen(['hc','events','--json','--label',wl.LOST+'=1'],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
            if select.select([events.stdout],[],[],60 if due is None else min(60,max(0,due-clock())))[0]:
                chunk = os.read(events.stdout.fileno(),1<<16)
                if not chunk:  # Herdr restarted: a new line, whose first answer lists every mark
                    events.kill()
                    events.wait()
                    events, line = None, b''
                    time.sleep(5)
                    continue
                *whole, line = (line+chunk).split(b'\n')
                for told in map(json.loads,filter(None,whole)):
                    event = told.get('params') or {}
                    marks = [(t.get('address'),t.get('labels') or {}) for t in told.get('terminals') or ()]
                    if event.get('type')=='labels':
                        marks.append((event.get('terminal'),(event.get('data') or {}).get('labels') or {}))
                    for address, labels in marks:
                        if labels.get(wl.LOST)=='1' and seen.get(address)!=(mark:=labels.get(wl.LOST_AT)):
                            seen[address], due = mark, clock()
            if due is not None and clock()>=due:
                out = run([sys.executable,str(Path(__file__).with_name('session-reaper.py')),'relay-lost'],stdin=subprocess.DEVNULL,
                          capture_output=True,text=True,timeout=300).stdout
                again = 10 if '"skipped"' in out else json.loads(out or '{}').get('again_s')
                due = again and clock()+again
    finally:
        if events:
            events.kill()
            events.wait(5)


def keep_relaying(alive):
    while alive():
        try:
            relay_on_mark(alive)
        except (OSError,ValueError,AttributeError,subprocess.SubprocessError):
            time.sleep(30)  # the five-minute reading goes on meanwhile


def keep_asking(alive):
    import config_db_line
    config_db_line.keep_asking(alive)


def newer_code(since):
    """A file this program runs has changed after `since`, and is no longer being written."""
    here, changed = Path(__file__).parent, []
    for path in {getattr(m,'__file__',None) for m in list(sys.modules.values())}:
        if path and Path(path).parent==here:
            with contextlib.suppress(OSError):  # away for a moment while a landing writes it
                changed.append(Path(path).stat().st_mtime)
    return since < max(changed,default=0) < time.time()-10


def fleet_command(cmd, root, sid):
    import machine_allocator as alloc
    import prompt_hook
    binding = alloc.event_session(root, sid)
    if not binding:
        return 2
    root, directory = binding
    state = fleet_state(directory)
    def subscribed():
        # Read again each time: a restart in place ends the watch while this process lives on. It then has to go, so that a
        # new one can start (25 Dec 2026: every reading was empty for over three hours, and on 22 Dec for 91 minutes).
        try:
            now = fleet_state(directory)
            return (now.get('watch') == state['watch'] and not now.get('ended')
                    and (directory/'subscription').read_text() == str(root))
        except (OSError, ValueError, AttributeError):
            return False
    if not state or not subscribed() or not alloc.event_leader():
        return 1
    parent = observer_parent(root,sid)
    if not parent:
        return 1
    if cmd in ('fleet-sample','fleet-event-sample'):
        import outcome_verification
        def publish(reading):
            print(json.dumps(reading), flush=True)
        def sample_fleet():
            try:
                import ask_audit
                ask_audit.watch()  # the clock that runs while he types nothing: a message of his that is missing or late is told
            except Exception as why:  # noqa: BLE001 - the fleet reading goes on; each prompt runs the same watch
                print(f'typed watch: {type(why).__name__}: {why}', file=sys.stderr)
            alloc.observation_readings(root, publish=publish)
            return ()
        def restarts():
            # A session a restart left at its shell is taken up again here, whatever pauses the restarts.
            import session_rotate
            session_rotate.start_finish()
            return ()
        def replies():
            # The reader of live conversations has no end time: one that a restart or a changed program ended starts again.
            # On the other machines, where no such clock runs, each look is started from here.
            import reply_watch
            reply_watch.wake()
            reply_watch.start("reply-watch-far", "far")
            return ()
        def missed():
            # Messages to him that nobody answered, counted apart from the reader that should have brought them.
            import unanswered
            unanswered.start_due()
            return ()
        def machines():
            # One that dropped off comes back with its saved key: after a restart, at the end of a rest order, when the screen opens.
            import tab_resume
            tab_resume.start_look()
            return ()
        def orders():
            import decision_ledger
            decision_ledger.retry_sync(root)
            return ()
        collectors = [('fleet',sample_fleet)]
        if cmd=='fleet-sample':
            # First: with nothing lost it is one short read, and a slow fleet reading must not cost a message its turn.
            collectors.insert(0,('lost-messages',lambda:lost_messages(root,sid)))
            collectors.insert(1,('orders',orders))
            collectors.insert(2,('replies',replies))
            collectors.insert(3,('machines',machines))
            collectors.extend([('hooks',lambda:[hook_reading(time.time())]),('deploys',lambda:[deployed_reading()]),
                               ('config-outcomes',lambda:[outcome_verification.scan_acceptance()]),('health',lambda:health_pass(root,parent)),
                               ('restarts',restarts),('unanswered',missed)])
        for part, read in in_turn(directory,collectors) if cmd=='fleet-sample' else collectors:
            try:
                for reading in read():
                    print(json.dumps(reading),flush=True)
            except (OSError,ValueError,KeyError,TypeError,AttributeError,subprocess.SubprocessError) as exc:
                print(json.dumps(dict(part=part,result='unknown',reason=type(exc).__name__)),flush=True)
        return 0
    began, fd = time.time(), prompt_hook._locked(directory.parent/'observation-run.lock')
    if fd is None:
        return 0
    state.update(started=True,epoch=time.time(),lease_s=2*state['interval_s']+state['grace_s'])
    record_fleet(dict(state,t='observation-start',at=dt.datetime.now(dt.timezone.utc).isoformat()))
    atomic_file.write_text(directory/'observation.json',json.dumps(state),mode=0o600)
    pipe = directory/'observation-wake'
    try:
        try:
            os.mkfifo(pipe, mode=0o600)
        except FileExistsError:
            pass
        wake = os.open(pipe,os.O_RDWR|os.O_NONBLOCK)
        def alive():
            # Herdr kills this non-outliving child on parent exit. Check again in the bounded
            # sampler subprocess before every native read; an unavailable metadata read is
            # unknown for that tick, not a reason to leave a still-live owner blind forever.
            return subscribed() and not newer_code(began)
        events_read = float('-inf')
        def wait_or_event(delay):
            nonlocal events_read
            asked = directory/'queue-asked'   # a report freed a machine; a pass that runs is waited for, never doubled
            if asked.is_file():
                delay = min(delay,10)
                if request_queued_placement(root,sid,state,asked.stat().st_mtime_ns):
                    asked.unlink(missing_ok=True)
            events = directory/'observation-events'
            pending = [p for p in events.glob('*') if re.fullmatch(r'[0-9a-f]{64}',p.name)][:128]
            rest = events_read+EVENT_GAP-time.monotonic()
            if pending and rest<=0:
                fleet_tick(root,sid,state,None,event=[p.name for p in pending])
                events_read = time.monotonic()
                for marker in pending:
                    marker.unlink(missing_ok=True)
                return
            # An event inside the gap keeps its mark and is read when the gap is over.
            if select.select([wake],[],[],min(delay,rest) if pending else delay)[0]:
                os.read(wake,4096)
        over = threading.Event()
        relay, asks = (threading.Thread(target=loop,args=(lambda: subscribed() and not over.is_set(),),daemon=True) for loop in (keep_relaying,keep_asking))
        relay.start()
        asks.start()
        try:
            scheduled_slots(state['epoch'],state['interval_s'],alive,
                            lambda due: fleet_tick(root,sid,state,due), sleep=wait_or_event)
            again = subscribed()  # it only stopped for the code that landed meanwhile
            if again:
                over.set()
                relay.join(330)  # what it hands over now goes out first
                asks.join(30)
        finally:
            os.close(wake)
    finally:
        os.close(fd)
    if again:
        for child in PLACEMENTS:  # the code that starts in place knows none of them: each stayed as an ended process (31 Dec 2026)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(60)
        os.execv(sys.executable,[sys.executable,*sys.argv])
    return 0


def wake_prompt(sid):
    return (f'SESSION WAKE [{sid}]: reconcile all open obligations, workers, PRs and the land queue. '
            'Run python3 ~/.agents/bin/supervisor.py pass --event wake --cwd . to check overdue rows across known projects; '
            f'Run python3 ~/.agents/bin/machine_allocator.py event --enable --root . --session {sid} to reconcile open work in the background now; '
            'Run python3 ~/.agents/bin/machine_allocator.py rebalance --event wake before dispatching; '
            'reroute queued fixes by current fleet load, leave in-flight work unless measured migration admission passes. '
            'Read worker screens and unread reports; relaunch WEDGED owners; continue every agent-owned item. '
            'Remove this recurring wake with CronDelete when no uncovered agent-owned item remains; a verified future cron covers its own item. Finish unchanged wakes silently.')


def is_wake_prompt(prompt, sid):
    """The session marker identifies infrastructure independently of editable prompt wording."""
    return bool(sid and str(prompt or '').startswith(f'SESSION WAKE [{sid}]:'))


def wake_armed(root, sid, tasks=None):
    """This session's recurring SESSION WAKE cron is armed by an actual CronCreate receipt and still due."""
    tasks = load(Path(root)) if tasks is None else tasks
    return any(t.get('session') == sid and t.get('status') == 'pending' and is_wake_prompt(t.get('prompt'), sid)
               and t.get('armed_session') == sid and t.get('job_id') and t.get('cron') == WAKE_CRON
               and t.get('recurring') and state(t, now())[0] in ('pending', 'overdue') for t in tasks)


def linked_task(row, task):
    """Resolve a saved task field or the named task in a recorded scheduling note."""
    ids = {str(value) for value in (task.get('id'), task.get('job_id')) if value}
    if row.get('id') == 'task-' + str(task.get('id')) or row.get('task_id') in ids:
        return True
    return any(match[1] in ids for field in ('reason', 'next')
               for match in re.finditer(r'\bscheduled:\s*task\s+([\w-]+)\b', row.get(field) or '', re.I))


def task_covers(row, sid, task, at=None):
    """A future same-session job covers its item only while native CronList proves it exists."""
    if not linked_task(row, task):
        return False
    try:
        kind, due = state(task, at or now())
        executable = bool(kind == 'pending' and due and state(task, due)[0] not in ('closed', 'expired'))
    except (KeyError, TypeError, ValueError):
        return False
    return bool(task.get('status') == 'pending' and task.get('session') == sid
                and task.get('armed_session') == sid and task.get('listed_session') == sid
                and task.get('job_id') and executable
                and not (task.get('last_fired') and not task.get('result')))


def session_wake(root, sid, rows):
    """Require an actual same-session CronCreate receipt; never fabricate a job from a saved intention."""
    if not sid or os.environ.get('AGENT_DELEGATED_WORKER') == '1':
        return ''
    from obligations import waits_on_simon
    all_tasks = load(Path(root))
    tasks = [t for t in all_tasks if t.get('session') == sid and t.get('status') == 'pending'
             and is_wake_prompt(t.get('prompt'), sid)]
    active = [r for r in rows if sid in (r.get('session'), r.get('touched_session')) and not waits_on_simon(r)
              and r.get('status') not in ('simon', 'done', 'closed')
              and not (r.get('source') == 'scheduled' and r.get('item', '').startswith('SESSION WAKE ['))
              and not any(task_covers(r, sid, t) for t in all_tasks)]
    if active:
        if wake_armed(root, sid, tasks):
            return ''
        return 'SESSION WAKE MISSING: run CronCreate ' + json.dumps(dict(cron=WAKE_CRON, prompt=wake_prompt(sid), recurring=True))
    if tasks:
        return 'SESSION WAKE COMPLETE: remaining items are human-owned or have their own armed cron; run CronDelete for ' + ', '.join(str(t['job_id']) for t in tasks)
    return ''


def now() -> dt.datetime:
    fixed = os.environ.get("SCHEDULED_TASKS_NOW")
    return dt.datetime.fromisoformat(fixed) if fixed else dt.datetime.now()


# ------------------------------------------------------------------ cron (5 fields, local time)
RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)]


def field_values(text: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in text.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            step = int(s)
        if part in ("*", ""):
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
        else:
            a = b = int(part)
        out.update(v for v in range(a, b + 1, step) if lo <= v <= hi or (hi == 6 and v == 7))
    return {0 if (hi == 6 and v == 7) else v for v in out}


def parse_cron(expr: str) -> list[set[int]]:
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"cron needs 5 fields: {expr!r}")
    return [field_values(p, lo, hi) for p, (lo, hi) in zip(parts, RANGES)]


def matches(fields: list[set[int]], t: dt.datetime, expr: str) -> bool:
    minute, hour, dom, month, dow = fields
    if t.minute not in minute or t.hour not in hour or t.month not in month:
        return False
    dom_any, dow_any = expr.split()[2] == "*", expr.split()[4] == "*"
    in_dom, in_dow = t.day in dom, (t.weekday() + 1) % 7 in dow
    if dom_any or dow_any:
        return in_dom and in_dow
    return in_dom or in_dow  # cron's rule: both restricted means either matches


def fire_times(expr: str, start: dt.datetime, end: dt.datetime):
    """Every scheduled minute in (start, end], oldest first."""
    fields = parse_cron(expr)
    t = start.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    while t <= end:
        if matches(fields, t, expr):
            yield t
            t += dt.timedelta(minutes=1)
            continue
        if t.hour not in fields[1] or t.month not in fields[3]:
            t = (t + dt.timedelta(hours=1)).replace(minute=0)
        else:
            t += dt.timedelta(minutes=1)


def next_fire(expr: str, after: dt.datetime) -> dt.datetime | None:
    return next(fire_times(expr, after, after + dt.timedelta(days=SCAN_DAYS)), None)


def last_fire(expr: str, after: dt.datetime, upto: dt.datetime) -> dt.datetime | None:
    last = None
    for t in fire_times(expr, after, upto):
        last = t
    return last


# ------------------------------------------------------------------ store
def _root_metadata(base):
    result=subprocess.run(['git','-C',str(base),'rev-parse','--path-format=absolute',
                           '--show-toplevel','--git-common-dir'],capture_output=True,text=True,timeout=5)
    if result.returncode:
        return None
    parts=result.stdout.strip().splitlines()
    if len(parts)!=2 or not all(parts):
        raise ValueError('Git project metadata is incomplete')
    return Path(parts[0]),Path(parts[1]).resolve()


def root_of(cwd: str | None, *, explicit=False) -> Path:
    project=os.environ.get('CLAUDE_PROJECT_DIR')
    base=cwd if explicit and cwd else project or cwd or os.getcwd()
    try:
        selected=_root_metadata(base)
        if selected and explicit and cwd and project:
            context=selected if os.path.abspath(str(cwd))==os.path.abspath(project) else _root_metadata(project)
            if context and selected[1]==context[1]:
                return context[0]
    except (OSError,subprocess.SubprocessError,ValueError) as exc:
        if explicit and cwd:
            raise ValueError('Cannot verify the explicit project journal') from exc
        return Path(base)
    return selected[0] if selected else Path(base)


def load(root: Path) -> list[dict]:
    try:
        return json.loads((root / STORE).read_text()).get("tasks", [])
    except Exception:
        return []


def save(root: Path, tasks: list[dict]) -> None:
    path = root / STORE
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps({"tasks": tasks}, indent=1) + "\n")


def aware(t: dt.datetime | None) -> str | None:
    """A one-shot's due time with its UTC offset, so a timezone or daylight-saving change keeps the instant."""
    return t.astimezone().isoformat(timespec="seconds") if t else None


def local_tz() -> str:
    return os.environ.get("TZ") or dt.datetime.now().astimezone().tzname() or ""


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def stamp(t: dt.datetime) -> str:
    return t.isoformat(timespec="seconds")


def state(task: dict, at: dt.datetime) -> tuple[str, dt.datetime | None]:
    """('overdue', missed time) | ('pending', next time) | ('expired', None) | ('closed', None)."""
    if task.get("status") != "pending":
        return "closed", None
    created = dt.datetime.fromisoformat(task["created"])
    since = dt.datetime.fromisoformat(task["last_fired"]) if task.get("last_fired") else created
    try:
        if task.get("recurring"):
            if at - created > dt.timedelta(days=RECURRING_EXPIRY_DAYS):
                return "expired", None
            missed = last_fire(task["cron"], max(since, at - dt.timedelta(days=CATCH_UP_DAYS)), at)
            if missed:
                return "overdue", missed
            return "pending", next_fire(task["cron"], at)
        due = (dt.datetime.fromisoformat(task["due"]).astimezone().replace(tzinfo=None) if task.get("due")
               else next_fire(task["cron"], created))
        if due is None:
            return "expired", None
        if due <= at:
            return ("overdue", due) if at - due <= dt.timedelta(days=CATCH_UP_DAYS) else ("expired", None)
        return "pending", due
    except Exception:
        return "closed", None


def job_id(response) -> str | None:
    text = response if isinstance(response, str) else json.dumps(response or {})
    m = re.search(r"\btask ([0-9a-f]{6,})\b", text) or re.search(r'"(?:id|jobId|job_id)"\s*:\s*"([^"]+)"', text)
    return m.group(1) if m else None


# ------------------------------------------------------------------ hook events
def on_create(root: Path, payload: dict) -> None:
    inp = payload.get("tool_input") or {}
    cron, prompt = inp.get("cron"), inp.get("prompt")
    if not cron or not prompt:
        return
    parse_cron(cron)
    tasks = load(root)
    jid = job_id(payload.get("tool_response"))
    sid = payload.get("session_id")
    for t in tasks:  # re-arming the same promise updates its record
        if t.get("session") == sid and t.get("status") == "pending" and norm(t["prompt"]) == norm(prompt) and t["cron"] == cron:
            t.update(job_id=jid, armed_session=sid, listed_session=None)
            if t.get("recurring"):  # CronCreate's recurring expiry restarts when it is created again
                t["created"] = stamp(now())
            save(root, tasks)
            return
    tasks.append({"id": jid or f"t{len(tasks) + 1}", "job_id": jid, "cron": cron, "prompt": prompt,
                  "recurring": inp.get("recurring", True) is not False, "created": stamp(now()),
                  "session": sid, "armed_session": sid, "status": "pending", "last_fired": None,
                  "due": None if inp.get("recurring", True) is not False else aware(next_fire(cron, now())),
                  "tz": local_tz()})
    save(root, tasks)


def on_delete(root: Path, payload: dict) -> None:
    jid = (payload.get("tool_input") or {}).get("id")
    tasks = load(root)
    for t in tasks:
        if t.get('session') == payload.get('session_id') and jid and t.get("job_id") == jid and t.get("status") == "pending":
            t["status"] = "cancelled"
    save(root, tasks)


def on_list(root: Path, payload: dict) -> None:
    """Mirror the live CronList inventory; a saved promise alone is not an armed scheduler."""
    response = payload.get("tool_response")
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except ValueError:
            return
    jobs = response if isinstance(response, list) else (response or {}).get("jobs", (response or {}).get("tasks"))
    if not isinstance(jobs, list):
        return
    ids = {str(t.get("id") or t.get("job_id") or t.get("jobId")) for t in jobs if isinstance(t, dict)}
    tasks = load(root)
    for t in tasks:
        if t.get('session') != payload.get('session_id'):
            continue
        t["listed_session"] = payload.get("session_id") if str(t.get("job_id")) in ids else None
        t['armed_session'] = payload.get('session_id') if str(t.get('job_id')) in ids else None
        t["listed_at"] = stamp(now())
    save(root, tasks)


def on_result(root: Path, sid: str, said: str, turn_start: float | None = None) -> None:
    """A firing is not completion until a turn of the session that fired it posts its result. The result may land
    in any later turn (a background job finishing after the firing turn ends); CronList clears armed_session once a
    one-shot leaves the listing, so the durable fired_session and creator session also count."""
    if not said.strip():
        return
    tasks, changed = load(root), False
    for t in tasks:
        if sid not in (t.get("fired_session"), t.get("armed_session"), t.get("session")) or not t.get("last_fired"):
            continue
        fired = dt.datetime.fromisoformat(t["last_fired"]).timestamp()
        if fired > now().timestamp() or t.get("result_at"):
            continue
        result = re.search(r"^\s*(?:[-*]\s*)?Task\s+" + re.escape(str(t["id"])) +
                           r"\s+result:\s*((?:PASS|FAIL|DONE|OBSERVED)\b[^\n]*?)\s*\|\s*evidence:\s*(\S.+)$", said, re.I | re.M)
        if not result or re.search(r"\b(?:running|in progress|queued|starting|pending|waiting|not (?:done|finished|complete))\b", result[1], re.I):
            continue
        t.update(result=result.group(0).strip()[:1000], result_at=stamp(now()))
        changed = True
    if changed:
        save(root, tasks)


def on_prompt(root: Path, payload: dict) -> str:
    return capture_prompt(root, payload) + report(root, load(root), now(), payload.get("session_id"), restarted=False)


def is_scheduled(root: Path, payload: dict) -> bool:
    """Is this prompt the text of a scheduled task of this session? Nobody typed it, however it reads."""
    prompt = norm(payload.get("prompt") or "")
    return bool(prompt) and any(t.get("session") == payload.get("session_id") and norm(str(t.get("prompt") or "")) == prompt for t in load(root))


def capture_prompt(root: Path, payload: dict) -> str:
    """Persist this exact firing before advisory passes can coalesce inputs."""
    tasks = load(root)
    if not tasks:
        return ""
    prompt, at, changed = norm(payload.get("prompt") or ""), now(), False
    fired = []
    for t in tasks:
        if t.get('session') == payload.get('session_id') and t.get("status") == "pending" and prompt and norm(t["prompt"]) == prompt:
            t["last_fired"] = stamp(at)
            t["armed_session"] = t["fired_session"] = payload.get("session_id")
            t.pop("result", None)
            t.pop("result_at", None)
            if not t.get("recurring"):
                t["status"] = "done"
            changed = True
            if not t['prompt'].startswith('SESSION WAKE ['):
                fired.append(str(t["id"]))
    if changed:
        save(root, tasks)
    result_notice = ("Scheduled task fired: " + ", ".join(fired) +
                     ". After its check returns, post `Task <id> result: PASS|FAIL|DONE|OBSERVED <finding> | evidence: <source>`. "
                     "A starting or waiting note is not a result.\n") if fired else ""
    return result_notice


def on_start(root: Path, payload: dict) -> str:
    tasks = load(root)
    if not tasks:
        return ""
    if payload.get("source") in ("startup", "resume", None):
        for t in tasks:
            if t.get('session') == payload.get('session_id') and t.get("status") == "pending":
                t["armed_session"] = None
        save(root, tasks)
    return report(root, tasks, now(), payload.get("session_id"), restarted=True)


def report(root: Path, tasks: list[dict], at: dt.datetime, sid, restarted: bool) -> str:
    overdue, unarmed, expired = [], [], False
    for t in tasks:
        if t.get('session') != sid:
            continue
        kind, when = state(t, at)
        if kind == "overdue":
            overdue.append((t, when))
        elif kind == "pending" and t.get("armed_session") != sid:
            unarmed.append((t, when))
        elif kind == "expired":
            t["status"] = "expired"
            expired = True
    if expired:
        save(root, tasks)
    if not overdue and not unarmed:
        foreign = [t for t in tasks if t.get('session') != sid and t.get('status') == 'pending']
        return (f"SCHEDULED TASK OWNERSHIP: {len(foreign)} pending task(s) belong to other sessions; "
                "leave them with their creating session. Do not run or re-arm them here.") if foreign else ''
    cli = f"python3 ~/.agents/bin/scheduled_tasks.py"
    lines = ["SCHEDULED TASKS (durable copy of CronCreate jobs, "
             f"{root / STORE}; session crons die with the session):"]
    for t, when in overdue:
        lines.append(f"- OVERDUE {t['id']}: was due {stamp(when)}, never ran. Run its prompt NOW, before the new ask "
                     f"(one catch-up run), tell Simon it ran late and why, then `{cli} done {t['id']} --root {root}`."
                     f" Prompt: {t['prompt']}")
    for t, when in unarmed:
        lines.append(f"- PENDING {t['id']}: next {stamp(when)} ({t['cron']}, {'recurring' if t.get('recurring') else 'one-shot'})"
                     f" is not armed in this session. Run CronList; if it is missing, CronCreate it again with the same"
                     f" cron and prompt (the hook re-links it). Prompt: {t['prompt']}")
    if restarted and unarmed:
        lines.append("A restarted session runs nothing until it takes a turn: re-arm now so the promised time holds.")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd = argv[0]
    if cmd == 'fleet-notify' and len(argv) == 4:
        import machine_allocator as alloc
        _, root, sid, key = argv
        binding = alloc.event_session(root,sid)
        if binding and alloc.event_leader() and not alloc.event_worker({}):
            root, directory = binding
            if (directory/'subscription').read_text() == str(root):
                notify_fleet(root,sid,directory,key)
        return 0
    if cmd in ('fleet-watch','fleet-sample','fleet-event-sample') and len(argv) == 3:
        return fleet_command(cmd,argv[1],argv[2])
    if cmd in ("hook", "prompt-context"):
        if os.environ.get("AGENT_DELEGATED_WORKER") == "1":
            return 0
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            root = root_of(payload.get("cwd"))
            event, tool = payload.get("hook_event_name"), payload.get("tool_name")
            out = ""
            if cmd == 'prompt-context':
                out = report(root, load(root), now(), payload.get('session_id'), restarted=False)
            elif event == "PostToolUse" and tool == "CronCreate":
                on_create(root, payload)
            elif event == "PostToolUse" and tool == "CronDelete":
                on_delete(root, payload)
            elif event == "PostToolUse" and tool == "CronList":
                on_list(root, payload)
            elif event == "UserPromptSubmit":
                out = on_prompt(root, payload)
            elif event == "SessionStart":
                out = on_start(root, payload)
            if out:
                print(out)
        except Exception:
            pass
        return 0
    root = root_of(argv[argv.index("--root") + 1] if "--root" in argv else None, explicit="--root" in argv)
    tasks = load(root)
    if cmd in ("done", "cancel") and len(argv) > 1:
        hit = [t for t in tasks if argv[1] in (t.get("id"), t.get("job_id"))]
        for t in hit:
            if cmd == "cancel":
                t["status"] = "cancelled"
                continue
            t["last_fired"] = stamp(now())
            if not t.get("recurring"):  # a recurring task stays pending for its next run
                t["status"] = "done"
        save(root, tasks)
        print(f"{cmd}: {len(hit)}")
        return 0 if hit else 1
    if cmd in ("list", "due"):
        at = now()
        for t in tasks:
            kind, when = state(t, at)
            if cmd == "due" and kind != "overdue":
                continue
            print(f"{t['id']}\t{t.get('status')}\t{kind}\t{stamp(when) if when else '-'}\t{t['cron']}\t{t['prompt'][:80]}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
