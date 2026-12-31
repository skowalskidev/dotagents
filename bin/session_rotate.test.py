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
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ENGINE = Path(__file__).resolve().parent / 'session_rotate.py'
sys.path.insert(0, str(ENGINE.parent))
os.environ['LOCAL_CAPACITY_ROOT'] = os.path.join(tempfile.mkdtemp(prefix='no-capacity-'), 'none')  # never this machine's own leases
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
    if t.get('silent') and not t.get('renewed'):
        return  # Herdr shows no state for it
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
                      'pid': t['pid'], 'parent': t.get('parent'), 'keep': t.get('keep', False), 'labels': t.get('labels', {}),
                      'status_ms': t.get('status_ms', 0), 'foreground': {'argv': t['fg'], 'pid': t['pid']},
                      'status': {'app': t['agent'], 'state': t['status']}, 'records': t.get('records', {})}))
elif cmd == 'send':
    t, text = term(args[1]), args[2]
    if t.get('types_on') and t['types_on'] in text:
        t['screen'] = t['typed_screen']  # he starts typing while this step runs
    if os.environ.get('HC_TERMINAL_ID') and text.startswith(('/', 'clear && ')):
        text = '<hc from="%s">%s</hc>' % (os.environ['HC_TERMINAL_ID'], text)  # hc 0.1.23: wrapped, so not a command
    acks = os.path.join(os.environ['AGENT_HOME'], 'state', 'quota', 'acks')
    text = re.sub(r'^\[from session-rotate\] (?=SESSION )', '', text)
    if text.startswith('SESSION RESTART'):
        nonce = re.search(r'ATTEMPT (\w+)', text).group(1)
        if t.get('ack') == 'defer':
            os.makedirs(acks, exist_ok=True)
            open(os.path.join(acks, t['address'].split('/')[-1]), 'w').write('ROTATION DEFERRED ATTEMPT %s live walk\n' % nonce)
        elif t.get('ack') == 'turn':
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
        t['renewed'] = t['fg'] != ['/bin/zsh']
        touch(t, 'idle')
    elif text.startswith('[from session-rotate]') and t.get('swallows', 0) > 0:
        t['swallows'] -= 1
    elif text.startswith('[from session-rotate]'):
        if t.get('pickup', True) and 'touch' in text:
            open(re.search(r"touch '?([^'`]+)'?`", text).group(1), 'w').close()
        touch(t, 'idle')
elif cmd == 'read':
    print(term(args[1]).get('screen', ''))
elif cmd == 'attach':
    print(term(args[2]).get('paint', ''))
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
           'unlisted': d.get('unlisted', []) if not machine else [],
           'sessions': {str(t['pid']): {'pid': t['pid'], 'session': t['session'], 'version': '2.1.331', 'busy': t.get('busy', False),
                                         'home': t.get('home')}
                        for t in mine if t['fg'] != ['/bin/zsh'] and t['pid'] in q['pids']}}
elif q['mode'] == 'needs':
    out = {'error': 'connection lost'} if machine in d.get('mute', []) else {
        'commit': d.get('commits', {}).get(machine, 'c1'), 'version': 'v2', 'sessions': {}}
    by = {t['address']: t for t in mine}
    for one in q['sessions'] if 'sessions' in out else []:
        t = by.get(one['address']) or d.get('others', {}).get(one['address'], {})
        old = not t.get('renewed') or t.get('stuck')
        out['sessions'][one['address']] = {'needs': t.get('needs', []) if old else [], 'unknown': t.get('unknown', []), 'want': t.get('want', 'w1'),
                                           'behind': False, 'holds': 'v1' if old and t.get('needs') else 'v2'}
elif q['mode'] == 'moment':
    t = next(t for t in mine if t['address'] == q['address'])
    d['moments'] = d.get('moments', 0) + 1
    out = dict({'status': 'idle', 'typed_s': 9999, 'held': [], 'stacks': [], 'work': [], 'helpers': [], 'timers': [], 'carried': None,
                'session': t['session'], 'settings': {'model': t.get('answer', {}).get('model', 'claude-opus-5-6'),
                                                      'effort': t.get('answer', {}).get('effort', 'high'), 'mode': 'auto', 'dirs': []}},
               **t.get('moment', {})) if t.get('moment') != 'mute' else {'error': 'connection lost'}
    if q.get('since') and 'after' in t:
        out.update(t['after'])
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
    elif t.get('moved'):
        out = {'refused': True, 'changed': True, 'error': 'it changed since the look'}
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
                PATH='%s%s%s' % (tmp, os.pathsep, os.environ['PATH']),  # a bare `hc` is the fake one too
                WORKER_LIVENESS_STATE=str(tmp / 'kept'), AGENT_SESSION_REAPER_STATE=str(tmp / 'reaper'),  # no text of a test is handed over
                SESSION_ROTATE_TRANSCRIPTS=str(tmp / 'projects'), SESSION_ROTATE_VERIFY_S='2',
                SESSION_ROTATE_CHECKOUT=str(tmp),  # never this checkout's unchecked landings
                SESSION_ROTATE_LOCK_WAIT_S='1', SESSION_ROTATE_TAKEN_S='2', CLAUDE_MODEL_CATALOG_DIR=str(tmp / 'catalog'),
                AGENT_IDENTITY_FILE=str(tmp / 'identity.local.json'),  # never this machine's own profiles
                AGENT_MACHINE_REGISTRY=str(tmp / 'machines.json'), AGENT_HEAVY_HOLD_FILE=str(tmp / 'hold' / 'heavy.json'))  # nor its machines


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
    check(not any(c[0] == 'kill' for c in state['calls']), 'nothing killed')
    check(len(texts) > 4 and texts[4].startswith('[from session-rotate]'), 'pickup brief framed as an agent message')
    check('do not push' in texts[0] and 'push all' not in texts[0], 'checkpoint asks for no push')


def test_a_chat_without_a_state_rotates_too():
    """31 Dec 2026: after a restart of the Mac three chats stood without a status, and rotate, the way to repair that, refused each of them:
    'not a live Claude Code or Codex terminal'. restart-all did find them."""
    tmp, _ = setup(silent=True)
    state = json.loads((tmp / 'state.json').read_text())
    state['terminals'][0].update(agent=None, status=None)
    (tmp / 'state.json').write_text(json.dumps(state))
    r, state = run(tmp, 'rotate', 't1', *fast())
    texts = sent(state, 't1')
    check(r.returncode == 0 and [t.split()[0] for t in texts] == ['[from', '/exit', 'clear', '[from'],
          'its own answer says it is at rest, and nothing is typed whose end nobody would see: %s %s' % (r.stdout, [t[:20] for t in texts]))
    state['terminals'][0].update(ack='none', renewed=False, status=None)
    (tmp / 'state.json').write_text(json.dumps(dict(state, calls=[])))
    (tmp / 'agents/state/quota/rotations.jsonl').unlink(missing_ok=True)
    r, state = run(tmp, 'rotate', 't1', '--ack-wait', '2', '--step-wait', '2', '--pickup-wait', '2')
    check(r.returncode == 1 and not any(t.startswith(('/exit', 'clear')) for t in sent(state, 't1')), 'without an answer it is left running')


def test_a_worker_keeps_its_settings_over_two_restarts():
    """After a restart Herdr's record of its terminal is a shell: the second one would have brought a worker back as a chat of his."""
    import session_rotate as rot
    launcher, given = str(ENGINE.parent / 'claude-launch.py'), ['AGENT_DELEGATED_WORKER=1', 'AGENT_WORKER_ROLE=build']
    first = rot.launch_parts({'argv': ['env', *given, launcher, 'a brief']}, {})
    again = rot.launch_parts({'argv': ['/bin/bash'], 'labels': {rot.ENV_LABEL: json.dumps(first[0])}, 'foreground': {'argv': ['/x/claude', '--resume', 'w']}}, {})
    check(first[0] == given and again[0] == given, 'the settings are gone: %s %s' % (first, again))


def test_the_brief_names_what_a_restart_of_the_machine_cut():
    import session_rotate as rot
    said = rot.restart_brief({'labels': {'role': 'orchestrator'}}, before=dict(cut=True, helpers=[], timers=[], shells=['the slow suite'], ended=['t9 build']),
                             why='This machine restarted. ')
    check(said.startswith('[from session-rotate] This machine restarted. ') and 'the slow suite' in said and 't9 build' in said and '\n' not in said,
          'one line, no order of the human named: ' + said[:200])
    many = rot.lost(dict(shells=['s%d' % n for n in range(20)]))
    check('s7' in many and 's8' not in many and '12 more' in many, 'a long list is cut and says so')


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
        codex = next(t for t in state['terminals'] if t['address'] == 't20')
        codex.update(swallows=swallows, screen=screen)
        if 'half a sentence' in screen:  # typed after the relaunch: typed before it, nothing restarts
            codex.update(screen='', types_on='clear && ', typed_screen=screen)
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


def locked(tmp):
    """A file lock keeps the fakes' concurrent state writes whole."""
    for file in (tmp / 'hc.py', tmp / 'probe.py'):
        text = file.read_text()
        if 'LOCK_EX' not in text:
            file.write_text("import fcntl, os\nlock = open(os.environ['FAKE_STATE'] + '.lock', 'a')\n"
                            "fcntl.flock(lock, fcntl.LOCK_EX)\n" + text)


def restart(tmp, *args):
    """restart-all against the fakes."""
    locked(tmp)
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
    check(by['t17n']['stopped'] and by['t17n']['at_stop'] == {'status': 'idle', 'keep': True} and by['t17n']['keep'],
          'a working hc run worker rests, is kept, killed, revived, and stays kept for the next restart of its machine: %s' % by['t17n'].get('at_stop'))
    check(by['t1']['stopped'] is False, 'a shell-hosted agent gets a plain signal, its shell stays')
    stops = [q['session'] for _, q in state['probes'] if q['mode'] == 'stop']
    check(stops[-1] == SESSION and len(stops) == 5, 'the Orchestrator goes last: %s' % stops)
    check(not sent(state, 't20') and 'Codex' in r.stdout, 'a Codex terminal is named and left alone')
    check('down: machine needs_login' in r.stdout, 'an unreachable machine is named')
    check(all(by[a]['held'] for a in ('t1', 't17n', 'box/t9')) and
          not (tmp / 'agents/state/quota/restart-all.json').exists(), 'the queue hold spans the restart only')
    check(not any(c[0] == 'kill' for c in state['calls']), 'no terminal closed')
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
        check(r.returncode == 0 and '| OK |' in r.stdout and by['t17n'].get('keep') and by['t17n']['fg'] != ['/bin/zsh'],
              'a stopped worker is relaunched although the second stop is refused: ' + r.stdout)
        tmp, _ = setup()
        fleet_state(tmp, cut=9999)  # the link stays down
        r, state, by = restart(tmp, '--foreground', '--only', 't17n')
        check(r.returncode == 1 and 'left running' not in r.stdout and 'type in its shell' in r.stdout and by['t17n'].get('keep')
              and rows(tmp)[-1]['step'] == 'stopped', 'unreadable: kept, recoverable and its command named: ' + r.stdout)
        by['t17n'].update(blind_until=0, cut=0)
        (tmp / 'state.json').write_text(json.dumps(state))
        r, state, by = restart(tmp, '--foreground', '--only', 't17n')
        check(r.returncode == 0 and '| finish |' in r.stdout and by['t17n'].get('keep'), 'a rerun finishes it: ' + r.stdout)
    finally:
        del os.environ['SESSION_ROTATE_SHELL_WAIT_S']


