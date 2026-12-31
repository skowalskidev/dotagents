#!/usr/bin/env python3
"""Pins bin/scheduled_tasks.py: a CronCreate promise survives a session restart, a missed one is caught
up exactly once, a re-armed or cancelled one goes quiet, and nothing breaks the session.

The first case replays the 27 Nov 2026 incident: "pause and resume at 7am" scheduled at 00:13 local as a
CronCreate one-shot (0 7 28 11 *), the session restarted overnight, and the next prompt came at 09:05.
Without this engine the restarted session's SessionStart and first prompt say nothing about it."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import herdr_fake  # noqa: E402
herdr_fake.quiet()  # its prompt events start no background reader

ENGINE = Path(__file__).resolve().parent / "scheduled_tasks.py"
FAILURES: list[str] = []
PROMPT = "Resume the paused session work at 7am: finish the open PR, re-run the readout."


def check(ok: bool, msg: str) -> None:
    if not ok:
        FAILURES.append(msg)
        print("FAIL:", msg)


def hook(root: Path, payload: dict, at: str, env: dict | None = None) -> str:
    e = {**os.environ, "SCHEDULED_TASKS_NOW": at, "CLAUDE_PROJECT_DIR": str(root), **(env or {})}
    e.pop("AGENT_DELEGATED_WORKER", None) if not (env or {}).get("AGENT_DELEGATED_WORKER") else None
    r = subprocess.run([sys.executable, str(ENGINE), "hook"], input=json.dumps({"cwd": str(root), **payload}),
                       capture_output=True, text=True, env=e, timeout=30)
    check(r.returncode == 0, f"hook exits 0 (got {r.returncode}: {r.stderr[-300:]})")
    return r.stdout


def create(root, cron, prompt=PROMPT, recurring=False, sid="s1", at="2026-11-28T00:13:00", jid="a34ceffb"):
    return hook(root, {"hook_event_name": "PostToolUse", "tool_name": "CronCreate", "session_id": sid,
                       "tool_input": {"cron": cron, "prompt": prompt, "recurring": recurring},
                       "tool_response": f"Scheduled one-shot task {jid} ({cron}). Session-only."}, at)


def start(root, at, sid="s1", source="startup"):
    return hook(root, {"hook_event_name": "SessionStart", "session_id": sid, "source": source}, at)


def prompt(root, text, at, sid="s1"):
    return hook(root, {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": text}, at)


def tasks(root):
    return json.loads((root / ".context" / "scheduled-tasks.json").read_text())["tasks"]


def fresh() -> Path:
    return Path(tempfile.mkdtemp(prefix="sched-"))


# 1. The incident: restart overnight, next prompt at 09:05 -> overdue surfaced at SessionStart and on the prompt.
r = fresh()
create(r, "0 7 28 11 *")
check(len(tasks(r)) == 1 and tasks(r)[0]["job_id"] == "a34ceffb", "CronCreate is recorded durably with its job id")
out = start(r, "2026-11-28T09:05:00")
check("OVERDUE a34ceffb" in out and "2026-11-28T07:00:00" in out and PROMPT in out,
      f"a restarted session is told the 7am resume is overdue, with its prompt: {out!r}")
out = prompt(r, "do you didn't do the 7am tasks? just answer", "2026-11-28T09:05:10")
check("OVERDUE a34ceffb" in out, "the next prompt repeats the overdue task until it is done")
subprocess.run([sys.executable, str(ENGINE), "done", "a34ceffb", "--root", str(r)], capture_output=True,
               env={**os.environ, "SCHEDULED_TASKS_NOW": "2026-11-28T09:06:00"})
check(prompt(r, "next ask", "2026-11-28T09:07:00") == "", "once marked done, prompts are quiet")

# 2. Restart BEFORE the time: the pending task is flagged for re-arming; re-creating it re-links, no duplicate.
r = fresh()
create(r, "0 7 28 11 *")
out = start(r, "2026-11-28T02:00:00")
check("PENDING a34ceffb" in out and "CronList" in out and "OVERDUE" not in out,
      f"a restart before the time asks to re-arm, not to run: {out!r}")
check("PENDING" in prompt(r, "hi", "2026-11-28T02:01:00"), "an unarmed pending task is repeated on the next prompt")
create(r, "0 7 28 11 *", sid="s1", at="2026-11-28T02:02:00", jid="bbbb1111")
check(len(tasks(r)) == 1 and tasks(r)[0]["job_id"] == "bbbb1111", "re-arming updates the same record, no duplicate")
check(prompt(r, "hi", "2026-11-28T02:03:00") == "", "a re-armed task is quiet in the same session")

# 3. The cron fires in a live session: its own prompt arriving marks a one-shot done.
r = fresh()
create(r, "0 7 28 11 *", sid="s1")
check("Task <id> result:" in prompt(r, PROMPT, "2026-11-28T07:00:30", sid="s1"), "the firing prompt requests the result evidence without reporting overdue")
check(tasks(r)[0]["status"] == "done", "a one-shot whose prompt fired is done")
check(start(r, "2026-11-28T09:00:00") == "", "a done task never resurfaces after a restart")

# 4. CronDelete cancels it.
r = fresh()
create(r, "0 7 28 11 *")
hook(r, {"hook_event_name": "PostToolUse", "tool_name": "CronDelete", "session_id": "s1", "tool_input": {"id": "a34ceffb"}}, "2026-11-28T01:00:00")
check(tasks(r)[0]["status"] == "cancelled" and start(r, "2026-11-28T09:00:00") == "", "a deleted task is cancelled and quiet")

# 5. Recurring: missed runs give exactly one catch-up, then pending for the next run.
r = fresh()
create(r, "17 * * * *", prompt="hourly check", recurring=True, at="2026-11-28T00:05:00", jid="cccc2222")
out = start(r, "2026-11-28T05:30:00")
check(out.count("OVERDUE cccc2222") == 1 and "2026-11-28T05:17:00" in out,
      f"one catch-up for the most recent missed run: {out!r}")
prompt(r, "hourly check", "2026-11-28T05:31:00", sid="s1")
out = prompt(r, "other", "2026-11-28T05:40:00", sid="s1")
check("OVERDUE" not in out and tasks(r)[0]["status"] == "pending", f"after firing, a recurring task is pending again: {out!r}")

# 6. Out of the window: a one-shot missed by more than 7 days expires instead of nagging.
r = fresh()
create(r, "0 7 28 11 *")
check(start(r, "2026-12-09T09:00:00") == "" and tasks(r)[0]["status"] == "expired", "a stale one-shot expires quietly")

# 7. Fail open and stay out of delegated workers.
r = fresh()
res = subprocess.run([sys.executable, str(ENGINE), "hook"], input="not json", capture_output=True, text=True,
                     env={**os.environ, "CLAUDE_PROJECT_DIR": str(r)})
check(res.returncode == 0 and res.stdout == "", "malformed input exits 0 and prints nothing")
create(r, "0 7 28 11 *")
out = hook(r, {"hook_event_name": "SessionStart", "session_id": "w", "source": "startup"}, "2026-11-28T09:00:00",
           env={"AGENT_DELEGATED_WORKER": "1"})
check(out == "", "a delegated worker gets no scheduled-task context")
check(start(r, "2026-11-28T09:00:00", source="compact").count("OVERDUE") == 1,
      "a compaction keeps arming but still reports an overdue task")

# 8. Cron parsing: weekday and list forms.
sys.path.insert(0, str(ENGINE.parent))
import importlib.util
spec = importlib.util.spec_from_file_location("st", ENGINE)
st = importlib.util.module_from_spec(spec)
spec.loader.exec_module(st)
import datetime as dt
check(st.next_fire("0 9 * * 1-5", dt.datetime(2026, 11, 28, 10)) == dt.datetime(2026, 11, 30, 9),
      "weekdays 9am after a Saturday is Monday 9am")
check(st.next_fire("15,45 */2 * * *", dt.datetime(2026, 11, 28, 1, 50)) == dt.datetime(2026, 11, 28, 2, 15),
      "lists and steps parse")

# 9. Judges' holes: `done` on a recurring task keeps it alive; a one-shot keeps its instant across a timezone change.
r = fresh()
create(r, "17 * * * *", prompt="hourly check", recurring=True, at="2026-11-28T00:05:00", jid="dddd3333")
subprocess.run([sys.executable, str(ENGINE), "done", "dddd3333", "--root", str(r)], capture_output=True,
               env={**os.environ, "SCHEDULED_TASKS_NOW": "2026-11-28T05:30:00"})
check(tasks(r)[0]["status"] == "pending" and tasks(r)[0]["last_fired"], "done on a recurring task stamps it and keeps it pending")
r = fresh()
hook(r, {"hook_event_name": "PostToolUse", "tool_name": "CronCreate", "session_id": "s1",
         "tool_input": {"cron": "0 7 28 11 *", "prompt": PROMPT, "recurring": False},
         "tool_response": "Scheduled one-shot task eeee4444"}, "2026-11-28T00:13:00", env={"TZ": "Asia/Singapore"})
out = hook(r, {"hook_event_name": "SessionStart", "session_id": "s1", "source": "startup"}, "2026-11-28T01:30:00",
           env={"TZ": "Europe/London"})
check("OVERDUE eeee4444" in out, f"07:00 Singapore is overdue at 01:30 London (09:30 Singapore): {out!r}")

import importlib.util
wake_spec = importlib.util.spec_from_file_location('scheduled_wake_test', ENGINE)
wake_engine = importlib.util.module_from_spec(wake_spec)
wake_spec.loader.exec_module(wake_engine)
wake_engine.keep_relaying = wake_engine.keep_asking = lambda alive: None  # a watch of a test hands over no real text and asks no real database
wake = wake_engine.wake_prompt('fleet')
check('machine_allocator.py rebalance --event wake' in wake, 'wake omitted automatic fleet load check')
check(wake_engine.is_wake_prompt(wake, 'fleet'), 'load check changed the infrastructure wake marker')

def test_quiet_owner_ticks_without_tool_events():
    import time
    start = time.time()
    actual = []
    wake_engine.scheduled_slots(start,0.05,lambda:len(actual)<3,
                                lambda due:actual.append((due,time.time())))
    check(len(actual)==3 and actual[2][1]-start>=0.09 and
          all(at>=due for due,at in actual),'real wall clock supplies three distinct quiet-owner ticks')


def test_missing_capacity_breaks_continuous_idle_evidence():
    row=dict(part='balancer/box',result='pass',values=dict(load_per_vcpu=0.2,eligible=1,eligible_ids=["task-a"],active_tasks=0,assigned_tasks=0,available=True))
    state={}
    for at in [100,400,700,1000,1300]:
        state, alert=wake_engine.fleet_incident(row,state,at)
    check(alert and alert['failed_at']==1000,'idle criterion measured only after continuous eligible work')
    state,_=wake_engine.fleet_incident(dict(row,result='unknown'),state,1350)
    state,alert=wake_engine.fleet_incident(row,state,1600)
    check(alert is None and state['idle_tasks']=={'task-a':1600},'unavailable input breaks idle duration')
    for busy in (dict(active_tasks=5),dict(assigned_tasks=1),{}):
        prior={}
        for i in range(6):
            fields=dict(row['values'],**busy)
            if not busy:
                fields['eligible_ids']=[str(i)]
            prior,alert=wake_engine.fleet_incident(dict(row,values=fields),prior,100+i*300)
            check(alert is None,'busy hosts, existing assignments and unrelated task IDs cannot qualify as idle')
    deploys=lambda *ids: dict(part='deploys',result='fail',failed_at=1,reason='; '.join(ids[:6]),values={},incidents=[dict(id=i) for i in ids])
    seen,first=wake_engine.fleet_incident(deploys('#1 failed','#2 failed'),{},100)
    seen,repaired=wake_engine.fleet_incident(deploys('#2 failed'),seen,400)
    seen,added=wake_engine.fleet_incident(deploys('#2 failed','#3 failed'),seen,700)
    assert first and not repaired and added, 'a new open PR alerts and a repaired one stays quiet'
    six=['#%d failed'%n for n in range(1,7)]
    seen,_=wake_engine.fleet_incident(deploys(*six),{},100)
    assert wake_engine.fleet_incident(deploys(*six,'#7 failed'),seen,400)[1], 'a seventh open PR raised no alert'
    _,alert=wake_engine.fleet_incident(dict(row,values={'load_per_vcpu':1.50001}),state,1650)
    check(alert and alert['failed_at'] is None,'overload alerts without inventing an onset')


def test_quiet_tick_only_wakes_verified_existing_dispatch():
    from unittest import mock
    import machine_allocator
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        state={'watch':'watch'}
        with mock.patch.object(machine_allocator,'event_session',return_value=(root,root)), \
             mock.patch.object(machine_allocator,'event_leader',return_value=True), \
             mock.patch.object(machine_allocator,'pending_event',return_value=None), \
             mock.patch.object(wake_engine.subprocess,'Popen') as launch, \
             mock.patch.object(wake_engine,'observer_parent',return_value=None) as parent:
            wake_engine.request_queued_placement(root,'sid',state,300)
            check(not launch.called and not (root/'pending').exists(), 'unbound observer cannot wake dispatch')
            parent.return_value='t1'
            wake_engine.request_queued_placement(root,'sid',state,300)
            args=launch.call_args.args[0]
            check(len(args[args.index('--event-id')+1])==64 and launch.call_args.kwargs['env']['AGENT_FLEET_CLOCK_EVENT']=='1',
                  'clock placement uses an isolated event-scoped observer process')
            (root/'pending').write_text('native-event')
            wake_engine.request_queued_placement(root,'sid',state,600)
            check((root/'pending').read_text()=='native-event','timer cannot overwrite a concurrent native event')



def test_bound_sampler_entry_runs_without_owner_tool_events():
    import time
    from unittest import mock
    import machine_allocator
    import worker_liveness
    with tempfile.TemporaryDirectory() as d:
        root=Path(d).resolve()
        with mock.patch.object(machine_allocator,'registry_path',return_value=root/'fleet.json'):
            _,directory=machine_allocator.event_session(root,'sid')
        directory.mkdir(parents=True)
        (directory/'subscription').write_text(str(root))
        (directory.parent/'observation-owner').write_text(directory.name)
        watch='a'*32
        state=dict(watch=watch,epoch=time.time(),interval_s=0.04,grace_s=0.01,parts=['workers'],parent='t1',birth=10)
        (directory/'observation.json').write_text(json.dumps(state))
        def native(argv,**_):
            if argv[1]=='t1':
                return dict(address='t1',created_ms=10,state='live')
            return dict(address='t2',state='live',parent='t1',name='obs-'+watch[:16],die_with_parent=True,
                        argv=[sys.executable,str(ENGINE.resolve()),'fleet-watch',str(root),'sid'])
        reads=[]
        def tick(_root,_sid,_state,due):
            reads.append((due,time.time(),os.getloadavg()[0]))
            if len(reads)==3:
                (directory/'subscription').unlink()
        with mock.patch.dict(os.environ,HC_TERMINAL_ID='t2'), \
             mock.patch.object(machine_allocator,'registry_path',return_value=root/'fleet.json'), \
             mock.patch.object(machine_allocator,'event_leader',return_value=True), \
             mock.patch.object(worker_liveness,'hc_json',side_effect=native), \
             mock.patch.object(wake_engine,'record_fleet'), mock.patch.object(wake_engine,'fleet_tick',side_effect=tick):
            rc=wake_engine.fleet_command('fleet-watch',root,'sid')
        check(rc==0 and len(reads)==3 and all(actual>=due and load>=0 for due,actual,load in reads),
              'bound sampler entry reads real local load on three timer ticks and exits when unsubscribed')


def test_a_new_mark_hands_over_at_once():
    # 31 Dec 2026: a worker's kept text waited up to five minutes for the next reading.
    from unittest import mock
    lines, runs, answers = [], [], iter(['{"again_s": 20}', '{}', '{"skipped": "another pass"}', '{}', '{}'])
    mark = lambda at, **more: json.dumps(dict(method='event',params=dict(type='labels',terminal='box/t5',data=dict(labels={'report.lost':'1','report.at':at,**more}))))
    now = [0.0]
    reader, writer = os.pipe()
    events = mock.Mock(stdout=open(reader,'rb',buffering=0))
    def popen(argv, **_):
        lines.append(argv)
        return events
    def run(argv, **_):
        runs.append((now[0],argv[-1]))
        return mock.Mock(stdout=next(answers))
    steps = iter([json.dumps(dict(terminals=[dict(address='box/t5',labels={'report.lost':'1','report.at':'1'})])), mark('1'), None, mark('2'), None, mark('2',**{'report.lost':'0'}), mark('2')])
    def alive():
        try: step = next(steps)
        except StopIteration: return False
        now[0] += 10
        if step: os.write(writer,(step+'\n').encode())
        return True
    real = wake_engine.select.select
    with mock.patch.object(wake_engine.select,'select',side_effect=lambda r,w,x,wait: real(r,w,x,0)):
        wake_engine.relay_on_mark(alive,popen,run,lambda:now[0])
    os.close(writer)
    check([at for at,_ in runs]==[10,30,40,50] and {what for _,what in runs}=={'relay-lost'} and len(lines)==1,
          f'a mark that stood at the start, its next look, a new mark and a pass that was busy each run once, a known mark none: {runs}')
    check([name for name,_,_ in events.method_calls]==['kill','wait'],f'the listening program is collected, with a limit: {events.method_calls}')


def test_a_watch_goes_on_with_the_code_that_landed():
    # 31 Dec 2026: the watch ran the code it had started with, so after each landing somebody had to end it by hand.
    import time
    import types
    from unittest import mock
    import machine_allocator
    with tempfile.TemporaryDirectory() as d, mock.patch.object(wake_engine,'__file__',str(Path(d)/'a.py')):
        part=Path(d)/'part.py'
        part.write_text('')
        with mock.patch.dict(sys.modules,proof_part=types.SimpleNamespace(__file__=str(part))):
            start=time.time()-100
            for at, want in ((start-5,False),(start+5,True),(time.time(),False)):
                os.utime(part,(at,at))
                check(wake_engine.newer_code(start) is want,f'a part changed {at-start:.0f} s after the start: {want}; one still being written waits')
            part.unlink()
            check(wake_engine.newer_code(start) is False,'a file that is away for a moment')
    with tempfile.TemporaryDirectory() as d, mock.patch.object(machine_allocator,'registry_path',return_value=Path(d).resolve()/'fleet.json'):
        root=Path(d).resolve()
        _,directory=machine_allocator.event_session(root,'sid')
        directory.mkdir(parents=True)
        (directory/'subscription').write_text(str(root))
        (directory/'observation.json').write_text(json.dumps(dict(watch='a'*32,epoch=time.time(),interval_s=0.02,grace_s=0.01,parts=['workers'],parent='t1',birth=10)))
        ticks,done=[],[]
        def relaying(alive):
            while alive(): time.sleep(0.01)
            time.sleep(0.2)
            done.append('handed over')
        with mock.patch.object(machine_allocator,'event_leader',return_value=True), mock.patch.object(wake_engine,'observer_parent',return_value='t1'), \
             mock.patch.object(wake_engine,'record_fleet'), mock.patch.object(wake_engine,'fleet_tick',side_effect=lambda *_:ticks.append(1)), \
             mock.patch.object(wake_engine,'keep_relaying',relaying), mock.patch.object(wake_engine,'newer_code',side_effect=lambda since:len(ticks)>2), \
             mock.patch.object(wake_engine,'PLACEMENTS',[mock.Mock(wait=lambda limit: done.append(f'collected within {limit}'))]), \
             mock.patch.object(os,'execv',side_effect=lambda *a:done.append(a)):
            wake_engine.fleet_command('fleet-watch',root,'sid')
        check(done==['handed over','collected within 60',(sys.executable,[sys.executable,*sys.argv])],f'it starts itself again in place, once nothing is in its hand: {done}')
        check(json.loads((directory/'observation.json').read_text()).get('ended') is None,'the same watch goes on')


def test_an_ended_watch_leaves_and_an_outage_is_told_once():
    # 25 Dec 2026: a restart in place ended the watch while its process lived on. It kept the run lock, so no new one could
    # start, and every five-minute reading was empty for over three hours without a word.
    import time
    from unittest import mock
    import machine_allocator
    for change in (dict(ended=5.0), dict(watch='b'*32), None):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(machine_allocator,'registry_path',return_value=Path(d).resolve()/'fleet.json'):
            root=Path(d).resolve()
            _,directory=machine_allocator.event_session(root,'sid')
            directory.mkdir(parents=True)
            (directory/'subscription').write_text(str(root))
            state=dict(watch='a'*32,epoch=time.time(),interval_s=0.02,grace_s=0.01,parts=['workers'],parent='t1',birth=10)
            (directory/'observation.json').write_text(json.dumps(state))
            reads=[]
            def tick(*_):
                reads.append(1)
                if change and len(reads)==2:
                    (directory/'observation.json').write_text(json.dumps(dict(state,**change)))
                if len(reads)==5:
                    (directory/'subscription').unlink()
            with mock.patch.object(machine_allocator,'event_leader',return_value=True), mock.patch.object(wake_engine,'observer_parent',return_value='t1'), \
                 mock.patch.object(wake_engine,'record_fleet'), mock.patch.object(wake_engine,'fleet_tick',side_effect=tick):
                rc=wake_engine.fleet_command('fleet-watch',root,'sid')
            check((rc,len(reads))==(0,2 if change else 5),f'a watch goes on until it ended or a newer one took over: {change} {len(reads)}')
    unread=dict(part='fleet',result='unknown',reason=wake_engine.UNREAD)
    state,told={},[]
    for at in range(0,2700,300):
        state,alert=wake_engine.fleet_incident(unread,state,at)
        told+=[(at,alert['failed_at'],'no reading for over 15 minutes' in alert['message'])] if alert else []
    check(told==[(1200,0,True)],f'one alert, with the time the readings stopped: {told}')
    state,alert=wake_engine.fleet_incident(dict(part='fleet',result='pass',values={}),state,2700)
    check(alert is None and 'unread_since' not in state,'a reading ends it')
    for at in range(0,2700,300):
        state,alert=wake_engine.fleet_incident(dict(unread,reason='read budget exhausted'),state,at)
        check(alert is None,'a part that says why it could not read is no outage')
    with tempfile.TemporaryDirectory() as d, mock.patch.object(machine_allocator,'registry_path',return_value=Path(d).resolve()/'fleet.json'):
        root=Path(d).resolve()
        _,directory=machine_allocator.event_session(root,'sid')
        directory.mkdir(parents=True)
        for fleet, want in ((b'',1),(json.dumps(dict(part='fleet',result='pass',values={})).encode()+b'\n',2)):
            old=time.time()-1500
            (directory/'observation-incidents.json').write_text(json.dumps({p:dict(last=old,unread_since=old) for p in ('fleet','workers','deploys')}))
            proc=mock.Mock(communicate=mock.Mock(return_value=(fleet,b'')))
            with mock.patch.object(wake_engine.subprocess,'Popen',return_value=proc), mock.patch.object(wake_engine,'record_fleet'), \
                 mock.patch.object(wake_engine,'dispatch_subscribed_work'), mock.patch('obligations.queue_context') as said:
                wake_engine.fleet_tick(root,'sid',dict(watch='w',parts=['fleet','workers','deploys'],epoch=0,interval_s=300),300)
            check(len(said.call_args[0][3])==want,f'nothing read at all is one line, a missing part is its own: {said.call_args}')


def test_no_part_of_a_look_waits_forever_behind_a_slow_one():
    # 31 Dec 2026: the parts ran in one fixed order until the look was ended at 50 s, so 136 of 218 looks read no deploys or outcomes.
    from unittest import mock
    names=list('abcdef')
    def looks(slow, count, room=50):
        ran=[]
        with tempfile.TemporaryDirectory() as d:
            for _ in range(count):
                left,done=room,[]
                turns=wake_engine.in_turn(Path(d),[(n,None) for n in names])
                for part,_read in turns:
                    left-=slow.get(part,1)
                    if left<0:
                        break   # the look is ended in this part
                    done.append(part)
                turns.close()
                ran.append(''.join(done))
        return ran
    check(looks({},2)==['abcdef']*2,'a look that comes to its end leaves the order as it is')
    check(looks(dict(c=40,d=30),4)==['abc','defab','c','defab'],f'the part it was in goes first: {looks(dict(c=40,d=30),4)}')
    hung=looks(dict(b=999),4)
    check(hung==['a','','cdefa',''],f'one that hangs with the whole look for itself lets the ones behind it go first: {hung}')
    check(all(set(''.join(looks(slow,6)))==set(names)-set(k for k,v in slow.items() if v>50) for slow in (dict(a=999),dict(f=999),dict(a=999,b=999),dict.fromkeys(names,30),dict.fromkeys(names,49))),
          'whatever is slow, each part that fits in a look is read within six')
    with tempfile.TemporaryDirectory() as d:
        for text in ('','gone 3','b'):
            (Path(d)/'observation-turn').write_text(text)
            check([p for p,_ in wake_engine.in_turn(Path(d),[(n,None) for n in names])]==names,f'an unknown mark {text!r} changes nothing')
        check(not (Path(d)/'observation-turn').exists(),'and is gone after a whole look')
        (Path(d)/'observation-turn').write_text('d 3')
        import machine_allocator
        root,said=Path(d).resolve(),Path(d)/'pass.log'
        for event, part in ((None,'d'),(['e'],'fleet')):
            hangs=mock.Mock(communicate=mock.Mock(side_effect=subprocess.TimeoutExpired('x',50)))
            with mock.patch.object(machine_allocator,'event_session',return_value=(root,root)), mock.patch.object(wake_engine.subprocess,'Popen',return_value=hangs), mock.patch('prompt_hook._kill'), \
                 mock.patch.object(wake_engine,'record_fleet'), mock.patch.object(wake_engine,'PASS_LOG',said), mock.patch.object(wake_engine,'dispatch_subscribed_work'), mock.patch('obligations.queue_context'):
                wake_engine.fleet_tick(root,'sid',dict(watch='w',parts=['fleet'],epoch=0,interval_s=300),300,event)
            check(said.read_text().splitlines()[-1].endswith('ended after 50 s in '+part),f'the log names the part a look was ended in: {said.read_text()}')


def test_events_close_together_share_one_reading():
    # 31 Dec 2026: 1,275 event readings in a day for 1,446 events, half of them within 48 s of the last.
    import time
    from unittest import mock
    import machine_allocator
    with tempfile.TemporaryDirectory() as d, mock.patch.object(machine_allocator,'registry_path',return_value=Path(d).resolve()/'fleet.json'):
        root=Path(d).resolve()
        _,directory=machine_allocator.event_session(root,'sid')
        events=directory/'observation-events'
        events.mkdir(parents=True)
        (directory/'subscription').write_text(str(root))
        (directory/'observation.json').write_text(json.dumps(dict(watch='a'*32,epoch=time.time(),interval_s=60,grace_s=1,parts=['workers'],parent='t1',birth=10)))
        reads=[]
        def happens(*keys):
            for key in keys:
                (events/(key*64)).touch()
                with contextlib.suppress(OSError):
                    fd=os.open(directory/'observation-wake',os.O_WRONLY|os.O_NONBLOCK)
                    os.write(fd,b'1')
                    os.close(fd)
        def tick(_root,_sid,_state,due,event=None):
            reads.append((time.monotonic(),sorted(key[0] for key in event or ())))
            if len(reads)==1:
                happens('b')
            elif len(reads)==2:
                happens('c','d')   # while the reading of the first one runs
            else:
                (directory/'subscription').unlink()
        with mock.patch.object(machine_allocator,'event_leader',return_value=True), mock.patch.object(wake_engine,'observer_parent',return_value='t1'), \
             mock.patch.object(wake_engine,'record_fleet'), mock.patch.object(wake_engine,'fleet_tick',side_effect=tick), \
             mock.patch.object(wake_engine,'keep_relaying'), mock.patch.object(wake_engine,'newer_code',return_value=False), mock.patch.object(wake_engine,'EVENT_GAP',0.5):
            wake_engine.fleet_command('fleet-watch',root,'sid')
        check([keys for _,keys in reads]==[[],['b'],['c','d']],f'the first event is read at once, those behind it together: {reads}')
        check(reads[2][0]-reads[1][0]>=0.5 and not list(events.iterdir()),'after the gap, and no event stays behind')


def test_what_a_failing_pass_says_is_kept_for_the_health_check():
    # 31 Dec 2026: the pass that lists what he types threw its errors away, so a broken one showed nowhere.
    import time
    from unittest import mock
    import machine_allocator
    import scheduled_tasks as wake_engine
    with tempfile.TemporaryDirectory() as d, mock.patch.object(machine_allocator,'registry_path',return_value=Path(d).resolve()/'fleet.json'):
        root,log=Path(d).resolve(),Path(d)/'pass.log'
        machine_allocator.event_session(root,'sid')[1].mkdir(parents=True)
        for text in ('','Traceback (most recent call last):\n  File "x"\nValueError: no such place\n','priorities: Away: down\n'):
            def begins(cmd,stderr=None,**_):
                stderr.write(text.encode())
                return mock.Mock(communicate=mock.Mock(return_value=(b'',b'')))
            with mock.patch.object(wake_engine.subprocess,'Popen',side_effect=begins), mock.patch.object(wake_engine,'record_fleet'), mock.patch.object(wake_engine,'PASS_LOG',log), \
                 mock.patch.object(wake_engine,'dispatch_subscribed_work'), mock.patch('obligations.queue_context'):
                wake_engine.fleet_tick(root,'sid',dict(watch='w',parts=['fleet'],epoch=0,interval_s=300),300)
        kept=[line.split(' ',1) for line in log.read_text().splitlines()]
        check([k[1] for k in kept]==['ValueError: no such place','priorities: Away: down'],f'the last line of each pass that said something: {kept}')
        import config_health
        check(all(abs(config_health._epoch(k[0])-time.time())<60 for k in kept),'with a time the health check reads')
        spec=dict(next(s for s in config_health.LOG_OUTCOMES if 'ask_audit' in s['part']),log=log)
        with mock.patch.object(config_health,'LOG_OUTCOMES',[spec]):
            named=lambda: [f['why'] for f in config_health.outcome_findings() if f['part']==spec['part']]
            check(named()==[],'two failures are none to tell')
            log.write_text(log.read_text()*11)
            check(len(named())==1 and '22 failures in 2 h' in named()[0],f'a pass that keeps failing is a broken part: {named()}')


def test_a_calm_server_beside_waiting_work_is_told_once():
    # 28 Dec 2026: two servers stood at 7 and 1 percent for half an hour beside named work and nothing said so.
    import time
    from unittest import mock
    import machine_allocator
    import work_queue
    def calm(**values):
        return dict(part='balancer/box',result='pass',values=dict(dict(cpu_percent=7,active_tasks=0,load_per_vcpu=0.1,admission='ready',waiting=4,
                    held_by='agent cap: 2 of 2 agents here'),**values))
    def told(rows,step=300,times=None):
        state,out={},[]
        for i,row in enumerate(rows):
            state,text=wake_engine.calm_alarm(row,state,times[i] if times else 1000+i*step)
            if text:
                state['told']=list(wake_engine.CALM_TOLD)
                out.append((i,text))
        return out
    first=told([calm()]*8)
    check([i for i,_ in first]==[2],f'one message, at ten minutes: {first}')
    check(all(x in first[0][1] for x in ('box','7% CPU','4 queued jobs','agent cap: 2 of 2','10 min')),first[0][1])
    check(not told([calm(),calm()]),'five minutes are no alarm')
    check(told([calm(held_by='pause by t9 until 28 Dec 20:30 +0700')]*4),"an agent's pause raises it")
    for name,row in dict(his_pause=calm(held_by=work_queue.HIS_PAUSE),quiet=calm(admission='quiet'),setup=calm(admission='setup'),
                         busy=calm(cpu_percent=30),no_work=calm(waiting=0),unread=calm(cpu_percent=None),uncounted=calm(waiting=None)).items():
        check(not told([row]*6),f'{name} raises none')
    check([i for i,_ in told([calm()]*3+[calm(cpu_percent=100)]*4+[calm()]*5)]==[2,9],'a mean that stays busy for ten minutes ends the episode, the next one is told again')
    check([i for i,_ in told([calm()]*3+[calm(cpu_percent=100)]+[calm()]*5)]==[2],'one that swings over the line and back tells nobody twice')
    check([i for i,_ in told([calm()]*3+[calm(cpu_percent=45)]+[calm()]*4)]==[2],'one busy reading ends none')
    check([i for i,_ in told([calm()]*3+[calm(waiting=0)]*3+[calm()]*4)]==[2,8],'work that ran out for ten minutes ends it, and new work has to wait its own ten')
    check([i for i,_ in told(([calm()]*4+[calm(waiting=0)])*5)]==[2],'a count that falls to 0 for a moment tells nobody twice')
    check(told([calm(waiting=0) if i%45==44 else calm() for i in range(300)],step=12),'and it hides no calm server either')
    for missing in ('cpu_percent','active_tasks','waiting'):
        for many in (1,9):
            check([i for i,_ in told([calm()]*3+[calm(**{missing:None})]*many+[calm()]*4)]==[2],f'{many} without {missing} tell nobody twice')
    check(not told([calm(),calm()],step=1500),'two readings far apart are no ten minutes')
    # The real readings of 28 Dec 2026, 19:15 to 19:51 (+07), a minute or less apart: `seconds:CPU percent`, `-` for a lost one, `e` for one
    # between the five-minute looks. The mean says calm where single readings, 13 of 59 over 30 percent, never let ten minutes pass.
    evening=dict(small=(
        '9:100e 36:100e 81:100e 103:100 113:100e 138:100e 170:100e 196:100e 217:100e 259:97e 300:74e 340:-e 373:82e 409:87 412:100e 440:85e 473:71e 476:68e '
        '478:65e 482:63e 484:60e 486:59e 493:58e 495:56e 519:96e 521:100e 551:82e 554:98e 559:100e 562:100e 569:99e 571:100e 589:100e 602:100e 622:89e 624:86e '
        '653:88e 656:98e 658:93e 669:100e 677:93e 680:96e 707:100 710:100e 730:-e 739:-e 748:87e 777:44e 785:63e 787:41e 791:36e 793:39e 806:23e 814:29e '
        '837:11e 860:9e 863:9e 868:7e 873:6e 877:6e 882:5e 887:10e 895:5e 898:26e 902:20e 925:4e 930:3e 936:8e 941:4e 974:6e 1021:2 1024:21e 1044:11e 1079:4e '
        '1129:25e 1155:47e 1180:24e 1213:38e 1220:51e 1224:36e 1229:30e 1259:16e 1305:8 1307:5e 1319:18e 1339:19e 1369:30e 1390:16e 1409:11e 1452:70e 1487:12e '
        '1525:67e 1563:18e 1609:10 1613:38e 1633:16e 1635:15e 1637:14e 1640:13e 1643:12e 1653:8e 1655:7e 1659:6e 1689:2e 1734:3e 1784:1e 1838:3e 1875:99e '
        '1880:100e 1930:100 1935:100e 1939:100e 1948:83e 1955:98e 1958:85e 1961:82e 1966:81e 1976:-e 1989:100e 1995:100e 2006:100e 2010:99e 2036:100e 2043:98e '
        '2045:98e 2048:100e 2054:96e 2067:99e 2075:89e 2080:88e 2087:100e 2090:99e 2093:100e 2100:100e 2116:-e 2150:-e 2156:99e 2170:-e 2181:-e '),
        big=(
        '9:85e 36:98e 81:96e 103:98 113:86e 138:82e 170:68e 196:49e 217:57e 259:52e 300:62e 340:-e 373:56e 409:50 412:65e 440:54e 473:88e 476:63e 478:100e '
        '482:88e 484:67e 486:67e 493:92e 495:58e 519:80e 521:78e 551:66e 554:64e 559:63e 562:63e 569:55e 571:53e 589:33e 602:38e 622:34e 624:24e 653:44e '
        '656:29e 658:27e 669:21e 677:80e 680:39e 707:35 710:16e 730:-e 739:-e 748:31e 777:36e 785:38e 787:37e 791:38e 793:41e 806:48e 814:44e 837:38e 860:85e '
        '863:60e 868:57e 873:67e 877:57e 882:66e 887:76e 895:55e 898:51e 902:57e 925:38e 930:39e 936:44e 941:38e 974:96e 1021:39 1024:57e 1044:89e 1079:66e '
        '1129:94e 1155:94e 1180:74e 1213:82e 1220:66e 1224:58e 1229:50e 1259:21e 1305:47 1307:24e 1319:64e 1339:16e 1369:8e 1390:46e 1409:23e 1452:19e 1487:6e '
        '1525:8e 1563:17e 1609:15 1613:60e 1633:78e 1635:43e 1637:40e 1640:37e 1643:34e 1653:46e 1655:62e 1659:39e 1689:43e 1734:19e 1784:22e 1838:41e 1875:45e '
        '1880:68e 1930:45 1935:70e 1939:67e 1948:85e 1955:98e 1958:84e 1961:99e 1966:98e 1976:-e 1989:99e 1995:100e 2006:81e 2010:89e 2036:92e 2043:79e '
        '2045:78e 2048:76e 2054:88e 2067:75e 2075:94e 2080:100e 2087:92e 2090:87e 2093:93e 2100:89e 2116:-e 2150:-e 2156:88e 2170:-e 2181:-e '))
    for name,minutes in dict(small=[21],big=[30]).items():
        pairs=[pair.rstrip('e').split(':') for pair in evening[name].split()]
        rows=[calm(cpu_percent=None if cpu=='-' else int(cpu)) for _,cpu in pairs]
        got=[int(pairs[i][0])//60 for i,_ in told(rows,times=[1000+int(at) for at,_ in pairs])]
        check(got==minutes,f'{name}: once, at 19:36 and 19:45: {got}')
    # Through the clock itself: each of the two hears it once, and the lead who was not live hears it at the next reading.
    with tempfile.TemporaryDirectory() as d, mock.patch.object(machine_allocator,'registry_path',return_value=Path(d).resolve()/'fleet.json'):
        root=Path(d).resolve()
        _,directory=machine_allocator.event_session(root,'sid')
        directory.mkdir(parents=True)
        row=calm(eligible=1,eligible_ids=['a'],active_tasks=0,assigned_tasks=0,available=True,held_by='nothing: it has room')
        proc=mock.Mock(communicate=mock.Mock(return_value=(json.dumps(row).encode()+b'\n',b'')))
        sent,leads,clock=[],[None,dict(address='t5')],[time.time()]
        def find(roles,role,area='',**_):
            return dict(address='t1') if role=='orchestrator' else (check(area=='pr-checks',area) or leads.pop(0))
        with mock.patch.object(wake_engine.subprocess,'Popen',return_value=proc), mock.patch.object(wake_engine,'record_fleet') as record, \
             mock.patch.object(wake_engine,'dispatch_subscribed_work'), mock.patch('obligations.queue_context') as notices, \
             mock.patch.object(wake_engine.time,'time',side_effect=lambda:clock[0]), mock.patch('agent_roles.profile_here',return_value=('work',True)), \
             mock.patch('agent_roles.find',side_effect=find), mock.patch('lost_machine.tell',side_effect=lambda to,text:sent.append((to,text)) or True):
            for _ in range(7):
                wake_engine.fleet_tick(root,'sid',dict(watch='w',parts=['balancer/box'],epoch=0,interval_s=300),300)
                clock[0]+=300
        check([to for to,_ in sent]==['t1','t5'] and 'CALM SERVER: box' in sent[0][1],f'one message each: {sent}')
        check(not notices.called,f'the same episode is not told a second time as spare capacity: {notices.call_args}')
        check(sum(c.args[0]['t']=='calm-server' for c in record.call_args_list)==2,'and the log keeps it')
        # Nobody live: one try and one log row per five-minute look, whatever readings an event brings between them.
        clock[0]+=10000
        with mock.patch.object(wake_engine.subprocess,'Popen',return_value=proc), mock.patch.object(wake_engine,'record_fleet') as record, \
             mock.patch.object(wake_engine,'dispatch_subscribed_work'), mock.patch('obligations.queue_context'), \
             mock.patch.object(wake_engine.time,'time',side_effect=lambda:clock[0]), mock.patch('agent_roles.profile_here',return_value=('work',True)), \
             mock.patch('agent_roles.find',return_value=None), mock.patch('lost_machine.tell') as tell:
            proc.communicate.return_value=(json.dumps(dict(row,part='balancer/other')).encode()+b'\n',b'')
            for look in range(8*5):
                wake_engine.fleet_tick(root,'sid',dict(watch='w',parts=['balancer/other'],epoch=0,interval_s=300),300,**(dict(event='end') if look%5 else {}))
                clock[0]+=60
        tries=[c.args[0]['epoch'] for c in record.call_args_list if c.args[0]['t']=='calm-server']
        check(4<=len(tries)<=6 and min(b-a for a,b in zip(tries,tries[1:]))>=300,f'tries every five minutes only: {tries}')
        check(not tell.called,'and nobody was reached')


def test_a_queue_that_starts_nothing_for_an_hour_says_so_once_an_hour():
    # 31 Dec 2026: one start in 3.2 hours beside 38 rows and a machine with room, and no word of it.
    from unittest import mock
    import time
    import machine_allocator
    import work_queue
    def ticks(why,room,hours=3):
        """The messages of so many hours of five-minute looks: [(minute, to, text)]."""
        sent,clock,begin=[],[time.time()],time.time()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(machine_allocator,'registry_path',return_value=Path(d).resolve()/'fleet.json'):
            root=Path(d).resolve()
            machine_allocator.event_session(root,'sid')[1].mkdir(parents=True)
            proc=mock.Mock()
            def find(roles,role,area='',scope='',**_):
                return dict(address='config-lead' if scope=='config' else 't1')
            with mock.patch.object(wake_engine.subprocess,'Popen',return_value=proc), mock.patch.object(wake_engine,'record_fleet'), \
                 mock.patch.object(wake_engine,'dispatch_subscribed_work'), mock.patch('obligations.queue_context'), \
                 mock.patch.object(wake_engine.time,'time',side_effect=lambda:clock[0]), mock.patch('agent_roles.profile_here',return_value=('work',True)), \
                 mock.patch('agent_roles.find',side_effect=find), mock.patch.object(work_queue,'no_start',return_value=why), \
                 mock.patch('lost_machine.tell',side_effect=lambda to,text:sent.append((round((clock[0]-begin)/60),to,text)) or True):
                for look in range(hours*12):
                    row=dict(part='fleet',result='unknown',values=dict(room_beside_work=['box'] if room(look) else []))
                    proc.communicate.return_value=(json.dumps(row).encode()+b'\n',b'')
                    wake_engine.fleet_tick(root,'sid',dict(watch='w',parts=['fleet'],epoch=0,interval_s=300),300)
                    clock[0]+=300
        return sent
    said=ticks('208 x #1 opened today',lambda look:True)
    check([(at,to) for at,to,_ in said]==[(m,to) for m in (50,105,160) for to in ('t1','config-lead')],f'both hear it, once an hour: {said}')
    check(all(word in said[0][2] for word in ('QUEUE STARTS NOTHING','box','208 x #1 opened today')),said[0][2])
    check(len(ticks('x',lambda look:look%2==0,1))==2,'room in half of the looks is enough: its processor swings')
    check(not ticks('x',lambda look:look%3==0),'room in a third of them is a full machine')
    check(not ticks('',lambda look:True),'a queue that started something says nothing')


def test_each_repository_is_read_first_in_turn():
    # The reading's 15 seconds ran out in more than half of a day's passes, always before the last repository by name.
    from unittest import mock
    import obligations
    import outcome_verification
    read,shares=[],[]
    with tempfile.TemporaryDirectory() as d, mock.patch.object(outcome_verification,'state_path',return_value=Path(d)/'o.json'), \
         mock.patch.object(obligations,'refresh_product_inventories',return_value={}), mock.patch.object(obligations,'product_inventories',return_value=[]), \
         mock.patch.object(obligations,'registered_product_roots',return_value=[Path('/a'),Path('/b'),Path('/c')]), \
         mock.patch.object(obligations,'product_inventory_gap'), \
         mock.patch.object(obligations,'observe_due_products',side_effect=lambda root,limit,share: read.append(str(root)) or shares.append(limit-share) or dict(result='pass',values={})):
        for tick in range(4):
            with mock.patch.object(wake_engine.time,'time',return_value=tick*wake_engine.FLEET_PERIOD+7.0):
                wake_engine.deployed_reading()
        with mock.patch.object(obligations,'registered_product_roots',return_value=[]):
            check(wake_engine.deployed_reading()['result']=='pass','no repository at all is no error')
    check(''.join(read).replace('/','')=='abcbcacababc',f'every repository each time, another one first: {read}')
    check(shares[0]>9 and 4<shares[1]<shares[0] and abs(shares[2])<1,f'each repository may start readings for its share of the time left: {shares[:3]}')


def test_a_merge_gets_its_row_after_a_look_that_was_cut_off():
    # 31 Dec 2026: the merges were asked for in every second look, behind ten reads of the whole record, so rows came up to 23 hours late.
    import subprocess
    from unittest import mock
    import obligations
    import outcome_verification
    import pr_status
    import record_sync
    merge=dict(number=8,headRefOid='a'*40,mergeCommit={'oid':'b'*40},url='https://github.com/o/r/pull/8',mergedAt='2026-12-30T10:00:00Z')
    with tempfile.TemporaryDirectory() as d:
        root=Path(d).resolve()/'r'
        for cmd in (['init','-q',str(root)],['-C',str(root),'remote','add','origin','https://github.com/o/r.git']):
            subprocess.run(['git',*cmd],check=True,capture_output=True)
        (root/'.context').mkdir()
        obligations.store_add(root,dict(t='open',id='product-missing-7-'+'c'*40,source='product',repo='o/r',pr='7',head='c'*40,session='',
                                        owner='t1',item='x',next='y',criteria=[],checks=[],landed_at=1,merge_sha='d'*40,watch=True))
        with (root/'.context/obligations.jsonl').open('a') as ledger:
            ledger.write(''.join(json.dumps(dict(ts=n+1,t='open',id=f'request-{n}',source='request',item='z',session='',owner='t1'))+'\n' for n in range(300)))
        parsed,real=[],record_sync.row_of
        asked=iter([KeyboardInterrupt(),[merge]])   # the first look is ended while it asks
        def merged(*_):
            said=next(asked)
            if isinstance(said,BaseException):
                raise said
            return said
        with mock.patch.object(outcome_verification,'state_path',return_value=Path(d)/'o.json'), mock.patch.object(obligations,'register'), \
             mock.patch.object(obligations,'registered',return_value=[]), mock.patch.object(obligations,'registered_product_roots',return_value=[root]), \
             mock.patch.object(obligations,'merge_orders',return_value={}), mock.patch.object(pr_status,'refresh_merged',side_effect=merged), \
             mock.patch.object(obligations,'red_deploys',return_value=[]), mock.patch.object(obligations,'deploy_rows'), \
             mock.patch.object(obligations,'observe_due_products',return_value=dict(result='pass',values={})), \
             mock.patch.object(record_sync,'row_of',side_effect=lambda line: parsed.append(line) or real(line)), \
             mock.patch('decision_ledger.merge_waits_for_closing'), mock.patch('decision_ledger.close_replaced_in_background'):
            for tick in (0,1):
                with mock.patch.object(wake_engine.time,'time',return_value=1900000200+tick*wake_engine.FLEET_PERIOD+7.0), contextlib.suppress(KeyboardInterrupt):
                    wake_engine.deployed_reading()
        rows=[r['pr'] for r in obligations.store_state(root)[0].values() if r.get('source')=='product']
        check(rows==['7','8'],f'the next look writes the row of the merge: {rows}')
        check(parsed and not any('request-' in line for line in parsed),f'a look reads the lines about merges alone: {len(parsed)} parsed')


def test_another_side_leaves_only_counts_in_the_samples_and_no_model_reads():
    import subprocess
    from unittest.mock import patch
    import guarded_rollback
    import obligations
    fail = dict(result='fail',values=dict(due=1,skipped=1),skipped=['#9'],errors=['#7 ValueError: Acme secret plan'],incidents=[dict(id='acme/shop#7:deploy failed',why='#7 deploy failed')])
    red = [('f'*40,'Deploy Acme','#8')]
    with tempfile.TemporaryDirectory() as d:
        roots = {Path(d)/'own':'personal',Path(d)/'acme':'work'}
        for root in roots:
            root.mkdir()
        written = {}
        run = subprocess.run
        started = []
        def spy(argv,*a,**k):
            started.append(str(argv)); return run(argv,*a,**k)
        def sample(which):
            with patch.object(obligations,'refresh_product_inventories',return_value={}),patch.object(obligations,'registered_product_roots',return_value=[r for r in roots if r.name in which]), \
                 patch.object(obligations,'product_inventories',return_value=[]),patch.object(obligations,'product_inventory_gap'),patch.object(subprocess,'run',spy), \
                 patch.object(obligations,'observe_due_products',side_effect=lambda root,limit,*_: dict(fail,errors=list(fail['errors']),incidents=list(fail['incidents']))), \
                 patch.object(obligations,'red_deploys',return_value=red),patch.object(obligations,'deploy_rows',side_effect=lambda root,reading,now: written.update({root.name:list(reading['red'])})), \
                 patch.object(obligations,'receiver_profile',side_effect=lambda root,target='': roots.get(root,'personal')),patch.object(guarded_rollback,'github',side_effect=AssertionError('no login here')):
                return wake_engine.deployed_reading()
        other = sample(('acme',))
        text = json.dumps(other)
        check(not any(w in text.lower() for w in ('acme','#7','#8','#9','fffff')),f'a word of the other side stands in the sample: {text}')
        check((other['values']['red'],other['values']['failed_reads'],other['values']['skipped'],other['result'])==(1,1,1,'pass'),f'its counts stand: {other}')
        check(written=={'acme':red},'and its finding went to its own ledger')
        both = sample(('own','acme'))
        check([i['why'] for i in both['incidents']]==['#7 deploy failed'] and both['errors']==fail['errors'] and both['result']=='fail' and both['skipped']==['#9'],'its own side is named')
        check(not any(m in s for s in started for m in ('claude','codex','judge')),f'the reading is a plain program: {started}')


def test_reader_health_and_native_lifecycle():
    from unittest import mock
    import config_events
    import outcome_verification
    import machine_allocator
    import prompt_hook
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        events=root/'config-events'
        events.mkdir()
        (events/'status.json').write_text(json.dumps(dict(lastRun=100,lastRunComplete=True)))
        with mock.patch.object(outcome_verification,'state_path',return_value=root/'outcomes.json'), \
             mock.patch.object(config_events,'update'), mock.patch.object(config_events,'hook_ok',return_value={}), \
             mock.patch.object(wake_engine.time,'time',return_value=100):
            quiet=wake_engine.hook_reading(100)
            check(quiet['heartbeat']=='pass' and quiet['values']['recent_native_errors']==0,'quiet indexed hooks have a healthy reader')
            # 108 alerts from 16 to 22 Dec 2026 read "hooks reported criterion failed" and named no hook.
            def failing(*names):
                (events/'events-1970-01.jsonl').write_text(''.join(json.dumps(dict(kind='hook_error',outcome='timed_out',component=n,
                    ts='1970-01-01T00:01:%02dZ' % (20+i),source_ref=dict(file='s.jsonl')))+'\n' for i,n in enumerate(names)))
                return wake_engine.hook_reading(100)
            first=failing('hooks/slow.py','bin/other.py')
            state,alert=wake_engine.fleet_incident(first,{},100)
            check(first['result']=='fail' and alert and 'hooks/slow.py' in alert['message'] and 'bin/other.py' in alert['message']
                  and 'criterion failed' not in alert['message'],'a hook alert names the hooks that failed')
            check(wake_engine.fleet_incident(failing('bin/other.py','hooks/slow.py','hooks/slow.py'),state,101)[1] is None,
                  'the same failing hooks do not alert again when only their count changes')
            check(wake_engine.fleet_incident(failing('hooks/new.py'),state,102)[1],'a different failing hook alerts again')
        session=root/('a'*64)
        session.mkdir()
        with mock.patch.dict(os.environ,{'HC_TERMINAL_ID':'t1'},clear=True), \
             mock.patch.object(wake_engine,'native_parent',return_value={'created_ms':10}), \
             mock.patch.object(machine_allocator,'read_registry',return_value={'machines':[]}), \
             mock.patch.object(wake_engine.subprocess,'run',return_value=mock.Mock(returncode=1)) as native, \
             mock.patch.object(wake_engine,'record_fleet') as record:
            wake_engine.arm_fleet(root,'s',session)
            check([c.args[0]['t'] for c in record.call_args_list]==['observation-unavailable'],
                  'failed native launch records unknown coverage without a started watch')
            held=prompt_hook._locked(root/'observation-run.lock')
            try:
                wake_engine.arm_fleet(root,'other',session)
                check(native.call_count==1,'active fleet leader prevents a second sampler')
            finally:
                os.close(held)

def test_shared_clock_routes_eligible_work_to_verified_secondary():
    import hashlib
    from unittest import mock
    import machine_allocator as alloc
    import worker_liveness
    import work_queue
    import prompt_hook
    with tempfile.TemporaryDirectory() as d:
        base=Path(d).resolve()
        primary,secondary=base/'primary',base/'secondary'
        primary.mkdir()
        secondary.mkdir()
        with mock.patch.dict(os.environ,{'HC_TERMINAL_ID':'t2','CODEX_THREAD_ID':'two',
                                         'DECISION_LEDGER_HOME':str(base/'keys')},clear=True), \
             mock.patch.object(alloc,'registry_path',return_value=base/'fleet.json'), \
             mock.patch.object(alloc,'event_leader',return_value=True), \
             mock.patch.object(work_queue,'project_key',side_effect=lambda root: Path(root).name):
            _,first=alloc.event_session(primary,'one')
            _,second=alloc.event_session(secondary,'two')
            for directory,root in [(first,primary),(second,secondary)]:
                directory.mkdir(parents=True)
                (directory/'subscription').write_text(str(root))
            state=dict(parent='t1',birth=1,watch='b'*32)
            (first/'observation.json').write_text(json.dumps(state))
            pointer=first.parent/'observation-owner'
            pointer.write_text(first.name)
            terms={'t1':dict(address='t1',cwd=str(primary),created_ms=1,state='live'),
                   't2':dict(address='t2',cwd=str(secondary),created_ms=2,state='live'),
                   't3':dict(address='t3',parent='t1',name='obs-'+'b'*16,state='live',die_with_parent=True,
                             argv=[sys.executable,str(ENGINE.resolve()),'fleet-watch',str(primary),'one'])}
            with mock.patch.object(worker_liveness,'hc_json',side_effect=lambda argv,**_:terms.get(argv[1],{})), \
                 mock.patch.object(wake_engine.subprocess,'Popen') as launch, \
                 mock.patch.object(wake_engine.subprocess,'run') as native:
                lock=prompt_hook._locked(first.parent/'observation-run.lock')
                try:
                    wake_engine.arm_fleet(secondary,'two',second)
                finally:
                    os.close(lock)
                receipt=second/'observation-subscription.json'
                check(receipt.is_file() and not native.called,'a secondary subscription binds while the fleet watcher is running')
                os.environ['HC_TERMINAL_ID']='t3'
                row=dict(state='queued',project_key='secondary',source_id='task-b',cwd=str(secondary))
                key=hashlib.sha256(json.dumps(['secondary','task-b']).encode()).hexdigest()
                samples={'balancer/box':dict(values=dict(eligible_ids=[key],eligible_here=0))}
                with mock.patch.object(alloc,'read_parked',return_value=[row]):
                    wake_engine.dispatch_subscribed_work(primary,'one',state,300,first,samples)
                    args=launch.call_args.args[0]
                    check(launch.call_count==1 and args[args.index('--root')+1]==str(secondary)
                          and args[args.index('--session')+1]=='two' and wake_engine.observer_parent(secondary,'two')=='t2'
                          and launch.call_args.kwargs['env']['HC_TERMINAL_ID']=='t3',
                          'one shared tick dispatches the eligible secondary repo with its own verified parent')
                    for address,field,value in [('t2','state','exited'),('t2','created_ms',99),('t2','cwd',str(primary)),
                                                ('t3','name','foreign'),('t3','parent','t9'),('t3','argv',['wrong'])]:
                        before=terms[address][field]
                        terms[address][field]=value
                        wake_engine.dispatch_subscribed_work(primary,'one',state,600,first,samples)
                        check(launch.call_count==1,'dead, reassigned or unrelated native owner cannot authorize placement')
                        terms[address][field]=before
                    signed=receipt.read_text()
                    receipt.write_text(json.dumps(dict(json.loads(signed),parent='t1')))
                    wake_engine.dispatch_subscribed_work(primary,'one',state,900,first,samples)
                    receipt.write_text(signed)
                    (second/'subscription').unlink()
                    wake_engine.dispatch_subscribed_work(primary,'one',state,1200,first,samples)
                    check(launch.call_count==1,'altered or unsubscribed target cannot start a clock placement')
                    os.environ.update(HC_TERMINAL_ID='t1',CODEX_THREAD_ID='one')
                    pointer.write_text('../foreign')
                    with mock.patch.object(wake_engine,'stop_fleet') as stop:
                        wake_engine.arm_fleet(primary,'one',first)
                        check(not native.called and not stop.called and pointer.read_text()=='../foreign',
                              'arming refuses an invalid owner pointer without following it')

test_shared_clock_routes_eligible_work_to_verified_secondary()
test_a_new_mark_hands_over_at_once()
test_a_watch_goes_on_with_the_code_that_landed()
test_an_ended_watch_leaves_and_an_outage_is_told_once()
test_no_part_of_a_look_waits_forever_behind_a_slow_one()
test_events_close_together_share_one_reading()
test_what_a_failing_pass_says_is_kept_for_the_health_check()
test_a_calm_server_beside_waiting_work_is_told_once()
test_a_queue_that_starts_nothing_for_an_hour_says_so_once_an_hour()
test_each_repository_is_read_first_in_turn()
test_a_merge_gets_its_row_after_a_look_that_was_cut_off()
test_another_side_leaves_only_counts_in_the_samples_and_no_model_reads()
test_reader_health_and_native_lifecycle()

test_quiet_owner_ticks_without_tool_events()
test_missing_capacity_breaks_continuous_idle_evidence()
test_quiet_tick_only_wakes_verified_existing_dispatch()
test_bound_sampler_entry_runs_without_owner_tool_events()


def test_explicit_root_cli_does_not_mutate_another_project():
    import importlib.util
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as folder:
        a,b=Path(folder)/'explicit',Path(folder)/'chat'
        for root in (a,b):
            (root/'.context').mkdir(parents=True)
            (root/'.context/scheduled-tasks.json').write_text(json.dumps({'tasks':[dict(id='one',job_id='one',status='pending',recurring=False)]}))
        spec=importlib.util.spec_from_file_location('scheduled_scope',ENGINE)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with patch.dict(os.environ,CLAUDE_PROJECT_DIR=str(b)):
            check(module.root_of(str(a))==b,'ordinary cwd lost its native project fallback')
            p=subprocess.run([sys.executable,str(ENGINE),'done','one','--root',str(a)],env=dict(os.environ),capture_output=True,text=True,timeout=30)
        check(p.returncode==0,'explicit-root CLI failed: '+p.stderr[-200:])
        check(json.loads((a/'.context/scheduled-tasks.json').read_text())['tasks'][0]['status']=='done','explicit project was not changed')
        check(json.loads((b/'.context/scheduled-tasks.json').read_text())['tasks'][0]['status']=='pending','another project was changed by --root')

test_explicit_root_cli_does_not_mutate_another_project()


def test_unreadable_git_metadata_does_not_guess_an_explicit_journal():
    import importlib.util
    from unittest.mock import patch
    spec=importlib.util.spec_from_file_location('scheduled_unreadable_scope',ENGINE)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    with patch.dict(os.environ,CLAUDE_PROJECT_DIR='/fixture/chat'),patch.object(module.subprocess,'run',side_effect=subprocess.TimeoutExpired('git',5)):
        refused=False
        try:module.root_of('/fixture/explicit',explicit=True)
        except ValueError:refused=True
        check(refused,'unreadable Git metadata guessed the explicit journal')
        check(module.root_of('/fixture/explicit')==Path('/fixture/chat'),'ordinary native fallback changed on unreadable Git metadata')

test_unreadable_git_metadata_does_not_guess_an_explicit_journal()

def test_the_clock_tells_a_late_named_launch_even_when_nothing_is_eligible():
    import importlib.util
    from unittest.mock import patch
    sys.path.insert(0, str(ENGINE.parent))
    import machine_allocator
    import work_queue
    spec=importlib.util.spec_from_file_location('scheduled_late_named',ENGINE)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    with patch.object(work_queue,'tell_late') as late, patch.object(machine_allocator,'read_quiet',return_value={}):
        module.dispatch_subscribed_work('/fixture','one',{},300,Path('/fixture/dir'),{})
    check(late.call_count==1,'a clock tick with nothing eligible did not send the late message')

test_the_clock_tells_a_late_named_launch_even_when_nothing_is_eligible()

def test_the_watch_hands_over_lost_messages():
    import contextlib, io
    from unittest import mock
    import machine_allocator as alloc
    import machine_health
    import obligations
    import outcome_verification
    with tempfile.TemporaryDirectory() as d:
        (Path(d)/'subscription').write_text('/repo')
        restarts, orders = [], []
        def sample(cmd, **flush):
            out=io.StringIO()
            with mock.patch.object(alloc,'event_session',return_value=(Path('/repo'),Path(d))), mock.patch.object(alloc,'event_leader',return_value=True), \
                 mock.patch.object(alloc,'observation_readings'), mock.patch.object(wake_engine,'observer_parent',return_value=True), \
                 mock.patch.object(wake_engine,'fleet_state',return_value=dict(watch='w',interval_s=300,grace_s=60)), \
                 mock.patch.object(wake_engine,'hook_reading',return_value=dict(part='hooks')), \
                 mock.patch.object(wake_engine,'deployed_reading',return_value=dict(part='deploys')), \
                 mock.patch.object(outcome_verification,'scan_acceptance',return_value=dict(part='config-outcomes')), \
                 mock.patch.object(machine_health,'start_due'), mock.patch('session_rotate.start_finish') as again, mock.patch('decision_ledger.retry_sync',side_effect=lambda root: orders.append(root)), mock.patch.object(wake_engine,'record_fleet') as logged, \
                 mock.patch.object(obligations,'queue_context') as told, mock.patch.object(obligations,'_sibling') as sibling, contextlib.redirect_stdout(out):
                sent=sibling.return_value.relay_lost; sent.configure_mock(**flush)
                wake_engine.fleet_command(cmd,'/repo','sid')
            restarts.append(again.call_count)
            return sent.call_count, told.call_args_list, logged.call_args_list, [json.loads(line)['part'] for line in out.getvalue().splitlines()]
        check(sample('fleet-sample',return_value=dict(sent=[]))==(1,[],[],['hooks','deploys','config-outcomes']),'each look sends what is due and says nothing')
        check(orders==[Path('/repo')],'each look tries the orders that reached nobody again')
        check(restarts==[1],f'each look takes up a session a restart left at its shell: {restarts}')
        count,told,_,_ = sample('fleet-sample',return_value=dict(late=['late one','late two']))
        check([c.args[3] for c in told]==[['late one'],['late two']] and len({c.args[2] for c in told})==2,f'each late report is one alert: {told}')
        with mock.patch.dict(os.environ,AGENT_QUIET_CONTEXT_STATE=d), mock.patch.object(obligations,'_sibling',**{'return_value.relay_lost.return_value':dict(late=['late one'])}):  # the real staging: the same words at every look
            wake_engine.lost_messages(Path(d),'sid')
            first=obligations.pending_context(Path(d),'sid')
            wake_engine.lost_messages(Path(d),'sid')
            check('late one' in str(first) and not obligations.pending_context(Path(d),'sid'),'an alert is handed out once')
            with mock.patch.object(obligations,'_sibling',**{'return_value.relay_lost.return_value':dict(late=['late two'])}):
                with mock.patch.object(obligations,'context_update',side_effect=BlockingIOError):
                    wake_engine.lost_messages(Path(d),'sid')
                wake_engine.lost_messages(Path(d),'sid')
            check('late two' in str(obligations.pending_context(Path(d),'sid')),'one that could not be staged comes at the next look')
        check(sample('fleet-event-sample',return_value={})[0]==0,'an event look sends none')
        with mock.patch('unanswered.start_due') as missed:
            sample('fleet-sample',return_value=dict(sent=[]))
            sample('fleet-event-sample',return_value={})
        check(missed.call_count==1,f'each five-minute look starts a due read of messages left open: {missed.call_count}')
        check(restarts[-1]==0,'and starts no restart')
        check(sample('fleet-sample',side_effect=OSError)[3]==['lost-messages','hooks','deploys','config-outcomes'],'a fault costs no other reading')

test_the_watch_hands_over_lost_messages()

def test_the_watch_starts_a_due_health_pass():
    # Nothing started one from 03:31 to 10:43 on 25 Dec 2026: only an Orchestrator's typed heartbeat did.
    from unittest import mock
    import contextlib
    import io
    import machine_allocator as alloc
    import machine_health
    import outcome_verification
    import tab_resume
    looks = []
    with tempfile.TemporaryDirectory() as d, mock.patch.object(tab_resume,'start_look',side_effect=lambda:looks.append(1)):
        (Path(d)/'subscription').write_text('/repo')
        def sample(cmd, **health):
            out=io.StringIO()
            with mock.patch.object(alloc,'event_session',return_value=(Path('/repo'),Path(d))), mock.patch.object(alloc,'event_leader',return_value=True), \
                 mock.patch.object(alloc,'observation_readings'), mock.patch.object(wake_engine,'observer_parent',return_value='t7'), \
                 mock.patch.object(wake_engine,'fleet_state',return_value=dict(watch='w',interval_s=300,grace_s=60)), \
                 mock.patch.object(wake_engine,'hook_reading',return_value=dict(part='hooks')), \
                 mock.patch.object(wake_engine,'deployed_reading',return_value=dict(part='deploys')), \
                 mock.patch.object(outcome_verification,'scan_acceptance',return_value=dict(part='config-outcomes')), \
                 mock.patch.object(wake_engine,'lost_messages',return_value=()), mock.patch('decision_ledger.retry_sync'), mock.patch.object(machine_health,'start_due',**health) as due, mock.patch('session_rotate.start_finish'), contextlib.redirect_stdout(out):
                wake_engine.fleet_command(cmd,'/repo','sid')
            return due.call_args_list, [json.loads(line)['part'] for line in out.getvalue().splitlines()]
        started, parts = sample('fleet-sample')
        check(started==[mock.call('/repo','t7',cleanup=False)],f'one read-only pass is offered each look, for the project and lead of the watch: {started}')
        check(parts==['hooks','deploys','config-outcomes'],f'the pass writes no reading of its own: {parts}')
        check(looks==[1],f'each look brings a machine back that is away: {looks}')
        check(sample('fleet-event-sample')[0]==[] and looks==[1],'an event look starts none')
        check(sample('fleet-sample',side_effect=OSError)[1][:3]==['hooks','deploys','config-outcomes'],'a pass that cannot start costs no other reading')

test_the_watch_starts_a_due_health_pass()


def test_a_report_asks_the_watch_for_a_pass():
    # 31 Dec 2026: a report claimed the next row for its own chat, which never started it; the watch had to start the pass instead.
    import threading
    import time
    from unittest import mock
    import machine_allocator
    with tempfile.TemporaryDirectory() as d, mock.patch.object(machine_allocator,'registry_path',return_value=Path(d).resolve()/'fleet.json'):
        root=Path(d).resolve()
        _,directory=machine_allocator.event_session(root,'sid')
        directory.mkdir(parents=True)
        (directory/'subscription').write_text(str(root))
        check((wake_engine.watched_root(),wake_engine.ask_pass())==('',False),'nobody watches: the report hands its row out itself')
        (directory.parent/'observation-owner').write_text(directory.name)
        (directory/'observation.json').write_text(json.dumps(dict(watch='a'*32,epoch=time.time(),interval_s=60,grace_s=1,parts=['workers'],parent='t1',birth=10)))
        os.mkfifo(directory/'observation-wake')
        check((wake_engine.watched_root(),wake_engine.ask_pass(),(directory/'queue-asked').exists())==('',False,False),'a watch that ended does not listen')
        passes,said=[],[]
        def place(_root,sid,_state,due):
            passes.append((time.monotonic(),sid))
            if len(passes)==1:
                return None   # a pass still runs: the ask stays
            (directory/'subscription').unlink()
            return True
        def report():
            while not (seen:=wake_engine.watched_root()):
                time.sleep(.02)
            said.extend([seen,time.monotonic(),wake_engine.ask_pass()])
        other=threading.Thread(target=report)
        other.start()
        real=wake_engine.select.select
        with mock.patch.object(machine_allocator,'event_leader',return_value=True), mock.patch.object(wake_engine,'observer_parent',return_value='t1'), \
             mock.patch.object(wake_engine,'record_fleet'), mock.patch.object(wake_engine,'fleet_tick'), mock.patch.object(wake_engine,'request_queued_placement',side_effect=place), \
             mock.patch.object(wake_engine.select,'select',side_effect=lambda r,w,x,t:real(r,w,x,min(t,.5))), \
             mock.patch.object(wake_engine,'keep_relaying'), mock.patch.object(wake_engine,'newer_code',return_value=False):
            wake_engine.fleet_command('fleet-watch',root,'sid')
        other.join(5)
        check(said[0]==str(root) and said[2] is True,f'a watch that listens takes the ask: {said}')
        check([sid for _,sid in passes]==['sid']*2 and passes[0][0]-said[1]<.4,f'it asks for the pass at once, and again when one still ran: {passes}, {said}')
        check(not (directory/'queue-asked').exists(),'one ask is one pass')

test_a_report_asks_the_watch_for_a_pass()


def test_the_clock_sees_a_claim_nobody_started():
    from unittest import mock
    import machine_allocator
    import work_queue
    claim=dict(state='running',decision_id='d',worker=None,label='x',started_at=1000)
    cases=[(claim,1000+work_queue.HAND_CLAIM_S,1),(claim,1100,0),(dict(claim,worker='t2'),9000,0),(dict(claim,launch_attempted=True),9000,0),(dict(claim,state='queued'),9000,0)]
    for row,now,want in cases:
        with tempfile.TemporaryDirectory() as d, mock.patch.object(machine_allocator,'registry_path',return_value=Path(d)/'fleet.json'), \
             mock.patch.object(machine_allocator,'read_parked',return_value=[row]), mock.patch.object(machine_allocator,'read_quiet',return_value={}), \
             mock.patch.object(work_queue,'tell_late'), mock.patch.object(work_queue,'now_ts',return_value=now), mock.patch('subscription_switch.pending_sleep_handover',return_value=False), \
             mock.patch.object(wake_engine,'request_queued_placement',return_value=True) as asked:
            directory=machine_allocator.event_session(Path(d),'sid')[1]
            directory.mkdir(parents=True)
            wake_engine.dispatch_subscribed_work(Path(d),'sid',{},300,directory,{})
            check(asked.call_count==want,f'{row} at {now}: {asked.call_count} passes')

test_the_clock_sees_a_claim_nobody_started()

print("ok" if not FAILURES else f"{len(FAILURES)} failure(s)")
sys.exit(1 if FAILURES else 0)
