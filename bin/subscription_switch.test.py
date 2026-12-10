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

ENGINE = Path(__file__).resolve().parent / 'subscription_switch.py'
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
    print(json.dumps({'terminals': [t for t in d['terminals'] if not t.get('killed')]}))
elif cmd == 'get':
    t = next(t for t in d['terminals'] if t['address'] == args[1]); print(json.dumps(t))
elif cmd == 'send':
    t = next(t for t in d['terminals'] if t['address'] == args[1])
    if t.get('acks', True):
        t['screen'] = 'CHECKPOINTED %s/.context/resume-codex.md' % t['worktree']
elif cmd == 'read':
    t = next(t for t in d['terminals'] if t['address'] == args[1]); print(t.get('screen', ''))
elif cmd == 'exec':
    command = args[3]
    if command.startswith('test -e '):
        sys.exit(0 if os.path.exists(command[8:].strip("'")) else 1)
    sys.exit(1)
elif cmd == 'kill':
    next(t for t in d['terminals'] if t['address'] == args[1])['killed'] = True
save()
'''

FAKE_LAUNCH = r'''
import json, os, sys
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
               SUBSCRIPTION_SWITCH_HC=str(tmp / 'hc'), SUBSCRIPTION_SWITCH_LAUNCH=str(tmp / 'launch.py'),
               FAKE_PICKUP=pickup)
    r = subprocess.run([sys.executable, str(ENGINE), 'migrate', '--to', 'openai', '--ack-wait', '1', '--pickup-wait', '1',
                        *args], capture_output=True, text=True, env=env, timeout=120)
    check(r.returncode == 0, 'migrate exits 0: ' + r.stderr[-400:])
    return r.stdout, json.loads((tmp / 'state.json').read_text())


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


if __name__ == '__main__':
    for fn in (test_workers_move_one_at_a_time, test_orchestrator_moves_with_flag, test_no_pickup_or_no_ack_keeps_old_agent):
        fn()
    print('subscription_switch.test.py: %s' % ('FAIL (%d)' % len(FAILURES) if FAILURES else 'ok'))
    sys.exit(1 if FAILURES else 0)