def test_an_error_after_the_relaunch_never_says_it_did_not_happen():
    import session_rotate as s
    calls = []

    def fake_hc(*args, **kw):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, '', '')

    def fake_probe(*args, mode='', **kw):
        if mode == 'verify':
            raise OSError('link lost')
        return {'now': 1.0, 'size': 1}
    info = dict(address='t5', state='live', created_ms=3, pid=9, foreground={'argv': ['claude']}, argv=[], status={'state': 'working'})
    shell = dict(info, foreground={'argv': ['/bin/zsh']})
    seen = iter([info, info, shell, shell])
    target = dict(address='t5', name='w', machine=None, last={}, role='', method='worker', session='s1', busy=False, pid=7,
                  keep=False, installed='')
    with patch.multiple(s, hc=fake_hc, detail=lambda a: next(seen, info), quiesce=lambda *a: '', record=lambda **k: None,
                        type_relaunch=lambda *a: True, probe=fake_probe):
        row = s.restart_one(target)
    check(row['verdict'] == 'FAILED' and 'link lost' in row['why'] and 'command' not in row, 'named as an error: %s' % row)
    check([c for c in calls if c[0] != 'read'] == [('keep', 't5')], 'the restarted session is told nothing and stays kept: %s' % calls)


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
    child, path_first = subprocess.Popen(['sleep', '60']), []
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
                               env=dict(os.environ, CLAUDE_CONFIG_DIR=str(tmp), HOME=str(tmp / 'home'),
                                        PATH=os.pathsep.join([*path_first, os.environ['PATH']])))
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
        check([(o['pid'], o['headless']) for o in ask(mode='facts', pids=[1 << 22]).get('outside', [])] == [(child.pid, False)],
              'a Claude outside Herdr is listed')
        fakes = tmp / 'fakes'  # a `ps` that gives two processes the name an agent has, and this test no parent: it may itself run below a Claude
        fakes.mkdir()
        agents = [subprocess.Popen(['sleep', '60']) for _ in range(2)]
        (fakes / 'ps').write_text("#!/bin/sh\n/bin/ps \"$@\" | sed -E 's/^( *%d .* )[^ ]*sleep *$/\\1codex/; s/^( *%d .* )[^ ]*sleep *$/\\12.1.355/; "
                                  "s/^( *%d) +[0-9]+ /\\1 1 /'\n" % (agents[0].pid, agents[1].pid, os.getpid()))
        (fakes / 'ps').chmod(0o755)
        path_first.append(str(fakes))
        try:
            got = ask(mode='facts', pids=[1 << 22])
            seen = {o['pid']: o['host'] for o in got['unlisted']}
            check(seen.get(agents[0].pid) == 'codex' and seen.get(agents[1].pid) == 'claude' and child.pid not in seen,
                  'a Codex and a Claude without a session file are listed: %s' % seen)
            got = ask(mode='facts', pids=[os.getpid()])
            check(got['codex'] == {str(os.getpid()): agents[0].pid} and agents[0].pid not in [o['pid'] for o in got['unlisted']],
                  "a terminal's own Codex is found under it: %s" % got['codex'])
        finally:
            path_first.clear()
            for agent in agents:
                agent.kill()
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


BAR = '─' * 60
EMPTY = 'some answer\n\n%s\n❯\u00a0\n%s\n  ⏵⏵ auto mode on' % (BAR, BAR)
TYPED = 'some answer\n\n%s\n❯\u00a0half a thought\n%s\n  ⏵⏵ auto mode on' % (BAR, BAR)
DIALOG = 'some answer\n\n%s\n Do you want to proceed?\n ❯ 1. Yes\n   2. No' % BAR


def due_state(tmp, others=None, machines=('box',), **per):
    """The orchestrator t1, a worker t17n, the Reviewer t14j, a Codex terminal t20 and a remote worker box/t9, all at rest;
    each keyword (t1, t17n, box_t9) changes one of them. needs says which parts it holds an older version of."""
    fleet_state(tmp)
    path = tmp / 'state.json'
    state = json.loads(path.read_text())
    state['terminals'] = [t for t in state['terminals'] if t['address'] != 't21']
    for t in state['terminals']:
        t.update(status='idle', screen=EMPTY if t['agent'] != 'codex' else '› Ask Codex to do anything\n', name=t.get('name') or t['address'])
        t.update(per.get(t['address'].replace('/', '_'), {}))
        if t['address'] == 't14j':
            t['labels'] = {'role': 'reviewer'}
    locked(tmp)
    state.update(machines=[{'name': m, 'state': 'connected'} for m in machines], **(others or {}))
    path.write_text(json.dumps(state))
    switch = tmp / 'agents' / 'state' / 'quota' / 'restart-by-itself.switch'
    switch.parent.mkdir(parents=True, exist_ok=True)
    switch.write_text('on\n')


def pass_over(tmp, *args):
    r, state = run(tmp, *(args or ('by-itself', '--relaunch-wait', '10')))
    by = {t['address']: t for t in state['terminals']}
    order = [a for a in (q[1].get('session') for q in state.get('probes', []) if q[1]['mode'] == 'stop' and not q[1].get('again'))]
    return r, by, [t['address'] for s in order for t in state['terminals'] if t['session'] == s]


def book(tmp):
    path = tmp / 'agents' / 'state' / 'quota' / 'restart-by-itself.json'
    return json.loads(path.read_text()) if path.exists() else {}


def put_book(tmp, **held):
    path = tmp / 'agents' / 'state' / 'quota' / 'restart-by-itself.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(book(tmp), **held)))


MCP = {'needs': ['MCP servers']}


def test_nobody_who_holds_the_current_parts_is_restarted():
    tmp, _ = setup()
    due_state(tmp)
    r, by, order = pass_over(tmp)
    check(r.returncode == 0 and not order and '5 sessions: 5 not needed' in r.stdout and 'update alone' not in r.stdout,
          'nothing to renew: no restart: ' + r.stdout + r.stderr[-300:])
    check(not any(t.get('renewed') for t in by.values()) and not rows(tmp), 'and nothing was typed anywhere')


def test_the_pass_restarts_exactly_who_needs_it_workers_first_and_the_caller_last():
    tmp, _ = setup()
    due_state(tmp, t1=MCP, t17n=dict(MCP, parent='t1'), t14j=MCP, t20=MCP, box_t9={})
    r, by, order = pass_over(tmp)
    check(order == ['t17n', 't14j', 't1'], 'one at a time, the worker, the Reviewer, the Orchestrator: %s %s' % (order, r.stdout + r.stderr[-400:]))
    check('5 sessions: 1 not needed, 1 not possible, 3 restarted' in r.stdout and not by['t20'].get('renewed') and not by['box/t9'].get('renewed'),
          'the one that needs nothing stays, and Codex is named, not restarted: ' + r.stdout)
    typed = [t for t in sent(json.loads((tmp / 'state.json').read_text()), 't17n') if t.startswith('clear && ')][0]
    check('restarted by itself' in typed and 'MCP servers' in typed and 'Simon ordered' not in typed, 'its brief says why: ' + typed[-900:])
    check(by['t17n']['held'] and not (tmp / 'agents/state/quota/restart-all.json').exists(), 'the queue holds only while one restarts')
    r, by, again = pass_over(tmp)
    check(again == order and '4 not needed, 1 not possible' in r.stdout, 'the next pass finds nothing to do: ' + r.stdout)

    tmp, _ = setup()
    due_state(tmp, t17n=MCP, t14j=MCP)
    subprocess.run([sys.executable, str(ENGINE), 'by-itself', '--relaunch-wait', '10'], env=dict(env_for(tmp), HC_TERMINAL_ID='t17n'),
                   capture_output=True, timeout=120)
    state = json.loads((tmp / 'state.json').read_text())
    stops = [q[1]['session'] for q in state['probes'] if q[1]['mode'] == 'stop']
    check(stops == ['reviewer-1', 'w1'], 'the session that called goes last: %s' % stops)

    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, labels={'role': 'sub-orchestrator'}), box_t9=MCP)
    order = pass_over(tmp)[2]
    check(order == ['box/t9', 't17n'], 'a worker goes before a lead listed above it: %s' % order)


def test_a_session_that_is_not_safe_waits_with_its_reason_and_the_next_one_goes():
    helper = {'id': 'a1', 'task': 'build it', 'folder': '/x', 'state': 'uncommitted'}
    for change, reason in (({'screen': TYPED}, 'text in its prompt box that was not sent'),
                           ({'screen': DIALOG}, 'its prompt box cannot be read'),
                           ({'screen': ''}, 'its prompt box cannot be read'),
                           ({'status': 'blocked'}, 'a question or dialog is open'),
                           ({'status': 'working'}, 'it is working'),
                           ({'moment': {'typed_s': 60}}, 'typed in it in the last 10 minutes'),
                           ({'moment': {'typed_s': None}}, 'it cannot be told when he last typed'),
                           ({'moment': {'held': ['a heavy lease (build, walk or test run)']}}, 'it holds a heavy lease'),
                           ({'moment': {'work': ['xcodebuild']}}, 'its background shell or monitor still runs xcodebuild'),
                           ({'moment': {'helpers': [helper]}}, 'its helper a1 has uncommitted work'),
                           ({'moment': {'helpers': [dict(helper, state='running')]}}, 'its helper a1 is still at work'),
                           ({'moment': {'stacks': ['a dev stack']}}, 'it holds a dev stack'),
                           ({'moment': 'mute'}, 'its machine could not say what it is doing')):
        tmp, _ = setup()
        due_state(tmp, t17n=dict(MCP, **change), box_t9=MCP)
        r, by, order = pass_over(tmp)
        check(order == ['box/t9'] and 'waiting: ' + reason in r.stdout, '%s: only that one waits: %s %s' % (reason, order, r.stdout + r.stderr[-300:]))
        check(by['t17n']['fg'] != ['/bin/zsh'] and not sent(json.loads((tmp / 'state.json').read_text()), 't17n'),
              '%s: it is left alone' % reason)
        check([w['reason'].startswith(reason) for w in book(tmp)['waiting'].values()] == [True], '%s: kept for the status: %s' % (reason, book(tmp)))
        if change.get('screen') == TYPED:
            state = json.loads((tmp / 'state.json').read_text())
            next(t for t in state['terminals'] if t['address'] == 't17n')['screen'] = EMPTY
            (tmp / 'state.json').write_text(json.dumps(state))
            r, by, order = pass_over(tmp)
            check(order == ['box/t9', 't17n'] and not book(tmp)['waiting'], 'and it goes once the box is empty: %s' % order)


def test_text_typed_while_the_pass_gets_ready_still_stops_it():
    import session_rotate as rot
    target = dict(address='t1', name='x', method='shell', role='', machine=None, last={}, session='s', busy=False, keep=False, pid=1,
                  installed='1', info={}, home='', agent='claude-code')
    info = {'status': {'state': 'idle'}, 'argv': ['/bin/zsh'], 'foreground': {'argv': ['/x/claude-launch.py'], 'pid': 1}, 'created_ms': 1}
    calls = []
    with patch.object(rot, 'detail', return_value=info), patch.object(rot, 'here_on', return_value={}), \
            patch.object(rot, 'hc', side_effect=lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(a, 0, EMPTY, '')), \
            patch.object(rot, 'probe', side_effect=lambda *a, **k: calls.append(('probe',))):
        row = rot.restart_one(target, auto=dict(note='', parts=['x'], guard=lambda *_: 'text in its prompt box'))
    check(row['verdict'] == 'WAITS' and {c[0] for c in calls} <= {'read'}, 'the guard is asked before anything is done: %s %s' % (row, calls))


