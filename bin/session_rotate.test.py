#!/usr/bin/env python3
"""Pins bin/session_rotate.py: a long-lived shell-hosted agent restarts in place on the SAME session id after a
nonce-bound checkpoint ack, a compaction and a clean exit, keeping its launcher flags; it counts only after the
successor touches this attempt's pickup marker; a deferral, a stale or missing ack, new input, Simon typing, a
running migration, a busy agent or a hung exit leaves it running; an `hc run` worker is refused; nothing is ever
killed; `due` picks agents by age or the agent process's own memory and skips workers, cooldowns and in-flight
attempts; a test or fixture environment never rotates real terminals. restart-all: every Claude terminal on every
machine restarts in its own terminal on its own session with the configured model and effort, the Orchestrator last;
a row is OK only from what the new process wrote; the queue and worker launches hold meanwhile.

Replays the 2026-12-21 orchestrator (t1: 378 h old, zsh-hosted) with a fake `hc` and a fake process table."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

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
    print(json.dumps({'terminals': [{k: t.get(k) for k in ('address', 'agent', 'state', 'name', 'cwd')} for t in d['terminals']]}))
elif cmd == 'machine':
    print(json.dumps({'machines': d.get('machines', [])}))
elif cmd == 'get':
    t = term(args[1])
    if time.time() < t.get('blind_until', 0):
        sys.exit(1)
    ledger = os.path.join(os.environ['AGENT_HOME'], 'state', 'quota', 'rotations.jsonl')
    recorded = os.path.exists(ledger) and '"compacted"' in open(ledger).read()
    if t.get('interject') and recorded and not t.get('interjected'):
        t['interjected'] = True
        t['turn'] = t.get('turn', 0) + 1
    print(json.dumps({'address': t['address'], 'argv': t['argv'], 'created_ms': t['birth'], 'turn': t.get('turn', 0),
                      'pid': t['pid'], 'keep': t.get('keep', False), 'labels': t.get('labels', {}),
                      'status_ms': t.get('status_ms', 0), 'foreground': {'argv': t['fg'], 'pid': t['pid']},
                      'status': {'app': t['agent'], 'state': t['status']}}))
elif cmd == 'send':
    t, text = term(args[1]), args[2]
    if os.environ.get('HC_TERMINAL_ID') and text.startswith(('/', 'clear && ')):
        text = '<hc from="%s">%s</hc>' % (os.environ['HC_TERMINAL_ID'], text)  # hc 0.1.23: wrapped, so not a command
    acks = os.path.join(os.environ['AGENT_HOME'], 'state', 'quota', 'acks')
    text = re.sub(r'^\[from session-rotate\] (?=SESSION )', '', text)
    if text.startswith('SESSION RESTART'):
        nonce = re.search(r'ATTEMPT (\w+)', text).group(1)
        if t.get('ack') == 'turn':
            touch(t, 'idle')
        elif t.get('ack') != 'none':
            os.makedirs(acks, exist_ok=True)
            if t.get('ack') == 'noted':
                os.makedirs(t['cwd'] + '/.context', exist_ok=True)
                open('%s/.context/resume-rotate-%s.md' % (t['cwd'], t['address'].replace('/', '-')), 'w').write('checkpoint')
            open(os.path.join(acks, t['address'].split('/')[-1]), 'w').write(
                'ROTATE-READY %s/.context/resume-rotate-%s.md SESSION %s ATTEMPT %s\n' % (t['cwd'], t['address'].replace('/', '-'), t['session'], nonce))
            touch(t, 'idle')
    elif text.startswith('SESSION ROTATION'):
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
        import shlex
        line = shlex.split(text[len('clear && '):])
        if t.get('dead_shell') or t.pop('drops_one', None):
            line = ['/bin/zsh']
        if t.get('dies'):
            line = ['/bin/zsh']
            t['fg'] = ['x', '--resume', t['session']]
        t['fg'] = t['fg'] if t.get('dies') else line if line == ['/bin/zsh'] else ['/usr/bin/python3'] + [a for a in line if a != 'env' and '=1' not in a]
        touch(t, 'idle')
    elif text.startswith('[from session-rotate]') and t.get('swallows', 0) > 0:
        t['swallows'] -= 1
    elif text.startswith('[from session-rotate]'):
        if t.get('pickup', True) and 'touch' in text:
            open(re.search(r"touch '?([^'`]+)'?`", text).group(1), 'w').close()
        touch(t, 'idle')
elif cmd == 'read':
    print(term(args[1]).get('screen', ''))
elif cmd == 'wait':
    print('')
elif cmd == 'exec':
    sys.exit(1)
elif cmd == 'keep':
    if term(args[1]).get('no_keep') and '--off' not in args:
        sys.exit(1)
    term(args[1])['keep'] = '--off' not in args
elif cmd == 'interrupt':
    touch(term(args[1]), 'idle')
elif cmd == 'kill':
    term(args[1])['killed'] = True
save()
'''

# The restart-all machine probe: machine name, then the query.
FAKE_PROBE = r'''
import json, os, sys
state = os.environ['FAKE_STATE']
d = json.load(open(state))
machine, q = sys.argv[1], json.loads(sys.argv[2])
mine = [t for t in d['terminals'] if (t['address'].split('/')[0] if '/' in t['address'] else '') == machine]
d['probes'] = d.get('probes', []) + [[machine, q]]
if q['mode'] == 'facts':
    out = {'installed': '2.1.355', 'home': '/home/x', 'update': 'ok', 'outside': d.get('outside', []) if not machine else [],
           'sessions': {str(t['pid']): {'pid': t['pid'], 'session': t['session'], 'version': '2.1.331', 'busy': t.get('busy', False),
                                         'home': t.get('home')}
                        for t in mine if t['fg'] != ['/bin/zsh'] and t['pid'] in q['pids']}}
elif q['mode'] == 'stop':
    t = next(t for t in mine if (t['session'] == q['session'] if q.get('again') else t['pid'] == q['root']))
    d['again'] = d.get('again', 0) + bool(q.get('again'))
    t['held'] = os.path.exists(os.path.join(os.environ['AGENT_HOME'], 'state', 'quota', 'restart-all.json'))
    if not q.get('again'):
        t['stopped'], t['at_stop'] = q['kill'], dict(status=t['status'], keep=t.get('keep', False))
    if t.get('gone'):
        out = {'refused': True, 'error': 'the terminal no longer runs session'}
    elif t.get('cut') and not q.get('again') and t['fg'] == ['/bin/zsh']:
        out = {'refused': True, 'error': 'the terminal no longer runs session'}   # the first stop did reach it
    elif t.get('cut') and not q.get('again'):
        import time
        t['fg'], t['blind_until'], out = ['/bin/zsh'], time.time() + t['cut'], {'error': 'connection lost'}
    elif t.get('unreached'):
        out = {'error': 'connection lost'}
    elif t.get('lost') and not q.get('again'):
        t['fg'], out = ['/bin/zsh'], {'error': 'connection lost'}
    else:
        t['fg'], out = ['/bin/zsh'], {'now': 100.0, 'size': 7}
else:
    t = next(t for t in mine if t['session'] == q['session'])
    if t.get('dies'):
        t['fg'], t['agent'] = ['/bin/zsh'], None
    out = {} if t.get('dies') else t.get('answer', {'version': '2.1.355', 'model': 'claude-opus-5-6', 'effort': 'high'})
json.dump(d, open(state, 'w'))
print(json.dumps(out))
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
    cwd = tmp / 'acme'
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
    (tmp / 'probe.py').write_text(FAKE_PROBE)
    (tmp / 'projects').mkdir()
    (tmp / 'catalog').mkdir()
    (tmp / 'catalog' / 'a-cc.json').write_text(json.dumps({'catalog': {'config': {'models': [
        {'id': 'claude-%s' % m, 'short_name': m} for m in ('opus-5-6', 'opus-5-5', 'sonnet-5-6', 'haiku-4-5-20251001')]}}}))
    return tmp, cwd


def env_for(tmp):
    return dict(os.environ, AGENT_HOME=str(tmp / 'agents'), FAKE_STATE=str(tmp / 'state.json'),
                SESSION_ROTATE_HC=str(tmp / 'hc'), SESSION_ROTATE_ACK_END_S='0.1', SESSION_ROTATE_PROBE=str(tmp / 'probe.py'),
                SESSION_ROTATE_PS=str(tmp / 'ps.txt'), HC_TERMINAL_ID='t17p',
                SESSION_ROTATE_TRANSCRIPTS=str(tmp / 'projects'), SESSION_ROTATE_VERIFY_S='2',
                SESSION_ROTATE_LOCK_WAIT_S='1', SESSION_ROTATE_TAKEN_S='2', CLAUDE_MODEL_CATALOG_DIR=str(tmp / 'catalog'),
                AGENT_IDENTITY_FILE=str(tmp / 'identity.local.json'))  # never this machine's own profiles


def run(tmp, *args):
    r = subprocess.run([sys.executable, str(ENGINE), *args], capture_output=True, text=True, env=env_for(tmp),
                       timeout=120)
    return r, json.loads((tmp / 'state.json').read_text())


def fast(*extra):
    # A met step returns at once, so a long wait costs nothing and holds under load; hang() is for steps that never come.
    return ('--ack-wait', '30', '--step-wait', '30', '--pickup-wait', '30', *extra)


def hang():
    return ('--ack-wait', '30', '--step-wait', '3', '--pickup-wait', '3')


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
    check([t.split()[0] for t in texts] == ['[from', '/compact', '/exit', 'clear', '[from'],
          'sends checkpoint, compact, exit, relaunch, pickup in order: %s' % [t[:20] for t in texts])
    want = 'clear && %s --model opus --effort high --resume %s' % (ENGINE.parent / 'claude-launch.py', SESSION)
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


def test_a_dropped_relaunch_is_typed_once_more():
    tmp, _ = setup(drops_one=True)
    r, state = run(tmp, 'rotate', 't1', '--ack-wait', '30', '--step-wait', '3', '--pickup-wait', '30')
    typed = [t for t in sent(state, 't1') if t.startswith('clear && ')]
    check(r.returncode == 0 and len(typed) == 2 and typed[0] == typed[1], 'a lost Enter left the agent down: %s %s' % (r.stdout, typed))


def test_a_swallowed_first_message_is_sent_once_more_only_into_an_empty_prompt():
    """2026-12-24: two resumed Codex sessions lost their first input, the prompt stood empty and no turn started."""
    footer = '\n\n  Model high - ~/project\n  ? for shortcuts'
    for swallows, screen, sends, code in ((1, 'older output\n\n› Ask Codex to do anything' + footer, 2, 0),
                                          (5, 'older output\n\n› Ask Codex to do anything' + footer, 2, 1),
                                          (5, 'older output\n\n› half a sentence somebody typed' + footer, 1, 1),
                                          (0, '› Ask Codex to do anything' + footer, 1, 0)):
        tmp, _ = setup()
        state = json.loads((tmp / 'state.json').read_text())
        next(t for t in state['terminals'] if t['address'] == 't20').update(swallows=swallows, screen=screen)
        (tmp / 'state.json').write_text(json.dumps(state))
        r, state = run(tmp, 'rotate', 't20', '--no-compact', '--ack-wait', '30', '--step-wait', '30', '--pickup-wait', '3')
        briefs = [t for t in sent(state, 't20') if t.startswith('[from session-rotate]') and 'SESSION ROTATION' not in t]
        check((len(briefs), r.returncode) == (sends, code) and len(set(briefs)) == 1,
              'swallowed %d with %r: %d sends, exit %d: %s' % (swallows, screen[:45], len(briefs), r.returncode, r.stdout[-200:]))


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
    r, state = run(tmp, 'rotate', 't1', *hang())
    check(r.returncode == 1 and 'did not return the terminal' in r.stdout, 'hung exit stops: ' + r.stdout)
    check(not any(c[0] == 'kill' for c in state['calls']) and not any(t.startswith('clear') for t in sent(state, 't1')),
          'hung exit: nothing killed, nothing typed into a live agent')


def test_busy_or_interrupted_agent_never_gets_exit():
    tmp, _ = setup(compact='hang')
    r, state = run(tmp, 'rotate', 't1', *hang())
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


def fleet_state(tmp, **worker):
    """The orchestrator, one Mac worker on Sonnet, one idle and one Codex terminal, plus a remote worker."""
    path = tmp / 'state.json'
    state = json.loads(path.read_text())
    by = {t['address']: t for t in state['terminals']}
    by['t1']['labels'] = {'role': 'orchestrator'}
    by['t17n'].update(name='build-it', fg=['/usr/bin/python3', str(ENGINE.parent / 'claude-launch.py'), '--model',
                                           'claude-sonnet-5-5', 'the brief'],
                      answer={'version': '2.1.355', 'model': 'claude-sonnet-5-6', 'effort': 'high'})
    remote = dict(by['t17n'], address='box/t9', name='far', pid=900, session='far-1', birth=16, status='idle',
                  argv=['env', 'AGENT_DELEGATED_WORKER=1', 'AGENT_CLAUDE_FIRST_TASK=x:y', 'PROFILE=a', '/r/claude-launch.py',
                        'brief'], fg=['/usr/bin/python3', '/r/claude-launch.py', 'brief'])
    remote.pop('answer')
    by['t17n'].update(worker)
    state['terminals'] = [*by.values(), remote]
    state['machines'] = [{'name': 'box', 'state': 'connected'}, {'name': 'down', 'state': 'needs_login'}]
    path.write_text(json.dumps(state))


def restart(tmp, *args):
    """restart-all against the fakes; a file lock keeps their concurrent state writes whole."""
    for file in (tmp / 'hc.py', tmp / 'probe.py'):
        text = file.read_text()
        if 'LOCK_EX' not in text:
            file.write_text("import fcntl, os\nlock = open(os.environ['FAKE_STATE'] + '.lock', 'a')\n"
                            "fcntl.flock(lock, fcntl.LOCK_EX)\n" + text)
    r, state = run(tmp, 'restart-all', *args)
    return r, state, {t['address']: t for t in state['terminals']}


def test_restart_all_covers_every_machine_in_place():
    tmp, _ = setup()
    fleet_state(tmp)
    found = json.loads((tmp / 'state.json').read_text())
    next(t for t in found['terminals'] if t['address'] == 't17n')['home'] = '/home/x/.claude-side'
    (tmp / 'state.json').write_text(json.dumps(found))
    r, state, by = restart(tmp, '--foreground', '--grace', '30')
    check(r.returncode == 1 and '5 of 5 Claude terminals' in r.stdout.splitlines()[0] and 'down: machine needs_login'
          in r.stdout.splitlines()[0], 'all five verified, the gap in the headline: ' + r.stdout + r.stderr[-400:])
    typed = {a: next((x for x in sent(state, a) if x.startswith('clear && ')), '') for a in by}
    check('--model opus --effort high --resume %s' % SESSION in typed['t1'] and '/sk:orchestrator-status [from session-rotate]'
          in typed['t1'], 'the Orchestrator resumes its session with its role skill: ' + typed['t1'][:200])
    check('AGENT_DELEGATED_WORKER=1' in typed['t17n'] and '--model sonnet ' in typed['t17n'] and 'the brief' not in
          typed['t17n'], 'a worker keeps its tier on the current release and drops its old prompt: ' + typed['t17n'][:200])
    check('CLAUDE_CONFIG_DIR=/home/x/.claude-side ' in typed['t17n'] and 'CLAUDE_CONFIG_DIR' not in typed['box/t9'],
          'a session resumes on the login folder it was found in: ' + typed['t17n'][:200])
    check('PROFILE=a' in typed['box/t9'] and 'FIRST_TASK' not in typed['box/t9'] and '/r/claude-launch.py' in typed['box/t9'],
          'a remote worker keeps its own environment and launcher: ' + typed['box/t9'][:200])
    check(by['t17n']['stopped'] and by['t17n']['at_stop'] == {'status': 'idle', 'keep': True} and not by['t17n']['keep'],
          'a working hc run worker rests, is kept, killed, revived, then unkept: %s' % by['t17n'].get('at_stop'))
    check(by['t1']['stopped'] is False, 'a shell-hosted agent gets a plain signal, its shell stays')
    stops = [q['session'] for _, q in state['probes'] if q['mode'] == 'stop']
    check(stops[-1] == SESSION and len(stops) == 5, 'the Orchestrator goes last: %s' % stops)
    check(not sent(state, 't20') and 'Codex' in r.stdout, 'a Codex terminal is named and left alone')
    check('down: machine needs_login' in r.stdout, 'an unreachable machine is named')
    check(all(by[a]['held'] for a in ('t1', 't17n', 'box/t9')) and
          not (tmp / 'agents/state/quota/restart-all.json').exists(), 'the queue hold spans the restart only')
    check(not any(c[0] in ('kill', 'read') for c in state['calls']), 'no terminal closed, no screen read')
    check(any('restart-all finished: 5 of 5' in x for x in sent(state, 't1')), 'the Orchestrator gets the result')


def test_restart_all_reports_only_what_the_new_process_wrote():
    tmp, _ = setup()
    fleet_state(tmp, answer={})
    state = json.loads((tmp / 'state.json').read_text())
    for t in state['terminals']:
        if t['address'] == 't14j':
            t['answer'] = {'version': '2.1.331', 'model': 'claude-opus-5-5', 'effort': 'medium'}
        if t['address'] == 'box/t9':
            t['gone'] = True
    (tmp / 'state.json').write_text(json.dumps(state))
    r, state, by = restart(tmp, '--foreground', '--grace', '30', '--only', 't17n,t14j,far,t21')
    line = {a: next((x for x in r.stdout.splitlines() if x.startswith('| %s |' % a)), '') for a in by}
    check(r.returncode == 1 and '1 of 4' in r.stdout, 'one of four verified: ' + r.stdout)
    check('CHECK: no reply' in line['t17n'], 'a relaunch with no answer is never called restarted: ' + line['t17n'])
    check('version 2.1.331' in line['t14j'] and 'effort medium, wanted high' in line['t14j'], 'mismatches named: ' + line['t14j'])
    check('FAILED' in line['box/t9'] and not any(x.startswith('clear') for x in sent(state, 'box/t9')),
          'a terminal whose session changed is left running: ' + line['box/t9'])
    check(not sent(state, 't1'), '--only touches nothing else')
    check(not by['box/t9'].get('keep'), 'a refused stop leaves no keep mark behind')


def test_restart_all_interrupts_after_the_grace_and_finishes_a_stranded_terminal():
    tmp, _ = setup()
    fleet_state(tmp, ack='none', dead_shell=True)
    r, state, by = restart(tmp, '--foreground', '--grace', '2', '--relaunch-wait', '2', '--only', 't17n')
    check(['interrupt', 't17n'] in state['calls'], 'an agent that never rests is interrupted, not deferred')
    check(r.returncode == 1 and 'the relaunch did not start' in r.stdout and 'type in its shell: `clear && env' in r.stdout,
          'a dead relaunch prints the exact command: ' + r.stdout)
    for t in state['terminals']:
        t.pop('dead_shell', None)
        if t['address'] == 't17n':
            t['agent'] = None
    (tmp / 'state.json').write_text(json.dumps(state))
    r, state, by = restart(tmp, '--foreground', '--only', 't17n')
    check(r.returncode == 0 and '| t17n | build-it | finish |' in r.stdout, 'a re-run finishes it: ' + r.stdout)
    for t in state['terminals']:
        if t['address'] == 't17n':
            t['fg'], t['agent'] = ['/bin/zsh'], None
    (tmp / 'state.json').write_text(json.dumps(state))
    r, _, _ = restart(tmp, '--dry-run')
    check('t17n' not in r.stdout, 'an agent closed after its restart is never brought back: ' + r.stdout)


def test_restart_all_recovers_a_lost_stop_answer_and_a_relaunch_that_dies():
    tmp, _ = setup()
    fleet_state(tmp, lost=True)
    r, state, by = restart(tmp, '--foreground', '--grace', '30', '--only', 't17n')
    check(r.returncode == 0 and '| OK |' in r.stdout and state['again'] == 1,
          'a stop whose answer was lost is asked again, then resumed: ' + r.stdout)
    tmp, _ = setup()
    fleet_state(tmp, dies=True)
    r, state, by = restart(tmp, '--foreground', '--grace', '30', '--only', 't17n')
    check(r.returncode == 1 and 'Claude exited after the relaunch' in r.stdout and 'type in its shell' in r.stdout,
          'a relaunch that dies names its command: ' + r.stdout)
    for t in state['terminals']:
        t.pop('dies', None)
    (tmp / 'state.json').write_text(json.dumps(state))
    r, state, by = restart(tmp, '--foreground', '--only', 't17n')
    check(r.returncode == 0 and '| finish |' in r.stdout, 'and a re-run finishes it: ' + r.stdout)
    texts = [x for x in sent(state, 't17n') if x.startswith('clear')]
    r, state = run(tmp, 'rotate', 't17n', '--dry-run')
    check(len(texts) == 2, 'typed once per run: %s' % len(texts))
    import session_rotate
    row = {'address': 't17n', 'birth': 12, 'at': 1}
    ledger = tmp / 'agents/state/quota/rotations.jsonl'
    with ledger.open('a') as fh:
        fh.write(json.dumps(dict(row, step='asked')) + '\n')
    code = 'import sys; sys.path.insert(0, %r); import session_rotate as s; print(s.latest()["t17n"]["env"])' % str(ENGINE.parent)
    out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env_for(tmp)).stdout
    check('AGENT_DELEGATED_WORKER=1' in out, 'a later rotation row keeps the worker environment: ' + out)


def test_restart_all_checkpoints_idle_background_work_and_reports_every_end():
    tmp, _ = setup()
    fleet_state(tmp)
    state = json.loads((tmp / 'state.json').read_text())
    for t in state['terminals']:
        t['busy'] = t['address'] in ('t14j', 't21')
        if t['address'] == 't21':
            t['status'] = 'blocked'
        if t['address'] == 't14j':
            t['answer'] = {'version': '2.1.355', 'model': 'claude-opus-5-5', 'effort': 'high'}
    (tmp / 'state.json').write_text(json.dumps(state))
    r, state, by = restart(tmp, '--foreground', '--grace', '30', '--only', 't14j,t21')
    check(sent(state, 't14j')[0].startswith('[from session-rotate] SESSION RESTART') and 'resume-rotate-t14j.md' in r.stdout + ' '.join(sent(state, 't14j')),
          'an idle agent with background work writes its own checkpoint: %s' % sent(state, 't14j')[:1])
    check(sent(state, 't21')[0].startswith('clear && '), 'an open dialog is never typed into: %s' % sent(state, 't21')[:1])
    check('model claude-opus-5-5, newest claude-opus-5-6' in r.stdout, 'an old release everywhere is no success: ' + r.stdout)
    r, _, _ = restart(tmp, '--foreground', '--only', 'typo')
    check(r.returncode == 1 and 'typo: not found' in r.stdout.splitlines()[0], 'a mistyped name is no success: ' + r.stdout)
    r, _, _ = restart(tmp, '--foreground', '--model', 'gpt')
    check(r.returncode == 2 and 'unknown model' in r.stdout, 'an unknown model is refused: ' + r.stdout)
    with open(tmp / 'agents/state/quota/switch.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        env = dict(env_for(tmp), HC_TERMINAL_ID='t1')
        hold = tmp / 'agents/state/quota/restart-all.json'
        hold.write_text('{"until": 9e12}')
        r = subprocess.run([sys.executable, str(ENGINE), 'restart-all', '--foreground'], capture_output=True, text=True, env=env)
        check(hold.exists(), 'a refused second run never lifts the first run\'s hold')
        hold.unlink()
    state = json.loads((tmp / 'state.json').read_text())
    check(r.returncode == 1 and any('nothing was restarted' in x for x in sent(state, 't1')),
          'a run that could not start tells its caller: ' + r.stdout)


def test_restart_all_finds_a_claude_herdr_does_not_label():
    """2026-12-25: a worker started through `env` was listed as app "env" with no state, and the restart passed it by."""
    launched = dict(agent='env', status=None, session='5e55-build-it', argv=['env', 'AGENT_DELEGATED_WORKER=1', '/r/claude-launch.py', '--model', 'opus', 'brief'],
                    fg=['/usr/bin/python3', '/r/claude-launch.py', '--model', 'opus', 'brief'], answer={'version': '2.1.355', 'model': 'claude-opus-5-6', 'effort': 'high'})
    tmp, _ = setup()
    fleet_state(tmp, **launched, ack='noted')
    r, state, _ = restart(tmp, '--dry-run')
    check('6 Claude' not in r.stdout and 't17n build-it: worker, state not shown by Herdr, Claude' in r.stdout
          and not any(c[0] in ('send', 'keep') for c in state['calls']), 'the preview names it and its unknown state: ' + r.stdout)
    r, state, by = restart(tmp, '--foreground', '--grace', '30', '--only', 'build-it')
    check(r.returncode == 0 and '| t17n | build-it | worker |' in r.stdout and 'SESSION RESTART' in sent(state, 't17n')[0]
          and by['t17n']['stopped'], 'it is asked first, then restarted once it answered: ' + r.stdout)
    tmp, _ = setup()
    fleet_state(tmp, **launched, ack='turn')
    r, state, by = restart(tmp, '--foreground', '--grace', '30', '--only', 't17n')
    check(r.returncode == 0 and by['t17n']['stopped'], 'a turn seen to end after the ask is an answer too: ' + r.stdout)
    tmp, _ = setup()
    fleet_state(tmp, **launched, ack='none')
    r, state, by = restart(tmp, '--foreground', '--grace', '2', '--only', 't17n')
    check(r.returncode == 1 and 'left running' in r.stdout and not any(q['mode'] == 'stop' for _, q in state['probes'])
          and not any(c[0] == 'interrupt' for c in state['calls']) and 'The restart did not happen' in sent(state, 't17n')[-1],
          'without an answer it may be busy: never stopped, never interrupted, told to carry on: ' + r.stdout)
    tmp, _ = setup()
    fleet_state(tmp, **dict(launched, fg=['/bin/zsh']))
    r, _, _ = restart(tmp, '--dry-run')
    check('t17n' not in r.stdout, 'a terminal whose Claude ended is no Claude terminal: ' + r.stdout)
    tmp, _ = setup()
    fleet_state(tmp, **dict(launched, argv=['env', 'A=1', 'python3', 'watch.py'], fg=['python3', 'watch.py']))
    r, _, _ = restart(tmp, '--dry-run')
    check('t17n' not in r.stdout, 'another program without a label stays out: ' + r.stdout)


def test_a_restart_that_does_not_happen_sends_the_agent_back_to_work():
    for case in ({'gone': True}, {'no_keep': True}, {'unreached': True}):
        tmp, _ = setup()
        fleet_state(tmp, **case)
        r, state, by = restart(tmp, '--foreground', '--grace', '30', '--only', 't17n')
        texts = sent(state, 't17n')
        check(r.returncode == 1 and 'FAILED' in r.stdout and 'restart did not happen' in texts[-1]
              and not any(x.startswith('clear') for x in texts), '%s: the agent is told to continue: %s' % (case, [x[:60] for x in texts]))
        check(not by['t17n'].get('keep') and 'type in its shell' not in r.stdout,
              '%s: no keep mark and no shell command for a running agent: %s' % (case, r.stdout))


def test_a_stop_whose_answer_is_lost_is_never_called_left_running():
    os.environ['SESSION_ROTATE_SHELL_WAIT_S'] = '3'
    try:
        tmp, _ = setup()
        fleet_state(tmp, cut=4)     # the link is back while the second try waits
        r, state, by = restart(tmp, '--foreground', '--only', 't17n')
        check(r.returncode == 0 and '| OK |' in r.stdout and not by['t17n'].get('keep') and by['t17n']['fg'] != ['/bin/zsh'],
              'a stopped worker is relaunched although the second stop is refused: ' + r.stdout)
        tmp, _ = setup()
        fleet_state(tmp, cut=9999)  # the link stays down
        r, state, by = restart(tmp, '--foreground', '--only', 't17n')
        check(r.returncode == 1 and 'left running' not in r.stdout and 'type in its shell' in r.stdout and by['t17n'].get('keep')
              and rows(tmp)[-1]['step'] == 'stopped', 'unreadable: kept, recoverable and its command named: ' + r.stdout)
        by['t17n'].update(blind_until=0, cut=0)
        (tmp / 'state.json').write_text(json.dumps(state))
        r, state, by = restart(tmp, '--foreground', '--only', 't17n')
        check(r.returncode == 0 and '| finish |' in r.stdout and not by['t17n'].get('keep'), 'a rerun finishes it: ' + r.stdout)
    finally:
        del os.environ['SESSION_ROTATE_SHELL_WAIT_S']


def test_an_error_after_the_relaunch_never_says_it_did_not_happen():
    import session_rotate as s
    calls = []

    def fake_hc(*args, **kw):
        calls.append(args)
        if args[:1] == ('keep',) and '--off' in args and len([c for c in calls if '--off' in c]) == 1:
            raise OSError('link lost')
        return subprocess.CompletedProcess(args, 0, '', '')
    info = dict(address='t5', state='live', created_ms=3, pid=9, foreground={'argv': ['claude']}, argv=[], status={'state': 'working'})
    shell = dict(info, foreground={'argv': ['/bin/zsh']})
    seen = iter([info, info, shell, shell])
    target = dict(address='t5', name='w', machine=None, last={}, role='', method='worker', session='s1', busy=False, pid=7,
                  keep=False, installed='')
    with patch.multiple(s, hc=fake_hc, detail=lambda a: next(seen, info), quiesce=lambda *a: '', record=lambda **k: None,
                        type_relaunch=lambda *a: True, probe=lambda *a, **k: {'now': 1.0, 'size': 1}):
        row = s.restart_one(target)
    check(row['verdict'] == 'FAILED' and 'link lost' in row['why'] and 'command' not in row, 'named as an error: %s' % row)
    check(not [c for c in calls if c[0] == 'send'] and calls[-1] == ('keep', 't5', '--off'),
          'the restarted session is told nothing and its keep mark is retried: %s' % calls)


def test_a_restart_never_loosens_a_restricted_session():
    import session_rotate as s
    args = ['--tools', 'Read', 'Grep', '--disallowedTools', 'Bash(git push:*)', '--settings', '{"a": 1}', '--mcp-config', 'x.json',
            '--strict-mcp-config', '--permission-mode=plan', '--resume', 'old-id', 'the brief']
    check(s.split_flags(args) == (args[:-3], []), 'every limit is carried, resume and prompt are not: %s' % (s.split_flags(args),))
    check(s.split_flags(['--sandbox', 'read-only', 'go'], 'codex') == (['--sandbox', 'read-only'], []), 'codex keeps its sandbox')
    tmp, _ = setup(fg=['/usr/bin/python3', str(ENGINE.parent / 'claude-launch.py'), '--new-limit', 'x'])
    fleet_state(tmp)
    r, state, _ = restart(tmp, '--foreground', '--only', 't1')
    check(r.returncode == 1 and 'started with --new-limit' in r.stdout.splitlines()[0] and not sent(state, 't1'),
          'an unknown option refuses the restart by name: ' + r.stdout)
    r, state = run(tmp, 'rotate', 't1', *fast())
    check(r.returncode == 1 and '--new-limit' in r.stdout and not sent(state, 't1'), 'and the rotation: ' + r.stdout)
    for fg in (['/x/claude/versions/2.1.355', '--new-limit', 'x'], ['claude', '--new-limit', 'x']):
        tmp, _ = setup(fg=fg)
        r, state = run(tmp, 'rotate', 't1', *fast())
        check(r.returncode == 1 and '--new-limit' in r.stdout and not sent(state, 't1'), 'without the launcher too: ' + r.stdout)


def test_a_rotation_left_at_its_shell_is_finished_on_the_right_home():
    import session_rotate as s
    import typed_messages
    check(s.shell_join(['env', 'A=b c', '~/.agents/bin/claude-launch.py']) == "env 'A=b c' ~/.agents/bin/claude-launch.py",
          'the remote shell expands its own home')
    info = dict(argv=['/bin/bash'], foreground={'argv': ['claude']}, address='box/none')
    check(s.relaunch_argv(info, 'claude-code', 'sid')[0] == '~/.agents/bin/claude-launch.py', 'no path of this machine is typed')
    for text in (s.instruction('t1', 'ab12'), s.checkpoint_ask('t1', 'ab12', 9),
                 '<command-name>/compact</command-name><command-args>%s</command-args>' % s.compact_focus('/n.md').split(' ', 1)[1]):
        check(not typed_messages.own_text(text), 'a rotation text never counts as typed by Simon: ' + text[:60])
    tmp, _ = setup()
    fleet_state(tmp, agent=None, fg=['/bin/zsh'])
    quota = tmp / 'agents/state/quota'
    quota.mkdir(parents=True)
    (quota / 'rotations.jsonl').write_text(json.dumps(dict(
        address='t17n', step='exited', at=int(time.time()), birth=12, agent='claude-code', session='w1', note='/n.md',
        command='clear && ~/.agents/bin/claude-launch.py --model sonnet --effort high --resume w1')) + '\n')
    r, state, _ = restart(tmp, '--foreground', '--only', 't17n')
    check(r.returncode == 0 and '| finish |' in r.stdout and '[from session-rotate]' in sent(state, 't17n')[-1],
          'a rotation that stopped after /exit is finished: ' + r.stdout)


def test_restart_all_keeps_its_results_when_the_second_scan_fails():
    import session_rotate as s
    tmp = Path(tempfile.mkdtemp(prefix='drive-test-'))
    calls, rows, notes = [], [], []
    boss = dict(address='t1', name='-', role='orchestrator', machine=None, session='s1', info={'cwd': '/r'}, last={})

    def fleet(only, update=False):
        calls.append(update)
        if not update:
            raise subprocess.TimeoutExpired('hc', 60)
        return [boss, dict(address='t2', name='w', role=None)], []
    with patch.multiple(s, fleet=fleet, restart_hold=lambda: tmp / 'hold', restart_one=lambda t, *a, **k: dict(
            address=t['address'], name=t['name'], method='shell', verdict='OK', why='', model='claude-opus-5-6'),
            isolated=lambda: False, observer_root=lambda sid, cwd: cwd + '/' + sid,
            rearm_observer=lambda *a: 'observer dead ' + ' '.join(a)):
        s.drive(rows, notes, None, '', 1, '', tmp / 'report.md', 1)
    check([r['address'] for r in rows] == ['t2', 't1'] and 'second scan failed' in notes[0],
          'a failed second scan still restarts the Orchestrator and is named: %s %s' % (rows, notes))
    check(rows[1]['verdict'] == 'CHECK' and rows[1]['why'] == 'observer dead t1 s1 /r/s1',
          'an Orchestrator without a live observer is not OK: %s' % rows[1])


def test_observer_counts_as_live_only_after_a_new_reading():
    import machine_allocator as alloc
    import scheduled_tasks
    import session_rotate as s
    base = Path(tempfile.mkdtemp(prefix='observer-test-')).resolve()
    folder = base / ('a' * 64)
    folder.mkdir()
    (base / 'observation-owner').write_text(folder.name)
    log, ran, killed = base / 'log.jsonl', [], []
    old = dict(watch='b' * 32, parent='t1', birth=1, started=True, ended=5)
    new = dict(watch='c' * 32, parent='t1', birth=1, started=True)

    def reading(watch, result):
        with log.open('a') as fh:
            fh.write(json.dumps(dict(t='observation-event', watch=watch, result=result, epoch=time.time() + 1)) + '\n')

    def fake_run(argv, **kw):
        ran.append((argv[2] if 'fleet-notify' in argv else argv[2:4], kw['env'].get('HC_TERMINAL_ID'),
                    'AGENT_DELEGATED_WORKER' in kw['env']))
        if 'fleet-notify' in argv and works:
            (folder / 'observation.json').write_text(json.dumps(new))
            reading('c' * 32, 'pass')
        elif 'fleet-notify' in argv:
            reading('b' * 32, 'pass')      # the ended watch
            reading('c' * 32, 'unknown')   # a sampler that can read nothing
    with patch.multiple(s, terminals=lambda: [dict(address='t9', name='obs-' + 'b' * 16), dict(address='t8', name='x')],
                        hc=lambda *a, **k: killed.append(a), OBSERVER_WAIT_S=3), \
            patch.object(alloc, 'event_leader', return_value=True), \
            patch.object(alloc, 'event_session', return_value=(base, folder)), \
            patch.object(scheduled_tasks, 'native_parent', return_value={'address': 't1'}), \
            patch.object(s.subprocess, 'run', side_effect=fake_run), \
            patch.dict(os.environ, {'AGENT_ORCHESTRATOR_LOG': str(log), 'AGENT_DELEGATED_WORKER': '1'}):
        for works in (False, True):
            log.write_text('{}\n')
            (folder / 'observation.json').write_text(json.dumps(old))
            why = s.rearm_observer('t1', 'sid', str(base))
            check(bool(why) != works, 'live only with a new reading from the current watch (%s): %s' % (works, why))
    check(killed == [('kill', 't9')] * 2, 'only the ended observer is stopped: %s' % killed)
    check(ran[0] == (['event', '--enable'], 't1', False) and ran[1] == ('fleet-notify', 't1', False),
          'enabled and notified as the Orchestrator terminal: %s' % ran[:2])


def test_restart_all_dry_run_touches_nothing_and_a_restart_holds_launches():
    tmp, _ = setup()
    fleet_state(tmp)
    r, state, _ = restart(tmp, '--dry-run')
    check(r.returncode == 0 and '5 Claude terminals would restart' in r.stdout and 'box/t9 far: worker' in r.stdout
          and not any(c[0] in ('send', 'keep', 'interrupt') for c in state['calls'])
          and all(q['mode'] == 'facts' and not q['update'] for _, q in state['probes']), 'dry run only reads: ' + r.stdout)
    code = ("import sys, json, argparse; sys.path.insert(0, %r); import work_queue, worker_launch, session_rotate as s; "
            "s.restart_hold().write_text(json.dumps({'until': 9e12})); held = work_queue.quota_hold(), "
            "worker_launch.launch(argparse.Namespace(name='dup'))[0]; s.restart_hold().write_text(json.dumps({'until': 1})); "
            "print(held, s.restart_running())" % str(ENGINE.parent))
    out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env_for(tmp), timeout=60)
    check(out.stdout.strip() == '(True, 75) False', 'the queue and every launch hold, and a dead hold lapses: '
          + out.stdout + out.stderr[-300:])


def test_machine_probe_reads_only_lines_written_after_the_restart():
    import session_rotate
    tmp = Path(tempfile.mkdtemp(prefix='probe-test-'))
    (tmp / 'sessions').mkdir()
    (tmp / 'projects' / 'p').mkdir(parents=True)
    child = subprocess.Popen(['sleep', '60'])
    try:
        (tmp / 'sessions' / ('%d.json' % child.pid)).write_text(json.dumps(
            {'pid': child.pid, 'sessionId': 'abc', 'version': '2.1.355', 'kind': 'interactive', 'cwd': '/x'}))
        path = tmp / 'projects' / 'p' / 'abc.jsonl'

        def say(at, model, **kw):
            with path.open('a') as fh:
                fh.write(json.dumps(dict(type='assistant', timestamp=datetime.fromtimestamp(at, timezone.utc).isoformat(),
                                         version='2.1.355', effort='high', message={'model': model}, **kw)) + '\n')

        def ask(**q):
            r = subprocess.run([sys.executable, '-I', '-', json.dumps(q)], input=session_rotate.PROBE, text=True,
                               capture_output=True, timeout=60,
                               env=dict(os.environ, CLAUDE_CONFIG_DIR=str(tmp), HOME=str(tmp / 'home')))
            return json.loads(r.stdout) if r.returncode == 0 else {'crash': r.stderr[-300:]}
        def shipped(home, chain):  # the links the installer leaves, the last one a real file
            (home / '.local/bin').mkdir(parents=True)
            for link, to in zip(chain, chain[1:]):
                (home / to).parent.mkdir(parents=True, exist_ok=True)
                (home / link).symlink_to(home / to)
            (home / chain[-1]).write_text('')
            r = subprocess.run([sys.executable, '-I', '-', json.dumps(dict(mode='facts', pids=[]))], input=session_rotate.PROBE,
                               text=True, capture_output=True, env=dict(os.environ, CLAUDE_CONFIG_DIR=str(tmp), HOME=str(home)), timeout=60)
            return json.loads(r.stdout).get('installed') if r.returncode == 0 else r.stderr[-300:]
        versions = '.local/share/claude/versions/'
        for name, chain, want in (
                ('one file per version', ['.local/bin/claude', versions + '2.1.355'], '2.1.355'),
                ('a Mac app bundle, 25 Dec 2026', ['.local/bin/claude', versions + '2.1.358', versions + 'bundles/2.1.358@ab/claude.app/Contents/MacOS/claude'], '2.1.358'),
                ('a package with no version in its path', ['.local/bin/claude', 'pkg/claude'], '')):
            got = shipped(tmp / name.replace(' ', '-'), chain)
            check(got == want, 'installed version, %s: %r' % (name, got))
        stale = tmp / 'sessions' / ('%d.json' % child.pid)
        os.utime(stale, (time.time() - 900, time.time() - 900))
        check(ask(mode='facts', pids=[os.getpid()]).get('sessions') == {} and 'refused' in
              ask(mode='stop', root=child.pid, session='abc', kill=True) and child.poll() is None,
              'a reused pid behind an old session file is never listed or signalled')
        os.utime(stale)
        say(time.time() - 50, 'claude-opus-5-5')
        got = ask(mode='facts', pids=[os.getpid()])
        check(got.get('sessions', {}).get(str(os.getpid()), {}).get('session') == 'abc', 'session found below the terminal: %s' % got)
        check([o['pid'] for o in ask(mode='facts', pids=[1 << 22]).get('outside', [])] == [child.pid],
              'a Claude outside Herdr is listed')
        check('error' in ask(mode='stop', root=child.pid, session='other', kill=False) and child.poll() is None,
              'a pid running another session is never signalled')
        editor = subprocess.Popen(['sleep', '60'])
        check('refused' in ask(mode='stop', root=editor.pid, session='abc', kill=True, pid=child.pid)
              and editor.poll() is None and child.poll() is None, 'another program in the terminal is never signalled')
        editor.kill()
        editor.wait()
        stopped = ask(mode='stop', root=child.pid, session='abc', kill=False)
        check(child.wait(5) == -15 and 'error' not in stopped and stopped.get('size') == path.stat().st_size, 'the right session is signalled: %s' % stopped)
        check('now' in ask(mode='stop', root=0, session='abc', kill=False, pid=child.pid, again=True),
              'a second ask after the old process is gone succeeds')
        other = subprocess.Popen(['sleep', '60'])
        (tmp / 'sessions' / ('%d.json' % other.pid)).write_text(json.dumps({'sessionId': 'abc', 'kind': 'interactive'}))
        got = ask(mode='stop', root=0, session='abc', kill=False, pid=child.pid, again=True)
        check('already runs' in got.get('error', '') and other.poll() is None, 'a session resumed elsewhere is left alone: %s' % got)
        other.kill()
        other.wait()
        since = dict(mode='verify', session='abc', since=stopped.get('now'), size=stopped.get('size'), wait=1)
        check(ask(**since) == {}, 'an old reply never verifies a restart')
        say(time.time() + 1, '<synthetic>')
        say(time.time() + 1, 'claude-haiku-5-5', isSidechain=True)
        check(ask(**since) == {}, 'an error notice or a subagent never verifies a restart')
        say(time.time() + 1, 'claude-opus-5-6')
        check(ask(**since).get('model') == 'claude-opus-5-6', 'the new reply does')
        # A session on a profile's own login keeps its records in that folder, outside the two this probe knows.
        side = tmp / 'side'
        (side / 'sessions').mkdir(parents=True)
        (side / 'projects' / 'p').mkdir(parents=True)
        kept = subprocess.Popen(['sleep', '60'])
        try:
            (side / 'sessions' / ('%d.json' % kept.pid)).write_text(json.dumps(
                {'sessionId': 'own', 'kind': 'interactive', 'cwd': '/x'}))
            row = ask(mode='facts', pids=[os.getpid()], homes=[str(side)]).get('sessions', {}).get(str(os.getpid()), {})
            check(row.get('session') == 'own' and row.get('home') == str(side), 'found in its own folder: %s' % row)
            check(ask(mode='facts', pids=[os.getpid()]).get('sessions') == {}, 'an unnamed folder is not searched')
            path = side / 'projects' / 'p' / 'own.jsonl'
            say(time.time() + 1, 'claude-opus-5-6')
            check(ask(mode='verify', session='own', since=0, size=0, wait=1, homes=[str(side)]).get('model')
                  == 'claude-opus-5-6', 'its restart is verified from that folder')
        finally:
            kept.kill()
    finally:
        child.kill()


def test_a_restart_resumes_on_the_login_folder_the_session_was_found_in():
    import session_rotate as rot
    info = dict(argv=['env', '-u', 'CLAUDE_CONFIG_DIR', 'AGENT_DELEGATED_WORKER=1', 'CLAUDE_CONFIG_DIR=/old',
                      '/r/claude-launch.py', 'brief'])
    with patch.object(rot, 'login_homes', return_value=['~/.claude-side']):
        side, default = (rot.restart_plan(info, {}, home=h)['env'] for h in ('/h/.claude-side', ''))
        check(side == ['AGENT_DELEGATED_WORKER=1', 'CLAUDE_CONFIG_DIR=/h/.claude-side'], 'its folder replaces: %s' % side)
        check(default == ['-u', 'CLAUDE_CONFIG_DIR', 'AGENT_DELEGATED_WORKER=1'],
              'a default session drops what the shell runs: %s' % default)
    with patch.object(rot, 'login_homes', return_value=[]):
        check(rot.restart_plan(info, {}, home='')['env'] == ['AGENT_DELEGATED_WORKER=1'], 'one login: no unset')
    check(rot.restart_plan(info, {})['env'] == ['-u', 'CLAUDE_CONFIG_DIR', 'AGENT_DELEGATED_WORKER=1',
                                                'CLAUDE_CONFIG_DIR=/old'], 'a folder not read is left as started')
    tmp = Path(tempfile.mkdtemp(prefix='homes-test-'))
    for folder, sid in (('.claude-side', 'abc'), ('.claude', 'def')):
        (tmp / folder / 'projects' / 'p').mkdir(parents=True)
        (tmp / folder / 'projects' / 'p' / (sid + '.jsonl')).write_text('{}')
    with patch.dict(os.environ, {'HOME': str(tmp)}), patch.object(rot, 'login_homes', return_value=['~/.claude-side']):
        os.environ.pop('SESSION_ROTATE_TRANSCRIPTS', None)
        check(rot.transcript('abc') == tmp / '.claude-side' / 'projects' / 'p' / 'abc.jsonl', 'found outside ~/.claude')
        check([rot.home_of(s) for s in ('abc', 'def', 'nobody')] == [str(tmp / '.claude-side'), '', None],
              'the folder each session runs from')


def main() -> int:
    tests = [test_a_stop_whose_answer_is_lost_is_never_called_left_running,
             test_an_error_after_the_relaunch_never_says_it_did_not_happen,
             test_a_restart_that_does_not_happen_sends_the_agent_back_to_work,
             test_a_restart_never_loosens_a_restricted_session,
             test_a_rotation_left_at_its_shell_is_finished_on_the_right_home,
             test_orchestrator_rotates_in_place_on_the_same_session, test_a_dropped_relaunch_is_typed_once_more,
             test_codex_agent_resumes_its_thread, test_a_swallowed_first_message_is_sent_once_more_only_into_an_empty_prompt,
             test_deferral_leaves_the_agent_running, test_a_stale_or_missing_ack_never_counts,
             test_hung_exit_stops_without_killing_or_typing, test_busy_or_interrupted_agent_never_gets_exit,
             test_simon_typing_or_a_migration_holds_the_exit, test_worker_and_self_are_refused,
             test_due_by_age_or_agent_memory_skipping_workers_and_cooldown,
             test_isolated_home_never_starts_a_real_rotation, test_restart_all_covers_every_machine_in_place,
             test_restart_all_finds_a_claude_herdr_does_not_label,
             test_restart_all_reports_only_what_the_new_process_wrote,
             test_restart_all_interrupts_after_the_grace_and_finishes_a_stranded_terminal,
             test_restart_all_recovers_a_lost_stop_answer_and_a_relaunch_that_dies,
             test_restart_all_checkpoints_idle_background_work_and_reports_every_end,
             test_restart_all_keeps_its_results_when_the_second_scan_fails,
             test_observer_counts_as_live_only_after_a_new_reading,
             test_restart_all_dry_run_touches_nothing_and_a_restart_holds_launches,
             test_machine_probe_reads_only_lines_written_after_the_restart,
             test_a_restart_resumes_on_the_login_folder_the_session_was_found_in]
    check({fn.__name__ for fn in tests} == {name for name in globals() if name.startswith('test_')}, 'main() runs every test')
    alone = [test_a_stop_whose_answer_is_lost_is_never_called_left_running,
             test_an_error_after_the_relaunch_never_says_it_did_not_happen,
             test_observer_counts_as_live_only_after_a_new_reading,
             test_restart_all_keeps_its_results_when_the_second_scan_fails,
             test_a_restart_resumes_on_the_login_folder_the_session_was_found_in]  # these patch shared modules
    for fn in alone:
        fn()
    with ThreadPoolExecutor(6) as pool:  # each test owns its temp home and mostly waits on timeouts
        for done in [pool.submit(fn) for fn in tests if fn not in alone]:
            done.result()
    print('session_rotate: %s' % ('FAIL %d' % len(FAILURES) if FAILURES else 'ok'))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
