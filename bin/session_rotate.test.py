#!/usr/bin/env python3
"""Pins bin/session_rotate.py: a long-lived shell-hosted agent restarts in place on the SAME session id after a
nonce-bound checkpoint ack, a compaction and a clean exit, keeping its launcher flags; it counts only after the
successor touches this attempt's pickup marker; a deferral, a stale or missing ack, new input, Simon typing, a
running migration, a busy agent or a hung exit leaves it running; an `hc run` worker is refused; nothing is ever
killed; `due` picks agents by age or the agent process's own memory and skips workers, cooldowns and in-flight
attempts; a test or fixture environment never rotates real terminals.

Replays the 2026-12-21 orchestrator (t1: 378 h old, zsh-hosted) with a fake `hc` and a fake process table."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ENGINE = Path(__file__).resolve().parent / 'session_rotate.py'
sys.path.insert(0, str(ENGINE.parent))
FAILURES: list = []
SESSION = 'e9268729-6e0d-4194-8a70-9601f81114f2'

FAKE_HC = r'''
import json, os, re, sys, time
state = os.environ['FAKE_STATE']
d = json.load(open(state))
args = sys.argv[1:]
d['calls'].append(args)
def term(a): return next(t for t in d['terminals'] if t['address'] == a)
def save(): json.dump(d, open(state, 'w'))
def touch(t, status):
    t['status'], t['status_ms'], t['turn'] = status, int(time.time() * 1000) + 5, t.get('turn', 0) + 1
cmd = args[0]
if cmd == 'ls':
    print(json.dumps({'terminals': [{k: t[k] for k in ('address', 'agent', 'state')} for t in d['terminals']]}))
elif cmd == 'get':
    t = term(args[1])
    ledger = os.path.join(os.environ['AGENT_HOME'], 'state', 'quota', 'rotations.jsonl')
    recorded = os.path.exists(ledger) and '"compacted"' in open(ledger).read()
    if t.get('interject') and recorded and not t.get('interjected'):
        t['interjected'] = True
        t['turn'] = t.get('turn', 0) + 1
    print(json.dumps({'address': t['address'], 'argv': t['argv'], 'created_ms': t['birth'], 'turn': t.get('turn', 0),
                      'status_ms': t.get('status_ms', 0), 'foreground': {'argv': t['fg'], 'pid': t['pid']},
                      'status': {'app': t['agent'], 'state': t['status']}}))
elif cmd == 'send':
    t, text = term(args[1]), args[2]
    acks = os.path.join(os.environ['AGENT_HOME'], 'state', 'quota', 'acks')
    if text.startswith('SESSION ROTATION'):
        nonce = re.search(r'ATTEMPT (\w+)', text).group(1)
        os.makedirs(acks, exist_ok=True)
        if t.get('ack') == 'defer':
            open(os.path.join(acks, t['address']), 'w').write('ROTATION DEFERRED ATTEMPT %s live walk\n' % nonce)
        elif t.get('ack') == 'stale':
            note = '%s/.context/resume-rotate.md' % t['cwd']
            open(note, 'w').write('old checkpoint')
            open(os.path.join(acks, t['address']), 'w').write(
                'ROTATE-READY %s SESSION %s ATTEMPT 0ldn0nce\n' % (note, t['session']))
        elif t.get('ack') == 'ghost':
            open(os.path.join(acks, t['address']), 'w').write(
                'ROTATE-READY %s/.context/missing.md SESSION %s ATTEMPT %s\n' % (t['cwd'], t['session'], nonce))
        elif t.get('ack') != 'none':
            note = '%s/.context/resume-rotate.md' % t['cwd']
            open(note, 'w').write('checkpoint')
            open(os.path.join(acks, t['address']), 'w').write(
                'ROTATE-READY %s SESSION %s ATTEMPT %s\n' % (note, t['session'], nonce))
        touch(t, 'idle')
    elif text.startswith('/compact'):
        t['compacted'] = True
        touch(t, 'busy-forever' if t.get('compact') == 'hang' else 'idle')
    elif text in ('/exit', '/quit'):
        if t.get('exit') != 'hang':
            t['fg'] = ['/bin/zsh']
    elif text.startswith('clear && '):
        t['fg'] = ['/usr/bin/python3'] + text[len('clear && '):].split()
        touch(t, 'idle')
    elif text.startswith('[from session-rotate]'):
        if t.get('pickup', True):
            open(re.search(r"touch '?([^'`]+)'?`", text).group(1), 'w').close()
        touch(t, 'idle')
elif cmd in ('read', 'wait'):
    print('')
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
  500     1   2048    01:00:00
  501   500 400000    00:59:59
  502   501 3000000    00:30:00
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
    fg = t1.pop('fg', ['/usr/bin/python3', launcher])
    terms = [
        dict(address='t1', agent='claude-code', state='live', status='working', argv=['/bin/zsh', '-l'], birth=11,
             fg=fg, pid=100, cwd=str(cwd), session=SESSION, **t1),
        dict(address='t17n', agent='claude-code', state='live', status='working', birth=12,
             argv=['env', 'AGENT_DELEGATED_WORKER=1', launcher], fg=['/usr/bin/python3', launcher], pid=200,
             cwd=str(cwd), session='w1'),
        dict(address='t14j', agent='claude-code', state='live', status='idle', birth=13,
             argv=['/bin/zsh', '-lic', '"$@"; exec "$0" -li'], fg=['/usr/bin/python3', launcher], pid=300,
             cwd=str(cwd), session='reviewer-1'),
        dict(address='t20', agent='codex', state='live', status='idle', birth=14, argv=['/bin/zsh', '-l'],
             fg=['/usr/bin/python3', str(ENGINE.parent / 'codex-launch.py')], pid=400, cwd=str(cwd),
             session='codex-thread-1'),
        dict(address='t21', agent='claude-code', state='live', status='idle', birth=15, argv=['/bin/zsh', '-l'],
             fg=['/usr/bin/python3', launcher], pid=500, cwd=str(cwd), session='devserver-1'),
    ]
    (tmp / 'state.json').write_text(json.dumps({'terminals': terms, 'calls': []}))
    (tmp / 'hc.py').write_text(FAKE_HC)
    (tmp / 'hc').write_text('#!/bin/sh\nexec %s %s "$@"\n' % (sys.executable, tmp / 'hc.py'))
    os.chmod(tmp / 'hc', 0o755)
    (tmp / 'ps.txt').write_text(PS)
    (tmp / 'projects').mkdir()
    return tmp, cwd


def env_for(tmp):
    return dict(os.environ, AGENT_HOME=str(tmp / 'agents'), FAKE_STATE=str(tmp / 'state.json'),
                SESSION_ROTATE_HC=str(tmp / 'hc'), SESSION_ROTATE_PS=str(tmp / 'ps.txt'), HC_TERMINAL_ID='t17p',
                SESSION_ROTATE_TRANSCRIPTS=str(tmp / 'projects'))


def run(tmp, *args):
    r = subprocess.run([sys.executable, str(ENGINE), *args], capture_output=True, text=True, env=env_for(tmp),
                       timeout=120)
    return r, json.loads((tmp / 'state.json').read_text())


def fast(*extra):
    return ('--ack-wait', '3', '--step-wait', '3', '--pickup-wait', '3', *extra)


def rows(tmp):
    path = tmp / 'agents' / 'state' / 'quota' / 'rotations.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def sent(state, address):
    return [c[2] for c in state['calls'] if c[:2] == ['send', address]]


def test_orchestrator_rotates_in_place_on_the_same_session():
    tmp, cwd = setup(fg=['/usr/bin/python3', str(ENGINE.parent / 'claude-launch.py'), '--model', 'opus',
                         'old prompt text'])
    r, state = run(tmp, 'rotate', 't1', *fast())
    check(r.returncode == 0, 'rotation exits 0: ' + r.stdout + r.stderr[-300:])
    texts = sent(state, 't1')
    check([t.split()[0] for t in texts] == ['SESSION', '/compact', '/exit', 'clear', '[from'],
          'sends checkpoint, compact, exit, relaunch, pickup in order: %s' % [t[:20] for t in texts])
    want = 'clear && %s --model opus --resume %s' % (ENGINE.parent / 'claude-launch.py', SESSION)
    check(len(texts) > 3 and texts[3] == want, 'relaunch keeps flags, drops the prompt, resumes the SAME id: %s'
          % (texts[3:4],))
    check(len(texts) > 1 and str(cwd / '.context/resume-rotate.md') in texts[1], 'compaction names the note')
    nonce = rows(tmp)[0].get('nonce', '')
    check((cwd / ('.context/resume-rotate.md.%s.picked-up' % nonce)).exists(), 'this attempt\'s pickup marker')
    check([r['step'] for r in rows(tmp)] == ['asked', 'ready', 'compacted', 'exited', 'relaunched', 'confirmed'],
          'ledger walks every step: %s' % [r['step'] for r in rows(tmp)])
    check(not any(c[0] in ('kill', 'read') for c in state['calls']), 'nothing killed and the screen is never read')
    check(len(texts) > 4 and texts[4].startswith('[from session-rotate]'), 'pickup brief framed as an agent message')
    check('do not push' in texts[0] and 'push all' not in texts[0], 'checkpoint asks for no push')


def test_codex_agent_resumes_its_thread():
    tmp, _ = setup()
    r, state = run(tmp, 'rotate', 't20', *fast('--no-compact'))
    texts = sent(state, 't20')
    check(r.returncode == 0 and '/quit' in texts and not any(t.startswith('/compact') for t in texts),
          'codex exits with /quit and --no-compact skips compaction: %s' % texts)
    check(any(t.endswith('codex-launch.py resume codex-thread-1') for t in texts), 'codex resumes its thread id')


def test_deferral_leaves_the_agent_running():
    tmp, _ = setup(ack='defer')
    r, state = run(tmp, 'rotate', 't1', *fast())
    texts = sent(state, 't1')
    check(r.returncode == 0 and 'deferred' in r.stdout and len(texts) == 1, 'a deferral stops after the ask: %s' % texts)
    check(rows(tmp)[-1]['step'] == 'deferred' and 'live walk' in rows(tmp)[-1]['reason'], 'deferral is recorded')


def test_a_stale_or_missing_ack_never_counts():
    tmp, _ = setup(ack='stale')
    r, state = run(tmp, 'rotate', 't1', '--ack-wait', '2')
    check(r.returncode == 1 and len(sent(state, 't1')) == 1 and rows(tmp)[-1]['step'] == 'stopped',
          'an earlier attempt\'s ack does not count: ' + r.stdout)
    tmp, _ = setup(ack='ghost')
    r, state = run(tmp, 'rotate', 't1', *fast())
    check(r.returncode == 1 and 'does not exist' in r.stdout and len(sent(state, 't1')) == 1,
          'an ack naming a missing checkpoint stops before /compact: ' + r.stdout)


def test_hung_exit_stops_without_killing_or_typing():
    tmp, _ = setup(exit='hang')
    r, state = run(tmp, 'rotate', 't1', *fast())
    check(r.returncode == 1 and 'did not return the terminal' in r.stdout, 'hung exit stops: ' + r.stdout)
    check(not any(c[0] == 'kill' for c in state['calls']) and not any(t.startswith('clear') for t in sent(state, 't1')),
          'hung exit: nothing killed, nothing typed into a live agent')


def test_busy_or_interrupted_agent_never_gets_exit():
    tmp, _ = setup(compact='hang')
    r, state = run(tmp, 'rotate', 't1', *fast())
    check(r.returncode == 1 and '/exit' not in sent(state, 't1'), 'a compaction still running never gets /exit')
    tmp, _ = setup(interject=True)
    r, state = run(tmp, 'rotate', 't1', *fast())
    check(r.returncode == 1 and 'new input' in r.stdout and '/exit' not in sent(state, 't1'),
          'input that arrives after compaction cancels the exit: ' + r.stdout)


def test_simon_typing_or_a_migration_holds_the_exit():
    tmp, _ = setup()
    folder = tmp / 'projects' / '-Users-me-dev-project'
    folder.mkdir()
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
    (folder / (SESSION + '.jsonl')).write_text(json.dumps(
        {'type': 'user', 'sessionId': SESSION, 'uuid': 'u1', 'timestamp': stamp, 'origin': {'kind': 'human'},
         'message': {'role': 'user', 'content': 'merge 2383 when green'}}) + '\n')
    r, state = run(tmp, 'rotate', 't1', *fast())
    check(r.returncode == 1 and 'Simon typed' in r.stdout and '/exit' not in sent(state, 't1'),
          'a message Simon typed minutes ago holds the exit: ' + r.stdout)
    tmp, _ = setup()
    quota = tmp / 'agents' / 'state' / 'quota'
    quota.mkdir(parents=True)
    with open(quota / 'switch.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        r, state = run(tmp, 'rotate', 't1', *fast())
    check(r.returncode == 1 and 'migration' in r.stdout and '/exit' not in sent(state, 't1'),
          'a running subscription migration goes first: ' + r.stdout)


def test_worker_and_self_are_refused():
    tmp, _ = setup()
    r, state = run(tmp, 'rotate', 't17n')
    check(r.returncode == 1 and 'hc run worker' in r.stdout and not sent(state, 't17n'), 'hc run worker refused')
    env = dict(env_for(tmp), HC_TERMINAL_ID='t1')
    r = subprocess.run([sys.executable, str(ENGINE), 'rotate', 't1'], capture_output=True, text=True, env=env)
    check(r.returncode == 1 and 'cannot rotate itself' in r.stdout, 'a session never rotates itself in its own turn')


def test_due_by_age_or_agent_memory_skipping_workers_and_cooldown():
    tmp, _ = setup()
    r, _ = run(tmp, 'due', '--json')
    got = {row['address']: row for row in json.loads(r.stdout)}
    check(set(got) == {'t1', 't14j', 't20'}, 'due: t1 and t14j by age, t20 by memory, worker and a big dev-server '
          'grandchild skipped: %s' % set(got))
    check(got.get('t1', {}).get('rss_mb') == 1855, 'the agent process memory is measured: %s' % got.get('t1'))
    check('memory' in got.get('t20', {}).get('reason', '') and 'age' not in got.get('t20', {}).get('reason', ''),
          't20 is due by memory only')
    run(tmp, 'rotate', 't1', *fast())
    r, _ = run(tmp, 'due', '--json')
    check('t1' not in {row['address'] for row in json.loads(r.stdout)}, 'a just-rotated agent is in cooldown')
    ledger = tmp / 'agents' / 'state' / 'quota' / 'rotations.jsonl'
    ledger.write_text(json.dumps({'address': 't14j', 'step': 'compacted', 'at': int(time.time()) - 3 * 3600,
                                  'birth': 13, 'nonce': 'abcd1234'}) + '\n')
    r, _ = run(tmp, 'due', '--json')
    check('t14j' in {row['address'] for row in json.loads(r.stdout)}, 'an attempt abandoned 3 h ago is due again')


def test_isolated_home_never_starts_a_real_rotation():
    tmp, _ = setup()
    for extra in ({'HOME': str(tmp)}, {'AGENT_ALLOCATOR_HERDR_FIXTURE': 'x'}):
        env = {k: v for k, v in os.environ.items() if k not in ('AGENT_HOME', 'SESSION_ROTATE_HC')}
        env.update(extra, PATH=str(tmp) + os.pathsep + env.get('PATH', ''), FAKE_STATE=str(tmp / 'state.json'))
        r = subprocess.run([sys.executable, str(ENGINE), 'start-due'], capture_output=True, text=True, env=env,
                           timeout=60)
        calls = json.loads((tmp / 'state.json').read_text())['calls']
        check(r.returncode == 0 and 'not started' in r.stdout and not calls,
              'isolated %s: start-due spawns nothing and calls no hc: %s %s' % (list(extra), r.stdout, calls))


def main() -> int:
    for test in (test_orchestrator_rotates_in_place_on_the_same_session, test_codex_agent_resumes_its_thread,
                 test_deferral_leaves_the_agent_running, test_a_stale_or_missing_ack_never_counts,
                 test_hung_exit_stops_without_killing_or_typing, test_busy_or_interrupted_agent_never_gets_exit,
                 test_simon_typing_or_a_migration_holds_the_exit, test_worker_and_self_are_refused,
                 test_due_by_age_or_agent_memory_skipping_workers_and_cooldown,
                 test_isolated_home_never_starts_a_real_rotation):
        test()
    print('session_rotate: %s' % ('FAIL %d' % len(FAILURES) if FAILURES else 'ok'))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