def test_a_restart_by_hand_never_loses_typed_text():
    tmp, _ = setup()
    due_state(tmp, t17n={'screen': TYPED})
    r, state, by = restart(tmp, '--foreground', '--grace', '5')
    check(by['t17n']['fg'] != ['/bin/zsh'] and not by['t17n'].get('renewed') and 'WAITS: text in its prompt box' in r.stdout
          and by['t14j'].get('renewed'), 'left running and named: ' + r.stdout)
    tmp, _ = setup()
    due_state(tmp, t17n={'status': 'working', 'types_on': 'SESSION RESTART', 'typed_screen': TYPED, 'session': 'worker-session-1'})
    r, state, by = restart(tmp, '--foreground', '--grace', '5')
    check(not by['t17n'].get('renewed') and 'WAITS: text in its prompt box' in r.stdout and len(sent(state, 't17n')) == 1,
          'typed while it got ready: left running, and nothing more is typed: %s %s' % (sent(state, 't17n'), r.stdout))
    tmp, _ = setup()
    due_state(tmp, t17n={'status': 'working', 'screen': TYPED})
    r, state, by = restart(tmp, '--foreground', '--grace', '5')
    check(not sent(state, 't17n') and 'WAITS: text in its prompt box' in r.stdout, 'a working one is not asked over his words: %s' % sent(state, 't17n'))


def test_the_box_tells_typed_text_from_a_hint():
    import session_rotate as rot
    dim = '\x1b[0m\r\n\x1b[38;2;2;2;2m%s\x1b[0m\r\n❯\u00a0\x1b[0m\x1b[2m%%s\x1b[0m\r\n%s' % (BAR, BAR)
    hint = EMPTY.replace('❯\u00a0', '❯\u00a0Try "fix it"')
    for name, screen, paint, want in (
            ('empty', EMPTY, '', ''), ('a dim hint', hint, dim % 'Try "fix it"', ''),
            ('a hint under the cursor', hint, dim.replace('[2m%s', '[7mT\x1b[0m\x1b[2m%s') % 'ry "fix it"', ''),
            ('a hint over two lines', hint.replace('fix it', 'fix\n  it'), dim % 'Try "fix\r\n   it"', ''),
            ('the same words typed', hint, (dim % 'Try "fix it"').replace('\x1b[2m', ''), 'text'),
            ('typed in a colour with a 2 in it', hint, (dim % 'Try "fix it"').replace('[2m', '[38;2;9;9;9m'), 'text'),
            ('a hint with a typed end', hint, dim % 'Try "fix\x1b[0m it"', 'text'),
            ('no styles to read', hint, '', 'text'), ('the hint all inverse', hint, dim.replace('[2m%s', '[7m%s') % 'Try "fix it"', 'text'),
            ('one letter under the cursor', EMPTY.replace('❯\u00a0', '❯\u00a0a'),
             dim.replace('[2m%s', '[7m%s') % 'a', 'text'),
            ('typed, with a dim sign drawn after the box', hint, (dim % 'Try "fix it"').replace('\x1b[2m', '') + '\r\n❯ \x1b[2mmore\x1b[0m', 'text'),
            ('a dialog', DIALOG, '', None), ('nothing', '', '', None)):
        with patch.object(rot, 'hc', side_effect=lambda *a, **k: subprocess.CompletedProcess(a, 0, paint if a[0] == 'attach' else screen, '')):
            got = rot.typed_text('t1')
        check(got == want, 'the box, %s: %r' % (name, got))
    for screen, want in (('› Ask Codex to do anything\n\n  Model high', ''), ('› half a thought\n\n  Model high', 'text'), ('1. Yes', None)):
        with patch.object(rot, 'hc', return_value=subprocess.CompletedProcess([], 0, screen, '')):
            check(rot.typed_text('t1', 'codex') == want, "Codex's box: %r" % screen)
    with patch.object(rot, 'hc', side_effect=subprocess.TimeoutExpired('hc', 3, output='❯ old'.encode())):
        check(rot.painted('t1') == '❯ old' and rot.typed_text('t1') is None, 'the watch stays open; what it painted counts')


def test_a_session_that_never_rests_is_asked_once_and_may_decline():
    for ack, want in (('', 'restarted'), ('defer', 'it asked to wait: live walk')):
        tmp, _ = setup()
        helper = {'id': 'a1', 'task': 'read the docs', 'folder': '/x', 'state': 'running'}
        due_state(tmp, t17n=dict(MCP, status='working', ack=ack or None, session='worker-session-1',
                                 moment={'helpers': [helper]}))
        put_book(tmp, waiting={'worker-session-1': {'address': 't17n', 'reason': 'x', 'since': time.time() - 3000}})
        r, by, order = pass_over(tmp)
        check(not order and not sent(json.loads((tmp / 'state.json').read_text()), 't17n'), 'under an hour it is not disturbed: ' + r.stdout)
        put_book(tmp, waiting={'worker-session-1': {'address': 't17n', 'reason': 'x', 'since': time.time() - 3700}})
        r, by, order = pass_over(tmp)
        texts = sent(json.loads((tmp / 'state.json').read_text()), 't17n')
        check(want in r.stdout and order == ([] if ack else ['t17n']), '%s: %s %s' % (want, order, r.stdout + r.stderr[-300:]))
        check('no deferral' not in texts[0] and 'ROTATION DEFERRED' in texts[0], 'it may decline: ' + texts[0][:200])
        if not ack:
            check('a1 (read the docs) in /x' in texts[1] and rows(tmp)[0]['helpers'][0]['id'] == 'a1',
                  'its helper is written down before and named after: ' + texts[1][-700:])
        else:
            pass_over(tmp)
            after = sent(json.loads((tmp / 'state.json').read_text()), 't17n')
            check(len(after) == len(texts), 'asked once for one config: %d then %d' % (len(texts), len(after)))
        check(not any(c[0] == 'interrupt' for c in json.loads((tmp / 'state.json').read_text())['calls']), 'never interrupted')


def test_a_codex_session_is_never_restarted_by_itself():
    tmp, _ = setup()
    due_state(tmp, t20=MCP)
    r, by, order = pass_over(tmp)
    state = json.loads((tmp / 'state.json').read_text())
    check(not order and not sent(state, 't20') and '| t20 | t20 | MCP servers | not possible: its current model and approval mode cannot be read'
          in r.stdout, 'its settings cannot be read, so it is left and named: ' + r.stdout)


def test_a_landing_during_a_pass_is_kept_and_holds_the_rest():
    import session_rotate as rot
    tmp, _ = setup()
    due_state(tmp, t17n=MCP, box_t9=MCP)
    gone = []

    def attempt(row, note, rows, wait):
        gone.append(row['address'])
        later = rot.notebook()
        later['landing'] = {'first': time.time(), 'last': time.time()}
        rot.keep_notebook(later, landing=True)
        row.update(verdict='restarted')
    with patch.dict(os.environ, env_for(tmp), clear=True), patch.object(rot, 'attempt', side_effect=attempt), patch('builtins.print') as said:
        rot.by_itself()
    check(len(gone) == 1 and 'under 10 minutes old' in str(said.call_args_list) and book(tmp)['landing'], 'the rest waits for it: %s %s' % (gone, book(tmp)))


def test_one_restart_per_config_and_six_hours_and_a_failed_one_is_repeated_once():
    now = time.time()
    for tries, reason in (([{'at': now - 90000, 'want': 'w1', 'ok': True}], 'restarted for this config already'),
                          ([{'at': now - 5 * 3600, 'want': 'a', 'ok': True}], 'restarted by itself in the last 6 hours'),
                          ([{'at': now - 90000, 'want': 'w1', 'ok': False}] * 2, 'its restart failed twice')):
        tmp, _ = setup()
        due_state(tmp, t17n=MCP)
        put_book(tmp, tries={'w1': tries})
        r, by, order = pass_over(tmp)
        check(not order and reason in r.stdout, '%s: %s' % (reason, r.stdout))
    tmp, _ = setup()
    due_state(tmp, t17n=MCP)
    put_book(tmp, tries={'w1': [{'at': now - 7 * 3600, 'want': 'a', 'ok': True}]})
    check(pass_over(tmp)[2] == ['t17n'], 'six hours later the next change may restart it')
    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, stuck=True))
    r, by, order = pass_over(tmp)
    check(order == ['t17n'] and 'CHECK: it still holds an older config' in r.stdout, 'still old after it: named with the repair: ' + r.stdout)
    r, by, order = pass_over(tmp)
    check(order == ['t17n'], 'and not restarted again for the same config: %s' % order)

    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, dead_shell=True), box_t9=MCP)
    r, by, order = pass_over(tmp, 'by-itself', '--relaunch-wait', '1')
    check(order == ['t17n'] and r.returncode == 1 and 'did not come back from its restart' in r.stdout, 'one is down: no other starts: ' + r.stdout)
    boss = sent(json.loads((tmp / 'state.json').read_text()), 't1')
    check(len(boss) == 1 and 'FAILED' in boss[0], 'its lead hears it: %s' % boss)
    r, by, order = pass_over(tmp, 'by-itself', '--relaunch-wait', '1')
    check([t['ok'] for t in book(tmp)['tries']['w1']] == [False, False], 'repeated once: %s' % book(tmp)['tries'])
    before = len(sent(json.loads((tmp / 'state.json').read_text()), 't17n'))
    r, by, order = pass_over(tmp, 'by-itself', '--relaunch-wait', '1')
    check(len(sent(json.loads((tmp / 'state.json').read_text()), 't17n')) > before and order == ['t17n'],
          'taken up a third time, and the others still wait: %s %s' % (order, r.stdout))
    check(len(sent(json.loads((tmp / 'state.json').read_text()), 't1')) == 1, 'its lead heard it once')


def test_landings_in_one_quiet_spell_are_one_restart_and_the_pauses_hold():
    import session_rotate as rot
    now = 1_000_000
    left = lambda first, last: rot.bundle_left({'landing': {'first': now - first, 'last': now - last}}, now)
    check((left(60, 60), left(700, 100), left(700, 601), left(3590, 0), left(3700, 0)) == (540, 500, 0, 10, 0),
          'ten minutes after the last, an hour after the first')
    tmp, _ = setup()
    due_state(tmp, t17n=MCP)
    put_book(tmp, landing={'first': time.time() - 700, 'last': time.time() - 100})
    r, by, order = pass_over(tmp)
    check(not order and 'under 10 minutes old' in r.stdout, 'the retry waits for the spell too: ' + r.stdout)
    put_book(tmp, landing={'first': time.time() - 3700, 'last': time.time()})
    r, by, order = pass_over(tmp)
    check(order == ['t17n'] and book(tmp)['landing'] == {}, 'then once for all of them: %s' % order)

    tmp, _ = setup()
    due_state(tmp, t17n=MCP)
    quota = tmp / 'agents' / 'state' / 'quota'
    (quota / 'restart-all.json').write_text(json.dumps({'until': time.time() + 60}))
    r, by, order = pass_over(tmp)
    check(not order and 'a restart of every session is running' in r.stdout, 'a restart hold: ' + r.stdout)
    (quota / 'restart-all.json').unlink()
    with open(quota / 'switch.lock', 'a') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        r, by, order = pass_over(tmp)
    check(not order and 'migration is running' in r.stdout, 'a migration: ' + r.stdout)
    asked, _ = setup()
    due_state(asked, t17n=dict(MCP, status='working', session='worker-session-1'))
    put_book(asked, waiting={'worker-session-1': {'address': 't17n', 'reason': 'x', 'since': time.time() - 3700}})
    with open(asked / 'agents' / 'state' / 'quota' / 'switch.lock', 'a') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        pass_over(asked)
    check(not sent(json.loads((asked / 'state.json').read_text()), 't17n'), 'and nobody is asked to save for a restart that cannot happen')
    r, by, order = pass_over(tmp, 'by-itself', '--off', 'watching it')
    r, by, order = pass_over(tmp)
    check(not order and 'the automatic start is off (watching it)' in r.stdout, 'the switch: ' + r.stdout)
    r, by, order = pass_over(tmp, 'restart-all', '--dry-run')
    check(r.returncode == 0 and 'would restart' in r.stdout, 'by hand it keeps working')
    pass_over(tmp, 'by-itself', '--on')
    check(pass_over(tmp)[2] == ['t17n'], 'and on again')


