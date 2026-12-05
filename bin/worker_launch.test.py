#!/usr/bin/env python3
"""worker_launch.py: the standing order picks codex; a failed codex start falls back to claude and is logged."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import worker_launch  # noqa: E402

FAILS = []


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


def fake_hc(codex_starts):
    """A fake `hc`: run records the launcher; ls shows the terminal with codex or claude as its agent."""
    state = {'agent': None, 'runs': [], 'closed': 0}

    def run(cmd, **kw):
        if cmd[:2] == ['hc', 'run']:
            state['runs'].append(cmd)
            launcher = cmd[-2]
            if 'codex-launch' in launcher and not codex_starts:
                return subprocess.CompletedProcess(cmd, 1, '', 'spawn_failed: codex: not found')
            state['agent'] = 'codex' if 'codex-launch' in launcher else 'claude-code'
            return subprocess.CompletedProcess(cmd, 0, '{}', '')
        if cmd[:2] == ['hc', 'ls']:
            terms = [{'name': 'w1', 'agent': state['agent'], 'state': 'live'}] if state['agent'] else []
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'terminals': terms}), '')
        if cmd[0] == 'ssh':
            return subprocess.CompletedProcess(cmd, 0, '/home/w', '')
        if cmd[:2] == ['hc', 'close']:
            state['closed'] += 1
            state['agent'] = None
        return subprocess.CompletedProcess(cmd, 0, '', '')
    return state, run


def args(on=None):
    return argparse.Namespace(name='w1', cwd='/tmp', on=on, parent=None, wait=1, brief='do the thing')


home = tempfile.mkdtemp()
ident = Path(home) / 'identity.local.json'
ident.write_text(json.dumps({'workerProviderOrder': ['openai', 'anthropic']}))
os.environ['AGENT_IDENTITY_FILE'] = str(ident)
os.environ['HOME'] = home
(Path(home) / '.agents' / '.git').mkdir(parents=True)
log = Path(home) / '.agents' / '.git' / worker_launch.LOG

for on in (None, 'server'):
    state, run = fake_hc(codex_starts=True)
    rc, result = worker_launch.launch(args(on), run=run, sleep=lambda s: None)
    check(rc == 0 and result['provider'] == 'openai' and not result['fallback_from'],
          f'order: codex was not started first ({on}): {result}')
    check('codex-launch.py' in state['runs'][0][-2] and (('--on' in state['runs'][0]) == bool(on)),
          f'order: wrong launch command ({on}): {state["runs"]}')
    if on:
        check(state['runs'][0][-2] == '/home/w/.agents/bin/codex-launch.py', f'remote: launcher path not absolute: {state["runs"][0][-2]}')
check(not log.exists(), 'a clean codex start must not log a fallback')

state, run = fake_hc(codex_starts=False)
rc, result = worker_launch.launch(args('server'), run=run, sleep=lambda s: None)
check(rc == 0 and result['provider'] == 'anthropic', f'fallback: claude did not take over: {result}')
check(result['fallback_from'][0]['provider'] == 'openai' and 'spawn_failed' in result['fallback_from'][0]['reason'],
      f'fallback: the codex failure reason was not kept: {result}')
check(state['closed'] == 1, 'fallback: the failed terminal was not closed')
entries = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
check(len(entries) == 1 and entries[0]['provider'] == 'anthropic', f'fallback: not logged: {entries}')

ident.write_text('{}')
os.environ['CLAUDECODE'] = '1'
check(worker_launch.order() == ['anthropic'], f'no order: a Claude chat must inherit claude: {worker_launch.order()}')

if FAILS:
    print('worker_launch.test: FAIL\n  ' + '\n  '.join(FAILS))
    sys.exit(1)
print('worker_launch.test: PASS')
