#!/usr/bin/env python3
"""
A durable copy of every Claude Code scheduled task, so a timed resume promised to Simon survives a
session restart and a missed one is caught up once instead of vanishing.

WHY: CronCreate tasks are session-scoped. Claude Code's docs: "Closing the terminal or letting the
session exit stops them firing", a restored task "doesn't fire for the runs it missed", and a one-shot
whose time passed is not restored (code.claude.com/docs/en/scheduled-tasks). The `durable` flag is a
no-op in this build. On 27 Nov 2026 "pause and resume at 7am" was a CronCreate one-shot; the Conductor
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

import datetime as dt
import json
import os
import re
import select
import subprocess
import sys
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


def arm_fleet(root, sid, directory):
    """Arm one parent-bound Herdr program per subscribed orchestrator. Never detach an OS service."""
    import machine_allocator as alloc
    import prompt_hook
    parent = os.environ.get('HC_TERMINAL_ID', '')
    if (not re.fullmatch(r't[0-9a-z]+', parent) or alloc.event_worker({})
            or any(k.startswith('AGENT_ALLOCATOR_') and k.endswith('FIXTURE') for k in os.environ)):
        return
    fd = prompt_hook._locked(directory/'observation-launch.lock')
    if fd is None:
        return
    try:
        run_fd = prompt_hook._locked(directory/'observation-run.lock')
        if run_fd is None:
            return
        os.close(run_fd)
        owner = native_parent(parent)
        if not owner:
            return
        state = fleet_state(directory)
        clock = time.time()
        if state.get('birth') != owner['created_ms'] or state.get('ended'):
            if state and not state.get('ended'):
                stop_fleet(directory)
            parts = ['fleet', 'queue', 'workers', 'hooks', 'deploys', 'config-outcomes']
            parts.extend('balancer/'+m['name'] for m in alloc.read_registry()['machines'])
            state = dict(watch=uuid.uuid4().hex, parent=parent, birth=owner['created_ms'], epoch=int(clock),
                         parts=parts, interval_s=FLEET_PERIOD, grace_s=FLEET_GRACE)
            record_fleet(dict(state, t='observation-start', at=dt.datetime.now(dt.timezone.utc).isoformat()))
        if clock-state.get('last_launch',0) < 15:
            return
        state['last_launch'] = clock
        atomic_file.write_text(directory/'observation.json', json.dumps(state), mode=0o600)
        # Native parent ownership couples lifetime; its completion note exposes an unexpected exit
        # to the existing event handler without adding a second monitor or blocking dispatch.
        cmd = ['hc','run','--bg','--parent',parent,'--rm','--name','obs-'+state['watch'][:16],
               sys.executable, str(Path(__file__).resolve()), 'fleet-watch', str(root), sid]
        result = subprocess.run(cmd, capture_output=True, timeout=5)
        if result.returncode:
            atomic_file.write_text(directory/'observation-launch-error', str(result.returncode), mode=0o600)
    finally:
        os.close(fd)


def stop_fleet(directory):
    state = fleet_state(directory)
    if state and not state.get('ended'):
        state['ended'] = time.time()
        record_fleet(dict(t='observation-stop', watch=state.get('report_watch',state['watch']), epoch=state['ended'],
                          at=dt.datetime.now(dt.timezone.utc).isoformat()))
        atomic_file.write_text(directory/'observation.json',json.dumps(state),mode=0o600)


def notify_fleet(root, sid, directory, key):
    if not re.fullmatch(r'[0-9a-f]{64}',key) or not os.environ.get('HC_TERMINAL_ID'):
        return
    arm_fleet(root,sid,directory)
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


def fleet_tick(root, sid, state, due, event=None):
    import machine_allocator as alloc
    import prompt_hook
    import obligations
    directory = alloc.event_session(root, sid)[1]
    cmd = [sys.executable, str(Path(__file__).resolve()), 'fleet-event-sample' if event else 'fleet-sample', str(root), sid]
    readings, raw = {}, b''
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        raw, _ = proc.communicate(timeout=50)
    except subprocess.TimeoutExpired as exc:
        raw = exc.output or b''
        prompt_hook._kill(proc)
    except OSError:
        pass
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
                              epoch=boundary,interval_s=state['interval_s'],grace_s=state['grace_s'],at=stamp))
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
        reading = readings.get(part, dict(part=part,result='unknown',source=None,reason='native reading unavailable'))
        record_fleet(dict(reading,t='observation-event' if event else 'observation-sample',
                          event=event,watch=state.get('report_watch',state['watch']),due_at=due,
                          epoch=observed,at=dt.datetime.now(dt.timezone.utc).isoformat()))
        before = previous.get(part, {})
        incidents, note = fleet_incident(reading, before, observed)
        previous[part] = incidents
        if note:
            record_fleet(dict(note,t='observation-alert',part=part,watch=state['watch'],epoch=observed,
                              at=dt.datetime.now(dt.timezone.utc).isoformat()))
            notices.append(note['message'])
    atomic_file.write_text(alarm_path,json.dumps(previous),mode=0o600)
    if notices:
        obligations.queue_context(root, sid, 'fleet-observation', notices)
    if not event and any((r.get('values') or {}).get('eligible_here',0)>0 for r in readings.values()):
        request_queued_placement(root,sid,state,due)


def observer_parent(root,sid):
    """Return a launch parent only when the native child belongs to this exact active subscription."""
    import machine_allocator as alloc
    import worker_liveness
    binding = alloc.event_session(root,sid)
    if not binding:
        return None
    root, directory = binding
    state = fleet_state(directory)
    try:
        if not state or state.get('ended') or (directory/'subscription').read_text()!=str(root):
            return None
    except OSError:
        return None
    address = os.environ.get('HC_TERMINAL_ID','')
    child = worker_liveness.hc_json(['get',address]) if address else {}
    if (child.get('parent')==state['parent'] and child.get('name')=='obs-'+state['watch'][:16]
            and child.get('die_with_parent') is True and native_parent(state['parent'],state['birth'])):
        return state['parent']
    return None


def request_queued_placement(root,sid,state,due):
    import hashlib
    import machine_allocator as alloc
    if not observer_parent(root,sid) or not alloc.event_leader():
        return
    root,directory = alloc.event_session(root,sid)
    key = hashlib.sha256(f"{state['watch']}/{due}".encode()).hexdigest()
    if not alloc.pending_event(directory,root):
        done = directory/'completed'
        if done.exists() and done.read_text()==key:
            return
        atomic_file.write_text(directory/'pending',key,mode=0o600)
    # The existing claim path rechecks quota, native ownership, project, machine fit and current
    # capacity. Telemetry authorizes neither a particular launch nor moving running work.
    alloc.start_event_drainer(root,sid,directory,clock_event=True)


def fleet_incident(row, previous, now):
    values = row.get('values', {})
    state = dict(last=now)
    reason, failure = None, None
    if (values.get('load_per_vcpu') or 0) > 1.5:
        reason = 'load exceeds 1.5 per vCPU'
    elif row.get('result') == 'unknown':
        return state, None
    elif (values.get('eligible') or 0) > 0 and values.get('available'):
        since = previous.get('idle_since',now) if now-previous.get('last',0) <= FLEET_PERIOD+FLEET_GRACE else now
        state['idle_since'] = since
        if now-since > 900:
            reason, failure = 'spare capacity beside eligible work for over 15 minutes', since+900
    elif row.get('result') == 'fail':
        reason, failure = row.get('reason') or 'criterion failed', row.get('failed_at')
    if not reason:
        return state, None
    state['reason'] = reason
    if previous.get('reason') == reason:
        return state, None
    return state, dict(incident=uuid.uuid4().hex, failed_at=failure,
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
    with (folder/('events-'+month+'.jsonl')).open('rb') as stream:
        size = stream.seek(0,2)
        stream.seek(max(0,size-65536))
        if size>65536:
            stream.readline()
        recent = [json.loads(line) for line in stream if line.endswith(b'\n')]
    failures = [outcome_verification.event_time(e) for e in recent if e.get('kind')=='hook_error' and e.get('source_ref')]
    active = [t for t in failures if t is not None and now-FLEET_PERIOD<=t<=now]
    covered = (size<=65536 or any((outcome_verification.event_time(e) or now)>0 and
                                  (outcome_verification.event_time(e) or now)<=now-FLEET_PERIOD for e in recent))
    result = 'fail' if active else 'pass' if fresh and covered and 0<=now-latest<=FLEET_PERIOD else 'unknown'
    return dict(part='hooks',source='config-events',result=result,failed_at=min(active,default=None),
                values=dict(recent_native_errors=len(active),last_clean_at=latest or None))


def deployed_reading():
    import obligations
    import outcome_verification
    limit = time.monotonic()+4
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
    for root in sorted(roots):
        if time.monotonic() >= limit:
            return dict(part='deploys',result='unknown',source='product-observation',reason='read budget exhausted')
        try:
            if merged.get(root):
                seen = {(r['url'],r['headRefOid']) for r in obligations.product_known_merges(root)}
                missing = [r for r in merged[root].values() if (r['url'],r['headRefOid']) not in seen]
                # Repeated ticks resume any remaining backlog from the independent retained windows.
                if missing:
                    obligations.note_product_merges(root,missing[:16],blocking=False)
            obligations.product_inventory_gap(root,latest.get(root),time.time())
            readings.append(obligations.observe_due_products(root,limit))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            readings.append(dict(result='unknown',values={'missing':1}))
    values = {key:sum(r.get('values',{}).get(key,0) for r in readings) for key in ('due','observed','missing','real_use_verified')}
    result = ('fail' if any(r.get('result')=='fail' for r in readings) else
              'pass' if values['observed'] and time.monotonic()<limit and all(r.get('result')=='pass' for r in readings) else 'unknown')
    return dict(part='deploys',result=result,source='product-observation',values=dict(scopes=len(readings),**values),
                failed_at=min((r['failed_at'] for r in readings if r.get('failed_at')),default=None))


def fleet_command(cmd, root, sid):
    import machine_allocator as alloc
    import prompt_hook
    binding = alloc.event_session(root, sid)
    if not binding:
        return 2
    root, directory = binding
    state = fleet_state(directory)
    def subscribed():
        try:
            return not state.get('ended') and (directory/'subscription').read_text() == str(root)
        except OSError:
            return False
    if not state or not subscribed() or not alloc.event_leader():
        return 1
    if not observer_parent(root,sid):
        return 1
    if cmd in ('fleet-sample','fleet-event-sample'):
        import outcome_verification
        collectors = [('fleet',lambda:alloc.observation_readings(root))]
        if cmd=='fleet-sample':
            collectors.extend([('hooks',lambda:[hook_reading(time.time())]),('deploys',lambda:[deployed_reading()]),
                               ('config-outcomes',lambda:[outcome_verification.scan_acceptance()])])
        for part, read in collectors:
            try:
                for reading in read():
                    print(json.dumps(reading),flush=True)
            except (OSError,ValueError,KeyError,TypeError,AttributeError,subprocess.SubprocessError) as exc:
                print(json.dumps(dict(part=part,result='unknown',reason=type(exc).__name__)),flush=True)
        return 0
    fd = prompt_hook._locked(directory/'observation-run.lock')
    if fd is None:
        return 0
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
            return subscribed()
        def wait_or_event(delay):
            events = directory/'observation-events'
            pending = [p for p in events.glob('*') if re.fullmatch(r'[0-9a-f]{64}',p.name)][:128]
            if pending:
                fleet_tick(root,sid,state,None,event=[p.name for p in pending])
                for marker in pending:
                    marker.unlink(missing_ok=True)
                return
            if select.select([wake],[],[],delay)[0]:
                os.read(wake,4096)
        try:
            scheduled_slots(state['epoch'],state['interval_s'],alive,
                            lambda due: fleet_tick(root,sid,state,due), sleep=wait_or_event)
        finally:
            os.close(wake)
    finally:
        os.close(fd)
    return 0


def wake_prompt(sid):
    return (f'SESSION WAKE [{sid}]: reconcile all open obligations, workers, PRs and the land queue. '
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
def root_of(cwd: str | None) -> Path:
    base = os.environ.get("CLAUDE_PROJECT_DIR") or cwd or os.getcwd()
    try:
        top = subprocess.run(["git", "-C", base, "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except Exception:
        top = ""
    return Path(top or base)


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
    root = root_of(argv[argv.index("--root") + 1] if "--root" in argv else None)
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