def test_a_landing_says_what_it_means_and_waits_for_the_later_one():
    import session_rotate as rot
    tmp, _ = setup()
    due_state(tmp, t17n=MCP)
    out = {'diff': 'rules/a.md\nnew-kind/x.bin', 'show': '{}'}
    told, passes = [], []
    with patch.dict(os.environ, env_for(tmp), clear=True), patch.object(rot, 'git_out', side_effect=lambda repo, verb, *a: out[verb]), \
            patch.object(rot, 'tell', side_effect=lambda *a: told.append(a)), patch.object(rot, 'by_itself', side_effect=lambda *a, **k: passes.append(k)), \
            patch.object(rot, 'LANDING_QUIET_S', 0.2), patch('builtins.print') as said:
        first = rot.rotation_lock('restart-wait.lock')
        rot.after_landing('a' * 40, 'b' * 40, 't1')
        check(not passes and len(told) == 1 and 'new-kind/x.bin' in told[0][1], 'an earlier one already waits; an unknown kind is told: %s' % told)
        first.close()
        rot.after_landing('a' * 40, 'b' * 40, 't1')
        check(len(passes) == 1 and len(told) == 1, 'one pass, and the unknown kind only once: %s %s' % (passes, told))
        check('Claude lines, Codex lines' in str(said.call_args_list), 'a rules landing means changed lines')
    r, by, order = pass_over(tmp, 'by-itself', '--off')
    with patch.dict(os.environ, env_for(tmp), clear=True), patch('builtins.print') as said:
        put_book(tmp, landing={})
        rot.by_itself('t1', landing=True)
    check('a dry run, nothing was restarted' in str(said.call_args_list) and '| MCP servers | would restart' in str(said.call_args_list)
          and not pass_over(tmp)[2], 'switched off, a landing only says which it would restart: %s' % said.call_args_list)


def test_a_machine_that_was_away_or_behind_catches_up():
    for others, reason in (({'mute': ['box']}, 'its machine did not answer'), ({'commits': {'box': 'c0'}}, 'does not have this config yet')):
        tmp, _ = setup()
        due_state(tmp, others, box_t9=MCP, t17n=MCP)
        r, by, order = pass_over(tmp)
        check(order == ['t17n'] and reason in r.stdout, '%s: %s' % (reason, r.stdout))
        state = json.loads((tmp / 'state.json').read_text())
        state.update(mute=[], commits={})
        (tmp / 'state.json').write_text(json.dumps(state))
        check(pass_over(tmp)[2] == ['t17n', 'box/t9'], 'it goes once its machine is back')


def test_a_machine_that_is_behind_gets_the_config_pushed_once_per_version():
    import session_rotate as rot
    import settings_split
    pushed, have = [], {'box': 'c0', 'two': 'c1'}

    def here_on(machine, **query):
        return {'commit': have.get(machine, 'c1'), 'sessions': {}}
    targets = [dict(address=m + '/t1', name=m, machine=m, method='shell', role='', last={}, info={}, session='s-' + m, pid=1, home='',
                    agent='claude-code') for m in ('box', 'two')]
    note = {}
    tmp, _ = setup()
    env = env_for(tmp)
    del env['SESSION_ROTATE_HC']
    with patch.dict(os.environ, env, clear=True), patch.object(rot, 'here_on', side_effect=here_on), \
            patch.object(rot, 'git_out', return_value='c1'), patch.object(rot, 'fleet', side_effect=lambda **k: ([dict(t) for t in targets], [])), \
            patch.object(settings_split, 'remotes', side_effect=lambda: pushed.append(dict(have))):
        rot.survey('', note, dry=True)
        check(not pushed, 'a dry run pushes nothing')
        for _ in range(2):
            rows_, _notes = rot.survey('', note)
        check(len(pushed) == 1 and note['sent'] == {'box': 'c1'}, 'once for the one that is behind: %s %s' % (pushed, note))
        have['two'] = 'c0'
        rot.survey('', note)
    check(len(pushed) == 2 and note['sent'] == {'box': 'c1', 'two': 'c1'}, 'and once when another falls behind: %s %s' % (pushed, note))


def test_only_a_landing_that_is_still_checked_pauses_the_pass():
    import session_rotate as rot
    repo = Path(tempfile.mkdtemp(prefix='pending-test-'))
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    record = repo / '.git' / 'agent-config-postmerge-pending.json'
    with patch.object(rot, 'HERE', repo / 'bin'):
        check(not rot.landings_unchecked(), 'no landing yet')
        for rows_, want in (([], False), ([{'sha': 'a' * 40, 'before': 'b' * 40}], True)):
            record.write_text(json.dumps({'pending': rows_}))  # as bin/config-land-check.py writes it
            check(rot.landings_unchecked() == want, 'pending %s' % rows_)


def test_every_session_is_in_the_report_and_an_unknown_part_restarts_nothing():
    tmp, _ = setup()
    outside = [{'pid': 77, 'cwd': '/w/site', 'version': '2.1.331', 'session': 'out-1', 'home': ''},
               {'pid': 78, 'cwd': '/w/job', 'version': '2.1.331', 'session': 'job-1', 'home': '/home/x/.claude-side', 'headless': True}]
    due_state(tmp, {'outside': outside, 'unlisted': [{'pid': 79, 'host': 'codex'}], 'others': {'pid 77': MCP, 'pid 78': MCP, 'pid 79': MCP}}, t17n={'unknown': ['MCP servers']}, t20=dict(MCP, argv=['env']))
    r, by, order = pass_over(tmp)
    check(not order and r.stdout.startswith('8 sessions: 5 not needed, 1 not possible, 2 waiting'), 'all eight: ' + r.stdout)
    for line in ('| pid 77 | site | MCP servers | waiting: it runs outside Herdr', '| pid 79 | codex | MCP servers | waiting: it runs outside Herdr', '| pid 78 | job | MCP servers | not needed: a headless run',
                 '| t20 | t20 | MCP servers | not possible: its terminal ends with Codex', '| t17n | build-it | - | not needed: cannot tell: MCP servers'):
        check(line in r.stdout, line + ' is missing: ' + r.stdout)


def test_after_a_day_its_lead_hears_it_once():
    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, status='working', parent='t14j', session='worker-session-1'))
    put_book(tmp, waiting={'worker-session-1': {'address': 't17n', 'reason': 'x', 'since': time.time() - 90000, 'asked': 'w1'}})
    for _ in range(2):
        pass_over(tmp)
    heard = sent(json.loads((tmp / 'state.json').read_text()), 't14j')
    check(len(heard) == 1 and 'has waited a day' in heard[0] and 'it is working' in heard[0] and '\n' not in heard[0], 'one line: %s' % heard)


def test_his_unsent_text_holds_a_session_however_old_and_it_is_reported_once():
    helper = {'id': 'a1', 'task': 'build it', 'folder': '/x', 'state': 'running'}
    for change, reason in (({'screen': TYPED}, 'text in its prompt box'), ({'screen': DIALOG}, 'its prompt box cannot be read'),
                           ({'status': 'blocked'}, 'a question or dialog is open'),
                           ({'moment': {'work': ['node']}}, 'its background shell or monitor still runs node'),
                           ({'moment': {'helpers': [helper]}}, 'its helper a1 is still at work')):
        tmp, _ = setup()
        due_state(tmp, t17n=dict(MCP, parent='t14j', session='worker-session-1', **change))
        for _ in range(2):
            r, by, order = pass_over(tmp)
        state = json.loads((tmp / 'state.json').read_text())
        heard = sent(state, 't14j')
        check(not order and not sent(state, 't17n'), '%s: never restarted and never typed into: %s' % (reason, r.stdout))
        check(len(heard) == 1 and 'is held back from' in heard[0] and 'build-it (t17n)' in heard[0] and reason in heard[0],
              '%s: said at once and once, by name: %s' % (reason, heard))
    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, screen=TYPED, session='worker-session-1'))
    put_book(tmp, waiting={'worker-session-1': {'address': 't17n', 'reason': 'x', 'since': time.time() - 40 * 86400}})
    r, by, order = pass_over(tmp)
    check(not order and not sent(json.loads((tmp / 'state.json').read_text()), 't17n'), 'however old, his words hold it: ' + r.stdout)
    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, parent='t14j', screen=TYPED), t14j={'screen': TYPED})
    pass_over(tmp)
    state = json.loads((tmp / 'state.json').read_text())
    check(not sent(state, 't14j') and len(sent(state, 't1')) == 1, 'a lead with his words in its box is not typed into; the Orchestrator hears it')
    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, parent='t14j', screen=TYPED), t14j={'screen': TYPED}, t1={'screen': TYPED})
    pass_over(tmp)
    check(not book(tmp)['waiting']['w1']['told'], 'with nobody who can take it the report waits')


def test_nothing_is_typed_over_his_words_or_into_a_dialog():
    import session_rotate as rot
    info = {'status': {'state': 'idle'}, 'foreground': {'argv': ['/x/claude-launch.py']}, 'argv': ['/bin/zsh']}
    for box, state, agent, goes in (('', 'idle', None, True), ('text', 'idle', None, False), (None, 'idle', None, True),
                                    (None, 'idle', 'claude-code', False), ('', 'blocked', None, False)):
        sends = []
        with patch.object(rot, 'left_alone', return_value=''), patch.object(rot, 'typed_text', return_value=box), \
                patch.object(rot, 'detail', return_value=dict(info, status={'state': state})), \
                patch.object(rot, 'hc', side_effect=lambda *a, **k: sends.append(a) or subprocess.CompletedProcess(a, 0, '', '')):
            went = rot.tell('t1', 'x', agent)
        check(went == goes and bool(sends) == goes, 'a report, box %r, %s, %s: %s' % (box, state, agent, sends))
    for box in ('text', ''):
        sends = []
        with patch.object(rot, 'typed_text', return_value=box), patch.object(rot, 'readable', return_value=info), \
                patch.object(rot, 'hc', side_effect=lambda *a, **k: sends.append(a)):
            rot.back_to_work('t1', 'why', False, True)
        check(bool(sends) == (box == ''), 'carry on, box %r: %s' % (box, sends))
    # the rotation by age is a restart by itself too
    for typed_on, sends_before in (('', 0), ('SESSION ROTATION', 1), ('/compact', 2)):
        change = dict(screen=TYPED) if not typed_on else dict(types_on=typed_on, typed_screen=TYPED)
        tmp, _ = setup(**change)
        r, state = run(tmp, 'rotate', 't1', *fast())
        texts = sent(state, 't1')
        check(r.returncode == 1 and len(texts) == sends_before and 'text in its prompt box' in r.stdout and '/exit' not in texts,
              'typed %s: left running: %s %s' % (typed_on or 'before', texts and [x[:20] for x in texts], r.stdout + r.stderr[-300:]))


