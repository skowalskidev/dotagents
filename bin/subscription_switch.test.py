#!/usr/bin/env python3
"""Pins bin/subscription_switch.py: a switch checkpoints every running agent of the other provider on every machine,
relaunches each on the new provider from its resume note one at a time, closes the old one only after the successor
confirms, moves the orchestrator only when asked, and never touches finished agents, the caller or the target kind.

Replays the 2026-12-11 Claude -> Codex move across the Mac and a Linux server with a fake `hc` and a fake launcher."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import importlib.util
from types import SimpleNamespace
from unittest.mock import patch

ENGINE = Path(__file__).resolve().parent / 'subscription_switch.py'
sys.path.insert(0,str(ENGINE.parent))
spec = importlib.util.spec_from_file_location('switch_rebalance',ENGINE)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
FAILURES: list = []

FAKE_HC = r'''
import json, os, sys
state = os.environ['FAKE_STATE']
d = json.load(open(state))
args = sys.argv[1:]
d['calls'].append(args)
def save(): json.dump(d, open(state, 'w'))
cmd = args[0]
if cmd == 'ls':
    if os.environ.get('FAKE_LS_FAIL'): sys.exit(1)
    print(json.dumps({'terminals': [t for t in d['terminals'] if not t.get('killed')]}))
elif cmd == 'get':
    t = next(t for t in d['terminals'] if t['address'] == args[1])
    print(json.dumps(dict(t,status=dict(state=t['status'],app=t.get('agent')))))
elif cmd == 'send':
    t = next(t for t in d['terminals'] if t['address'] == args[1])
    if t.get('acks', True):
        t['screen'] = 'CHECKPOINTED %s/.context/resume-codex.md' % t['worktree']
elif cmd == 'read':
    t = next(t for t in d['terminals'] if t['address'] == args[1]); print(t.get('screen', ''))
elif cmd == 'wait':
    t = next((t for t in d['terminals'] if t['address'] == args[1]),None)
    if t and t.get('screen','').startswith('CHECKPOINTED '): t['status'] = 'done'
elif cmd == 'exec':
    save()
    remote = args[3:]
    if remote and remote[0]=='--':remote=remote[1:]
    if len(remote)==3 and remote[:2]==['test','-e']:
        sys.exit(0 if os.path.exists(remote[2]) else 1)
    sys.exit(1)
elif cmd == 'kill':
    next(t for t in d['terminals'] if t['address'] == args[1])['killed'] = True
save()
'''

FAKE_LAUNCH = r'''
import json, os, sys
if os.environ.get('FAKE_LAUNCH_FAIL') == '1': sys.exit(1)
state = os.environ['FAKE_STATE']
d = json.load(open(state))
a = sys.argv[1:]
role, name, cwd, on, brief = a[1], a[3], a[5], a[7], a[8]
note = brief.split('touch ')[1].split('`')[0].strip("'").rsplit('.picked-up', 1)[0]
address = (on + '/' if on else '') + 'tn%d' % len(d['terminals'])
d['terminals'].append({'address': address, 'agent': 'codex', 'status': 'working', 'name': name, 'state': 'live'})
d['launches'].append({'role': role, 'name': name, 'cwd': cwd, 'on': on})
json.dump(d, open(state, 'w'))
if os.environ.get('FAKE_PICKUP', '1') == '1':
    open(note + '.picked-up', 'w').close()
print(address)
'''


def check(ok, msg):
    if not ok:
        FAILURES.append(msg)
        print('FAIL:', msg)


def setup(acks=True):
    tmp = Path(tempfile.mkdtemp(prefix='switch-test-'))
    terms = []
    for address, status, name, labels in (('t1', 'working', 'orchestrator', {'role': 'Orchestrator'}),
                                          ('t9', 'working', 'self', {}),
                                          ('vps/t48', 'working', 'ios-home-bugs', {}),
                                          ('vps/t4f', 'working', 'gates-1787', {}),
                                          ('vps/t60', 'done', 'finished', {})):
        wt = tmp / 'wt' / name
        (wt / '.context').mkdir(parents=True)
        terms.append({'address': address, 'agent': 'claude-code', 'status': status, 'name': name, 'state': 'live',
                      'labels': labels, 'worktree': str(wt), 'acks': acks})
    terms.append({'address': 'vps/t70', 'agent': 'codex', 'status': 'working', 'name': 'already-codex',
                  'state': 'live', 'labels': {}, 'worktree': str(tmp)})
    (tmp / 'state.json').write_text(json.dumps({'terminals': terms, 'calls': [], 'launches': []}))
    (tmp / 'hc.py').write_text(FAKE_HC)
    (tmp / 'hc').write_text('#!/bin/sh\nexec %s %s "$@"\n' % (sys.executable, tmp / 'hc.py'))
    os.chmod(tmp / 'hc', 0o755)
    (tmp / 'launch.py').write_text(FAKE_LAUNCH)
    return tmp


def run(tmp, *args, pickup='1'):
    env = dict(os.environ, AGENT_HOME=str(tmp / 'agents'), FAKE_STATE=str(tmp / 'state.json'), HC_TERMINAL_ID='t9',
               AGENT_MACHINE_REGISTRY=str(tmp / 'machines.json'), AGENT_HEAVY_HOLD_FILE=str(tmp / 'heavy-hold.json'),
               SUBSCRIPTION_SWITCH_HC=str(tmp / 'hc'), SUBSCRIPTION_SWITCH_LAUNCH=str(tmp / 'launch.py'),
               FAKE_PICKUP=pickup)
    r = subprocess.run([sys.executable, str(ENGINE), 'migrate', '--to', 'openai', '--ack-wait', '1', '--pickup-wait', '1',
                        *args], capture_output=True, text=True, env=env, timeout=120)
    check(r.returncode == 0, 'migrate exits 0: ' + r.stderr[-400:])
    return r.stdout, json.loads((tmp / 'state.json').read_text())


def test_sleep_move_excludes_only_its_native_owner():
    tmp=setup()
    state=tmp/'state.json'
    data=json.loads(state.read_text())
    for t in data['terminals']:
        t['created_ms']=20
    state.write_text(json.dumps(data))
    with patch.dict(os.environ,{'AGENT_HOME':str(tmp/'agents')}):
        m.record(address='vps/t48',source_birth=20,sleep_order='night',step='asked')
        m.record(address='vps/t4f',source_birth=9,sleep_order='old',step='asked')
    _, result=run(tmp)
    sends=[c[1] for c in result['calls'] if c[0]=='send']
    check(sends==['vps/t4f'],'ordinary migration excludes active sleep birth and admits unrelated incarnation')


def test_workers_move_one_at_a_time():
    tmp = setup()
    out, d = run(tmp)
    sends = [c[1] for c in d['calls'] if c[0] == 'send']
    check(sorted(sends) == ['vps/t48', 'vps/t4f'], 'only running Claude workers get the checkpoint: %r' % sends)
    check(all(l['role'] == 'worker' and l['on'] == 'vps' for l in d['launches']) and len(d['launches']) == 2,
          'each worker relaunches on its own machine: %r' % d['launches'])
    check(d['launches'][0]['cwd'].endswith('/wt/ios-home-bugs') and d['launches'][0]['name'] == 'ios-home-bugs-codex',
          'the successor starts in the note\'s worktree with a provider-suffixed name')
    killed = [t['address'] for t in d['terminals'] if t.get('killed')]
    check(sorted(killed) == ['vps/t48', 'vps/t4f'], 'old workers close after pickup: %r' % killed)
    order = [c[0] + ' ' + c[1] for c in d['calls'] if c[0] in ('kill',)]
    first_kill = next(i for i, c in enumerate(d['calls']) if c[0] == 'kill')
    second_launch_reads = [i for i, c in enumerate(d['calls']) if c[0] == 'read' and c[1] == 'vps/t4f']
    check(second_launch_reads and first_kill < second_launch_reads[0], 'one at a time: t48 closes before t4f moves')
    check('t1' not in sends and 'vps/t60' not in sends and 'vps/t70' not in sends and 't9' not in sends,
          'the orchestrator, finished agents, Codex agents and the caller are left alone without the flag')
    out2, d2 = run(tmp)
    check(not [c for c in d2['calls'][len(d['calls']):] if c[0] in ('send', 'kill')], 'a re-run repeats nothing')


def test_a_failed_fleet_read_keeps_the_pending_switch():
    tmp = setup()
    pending = tmp / 'agents' / 'state' / 'quota' / 'switch-pending.json'
    pending.parent.mkdir(parents=True)
    pending.write_text('{"to": "openai", "at": 1}')
    with patch.dict(os.environ, {'FAKE_LS_FAIL': '1'}):
        out, _ = run(tmp)
    check(pending.exists() and 'could not be read' in out, 'an unread fleet cleared the switch: %r' % out)
    run(tmp)
    check(not pending.exists(), 'a finished switch stays pending')


def test_orchestrator_moves_with_flag():
    tmp = setup()
    out, d = run(tmp, '--include-orchestrator')
    check(any(l['role'] == 'orchestrator' for l in d['launches']) and '[orchestrator]' in out,
          'the orchestrator moves through its role launcher with --include-orchestrator: %r' % d['launches'])
    check(next(t for t in d['terminals'] if t['address'] == 't1').get('killed'), 'the old orchestrator closes')


def test_no_pickup_or_no_ack_keeps_old_agent():
    tmp = setup()
    out, d = run(tmp, pickup='0')
    check(not [t for t in d['terminals'] if t.get('killed')] and 'did not confirm' in out,
          'no pickup: the old agents stay running and the report says so')
    tmp = setup(acks=False)
    out, d = run(tmp)
    check(not d['launches'] and 'no checkpoint ack' in out, 'no ack: nothing relaunched or closed')


def test_memory_rebalance_uses_shared_migration_and_remote_pickup():
    for mode in ('pass','no-pickup','prepare-fails','launch-fails','owner-changed','turn-changed'):
        tmp = setup()
        d = json.loads((tmp/'state.json').read_text())
        worker = dict(address='t2',agent='codex',status='working',state='live',name='project-build',
                      worktree=str(tmp/'wt'/'project'),created_ms=77,turn=1)
        Path(worker['worktree']).mkdir(parents=True)
        d['terminals'].append(worker)
        (tmp/'state.json').write_text(json.dumps(d))
        target_note = tmp/'remote'/'project'/'.context'/'resume-codex.md'
        target_note.parent.mkdir(parents=True)
        env = dict(AGENT_HOME=str(tmp/'agents'),FAKE_STATE=str(tmp/'state.json'),HC_TERMINAL_ID='t9',
                   SUBSCRIPTION_SWITCH_HC=str(tmp/'hc'),SUBSCRIPTION_SWITCH_LAUNCH=str(tmp/'launch.py'),
                   FAKE_PICKUP='0' if mode == 'no-pickup' else '1',FAKE_LAUNCH_FAIL='1' if mode == 'launch-fails' else '0')
        args = SimpleNamespace(to='openai',destination='vps',address='t2',include_orchestrator=False,
                               dry_run=False,ack_wait=1,pickup_wait=0)
        prep = dict(side_effect=ValueError('unprepared')) if mode == 'prepare-fails' else dict(return_value=str(target_note))
        with patch.dict(os.environ,env),patch.object(m,'prepare_remote_checkpoint',**prep):
            if mode in ('owner-changed','turn-changed'):
                changed = dict(worker,created_ms=88,status='done') if mode == 'owner-changed' else dict(worker,turn=2,status='done')
                with patch.object(m,'detail',side_effect=[worker,dict(worker,status='done'),changed]):
                    m.cmd_migrate(args)
            else:
                m.cmd_migrate(args)
        d = json.loads((tmp/'state.json').read_text())
        old = next(t for t in d['terminals'] if t['address'] == 't2')
        check(bool(old.get('killed')) == (mode == 'pass'),'rebalance close after confirmed pickup only: '+mode)
        if mode == 'pass':
            check(d['launches'] == [dict(role='worker',name='project-build-codex',cwd=str(target_note.parent.parent),on='vps')],
                  'same-provider rebalance did not reuse the worker launcher at the remote note')
            probes = [c for c in d['calls'] if c[0] == 'exec' and c[3:6] == ['--','test','-e']]
            check(probes and all(c[2] == 'vps' and c[6] == str(target_note)+'.picked-up' for c in probes),
                  'pickup was checked on the source instead of the successor machine')
            check(len([c for c in d['calls'] if c[0] == 'send']) == 1,'rebalance checkpointed more than one owner')


def test_pressure_rebalance_without_cost_admission_stays():
    import machine_allocator as a
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'AGENT_HOME': tmp}), \
            patch.object(m, 'terminals', return_value=[]), patch.object(m, 'progress', return_value={}), \
            patch.object(a, 'read_registry', return_value={'machines': []}), \
            patch.object(a, 'live_loads', return_value=({}, [])), patch.object(m, 'cmd_migrate') as move:
        m.quota_resume.state().mkdir(parents=True, exist_ok=True)
        m.cmd_rebalance(SimpleNamespace(dry_run=False, ack_wait=1, pickup_wait=1))
        check(not move.called, 'pressure-only rebalance started a migration without total-cost admission')


def test_tonight_rebalance_pressure_and_pins():
    import machine_allocator as a
    import worker_launch
    caps = {cap:True for cap in a.host_platform.REASONS}
    def machine(name,local=False):
        return dict(name=name,local=local,herdr=None if local else name,state='ready',boundary='personal',
                    subscriptions=[dict(agent='codex',boundary='personal')],
                    audit=dict(os='macos' if local else 'linux',capabilities=caps,
                               hardware=dict(cores=8 if local else 4,ram_gib=24 if local else 15.6,disk_free_gib=100)))
    mac, vps = machine('mac',True),machine('vps')
    load = dict(load_per_core=16/8,load5_per_core=22/8,load15_per_core=32/8,agents=12,
                mem_available_gib=5.5,ram_gib=24,swap_used_percent=11.5/13*100,
                swap_io_mib_s=13.3,cpu_idle_percent=0,steal_percent=0,psi_memory_some10=0)
    loads = dict(mac=load,vps=dict(load_per_core=3.3/4,load5_per_core=2.7/4,load15_per_core=2.8/4,
                 agents=1,mem_available_gib=11.1,ram_gib=15.6,cpu_idle_percent=50,steal_percent=0,swap_io_mib_s=0))
    term = dict(address='t2',name='build',agent='codex',status='working',state='live')
    info = dict(created_ms=77)
    receipt = dict(address='t2',created_ms=77,cwd='/dev/project-worktree',brief='Build the web feature',
                   provider='openai',needs='any')
    def select(receipt=receipt,info=info):
        return m.rebalance_candidate([mac,vps],loads,[term],{'t2':info},{'t2':receipt})
    with patch.object(worker_launch,'repo_boundary',return_value='personal'):
        check(select()['destination']=='vps','measured paging did not move the eligible project owner to remote headroom')
        catalog = '\n\n<!-- connector-catalog -->\nroute: example/xcode-account-upload'
        eligible = select(dict(receipt, brief=receipt['brief'] + catalog))
        check(eligible and eligible['destination'] == 'vps', 'catalog metadata pinned a portable worker')
        for needs in ('any', 'linux'):
            eligible = select(dict(receipt, needs=needs, brief='Review simulator logs.'))
            check(eligible and eligible['destination'] == 'vps', f'saved {needs} platform overridden by task text')
        for changed in (dict(receipt,needs='macos'),dict(receipt,needs='macos',brief='Run simulator checks'),
                        {k:v for k,v in receipt.items() if k!='needs'}, dict(receipt,needs='unknown'),
                        dict(receipt,placement_reason='credential boundary Mac-only route'),
                        dict(receipt,cwd=str(m.quota_resume.home()/'bin')),dict(receipt,created_ms=88)):
            check(select(changed) is None,'native/config/boundary/stale receipt pin was ignored')
        loads['mac']=dict(load,swap_io_mib_s=0)
        check(select() is None,'RAM 18.5/24 and swap in use 11.5/13 alone were invented into measured thrash')
        loads['mac']=load
        loads['vps']['mem_available_gib']=0.2
        check(select() is None,'a remote without memory headroom received a migration')


def test_remote_checkpoint_preserves_existing_checkout_and_owned_retry():
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        env = dict(os.environ,HOME=str(tmp/'remote'),GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_AUTHOR_NAME='Fixture',GIT_AUTHOR_EMAIL='fixture@example.invalid',
                   GIT_COMMITTER_NAME='Fixture',GIT_COMMITTER_EMAIL='fixture@example.invalid')
        def git(*args):
            return subprocess.run(['git',*map(str,args)],env=env,check=True,capture_output=True,text=True).stdout.strip()
        origin,seed = tmp/'origin.git',tmp/'seed'
        git('init','--bare',origin)
        git('init','-b','main',seed)
        (seed/'file').write_text('base')
        git('-C',seed,'add','file');git('-C',seed,'commit','-m','fixture')
        git('-C',seed,'remote','add','origin',origin)
        git('-C',seed,'push','origin','main')
        git('-C',seed,'switch','-c','feature')
        (seed/'file').write_text('feature')
        git('-C',seed,'commit','-am','fixture feature');git('-C',seed,'push','origin','feature')
        head=git('-C',seed,'rev-parse','HEAD')
        base=Path(env['HOME'])/'dev'/'project'
        base.parent.mkdir(parents=True)
        git('clone','-b','main',origin,base)
        before=git('-C',base,'rev-parse','HEAD')
        payload=dict(relative_repo='dev/project',origin=str(origin),branch='feature',head=head,key='fixture-owned',
                     note_name='resume-codex.md',note='Resume the project feature; checkpoint fixture.')
        def prepare():
            return subprocess.run([sys.executable,'-c',m.REMOTE_CHECKPOINT],input=json.dumps(payload),env=env,
                                  capture_output=True,text=True,timeout=30)
        result=prepare()
        check(result.returncode==0,'remote isolated worktree preparation failed: '+result.stderr[-300:])
        note=Path(json.loads(result.stdout)['note'])
        check(note.read_text()==payload['note'] and note.stat().st_mode & 0o777 == 0o600,'checkpoint transfer lost content or private mode')
        check(git('-C',base,'rev-parse','HEAD')==before and git('-C',base,'branch','--show-current')=='main',
              'preparation switched or reset the shared remote checkout')
        check(prepare().returncode==0,'an owned preparation could not resume after a launch failure')
        (note.parent/'rebalance-owner.json').write_text('{"key":"someone-else"}')
        check(prepare().returncode!=0 and note.exists(),'another owner target was overwritten or deleted')


def test_a_chat_started_in_the_main_checkout_saves_its_place_in_its_worktree():
    # 31 Dec 2026: a chat could not confirm its saved place, because its note lay in the worktree it works in
    with tempfile.TemporaryDirectory() as raw:
        home = Path(raw).resolve()
        env = dict(os.environ, HOME=str(home), AGENT_HOME=str(home/'.agents'), GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
                   GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')
        def git(*args):
            return subprocess.run(['git',*map(str,args)],env=env,check=True,capture_output=True,text=True).stdout.strip()
        main, tree, other = home/'dev/project', home/'dev/trees/task', home/'dev/other'
        git('init','--bare',home/'origin.git')
        for repo in (main,other):
            git('init','-b','main',repo)
            git('-C',repo,'commit','--allow-empty','-m','fixture')
        (main/'.git/info/exclude').write_text('.context/\n')
        git('-C',main,'remote','add','origin',home/'origin.git')
        git('-C',main,'worktree','add','-b','task',tree)
        git('-C',tree,'commit','--allow-empty','-m','work');git('-C',tree,'push','-u','origin','task')
        (main/'unfinished').write_text('another chat works here')
        notes = {}
        for name, folder in (('worktree',tree),('other repository',other),('no checkout',home/'loose')):
            notes[name] = folder/'.context/resume.md'
            notes[name].parent.mkdir(parents=True);notes[name].write_text('next step')
        notes['outside .context'] = tree/'resume.md'
        notes['outside .context'].write_text('next step')
        native = dict(address='t1',created_ms=7,turn=4,cwd=str(main),status=dict(state='working'))
        def ack(note, **change):
            args = SimpleNamespace(note=str(note),challenge='a'*32,birth=change.pop('asked',7))
            with patch.dict(os.environ,dict(HC_TERMINAL_ID='t1',HOME=env['HOME'],AGENT_HOME=env['AGENT_HOME'])), \
                    patch.object(m,'detail',return_value=dict(native,**change)):
                try:
                    return m.cmd_sleep_ack(args) == 0
                except (ValueError,OSError):
                    return False
        got = {name: ack(note) for name, note in notes.items()}
        notes['outside .context'].unlink()
        check(got == {name: name == 'worktree' for name in notes}, 'which note confirms a saved place: %s' % got)
        check(not ack(notes['worktree'],asked=8) and not ack(notes['worktree'],status=dict(state='idle')),
              'a wrong birth or an ended turn confirmed a saved place')
        import inspect
        code = inspect.getsource(m.note_checkout)+inspect.getsource(m.checkpoint_payload)+'\nimport json,sys\nprint(json.dumps(checkpoint_payload(*sys.argv[1:])))'
        out = subprocess.run([sys.executable,'-c',code,str(main),str(notes['worktree']),'k'],env=env,capture_output=True,text=True)
        saved = json.loads(out.stdout or '{}')
        check((saved.get('branch'),saved.get('head'),saved.get('relative_repo')) == ('task',git('-C',tree,'rev-parse','HEAD'),'dev/project'),
              'the place saved is not the worktree: %s %s' % (saved,out.stderr[-300:]))


def test_a_moved_worker_keeps_its_provider_through_the_launcher_not_the_brief():
    ran = []
    def fake(cmd, **kw):
        ran.append(cmd)
        return SimpleNamespace(returncode=0, stdout=json.dumps({'address': 'box/t9', 'provider': 'openai'}), stderr='')
    with tempfile.TemporaryDirectory() as tmp, patch.object(m, 'terminals', return_value=[]), patch.object(m, 'machine_of', return_value=''), \
            patch.object(m, 'brief', return_value='Resume the work.'), patch.object(m.subprocess, 'run', side_effect=fake), \
            patch.dict(os.environ, SUBSCRIPTION_SWITCH_LAUNCH=''):
        import worker_launch
        with patch.object(worker_launch, 'receipt_path', return_value=Path(tmp) / 'none.json'):
            (Path(tmp) / 'none.json').write_text('{}')
            got = m.launch({'address': 't1', 'name': 'w'}, {}, str(Path(tmp) / '.context' / 'resume.md'), 'openai', False, False, 'box')
    cmd = ran[-1]
    check(got == 'box/t9' and cmd[cmd.index('--required-provider') + 1] == 'openai' and cmd[-1] == 'Resume the work.',
          'a moved worker is bound by its brief text: %s' % cmd)


if __name__ == '__main__':
    for fn in (test_sleep_move_excludes_only_its_native_owner, test_workers_move_one_at_a_time,
               test_a_failed_fleet_read_keeps_the_pending_switch, test_orchestrator_moves_with_flag, test_no_pickup_or_no_ack_keeps_old_agent,
               test_memory_rebalance_uses_shared_migration_and_remote_pickup,test_tonight_rebalance_pressure_and_pins,
               test_pressure_rebalance_without_cost_admission_stays,
               test_remote_checkpoint_preserves_existing_checkout_and_owned_retry,
               test_a_chat_started_in_the_main_checkout_saves_its_place_in_its_worktree,
               test_a_moved_worker_keeps_its_provider_through_the_launcher_not_the_brief):
        fn()
    print('subscription_switch.test.py: %s' % ('FAIL (%d)' % len(FAILURES) if FAILURES else 'ok'))
    sys.exit(1 if FAILURES else 0)
