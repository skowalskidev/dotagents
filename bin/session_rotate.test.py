#!/usr/bin/env python3
"""Pins bin/session_rotate.py: a long-lived shell-hosted agent restarts in place on the SAME session id after a
checkpoint ack, a compaction and a clean exit; it confirms pickup before the rotation counts; a deferral, a missing
ack or a busy agent leaves it running; an `hc run` worker is refused; nothing is ever killed; `due` picks agents by
age or memory and skips workers, cooldowns and in-flight rotations; an isolated home never rotates real terminals.

Replays the 2026-12-21 orchestrator (t1: 378 h old, zsh-hosted) with a fake `hc` and a fake process table."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ENGINE = Path(__file__).resolve().parent / 'session_rotate.py'
sys.path.insert(0, str(ENGINE.parent))
FAILURES: list = []
SESSION = 'e9268729-6e0d-4194-8a70-9601f81114f2'

FAKE_HC = r'''
import json, os, sys
state = os.environ['FAKE_STATE']
d = json.load(open(state))
args = sys.argv[1:]
d['calls'].append(args)
def term(a): return next(t for t in d['terminals'] if t['address'] == a)
def save(): json.dump(d, open(state, 'w'))
cmd = args[0]
if cmd == 'ls':
    print(json.dumps({'terminals': [{k: t[k] for k in ('address', 'agent', 'state')} for t in d['terminals']]}))
elif cmd == 'get':
    t = term(args[1])
    print(json.dumps({'address': t['address'], 'argv': t['argv'], 'created_ms': t['birth'],
                      'foreground': {'argv': t['fg'], 'pid': t['pid']},
                      'status': {'app': t['agent'], 'state': t['status']}}))
elif cmd == 'send':
    t, text = term(args[1]), args[2]
    acks = os.path.join(os.environ['AGENT_HOME'], 'state', 'quota', 'acks')
    if text.startswith('SESSION ROTATION'):
        os.makedirs(acks, exist_ok=True)
        if t.get('ack') == 'defer':
            open(os.path.join(acks, t['address']), 'w').write('ROTATION DEFERRED live walk with Simon on PR 2383\n')
        elif t.get('ack') != 'none':
            open(os.path.join(acks, t['address']), 'w').write(
                'ROTATE-READY %s/.context/resume-rotate.md SESSION %s\n' % (t['cwd'], t['session']))
        t['status'] = 'idle'
    elif text.startswith('/compact'):
        t['compacted'] = True
        t['status'] = 'busy-forever' if t.get('compact') == 'hang' else 'idle'
    elif text in ('/exit', '/quit'):
        if t.get('exit') != 'hang':
            t['fg'] = ['/bin/zsh']
    elif text.startswith('clear && '):
        t['fg'] = ['/usr/bin/python3'] + text[len('clear && '):].split()
        t['status'] = 'idle'
    elif text.startswith('[from session-rotate]'):
        if t.get('pickup', True):
            note = text.split('touch ')[1].split('`')[0].strip("'")
            open(note, 'w').close()
elif cmd == 'read':
    print('')
elif cmd == 'wait':
    pass
elif cmd == 'exec':
    sys.exit(1)
elif cmd == 'kill':
    term(args[1])['killed'] = True
save()
'''

PS = '''  100     1   1024 15-17:49:48
  101   100 1900000 15-17:49:47
  200     1   2048    04:10:00
  201   200 300000    04:09:59
  300     1   2048 3-05:00:00
  301   300 900000 3-04:59:59
  400     1   2048    02:00:00
  401   400 1700000    01:59:59
'''


def check(ok, msg):
    if not ok:
        FAILURES.append(msg)
        print('FAIL:', msg)


def setup(**t1):
    tmp = Path(tempfile.mkdtemp(prefix='rotate-test-'))
    cwd = tmp / 'pointsgpt'
    (cwd / '.context').mkdir(parents=True)
    launcher = str(ENGINE.parent / 'claude-launch.py')
    terms = [
        dict(address='t1', agent='claude-code', state='live', status='working', argv=['/bin/zsh', '-l'], birth=11,
             fg=['/usr/bin/python3', launcher], pid=100, cwd=str(cwd), session=SESSION, **t1),
        dict(address='t17n', agent='claude-code', state='live', status='working', birth=12,
             argv=['env', 'AGENT_DELEGATED_WORKER=1', launcher], fg=['/usr/bin/python3', launcher], pid=200,
             cwd=str(cwd), session='w1'),
        dict(address='t14j', agent='claude-code', state='live', status='idle', birth=13,
             argv=['/bin/zsh', '-lic', '"$@"; exec "$0" -li'], fg=['/usr/bin/python3', launcher], pid=300,
             cwd=str(cwd), session='reviewer-1'),
        dict(address='t20', agent='codex', state='live', status='idle', birth=14, argv=['/bin/zsh', '-l'],
             fg=['/usr/bin/python3', str(ENGINE.parent / 'codex-launch.py')], pid=400, cwd=str(cwd),
             session='codex-thread-1'),
    ]
    (tmp / 'state.json').write_text(json.dumps({'terminals': terms, 'calls': []}))
    (tmp / 'hc.py').write_text(FAKE_HC)
    (tmp / 'hc').write_text('#!/bin/sh\nexec %s %s "$@"\n' % (sys.executable, tmp / 'hc.py'))
    os.chmod(tmp / 'hc', 0o755)
    (tmp / 'ps.txt').write_text(PS)
    return tmp, cwd


def env_for(tmp):
    return dict(os.environ, AGENT_HOME=str(tmp / 'agents'), FAKE_STATE=str(tmp / 'state.json'),
                SESSION_ROTATE_HC=str(tmp / 'hc'), SESSION_ROTATE_PS=str(tmp / 'ps.txt'), HC_TERMINAL_ID='t17p')


def run(tmp, *args):
    r = subprocess.run([sys.executable, str(ENGINE), *args], capture_output=True, text=True, env=env_for(tmp),
                       timeout=120)
    return r, json.loads((tmp / 'state.json').read_text())


def rows(tmp):
    path = tmp / 'agents' / 'state' / 'quota' / 'rotations.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def sent(state, address):
    return [c[2] for c in state['calls'] if c[:2] == ['send', address]]


def test_orchestrator_rotates_in_place_on_the_same_session():
    tmp, cwd = setup()
    r, state = run(tmp, 'rotate', 't1', '--ack-wait', '5', '--step-wait', '5', '--pickup-wait', '5')
    check(r.returncode == 0, 'rotation exits 0: ' + r.stdout + r.stderr[-300:])
    texts = sent(state, 't1')
    check([t.split()[0] for t in texts] == ['SESSION', '/compact', '/exit', 'clear', '[from'],
          'sends checkpoint, compact, exit, relaunch, pickup in order: %s' % [t[:20] for t in texts])
    check(texts[3] == 'clear && %s --resume %s' % (ENGINE.parent / 'claude-launch.py', SESSION),
          'relaunch resumes the SAME session id with the terminal\'s own launcher: ' + texts[3])
    check(str(cwd / '.context/resume-rotate.md') in texts[1], 'compaction focus names the checkpoint note')
    check((cwd / '.context/resume-rotate.md.picked-up').exists(), 'successor confirmed pickup')
    check([r['step'] for r in rows(tmp)] == ['asked', 'ready', 'compacted', 'exited', 'relaunched', 'confirmed'],
          'ledger walks every step: %s' % [r['step'] for r in rows(tmp)])
    check(not any(c[0] == 'kill' for c in state['calls']), 'nothing is killed')
    check(texts[4].startswith('[from session-rotate]'), 'the pickup brief is framed as an agent message, not Simon')


def test_codex_agent_resumes_its_thread():
    tmp, _ = setup()
    r, state = run(tmp, 'rotate', 't20', '--no-compact', '--ack-wait', '5', '--step-wait', '5', '--pickup-wait', '5')
    texts = sent(state, 't20')
    check(r.returncode == 0 and '/quit' in texts and not any(t.startswith('/compact') for t in texts),
          'codex exits with /quit and --no-compact skips compaction: %s' % texts)
    check(any(t.endswith('codex-launch.py resume codex-thread-1') for t in texts), 'codex resumes its thread id')


def test_deferral_leaves_the_agent_running():
    tmp, _ = setup(ack='defer')
    r, state = run(tmp, 'rotate', 't1', '--ack-wait', '5')
    texts = sent(state, 't1')
    check(r.returncode == 0 and 'deferred' in r.stdout and len(texts) == 1, 'a deferral stops after the ask: %s' % texts)
    check(rows(tmp)[-1]['step'] == 'deferred' and 'live walk' in rows(tmp)[-1]['reason'], 'deferral is recorded')


def test_no_ack_or_hung_exit_stops_without_killing():
    tmp, _ = setup(ack='none')
    r, state = run(tmp, 'rotate', 't1', '--ack-wait', '2')
    check(r.returncode == 1 and len(sent(state, 't1')) == 1 and rows(tmp)[-1]['step'] == 'stopped',
          'no ack: stopped after the ask, agent left running')
    tmp, _ = setup(exit='hang')
    r, state = run(tmp, 'rotate', 't1', '--ack-wait', '5', '--step-wait', '2')
    check(r.returncode == 1 and 'resume by typing in its shell' in r.stdout and SESSION in r.stdout,
          'hung exit prints the exact resume command: ' + r.stdout)
    check(not any(c[0] == 'kill' for c in state['calls']) and not any(t.startswith('clear') for t in sent(state, 't1')),
          'hung exit: nothing killed, nothing typed into a live agent')


def test_busy_after_compaction_does_not_exit():
    tmp, _ = setup(compact='hang')
    r, state = run(tmp, 'rotate', 't1', '--ack-wait', '5', '--step-wait', '2')
    check(r.returncode == 1 and '/exit' not in sent(state, 't1'), 'an agent still busy never gets /exit')


def test_worker_and_self_are_refused():
    tmp, _ = setup()
    r, state = run(tmp, 'rotate', 't17n')
    check(r.returncode == 1 and 'hc run worker' in r.stdout and not sent(state, 't17n'), 'hc run worker refused')
    env = dict(env_for(tmp), HC_TERMINAL_ID='t1')
    r = subprocess.run([sys.executable, str(ENGINE), 'rotate', 't1'], capture_output=True, text=True, env=env)
    check(r.returncode == 1 and 'cannot rotate itself' in r.stdout, 'a session never rotates itself in its own turn')


def test_due_by_age_or_memory_skipping_workers_and_cooldown():
    tmp, _ = setup()
    r, _ = run(tmp, 'due', '--json')
    got = {row['address']: row for row in json.loads(r.stdout)}
    check(set(got) == {'t1', 't14j', 't20'}, 'due: t1 and t14j by age, t20 by memory, worker skipped: %s' % set(got))
    check('age' in got['t1']['reason'] and got['t1']['rss_mb'] == 1855, 'children memory counted: %s' % got['t1'])
    check('memory' in got['t20']['reason'] and 'age' not in got['t20']['reason'], 't20 is due by memory only')
    run(tmp, 'rotate', 't1', '--ack-wait', '5', '--step-wait', '5', '--pickup-wait', '5')
    r, _ = run(tmp, 'due', '--json')
    check('t1' not in {row['address'] for row in json.loads(r.stdout)}, 'a just-rotated agent is in cooldown')


def test_isolated_home_never_starts_a_real_rotation():
    import importlib.util
    spec = importlib.util.spec_from_file_location('session_rotate_probe', ENGINE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    saved = {k: os.environ.get(k) for k in ('AGENT_HOME', 'SESSION_ROTATE_HC')}
    try:
        os.environ['AGENT_HOME'] = tempfile.mkdtemp(prefix='rotate-home-')
        os.environ.pop('SESSION_ROTATE_HC', None)
        mod.due = lambda: (_ for _ in ()).throw(AssertionError('due() ran in an isolated home'))
        check(mod.start_due() is None, 'isolated home: start_due is a no-op')
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def main() -> int:
    for test in (test_orchestrator_rotates_in_place_on_the_same_session, test_codex_agent_resumes_its_thread,
                 test_deferral_leaves_the_agent_running, test_no_ack_or_hung_exit_stops_without_killing,
                 test_busy_after_compaction_does_not_exit, test_worker_and_self_are_refused,
                 test_due_by_age_or_memory_skipping_workers_and_cooldown, test_isolated_home_never_starts_a_real_rotation):
        test()
    print('session_rotate: %s' % ('FAIL %d' % len(FAILURES) if FAILURES else 'ok'))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