def test_a_machine_under_his_sleep_order_is_left_alone_and_made_up_for_later():
    import session_rotate as rot
    import settings_split
    tmp, _ = setup()
    due_state(tmp, t17n=MCP, box_t9=MCP)
    registry = {'machines': [{'name': 'home', 'local': True}, {'name': 'box', 'herdr': 'box', 'ssh': 'user@box.invalid'}]}
    (tmp / 'machines.json').write_text(json.dumps(registry))
    order = tmp / 'sleep-order.json'
    order.write_text(json.dumps({'machine': 'box', 'quiet': True, 'until': None}))
    r, by, gone = pass_over(tmp)
    state = json.loads((tmp / 'state.json').read_text())
    check(gone == ['t17n'] and 'box: quiet on his order' in r.stdout and 'unreadable' not in r.stdout,
          'the others go on, and it is named once: %s %s' % (gone, r.stdout + r.stderr[-300:]))
    check(not [c for c in state['calls'] if any('box' in a for a in c)] and not [q for q in state['probes'] if q[0] == 'box'],
          'no restart and no look: %s' % [c for c in state['calls'] if any('box' in a for a in c)])
    with patch.dict(os.environ, env_for(tmp), clear=True), patch('builtins.print'):
        check(rot.hc('get', 'box/t9').returncode == 125 and rot.hc('exec', '--on', 'box', '--', 'true').returncode == 125
              and rot.probe('box', mode='facts')['error'].startswith('skipped') and rot.here_on('box', mode='needs')['error'].startswith('skipped')
              and not rot.tell('box/t9', 'x') and rot.rotate('box/t9') == 1
              and not rot.due(terms=[{'address': 'box/t9', 'agent': 'claude-code'}]), 'every other way there is shut too')
        ran = []
        with patch('connector_registry.export_catalogs', return_value=[]):
            got = settings_split.remotes(run=lambda *a, **k: ran.append(a))
        check(not ran and got == [('box', 'skipped: quiet on his order')], 'no config is pushed there: %s' % got)
    order.unlink()
    check(pass_over(tmp)[2] == ['t17n', 'box/t9'], 'awake again, its restart is made up for')
    tmp, _ = setup()
    due_state(tmp, t17n=MCP)
    (tmp / 'machines.json').write_text(json.dumps(registry))
    (tmp / 'sleep-order.json').write_text(json.dumps({'machine': 'home', 'quiet': True, 'until': None}))
    r, by, gone = pass_over(tmp)
    state = json.loads((tmp / 'state.json').read_text())
    check(not gone and 'this machine: quiet on his order' in r.stdout
          and not [c for c in state['calls'] if c[:1] in (['get'], ['read'], ['send']) and '/' not in c[1]]
          and not [q for q in state['probes'] if q[0] == ''], 'with this one quiet nothing here is looked at: ' + r.stdout)
    before = len(state['calls'])
    with patch.dict(os.environ, env_for(tmp), clear=True), patch('builtins.print') as said:
        check(not rot.due(terms=[{'address': 't1', 'agent': 'claude-code'}]) and rot.rotate('t1') == 1
              and 'quiet on his order' in str(said.call_args_list), 'the rotation by age neither: %s' % said.call_args_list)
    check(len(json.loads((tmp / 'state.json').read_text())['calls']) == before, 'not one look')
    env = env_for(tmp)
    del env['SESSION_ROTATE_PROBE']
    with patch.dict(os.environ, env, clear=True), patch.object(rot, 'here', return_value={}) as read:
        check(rot.here_on(None, mode='moment')['error'].startswith('skipped') and not read.called, 'nor are its processes read')
    # his order arrives while a pass is under way
    tmp, _ = setup()
    due_state(tmp, t17n=MCP, box_t9=MCP)
    (tmp / 'machines.json').write_text(json.dumps(registry))
    tried = []

    def attempt(row, note, rows, wait):
        tried.append(row['address'])
        (tmp / 'sleep-order.json').write_text(json.dumps({'machine': 'box', 'quiet': True, 'until': None}))
        row.update(verdict='restarted')
    with patch.dict(os.environ, env_for(tmp), clear=True), patch.object(rot, 'attempt', side_effect=attempt), patch('builtins.print') as said:
        rot.by_itself()
    check(tried == ['t17n'] and 'waiting: quiet on his order' in str(said.call_args_list), 'asked again before each: %s' % tried)


def test_it_is_off_until_switched_on_and_a_landing_only_writes_what_it_would_do():
    tmp, _ = setup()
    due_state(tmp, t17n=MCP)
    (tmp / 'agents' / 'state' / 'quota' / 'restart-by-itself.switch').unlink()
    put_book(tmp, landing={'first': time.time() - 700, 'last': time.time() - 700})
    import session_rotate as rot
    with patch.dict(os.environ, env_for(tmp), clear=True), patch('builtins.print') as said:
        rot.by_itself(landing=True)
    written = (tmp / 'agents' / 'state' / 'quota' / 'restart-reports' / 'by-itself.md').read_text()
    state = json.loads((tmp / 'state.json').read_text())
    check('never switched on' in written and '| t17n | build-it | MCP servers | would restart |' in written, 'who and why, to read first: ' + written)
    check(not sent(state, 't17n') and not [q for q in state['probes'] if q[1]['mode'] == 'stop'] and book(tmp)['landing'] == {}
          and not book(tmp)['tries'], 'and nothing happened: %s' % said.call_args_list)
    r, by, order = pass_over(tmp)
    check(not order and 'never switched on' in r.stdout, 'the later turns do not even look: ' + r.stdout)
    pass_over(tmp, 'by-itself', '--on')
    check(pass_over(tmp)[2] == ['t17n'], 'his word turns it on')


def test_a_failed_check_after_a_restart_stops_the_pass():
    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, stuck=True), t14j=MCP)
    for _ in range(2):
        r, by, order = pass_over(tmp)
        check(order == ['t17n'] and 'waiting: stopped after build-it: it still holds an older config' in r.stdout,
              'no other is started, also at a later turn: %s %s' % (order, r.stdout))
    check([('by-itself --on' in x) for x in sent(json.loads((tmp / 'state.json').read_text()), 't1')] == [True], 'the lead hears once how to go on')
    tmp2, _ = setup()
    due_state(tmp2, t17n=dict(MCP, stuck=True, parent='t14j'), t14j={'screen': TYPED})
    state = json.loads((tmp2 / 'state.json').read_text())
    next(x for x in state['terminals'] if x['address'] == 't1')['screen'] = TYPED
    (tmp2 / 'state.json').write_text(json.dumps(state))
    pass_over(tmp2)
    check(not sent(json.loads((tmp2 / 'state.json').read_text()), 't14j'), 'not into his words')
    state = json.loads((tmp2 / 'state.json').read_text())
    next(t for t in state['terminals'] if t['address'] == 't14j')['screen'] = EMPTY
    (tmp2 / 'state.json').write_text(json.dumps(state))
    for _ in range(2):
        pass_over(tmp2)
    check(len(sent(json.loads((tmp2 / 'state.json').read_text()), 't14j')) == 1 and not book(tmp2)['owed'], 'and it is told once the box is empty')
    pass_over(tmp, 'by-itself', '--on')
    check(pass_over(tmp)[2] == ['t17n', 't14j'], 'after a look it goes on')
    import session_rotate as rot
    for shell, stops in ((True, True), (False, False)):
        tmp, _ = setup()
        due_state(tmp, t17n=MCP, t14j=MCP)
        tried = []

        def attempt(row, note, rows, wait):
            tried.append(row['address'])
            raise OSError('boom')
        with patch.dict(os.environ, env_for(tmp), clear=True), patch.object(rot, 'attempt', side_effect=attempt), \
                patch.object(rot, 'foreground_is_shell', return_value=shell), patch('builtins.print'):
            rot.by_itself()
        check(len(tried) == (1 if stops else 2), 'broke with the session %s: %s' % ('down' if shell else 'up', tried))


def test_the_five_minute_observer_reads_each_restarted_session_again():
    import session_rotate as rot
    boss = dict(address='t1', role='orchestrator', machine=None, session='boss-session', info={'cwd': '/w'}, agent='claude-code')
    row = dict(boss, address='t17n', role='', session='worker-session-1', method='shell', name='build-it', needs=['MCP servers'],
               want='w1', order=0)
    live = [{'address': 't17n', 'state': 'live'}]
    for wrote, listed, want in (('', live, ''), ('no reading', live, 'no reading'), ('', [], 'does not show it')):
        asked = []
        with patch.object(rot, 'rearm_observer', side_effect=lambda *a: asked.append(a) or wrote), \
                patch.object(rot, 'terminals', return_value=listed):
            got = rot.observed_again('t17n', boss, '/w')
        check((got == '' if not want else want in got) and asked == [('t1', 'boss-session', '/w')], 'observer %r: %r %s' % (want, got, asked))
    tmp, _ = setup()
    seen, counted = [], []
    with patch.dict(os.environ, env_for(tmp), clear=True), patch.object(rot, 'isolated', return_value=False), \
            patch.object(rot, 'unsafe', return_value=('', False)), patch.object(rot, 'detail', return_value={'cwd': '/w'}), \
            patch.object(rot, 'here_on', return_value={}), patch.object(rot, 'observer_root', return_value='/w'), \
            patch.object(rot, 'restart_one', side_effect=lambda *a, **k: counted.append(len(book(tmp)['tries'][row['session']])) or {'verdict': 'OK'}), \
            patch.object(rot, 'tell'), \
            patch.object(rot, 'observed_again', side_effect=lambda *a: seen.append(a) or 'no reading'):
        rot.attempt(row, rot.notebook(), [boss, row], 1)
    check(seen == [('t17n', boss, '/w')] and row['verdict'] == 'CHECK' and row['why'] == 'no reading', 'a worker too: %s %s' % (seen, row))
    check(counted == [1], 'the try is on file before the stop, so a pass that dies still counts: %s' % counted)


def test_the_proof_names_a_lost_timer_and_a_changed_parent():
    timers = ['repeats "7 9 * * *": look at the queue', 'once "30 14 25 12 *": tell him', 'wakes 14:30: go on']
    for after, want in ({'carried': timers[:2]}, 'restarted'), ({'carried': timers[:1]}, 'CHECK: 1 of 2 timers not seen after the restart (once "30 14 25 12 *")'), \
            ({'carried': timers[:1], 'timers': timers[:1]}, 'restarted'), ({'carried': None}, 'CHECK: 2 of 2 timers'):
        tmp, _ = setup()
        due_state(tmp, t17n=dict(MCP, moment={'timers': timers}, after=after))
        r, by, order = pass_over(tmp)
        check('| MCP servers | %s' % want in r.stdout and 'tell him' not in r.stdout, '%s: %s' % (after, r.stdout + r.stderr[-300:]))
    typed = [t for t in sent(json.loads((tmp / 'state.json').read_text()), 't17n') if t.startswith('clear')][0]
    check('Set your next wake-up again (it wakes 14:30)' in typed, 'the wake-up that ended with the process is named: ' + typed[-500:])
    import session_rotate as rot
    target = dict(address='t1', machine=None, agent='claude-code', session='s', info={})
    good = {'version': 'v', 'sessions': {'t1': {'needs': [], 'unknown': [], 'holds': 'v', 'behind': False}}}
    with patch.object(rot, 'here_on', return_value=good), patch.object(rot, 'detail', return_value={'parent': 't9'}):
        check(rot.prove(target, {'parent': 't9'}, {}, 0) == '', 'all there')
        check('its parent was t2 and is t9' in rot.prove(target, {'parent': 't2'}, {}, 0), 'the parent link')
    good['sessions']['t1']['holds'] = ''
    with patch.object(rot, 'here_on', return_value=good), patch.object(rot, 'detail', return_value={}):
        check('config version was not read' in rot.prove(target, {}, {}, 0), 'no record since its start')


def test_a_machine_reads_its_own_sessions():
    import rules_reread
    import session_rotate as rot
    tmp = Path(tempfile.mkdtemp(prefix='here-test-')).resolve()   # the capacity gate refuses macOS' linked /var
    now = time.time()
    table = {10: (1, 'claude', 5000), 11: (10, 'zsh', 4990), 12: (11, 'node', 4980), 13: (10, 'zsh', 300), 14: (13, 'sleep', 300),
             15: (13, 'Python', 300), 16: (10, 'node', 4990)}
    with patch.object(rot, 'bash_tool_shells', side_effect=lambda pids: {p for p in pids if p != 11}):
        check(rot.running_work(table, 10) == ['Python', 'sleep'], "an MCP server's own shell is none: %s" % (rot.running_work(table, 10),))
        check(rot.running_work({10: (1, 'claude', 100), 20: (10, 'zsh', 90)}, 10) == ['zsh'], 'a shell with nothing below it still counts')

    def git(folder, *args):
        subprocess.run(['git', '-C', str(folder), '-c', 'user.name=a', '-c', 'user.email=a@example.com', *args], check=True,
                       capture_output=True)
    path = tmp / 'p' / 's.jsonl'
    logs = path.with_suffix('') / 'subagents'
    logs.mkdir(parents=True)
    path.write_text(json.dumps({'type': 'attachment', 'timestamp': datetime.fromtimestamp(now, timezone.utc).isoformat(), 'attachment': {
        'type': 'session_cron_carry', 'tasks': [{'id': 'ab', 'cron': '7 9 * * *', 'prompt': 'look at\nthe queue', 'recurring': True}]}}) + '\n')
    for name, facts, wrote, dirty in (('done', {'finished': True}, 0, False), ('plain', {}, 0, None), ('dirty', {}, 0, True),
                                      ('clean', {}, 0, False), ('quiet', {}, 4000, None), ('before', {}, 9000, None)):
        own = {}
        if dirty is not None and name != 'done':
            folder = tmp / name
            folder.mkdir()
            git(folder, 'init', '-q')
            git(folder, 'commit', '-q', '--allow-empty', '-m', 'x')
            if dirty:
                (folder / 'new').write_text('x')
            own = {'worktreePath': str(folder)}
        (logs / ('agent-%s.meta.json' % name)).write_text(json.dumps(dict({'description': 'do; "it"', 'agentType': 'x'}, **facts, **own)))
        (logs / ('agent-%s.jsonl' % name)).write_text('{}')
        os.utime(logs / ('agent-%s.jsonl' % name), (now - wrote, now - wrote))
    got = {h['id']: h['state'] for h in rot.open_helpers(path, now - 5000, '/cwd')}
    check(got == {'plain': 'running', 'dirty': 'uncommitted', 'clean': 'running', 'quiet': 'running'}, 'every unfinished one: %s' % got)
    (logs / 'agent-gone.meta.json').write_text(json.dumps({'worktreePath': str(tmp / 'removed')}))
    (logs / 'agent-gone.jsonl').write_text('{}')
    check({h['id']: h['state'] for h in rot.open_helpers(path, now - 5000, '/cwd')}['gone'] == 'running', 'a folder that is gone holds no changes')
    named = {h['id']: (h['task'], h['folder']) for h in rot.open_helpers(path, now - 5000, '/cwd')}
    check(named['plain'] == ('do it', '/cwd') and named['dirty'][1] == str(tmp / 'dirty'), 'with their folder and a title a shell can take: %s' % named)
    check(rot.carried(path, now - 9) == ['repeats "7 9 * * *": look at the queue'] and rot.carried(path, now + 9) is None, 'the carried timers')

    root = tmp / 'capacity'
    import importlib.util
    spec = importlib.util.spec_from_file_location('gate_under_test', ENGINE.parent / 'local-capacity.py')
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    with patch.dict(os.environ, LOCAL_CAPACITY_ROOT=str(root)):
        check(rot.capacity_of('abcdef12-x', set()) == ([], []), 'no capacity record, nothing held')
        gate.secure_root(root)
        gate.write_claims(root, {'0' * 8 + '-0000-0000-0000-' + '0' * 12: 'abcdef12 walk'})
        check(rot.capacity_of('abcdef12-1', set()) == (['a simulator'], []) and rot.capacity_of('12345678-1', set()) == ([], []),
              'a simulator belongs to its owner only: %s' % (rot.capacity_of('abcdef12-1', set()),))
    rows_ = {'version': 'v', 'agents': [dict(session='s1', terminal='t1', host='claude', needs=[], unknown=[], want='w', behind=False, holds='v')]}
    asked = [dict(address='t1', terminal='t1', agent='claude-code', session='s1', pid=1), dict(address='t2', terminal='t2', agent='claude-code', session='s2', pid=2),
             dict(address='t3', terminal='t3', agent='claude-code', session='s3', pid=None)]
    with patch.object(rules_reread, 'behind', return_value=rows_), patch.object(rules_reread, 'started_with', return_value={'x': '1'}) as started, \
            patch.object(rules_reread, 'needs', return_value=(['MCP servers'], [], 'w2')):
        got = rot.here({'mode': 'needs', 'sessions': asked})['sessions']
    check(got['t1']['holds'] == 'v' and got['t2']['needs'] == ['MCP servers'] and started.call_args[0][0]['pid'] == 2, 'without a record: from its start: %s' % got)
    check(got['t3']['needs'] == [] and got['t3']['unknown'], 'not found: unknown, never a restart')
    with patch.object(rules_reread, 'behind', return_value=None):
        check('error' in rot.here({'mode': 'needs', 'sessions': []}), 'unreadable records are an error, not "nobody"')


def down_at_its_shell(tmp, address, birth, session, hours=25):
    # A pass stopped this session `hours` ago and never got it back.
    path = tmp / 'state.json'
    state = json.loads(path.read_text())
    next(t for t in state['terminals'] if t['address'] == address).update(fg=['/bin/zsh'])
    path.write_text(json.dumps(state))
    quota = tmp / 'agents' / 'state' / 'quota'
    quota.mkdir(parents=True, exist_ok=True)
    at = int(time.time() - hours * 3600)
    with open(quota / 'rotations.jsonl', 'a') as fh:
        fh.write(json.dumps(dict(address=address, step='exited', at=at, birth=birth, agent='claude-code', session=session,
                                 command='clear && ~/.agents/bin/claude-launch.py --model sonnet --effort high --resume ' + session)) + '\n')
    put_book(tmp, tries={**book(tmp).get('tries', {}), session: [{'at': at, 'want': 'w1', 'ok': False, 'told': True}]})


LISTED = {'1': {'app': 'shell', 'state': 'working', 'title': 'x'}}


def test_what_herdr_lists_as_at_work_holds_and_its_own_ready_never_clears_it():
    for records, goes in (({}, True), ({'1': dict(LISTED['1'], state='done')}, True), (LISTED, False),
                          ({'2': {'app': 'agent', 'state': 'working'}}, False)):
        tmp, _ = setup()
        due_state(tmp, t17n=dict(MCP, records=records))
        r, by, order = pass_over(tmp)
        check(bool(order) == goes and ('Herdr lists 1' in r.stdout) != goes, 'records %s: %s %s' % (records, order, r.stdout + r.stderr[-300:]))
    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, status='working', session='worker-session-1', records=LISTED))
    put_book(tmp, waiting={'worker-session-1': {'address': 't17n', 'reason': 'x', 'since': time.time() - 3700}})
    r, by, order = pass_over(tmp)
    texts = sent(json.loads((tmp / 'state.json').read_text()), 't17n')
    check(not order and len(texts) >= 1 and 'ROTATION DEFERRED' in texts[0] and 'Herdr lists 1' in r.stdout
          and not any(t.startswith(('/exit', 'clear')) for t in texts), 'it said READY and still holds: %s %s' % (order, r.stdout + r.stderr[-300:]))


def test_the_agents_of_a_running_workflow_hold_it():
    import session_rotate as rot
    now = time.time()
    path = Path(tempfile.mkdtemp(prefix='flow-test-')) / 's.jsonl'
    flow = path.with_suffix('') / 'subagents' / 'workflows' / 'wf_1'
    flow.mkdir(parents=True)

    def agent(key, age=0):
        (flow / ('agent-%s.meta.json' % key)).write_text('{}')
        (flow / ('agent-%s.jsonl' % key)).write_text('{}')
        os.utime(flow / ('agent-%s.jsonl' % key), (now - age, now - age))
    for key, age in (('a', 0), ('b', 0), ('old', 9000)):
        agent(key, age)
    (flow / 'journal.jsonl').write_text('{"type":"started","agentId":"a"}\nnot json\n{"type":"started","agentId":"b"}\n'
                                        '{"type":"result","agentId":"b"}\n')
    got = [(h['id'], h['state'], h['task']) for h in rot.open_helpers(path, now - 5000, '/cwd')]
    check(got == [('a', 'workflow', 'wf_1')], 'only the one that started here and has no result: %s' % got)
    ended = path.with_suffix('') / 'workflows'
    ended.mkdir()
    for status, left in (('running', 1), ('completed', 0), ('killed', 0)):
        (ended / 'wf_1.json').write_text(json.dumps({'status': status}))
        check(len(rot.open_helpers(path, now - 5000, '/cwd')) == left, 'a workflow that is %s' % status)
    helper = {'id': 'a7', 'task': 'wf_1', 'folder': '/x', 'state': 'workflow'}
    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, status='working', session='worker-session-1', moment={'helpers': [helper]}))
    put_book(tmp, waiting={'worker-session-1': {'address': 't17n', 'reason': 'x', 'since': time.time() - 3700}})
    r, by, order = pass_over(tmp)
    check(not order and not any(t.startswith(('/exit', 'clear')) for t in sent(json.loads((tmp / 'state.json').read_text()), 't17n')),
          'READY does not clear it either: %s' % r.stdout)


def test_a_session_left_at_its_shell_is_finished_whatever_else_pauses_the_pass():
    import session_rotate as rot
    tmp, _ = setup()
    due_state(tmp, t14j=MCP)
    down_at_its_shell(tmp, 't17n', 12, 'w1', hours=1000)
    quota = tmp / 'agents' / 'state' / 'quota'
    (quota / 'restart-all.json').write_text(json.dumps({'until': time.time() + 600}))
    put_book(tmp, landing={'first': time.time(), 'last': time.time()})
    (quota / 'restart-by-itself.stopped').write_text('stopped after x\n')
    (quota / 'restart-by-itself.switch').write_text('watching it\n')
    with patch.dict(os.environ, env_for(tmp), clear=True), patch.object(rot.quota_resume, 'soft_stop', return_value=('w', 99, 0)), \
            patch('builtins.print') as said:
        rot.by_itself(wait=10)
    state = json.loads((tmp / 'state.json').read_text())
    by = {t['address']: t for t in state['terminals']}
    check(by['t17n']['fg'] != ['/bin/zsh'] and not by['t14j'].get('renewed'),
          'a day-old one comes back under a hold file, a fresh landing, the soft stop and --off; nothing else starts: %s' % said.call_args_list)

    tmp, _ = setup()
    due_state(tmp, t17n=MCP)
    down_at_its_shell(tmp, 't1', 11, SESSION)
    state = json.loads((tmp / 'state.json').read_text())
    next(t for t in state['terminals'] if t['address'] == 't1')['dead_shell'] = True
    (tmp / 'state.json').write_text(json.dumps(state))
    put_book(tmp, tries={SESSION: [{'at': time.time() - 90000, 'want': 'w1', 'ok': False}] * 3})
    r, by, order = pass_over(tmp, 'by-itself', '--relaunch-wait', '1')
    state = json.loads((tmp / 'state.json').read_text())
    heard = sent(state, 't14j')
    check(len(heard) == 1 and 'FAILED' in heard[0] and '(t1)' in heard[0] and not [x for x in sent(state, 't1') if 'FAILED' in x],
          'the Orchestrator is down, so another lead hears it, whatever the try count: %s %s' % (heard, r.stdout + r.stderr[-300:]))

    tmp, _ = setup()
    due_state(tmp, t17n=MCP)
    with patch.dict(os.environ, env_for(tmp), clear=True):
        check(rot.start_finish() is None, 'nobody down: the tick starts nothing')
        down_at_its_shell(tmp, 't17n', 12, 'w1', hours=1000)
        pid = rot.start_finish()
        check(bool(pid), 'the tick takes one that is down up again')
        if pid:
            os.waitpid(pid, 0)
    by = {t['address']: t for t in json.loads((tmp / 'state.json').read_text())['terminals']}
    check(by['t17n']['fg'] != ['/bin/zsh'], 'and it is back')


def test_the_last_look_before_the_signal_holds_what_changed():
    import session_rotate as rot
    home = Path(tempfile.mkdtemp(prefix='look-test-'))
    (home / 'sessions').mkdir()
    fake = home / 'hc'
    fake.write_text('#!/bin/sh\nsleep $(cat %s/slow)\ncat %s/$1\n' % (home, home))
    os.chmod(fake, 0o755)
    info = {'status': {'state': 'idle'}, 'turn': 3, 'status_ms': 9}

    def stop(now_info, screen, was_screen=EMPTY, sid='s', slow='0'):
        (home / 'get').write_text(json.dumps(now_info))
        (home / 'read').write_text(screen)
        (home / 'slow').write_text(slow)
        old = subprocess.Popen(['sleep', '60'])  # this test's own process stands in for Claude
        (home / 'sessions' / ('%d.json' % old.pid)).write_text(json.dumps({'sessionId': 's'}))
        query = dict(mode='stop', root=old.pid, session=sid, kill=False, pid=None, homes=[str(home)],
                     look=dict(terminal='t1', hc=str(fake), was=rot.glance_of(info, was_screen)))
        out = subprocess.run([sys.executable, '-I', '-', json.dumps(query)], input=rot.PROBE, capture_output=True, text=True, timeout=60)
        try:
            old.wait(timeout=2)
            alive = False
        except subprocess.TimeoutExpired:
            alive = True
            old.kill()
            old.wait()
        return json.loads(out.stdout or '{}'), alive
    got, alive = stop(info, EMPTY)
    check(not alive and 'now' in got, 'nothing changed: it is stopped: %s' % got)
    for name, args in (('a shell it just started', (dict(info, records=LISTED), EMPTY)), ('a new turn', (dict(info, turn=4), EMPTY)),
                       ('it works now', (dict(info, status={'state': 'working'}), EMPTY)), ('words in the box', (info, TYPED)),
                       ('a dialog', (info, DIALOG)), ('a draft he stashed', (info, EMPTY.replace('some answer', 'draft stashed'))),
                       ('another mode', (info, EMPTY.replace('auto mode on', 'plan mode on')))):
        got, alive = stop(*args)
        check(alive and got.get('changed') and 'now' not in got, '%s holds it: %s' % (name, got))
    got, alive = stop(info, EMPTY, slow='0.8')
    check(alive and got.get('changed'), 'two reads over 1 s hold it: %s' % got)
    got, alive = stop(info, EMPTY, sid='other')
    check(alive and got.get('changed'), 'another conversation: %s' % got)

    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, moved=True), t14j=MCP)
    r, by, order = pass_over(tmp)
    state = json.loads((tmp / 'state.json').read_text())
    looked = [q[1].get('look') for q in state['probes'] if q[1]['mode'] == 'stop']
    check(looked and all(x and x['was'][0] == 'idle' and x['terminal'] in ('t17n', 't14j') for x in looked), 'the pass sends its first look: %s' % looked)
    check('| t17n | build-it | MCP servers | waiting: it changed since the look' in r.stdout and by['t14j'].get('renewed')
          and not book(tmp)['tries'].get('w1'), 'a change at the last look waits, uncounted, and the next goes: %s' % r.stdout)


def test_screens_claude_really_draws_hold_unless_the_box_is_provably_empty():
    # Drawn by Claude Code 2.1.358 in a throwaway session, 2026-12-25; only the text of the styles is kept.
    import session_rotate as rot
    rule = '\x1b[38;5;244m%s\x1b[0m' % BAR
    footer = '  \x1b[38;5;220m\u23f5\u23f5 auto mode on\x1b[39m \x1b[38;5;248m(shift+tab to cycle)\x1b[39m'
    stash = ' ' * 60 + '\x1b[38;5;248mdraft stashed\x1b[39m'
    hint = '\x1b[39m\u276f\u00a0\x1b[2mTry "write a test for obligations.py"\x1b[0m'
    for name, above, box, below, want in (
            ('a fresh session', '', hint, footer, ''),
            ('a resumed one', '', '\x1b[39m\u276f\u00a0', footer, ''),
            ('a pasted block', '', '\x1b[39m\u276f\u00a0[Pasted text #1 +7 lines]', '  paste again to expand', 'text'),
            ('an image', stash, '\x1b[39m\u276f\u00a0[Image #2]', footer, 'text'),
            ('a dim line with a pasted block', '', '\x1b[39m\u276f\u00a0\x1b[2m[Pasted text #1 +7 lines]\x1b[0m', footer, 'text'),
            ('a dim image', '', '\x1b[39m\u276f\u00a0\x1b[2m[Image #2]\x1b[0m', footer, 'text'),
            ('a stashed draft behind the hint', stash, hint, footer, 'text'),
            ('a stashed draft, older wording', ' \u203a Stashed (auto-restores after submit)', '\u276f\u00a0', footer, 'text'),
            ('a suggested prompt, dim too', '', '\x1b[39m\u276f\u00a0\x1b[2mrun the tests again\x1b[0m', footer, 'text')):
        styled = '\n'.join([above, rule, box, rule, below])
        plain = re.sub(r'\x1b\[[0-9;:]*m', '', styled)
        with patch.object(rot, 'hc', side_effect=lambda *a, **k: subprocess.CompletedProcess(a, 0, styled if a[0] == 'attach' else plain, '')):
            got = rot.typed_text('t1')
        check(got == want, 'the box, %s: %r' % (name, got))
    screens = [EMPTY.replace('\u276f\u00a0', '\u276f\u00a0Try "fix it"'), TYPED]
    paint = '\u276f\u00a0\x1b[2mTry "fix it"\x1b[0m'
    with patch.object(rot, 'painted', return_value=paint), \
            patch.object(rot, 'hc', side_effect=lambda *a, **k: subprocess.CompletedProcess(a, 0, screens.pop(0), '')):
        check(rot.typed_text('t1') == 'text', 'typed over the hint while it was watched')


def test_the_restart_keeps_model_effort_mode_and_added_folders():
    import session_rotate as rot
    launcher = str(ENGINE.parent / 'claude-launch.py')

    def plan(argv, mode='auto', model='claude-opus-5-6', dirs=()):
        info = {'argv': ['/bin/zsh'], 'foreground': {'argv': ['python3', launcher, *argv]}}
        return rot.own_plan(info, {}, dict(model=model, effort='max', mode=mode, dirs=list(dirs)))
    got, why = plan(['--model', 'opus', '--effort', 'low', '--dangerously-skip-permissions', '--add-dir', '/a', '--add-dir=/b'], dirs=['/c'])
    check(not why and got['model'] == 'claude-opus-5-6' and got['effort'] == 'max'
          and got['flags'] == ['--add-dir', '/c', '/a', '/b', '--permission-mode', 'auto'], 'as it is now, never wider: %s %s' % (got, why))
    check(plan([], mode='default')[0]['flags'] == ['--permission-mode', 'manual'], 'the default mode by the name the CLI takes')
    got, why = plan(['--dangerously-skip-permissions'], mode='bypassPermissions')
    check(not why and '--dangerously-skip-permissions' in got['flags'], 'bypass stays where the start allows it: %s %s' % (got, why))
    got, why = plan([], mode='bypassPermissions')
    check(got is None and 'bypass' in why, 'and holds where it cannot be passed on: %s' % why)
    check(plan(['--model', 'claude-opus-5-6[1m]'])[0]['model'] == 'claude-opus-5-6[1m]', 'the long window stays')

    folder = Path(tempfile.mkdtemp(prefix='settings-test-'))
    path = folder / 's.jsonl'
    mode = {'type': 'permission-mode', 'permissionMode': 'plan'}
    reply = {'type': 'assistant', 'effort': 'high', 'message': {'model': 'claude-sonnet-5-6'}}
    env = {'type': 'attachment', 'attachment': {'type': 'environment', 'snapshot': {'additionalWorkingDirectories': [str(folder)]}}}
    used = {'type': 'system', 'subtype': 'local_command', 'content': '<command-name>/effort</command-name>'}

    def read(*rows):
        path.write_text(''.join(json.dumps(r, separators=(',', ':')) + '\n' for r in rows))
        return rot.session_settings(path)
    check(read(env, mode, reply) == dict(model='claude-sonnet-5-6', effort='high', mode='plan', dirs=[str(folder)]), 'all four')
    check('no effort' in read(env, mode, dict(reply, effort=None)).get('error', ''), 'one that is missing')
    check('/effort' in read(env, mode, reply, used).get('error', '') and 'error' not in read(env, mode, used, reply), 'changed, no reply yet')
    gone = dict(env, attachment={'type': 'environment', 'snapshot': {'additionalWorkingDirectories': ['/nowhere-at-all']}})
    check('gone' in read(gone, mode, reply).get('error', ''), 'a folder that is gone')
    check(rot.verdict({'model': 'claude-opus-5-5', 'version': '2.1.355', 'effort': 'high'}, '2.1.355', 'claude-opus-5-6', 'high'),
          'another release of the family is not the model it had')
    check(rot.verdict({'model': 'claude-opus-5-6', 'version': '2.1.355', 'effort': 'high'}, '2.1.355', 'claude-opus-5-5', 'high'),
          'also a newer one')

    tmp, _ = setup()
    due_state(tmp, t17n=MCP)
    pass_over(tmp)
    typed = [t for t in sent(json.loads((tmp / 'state.json').read_text()), 't17n') if t.startswith('clear && ')]
    check(typed and '--model claude-sonnet-5-6 --effort high' in typed[0] and '--permission-mode auto' in typed[0], 'typed: %s' % typed[:1])
    settings = {'model': 'claude-sonnet-5-6', 'effort': 'high', 'mode': 'plan', 'dirs': []}
    for change, reason in (({'settings': settings}, 'its permission mode on screen is not the one on record'),
                           ({'settings': {'error': 'no effort on record'}}, 'cannot be read (no effort on record)')):
        tmp, _ = setup()
        due_state(tmp, t17n=dict(MCP, moment=change))
        r, by, order = pass_over(tmp)
        check(not order and reason in r.stdout, '%s: %s' % (reason, r.stdout + r.stderr[-300:]))


RESUMING = 'Resume this conversation?\n \u276f 1. Yes\n   2. No'


def test_nothing_reaches_the_shell_of_a_terminal_being_restarted():
    import machine_allocator as alloc
    import session_rotate as rot
    import worker_liveness
    tmp, _ = setup()
    due_state(tmp)
    down_at_its_shell(tmp, 't17n', 12, 'w1', hours=0)
    hc = str(tmp / 'hc')
    env = env_for(tmp)
    env.pop('AGENT_RESTART_TYPES', None)

    def sends():
        return sent(json.loads((tmp / 'state.json').read_text()), 't17n')
    with patch.dict(os.environ, env, clear=True), patch.object(rot, 'DOOR_S', 0.3), patch.object(worker_liveness, 'hand_over_now'):
        check(str(worker_liveness.lost_dir()).startswith(str(tmp)) and shutil.which('hc') == hc,
              'a text kept here and its hand-over stay in this test')
        got = alloc.run_hc([hc, 'send', 't17n', 'rm the lot'], capture_output=True, text=True)
        check(got.returncode == 75 and 'NOT SENT' in got.stderr and not sends(), 'it waits at the door, then holds: %s' % (got.stderr,))
        check('NOT SENT' in worker_liveness.send_hook({'hook_event_name': 'PreToolUse', 'tool_input': {'command': "hc send t17n 'hello'"}}),
              "a hand-typed send is denied too")
        check(worker_liveness.dispatch('t17n', 'work on').get('refused') and not sends(), 'and the allocator path')
        check(alloc.run_hc([hc, 'send', 't14j', 'x'], capture_output=True, text=True).returncode == 0, 'other terminals are not held')
        check(alloc.run_hc([hc, 'send', 't17n', 'clear && x'], capture_output=True, text=True,
                           env=dict(os.environ, AGENT_RESTART_TYPES='1')).returncode == 0 and len(sends()) == 1, "the restart's own typing passes")
        state = json.loads((tmp / 'state.json').read_text())
        next(t for t in state['terminals'] if t['address'] == 't17n')['fg'] = ['/usr/bin/python3', str(ENGINE.parent / 'claude-launch.py')]
        (tmp / 'state.json').write_text(json.dumps(state))
        check(alloc.run_hc([hc, 'send', 't17n', 'x'], capture_output=True, text=True).returncode == 0, 'back again: it goes')
        claude = next(t for t in state['terminals'] if t['address'] == 't17n')['fg']
        state = json.loads((tmp / 'state.json').read_text())
        next(t for t in state['terminals'] if t['address'] == 't17n')['fg'] = ['/bin/zsh']
        (tmp / 'state.json').write_text(json.dumps(state))
        rot.record(address='t17n', step='compacted', birth=12, session='w1')
        check('NOT SENT' in rot.restart_door('t17n', 0.2), 'between /exit and the record of it, too')
        with patch.object(rot, 'detail', side_effect=AssertionError('asked')), \
                patch.object(rot.time, 'time', return_value=time.time() + 90000):
            check(rot.restart_door('t17n', 0.2) == '', 'a record a day old holds nobody and asks nothing')

        def back():
            now = json.loads((tmp / 'state.json').read_text())
            next(t for t in now['terminals'] if t['address'] == 't17n')['fg'] = claude
            (tmp / 'state.json').write_text(json.dumps(now))
        later = threading.Timer(1.0, back)
        later.start()
        check(rot.restart_door('t17n', 30) == '', 'the sender waits for it and then sends')
        later.join()


def test_a_question_how_to_resume_is_named_and_never_answered():
    import session_rotate as rot
    info = {'status': {'state': 'idle'}, 'foreground': {'argv': ['/x/claude-launch.py']}, 'argv': ['/bin/zsh']}
    for screen, goes in ((RESUMING, False), ('some answer', True), (EMPTY.replace('some answer', 'Resume this conversation?'), True)):
        sends = []
        with patch.object(rot, 'left_alone', return_value=''), patch.object(rot, 'detail', return_value=info), \
                patch.object(rot, 'hc', side_effect=lambda *a, **k: (a[0] == 'send' and sends.append(a))
                             or subprocess.CompletedProcess(a, 0, screen, '')):
            rot.tell('t1', 'x')
        check(bool(sends) == goes, 'a report onto %r: %s' % (screen[:25], sends))
    for screen, asks in ((RESUMING, True), (EMPTY.replace('some answer', 'Resume this conversation?'), False), ('some answer', False)):
        with patch.object(rot, 'hc', return_value=subprocess.CompletedProcess([], 0, screen, '')):
            check(rot.asks_to_resume('t1') == asks, 'the question only where the box would be: %r' % screen[:30])
    tmp, _ = setup(types_on='clear && ', typed_screen=RESUMING)
    r, state = run(tmp, 'rotate', 't1', '--ack-wait', '30', '--step-wait', '30', '--pickup-wait', '3')
    texts = sent(state, 't1')
    check(r.returncode == 1 and "it asks 'Resume this conversation?'" in r.stdout and texts[-1].startswith('clear && '),
          'the rotation by age too: %s %s' % (r.stdout + r.stderr[-300:], [x[:30] for x in texts]))
    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, types_on='clear && ', typed_screen=RESUMING, answer={}))
    r, by, order = pass_over(tmp, 'by-itself', '--relaunch-wait', '1')
    texts = sent(json.loads((tmp / 'state.json').read_text()), 't17n')
    check("CHECK: it asks 'Resume this conversation?'" in r.stdout and texts and texts[-1].startswith('clear && '),
          'named, and nothing typed after the relaunch: %s %s' % (r.stdout + r.stderr[-300:], [x[:30] for x in texts]))


def test_a_clear_between_the_look_and_the_turn_skips_that_one():
    tmp, _ = setup()
    due_state(tmp, t17n=dict(MCP, moment={'session': 'a-new-one'}), t14j=MCP)
    r, by, order = pass_over(tmp)
    check(order == ['t14j'] and 'its conversation changed since the look' in r.stdout, 'it is skipped, the next goes: %s %s' % (order, r.stdout))


def test_an_update_alone_restarts_nothing():
    for needs, goes in ((['Claude Code version'], False), (['Claude Code version', 'MCP servers'], True)):
        tmp, _ = setup()
        due_state(tmp, t17n={'needs': needs})
        r, by, order = pass_over(tmp)
        check(bool(order) == goes and ('an update alone restarts nothing' in r.stdout) != goes, '%s: %s %s' % (needs, order, r.stdout))


def test_a_dry_run_while_off_never_makes_a_restart_by_hand_wait():
    import session_rotate as rot
    tmp, _ = setup()
    due_state(tmp, t17n=MCP)
    quota = tmp / 'agents' / 'state' / 'quota'
    switch = quota / 'restart-by-itself.switch'
    for on in (False, True):
        switch.write_text('on\n' if on else 'not yet\n')
        with patch.dict(os.environ, env_for(tmp), clear=True), patch('builtins.print') as said, open(quota / 'rotate.lock', 'a') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            rot.locked_pass('', landing=True)
        written = str(said.call_args_list)
        check(('would restart' in written) != on and ('another rotation is running' in written) == on,
              'switched %s with the lock taken: %s' % ('on' if on else 'off', written[-600:]))
    switch.write_text('not yet\n')
    down = tmp / 'state.json'
    with patch.dict(os.environ, env_for(tmp), clear=True), patch('builtins.print'):
        down_at_its_shell(tmp, 't17n', 12, 'w1')
        rot.by_itself(reading=True, landing=True)
    check(not [q for q in json.loads(down.read_text())['probes'] if q[1]['mode'] == 'stop'], 'a pass without the lock restarts nobody')
    tmp, _ = setup()
    due_state(tmp, t17n=MCP)
    quota = tmp / 'agents' / 'state' / 'quota'
    (quota / 'restart-by-itself.switch').write_text('not yet\n')
    free = []
    real = rot.survey

    def survey(*args):
        lock = rot.rotation_lock()
        free.append(bool(lock))
        if lock:
            lock.close()
        return real(*args)
    with patch.dict(os.environ, env_for(tmp), clear=True), patch.object(rot, 'survey', side_effect=survey), patch('builtins.print'):
        rot.locked_pass('', landing=True)
    check(free == [True], 'and the dry run takes none itself: %s' % free)


def main() -> int:
    tests = [test_a_stop_whose_answer_is_lost_is_never_called_left_running,
             test_an_error_after_the_relaunch_never_says_it_did_not_happen,
             test_a_restart_that_does_not_happen_sends_the_agent_back_to_work,
             test_a_restart_never_loosens_a_restricted_session,
             test_a_rotation_left_at_its_shell_is_finished_on_the_right_home,
             test_orchestrator_rotates_in_place_on_the_same_session, test_a_chat_without_a_state_rotates_too,
             test_a_worker_keeps_its_settings_over_two_restarts, test_the_brief_names_what_a_restart_of_the_machine_cut, test_a_dropped_relaunch_is_typed_once_more,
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
             test_a_restart_resumes_on_the_login_folder_the_session_was_found_in,
             test_nobody_who_holds_the_current_parts_is_restarted,
             test_the_pass_restarts_exactly_who_needs_it_workers_first_and_the_caller_last,
             test_a_session_that_is_not_safe_waits_with_its_reason_and_the_next_one_goes,
             test_text_typed_while_the_pass_gets_ready_still_stops_it, test_a_restart_by_hand_never_loses_typed_text,
             test_the_box_tells_typed_text_from_a_hint, test_a_session_that_never_rests_is_asked_once_and_may_decline,
             test_a_codex_session_is_never_restarted_by_itself, test_a_landing_during_a_pass_is_kept_and_holds_the_rest,
             test_one_restart_per_config_and_six_hours_and_a_failed_one_is_repeated_once,
             test_landings_in_one_quiet_spell_are_one_restart_and_the_pauses_hold,
             test_a_landing_says_what_it_means_and_waits_for_the_later_one, test_a_machine_that_was_away_or_behind_catches_up,
             test_his_unsent_text_holds_a_session_however_old_and_it_is_reported_once, test_nothing_is_typed_over_his_words_or_into_a_dialog,
             test_a_machine_under_his_sleep_order_is_left_alone_and_made_up_for_later,
             test_it_is_off_until_switched_on_and_a_landing_only_writes_what_it_would_do, test_a_failed_check_after_a_restart_stops_the_pass,
             test_the_five_minute_observer_reads_each_restarted_session_again,
             test_every_session_is_in_the_report_and_an_unknown_part_restarts_nothing, test_after_a_day_its_lead_hears_it_once,
             test_the_proof_names_a_lost_timer_and_a_changed_parent, test_a_machine_reads_its_own_sessions,
             test_a_machine_that_is_behind_gets_the_config_pushed_once_per_version,
             test_only_a_landing_that_is_still_checked_pauses_the_pass,
             test_what_herdr_lists_as_at_work_holds_and_its_own_ready_never_clears_it,
             test_the_agents_of_a_running_workflow_hold_it,
             test_a_session_left_at_its_shell_is_finished_whatever_else_pauses_the_pass,
             test_the_last_look_before_the_signal_holds_what_changed,
             test_screens_claude_really_draws_hold_unless_the_box_is_provably_empty,
             test_the_restart_keeps_model_effort_mode_and_added_folders,
             test_nothing_reaches_the_shell_of_a_terminal_being_restarted,
             test_a_question_how_to_resume_is_named_and_never_answered,
             test_a_clear_between_the_look_and_the_turn_skips_that_one,
             test_an_update_alone_restarts_nothing,
             test_a_dry_run_while_off_never_makes_a_restart_by_hand_wait]
    check({fn.__name__ for fn in tests} == {name for name in globals() if name.startswith('test_')}, 'main() runs every test')
    alone = [test_a_stop_whose_answer_is_lost_is_never_called_left_running,
             test_an_error_after_the_relaunch_never_says_it_did_not_happen,
             test_observer_counts_as_live_only_after_a_new_reading,
             test_restart_all_keeps_its_results_when_the_second_scan_fails,
             test_text_typed_while_the_pass_gets_ready_still_stops_it, test_the_box_tells_typed_text_from_a_hint,
             test_a_landing_during_a_pass_is_kept_and_holds_the_rest,
             test_a_landing_says_what_it_means_and_waits_for_the_later_one, test_the_proof_names_a_lost_timer_and_a_changed_parent,
             test_a_machine_reads_its_own_sessions, test_nothing_is_typed_over_his_words_or_into_a_dialog,
             test_a_machine_under_his_sleep_order_is_left_alone_and_made_up_for_later,
             test_it_is_off_until_switched_on_and_a_landing_only_writes_what_it_would_do,
             test_the_five_minute_observer_reads_each_restarted_session_again,
             test_a_restart_resumes_on_the_login_folder_the_session_was_found_in,
             test_a_failed_check_after_a_restart_stops_the_pass,
             test_a_machine_that_is_behind_gets_the_config_pushed_once_per_version,
             test_only_a_landing_that_is_still_checked_pauses_the_pass,
             test_the_agents_of_a_running_workflow_hold_it,
             test_a_session_left_at_its_shell_is_finished_whatever_else_pauses_the_pass,
             test_the_last_look_before_the_signal_holds_what_changed,
             test_screens_claude_really_draws_hold_unless_the_box_is_provably_empty,
             test_the_restart_keeps_model_effort_mode_and_added_folders,
             test_nothing_reaches_the_shell_of_a_terminal_being_restarted,
             test_a_question_how_to_resume_is_named_and_never_answered,
             test_a_dry_run_while_off_never_makes_a_restart_by_hand_wait]  # these patch shared modules
    for fn in alone:
        fn()
    with ThreadPoolExecutor(6) as pool:  # each test owns its temp home and mostly waits on timeouts
        for done in [pool.submit(fn) for fn in tests if fn not in alone]:
            done.result()
    print('session_rotate: %s' % ('FAIL %d' % len(FAILURES) if FAILURES else 'ok'))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
