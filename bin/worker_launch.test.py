#!/usr/bin/env python3
"""worker_launch.py: the standing order picks codex; a failed codex start falls back to claude and is logged."""
import argparse
import atexit
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import contextlib
import io
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import herdr_fake  # noqa: E402
import worker_launch  # noqa: E402

os.environ['AGENT_SEATS'] = '[]'  # no case reads the live fleet's roles

# Transport handshakes are covered with real file locks in herdr_update.test.py. These tests fake hc/ssh.
worker_launch.sync_worker_catalog = lambda *a: True
worker_launch.machine_allocator.schedule_outcome_scan = mock.Mock()
NATIVE_CONNECTOR_BRIEF = worker_launch.connector_brief
worker_launch.connector_brief = lambda request, *a: request.brief
NATIVE_UPDATE_ADMISSION = worker_launch.update_admission
worker_launch.update_admission = lambda *a: contextlib.nullcontext(True)

FAILS = []


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


def test_a_named_machine_with_a_reason_overrides_only_the_platform_guess():
    def request(**changes):
        return argparse.Namespace(**dict(dict(brief='Build with Xcode and read its logs.', needs=None, on='node', reason='capacity'), **changes))
    check(worker_launch.platform_need(request()) == 'any', 'a named machine with a reason still waits for a guessed platform')
    for changes in (dict(on=None), dict(reason=None), dict(reason='  ')):
        check(worker_launch.platform_need(request(**changes)) == 'macos', 'the guess was waived without both a machine and a reason')
    for needs in ('macos', 'linux'):
        check(worker_launch.platform_need(request(needs=needs)) == needs, 'an explicit platform requirement became a guess')
    check(worker_launch.platform_need(request(placement_needs='macos')) == 'macos', 'queue platform constraints were waived')
    check(worker_launch.override_reason(request(reason='just because'), dict(audit=dict(os='linux'))) is None,
          'an arbitrary reason bypassed the existing machine override check')
    for os_name in ('linux', 'macos'):   # the refusal names every word that counts, and its example is one that works
        there, said = dict(audit=dict(os=os_name)), worker_launch.reason_help(dict(audit=dict(os=os_name)))
        example = re.search(r"--reason '([^']+)'", said)[1]
        check(worker_launch.override_reason(request(reason=example), there) == example, 'the example of the refusal is refused: ' + said)
        for word in worker_launch.REASON_WORDS + worker_launch.SYSTEM_WORDS[os_name]:
            check(word in said and worker_launch.override_reason(request(reason='for its ' + word), there), 'not named or not accepted: ' + word)
    alloc = worker_launch.machine_allocator
    with tempfile.TemporaryDirectory() as raw, mock.patch.object(alloc, 'read_registry', return_value={'machines': []}), \
         mock.patch.object(alloc, 'reservations_path', return_value=Path(raw)/'slots'), \
         mock.patch.object(alloc, 'live_loads', return_value=({}, [])), mock.patch.object(alloc, 'apply_reservations'), \
         mock.patch.object(alloc, 'read_parked', return_value=[]), mock.patch.object(alloc, 'merge_order_prs', return_value=set()), \
         mock.patch.object(worker_launch, 'provider_choice', return_value=['openai']), \
         mock.patch.object(alloc, '_held', return_value=[]), mock.patch.object(alloc, 'reserve') as reserve:
        for why in ('boundary mismatch', 'login unavailable', 'capacity full'):
            refused = dict(placements=[], refused={'node': why}, busy={})
            with mock.patch.object(alloc, 'place', return_value=refused) as place:
                args = request(name='probe', priority='normal')
                code, chosen, _ = worker_launch.place_worker_once(args, 'personal')
            check(code != 0 and chosen is None and place.call_args[0][2]['boundary'] == 'personal', 'a named target bypassed '+why)
        check(not reserve.called, 'a refused placement reserved capacity')


test_a_named_machine_with_a_reason_overrides_only_the_platform_guess()


def fake_hc(codex_starts, origin='git@example.test:me/side.git', email='me@home.test'):
    """A fake `hc`: run records the launcher; ls shows the terminal with codex or claude as its agent.
    ssh/bash answer the repo's origin and the machine's `claude auth status`."""
    state = {'agent': None, 'runs': [], 'closed': 0, 'probes': []}

    def run(cmd, **kw):
        shell = cmd[-1] if cmd[0] in ('ssh', 'bash') else ''
        if cmd[0]=='hc' and cmd[1]=='exec' and cmd[-1]==worker_launch.machine_allocator.ROUTE_PROBE[-1]:
            native=cmd[cmd.index('--on')+1]
            machines=worker_launch.machine_allocator.read_registry().get('machines',[])
            host=next((m.get('ssh') or m['name'] for m in machines if m.get('herdr')==native),
                      {'box-vps':'box-ssh','native-node':'compute-ssh'}.get(native,native))
            return subprocess.CompletedProcess(cmd,0,json.dumps([host,1000]),'')
        if cmd[0]=='ssh' and 'check_output' in shell and 'print(json.dumps([core,uid]))' in shell:
            return subprocess.CompletedProcess(cmd,0,json.dumps([cmd[-2],1000]),'')
        if 'remote get-url origin' in shell:
            state['probes'].append(cmd)
            return subprocess.CompletedProcess(cmd, 0, origin + '\n', '')
        if 'claude auth status' in shell or cmd[:2] == ['hc', 'exec'] and 'claude auth status' in cmd[-1]:
            state['probes'].append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'loggedIn': True, 'email': email}), '')
        if cmd[:3] == ['hc','machine','ls']:
            machines=worker_launch.machine_allocator.read_registry().get('machines',[])
            names={m.get('herdr') or m['name']:m.get('ssh') or m['name'] for m in machines if not m.get('local')}
            names.setdefault('server','server')
            return subprocess.CompletedProcess(cmd,0,json.dumps({'machines':[dict(name=n,host=h) for n,h in names.items()]}),'')
        if cmd[:2]==['hc','exec'] and '-c' in cmd and 'wrapper.stat()' in cmd[cmd.index('-c')+1]:
            return subprocess.CompletedProcess(cmd,0,'available','')
        if cmd[:2] == ['hc', 'run']:
            state['runs'].append(cmd)
            launcher = next(part for part in cmd if part.endswith('-launch.py'))
            if 'codex-launch' in launcher and not codex_starts:
                return subprocess.CompletedProcess(cmd, 1, '', json.dumps({'error':{'kind':'spawn_failed','message':'codex: not found'}}))
            state['agent'] = 'codex' if 'codex-launch' in launcher else 'claude-code'
            return subprocess.CompletedProcess(cmd, 0, '{}', '')
        if cmd[:2] == ['hc', 'ls']:
            call = state['runs'][-1] if state['runs'] else []
            address = call[call.index('--on')+1]+'/t7' if '--on' in call else 't7'
            terms = [{'name': 'w1', 'address': address, 'agent': state['agent'], 'state': 'live'}] if state['agent'] else []
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'terminals': terms}), '')
        if cmd[:2] == ['hc','get'] and state['runs'] and state['agent']:
            call=state['runs'][-1]
            receipt=dict(name='w1',address=cmd[2],created_ms=123,state='live',
                         labels={'launch_id':next(t.split('=',1)[1] for t in call if t.startswith('launch_id='))})
            return subprocess.CompletedProcess(cmd,0,json.dumps(receipt),'')
        if cmd[0] == 'ssh':
            return subprocess.CompletedProcess(cmd, 0, '/home/w', '')
        if cmd[:2] == ['hc', 'close']:
            state['closed'] += 1
            state['agent'] = None
        return subprocess.CompletedProcess(cmd, 0, '', '')
    return state, run


def args(on='here', boundary=None):
    return argparse.Namespace(name='w1', cwd='/tmp', on=on, parent=None, wait=1, brief='do the thing',
                              boundary=boundary, wait_min=0)


real_place_worker = worker_launch.place_worker

def transport_placement(request, boundary):
    # Transport/profile cases isolate scheduling; the real placement matrix below covers admission.
    target = getattr(request, 'placement_on', request.on)
    return 0, {'name': 'mac' if target in (None, 'here') else target,
               'local': target in (None, 'here')}, 'transport fixture'

worker_launch.place_worker = transport_placement

home = tempfile.mkdtemp()
ident = Path(home) / 'identity.local.json'
IDENT = {'workerProviderOrder': ['openai', 'anthropic'], 'workOrgMatch': 'AcmeCorp',
         'workEmail': 'me@acme.test', 'workClaudeLogins': ['ops@acme.test'], 'personalEmail': 'me@home.test'}
ident.write_text(json.dumps(IDENT))
os.environ['AGENT_IDENTITY_FILE'] = str(ident)
os.environ['AGENT_ORCHESTRATOR_LOG'] = str(Path(home)/'orchestrator.jsonl')
os.environ['AGENT_OUTCOME_STATE'] = str(Path(home)/'outcomes.json')
os.environ['AGENT_SUBSCRIPTIONS_FILE'] = str(Path(home)/'subscriptions.json')  # no case reads the real meters
registry = Path(home) / 'machines.json'
os.environ['AGENT_MACHINE_REGISTRY'] = str(registry)
os.environ['HOME'] = home
herdr = herdr_fake.Herdr().__enter__()  # the real hc would start a server for this home, and nobody would stop it
atexit.register(herdr.__exit__)
(Path(home) / '.agents' / '.git').mkdir(parents=True)
log = Path(home) / '.agents' / '.git' / worker_launch.LOG

for on in ('here', 'server'):
    state, run = fake_hc(codex_starts=True)
    rc, result = worker_launch.launch(args(on), run=run, sleep=lambda s: None)
    check(rc == 0 and result['provider'] == 'openai' and not result['fallback_from'],
          f'order: codex was not started first ({on}): {result}')
    check('codex-launch.py' in state['runs'][0][-2] and (('--on' in state['runs'][0]) == (on != 'here')),
          f'order: wrong launch command ({on}): {state["runs"]}')
    if on != 'here':
        check(state['runs'][0][-2] == '/home/w/.agents/bin/codex-launch.py', f'remote: launcher path not absolute: {state["runs"][0][-2]}')
check(not log.exists(), 'a clean codex start must not log a fallback')

# Simon, 2026-12-24: an area's lead starts its own workers, so its brief names that lead.
def seat(address, parent, **labels):
    return {'address': address, 'parent': parent, 'name': '', 'state': 'live', 'agent': 'codex', 'labels': labels}


seat_fleet = json.dumps([seat('t1', None, role='orchestrator', profile='personal'), seat(
    't10', 't1', role='sub-orchestrator', scope='project', profile='personal', area='pr-checks')])
WAY = 'with `python3 ~/.agents/bin/agent_roles.py send '  # 31 Dec 2026: a role, as a replaced lead has another address
for me, want in (('t10', f'the lead of area pr-checks, {WAY}sub-orchestrator --area pr-checks "<text>"`'),
                 ('t1', f'the Orchestrator, {WAY}orchestrator "<text>"`'), ('t99', '')):
    state, run = fake_hc(codex_starts=True)
    request = args('here', boundary='personal')
    with mock.patch.dict(os.environ, HC_TERMINAL_ID=me, AGENT_SEATS=seat_fleet):
        rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
    sent = '\n'.join(map(str, state['runs'][0])) if state['runs'] else ''
    line = sent.partition(worker_launch.REPORT_STEP)[2]
    check(rc == 0 and (line.startswith(want) if want else not line), f'report line of a worker {me} starts: {line!r} {result}')
    if me == 't10':
        check('A finding that changes the plan, a risk' in line and 'also goes to the Orchestrator' in line and 'Never to Simon' in line,
              f'a lead\'s worker may not tell the Orchestrator what it finds: {line}')
    elif me == 't1':
        check('exception' in line, f'a worker the Orchestrator starts for an area is the exception: {line}')

# 30 Dec 2026: the clock starts a queue row from a terminal without a seat, so its brief named nobody to report to.
for on in ('here', 'server'):
    for to, want in ((dict(address='t10', area='pr-checks'), f'the lead of area pr-checks, {WAY}sub-orchestrator --area pr-checks '),
                     (dict(address='t10', area='config'), f'the lead of area config, {WAY}sub-orchestrator --scope config '),
                     (dict(address='t1', area=''), f'the Orchestrator, {WAY}orchestrator ')):
        state, run = fake_hc(codex_starts=True)
        request = args(on, boundary='personal')
        request.report_to = to
        with mock.patch.dict(os.environ, HC_TERMINAL_ID='t99', AGENT_SEATS=seat_fleet):
            rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
        sent = '\n'.join(map(str, state['runs'][0])) if state['runs'] else ''
        line = sent.partition(worker_launch.REPORT_STEP)[2]
        check(rc == 0 and line.startswith(want) and 'Never to Simon' in line and sent.count(worker_launch.REPORT_STEP) == 1,
              f'report line of a worker the queue starts itself ({on}): {line!r} {result}')
        check('lead=' + to['address'] in state['runs'][0], f'the tree shows a queue worker under who started it, not under its lead ({on})')

# 31 Dec 2026: the config lead launched a claim of the PR area, and that worker got the config's scope and stood under the config lead.
for to, want in ((dict(address='t10', area='pr-checks'), ['lead=t10']), (dict(address='t5', area='config'), ['scope=config']), (None, ['scope=config'])):
    state, run = fake_hc(codex_starts=True)
    request = args('here', boundary='personal')
    request.report_to = to
    with mock.patch.dict(os.environ, HC_TERMINAL_ID='t5', AGENT_SEATS=seat_fleet), mock.patch('agent_door.who', return_value={'scope': 'config'}):
        worker_launch.launch(request, run=run, sleep=lambda s: None)
    got = [w for w in state['runs'][0] if str(w).startswith(('lead=', 'scope='))]
    check(got == want, f'labels of a worker that the config lead launches for {to}: {got}')

state, run = fake_hc(codex_starts=True)
attempt = mock.Mock()
request = args('here', boundary='personal')
request.brief = 'Provider: codex\nRun pinned queue work'
with mock.patch.object(worker_launch, 'place_worker', side_effect=AssertionError('duplicate placement')):
    rc, result = worker_launch.launch(request, run=run, placement={'name': 'mac', 'local': True},
                                      before_start=attempt, sleep=lambda _: None)
check(rc == 0 and result.get('address') == 't7' and attempt.call_count == 1,
      'verified queue claim did not start once on the selected target')
state, run = fake_hc(codex_starts=True)
request.boundary = 'work'
rc, result = worker_launch.launch(request, run=run, placement={'name': 'mac', 'local': True},
                                  before_start=attempt, sleep=lambda _: None)
check(rc != 0 and not state['runs'] and attempt.call_count == 1, 'queue placement bypassed target origin boundary')

worker_launch.update_admission = lambda *a: contextlib.nullcontext(False)
state, run = fake_hc(codex_starts=True)
rc, result = worker_launch.launch(args('here'), run=run, sleep=lambda s: None)
check(rc == 75 and not state['runs'], f'maintenance admission started a worker: {result}')
worker_launch.update_admission = lambda *a: contextlib.nullcontext(True)

state, run = fake_hc(codex_starts=False)
rc, result = worker_launch.launch(args('server'), run=run, sleep=lambda s: None)
check(rc == 0 and result['provider'] == 'anthropic', f'fallback: claude did not take over: {result}')
check(result['fallback_from'][0]['provider'] == 'openai' and 'spawn_failed' in result['fallback_from'][0]['reason'],
      f'fallback: the codex failure reason was not kept: {result}')
check(state['closed'] == 0, 'spawn rejection cannot justify closing another terminal')
entries = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
check(len(entries) == 1 and entries[0]['provider'] == 'anthropic', f'fallback: not logged: {entries}')

# Billing boundary: work and personal subscriptions never cross, checked on the machine that runs the worker.
WORK = 'git@github.com:AcmeCorp/app.git'
log.unlink(missing_ok=True)
state, run = fake_hc(codex_starts=False, origin=WORK, email='me@home.test')
rc, result = worker_launch.launch(args('server'), run=run, sleep=lambda s: None)
check(rc == 1 and result['provider'] is None, f'boundary: a work repo started under a personal Claude login: {result}')
check('not work' in result['fallback_from'][-1]['reason'] and 'me@home.test' not in json.dumps(result),
      f'boundary: the refusal must name the boundary and never the email: {result}')
check(any(c[0] == 'ssh' and 'server' in c for c in state['probes']), 'boundary: the login was not read on the remote machine')

state, run = fake_hc(codex_starts=False, origin=WORK, email='OPS@acme.test')
rc, result = worker_launch.launch(args('server'), run=run, sleep=lambda s: None)
check(rc == 0 and result['provider'] == 'anthropic' and result['boundary'] == 'work',
      f'boundary: a workClaudeLogins account must run a work repo: {result}')

state, run = fake_hc(codex_starts=True, origin='git@example.test:me/side.git', email='me@acme.test')
registry.write_text(json.dumps({'machines': [{'name': 'server', 'subscriptions': [
    {'agent': 'codex', 'boundary': 'work'}, {'agent': 'claude', 'boundary': 'personal'}]}]}))
rc, result = worker_launch.launch(args('server'), run=run, sleep=lambda s: None)
check(rc == 1 and not state['runs'], f'boundary: a personal repo ran on a work codex or claude login: {result}')
check('registers no personal codex login' in result['fallback_from'][0]['reason'], f'boundary: codex reason: {result}')
registry.unlink()

# 24 Dec 2026: this machine's registry entry listed the Claude login as work only, with the personal one beside it.
registry.write_text(json.dumps({'machines': [{'name': 'mac', 'local': True, 'subscriptions': [
    {'agent': 'claude', 'boundary': 'work'}, {'agent': 'codex', 'boundary': 'work'}]}]}))
own = Path(home) / 'claude-own'
own.mkdir()
TWO = {'profiles': {'mine': {'class': 'personal', 'owner': True, 'emails': ['me@home.test'],
                             'logins': {'claude': str(own), 'codex': str(own)}},
                    'acme': {'class': 'work', 'match': ['AcmeCorp']}}}


def read_login(email, asked):
    return lambda cmd, **kw: asked.append(cmd[-1]) or subprocess.CompletedProcess(
        cmd, 0, json.dumps({'loggedIn': True, 'email': email}), '')


def keychain_mac(email, signed_in=True):
    """2 Jan 2027: the Mac mini answered `claude auth status` with an error over ssh and signed in over Herdr."""
    def run(cmd, **kw):
        if cmd[0] == 'ssh':
            return subprocess.CompletedProcess(cmd, 1, json.dumps({'loggedIn': False}), '')
        return subprocess.CompletedProcess(cmd, 0 if signed_in else 1, json.dumps({'loggedIn': signed_in, 'email': email}), '')
    return run


with mock.patch.object(worker_launch, 'registry_machine', return_value=None):
    ask = lambda run: worker_launch.login_problem('anthropic', 'work', 'mini-ssh', IDENT, run, herdr_on='mini')
    check(ask(keychain_mac('ops@acme.test')) == '', 'a Mac whose login only Herdr can read takes Claude work')
    check('not work' in ask(keychain_mac('me@home.test')), 'a personal login there still takes no work')
    check('could not read' in ask(keychain_mac('ops@acme.test', False)), 'a signed-out Mac still takes no work')

with mock.patch.object(worker_launch.boundaries, 'unwired', return_value=[]):
    asked = []
    problem = worker_launch.login_problem('anthropic', 'personal', None, TWO, read_login('me@home.test', asked), 'mine')
    check(problem == '' and asked and f'CLAUDE_CONFIG_DIR={own}' in asked[0],
          f'personal work starts on the personal login this machine holds: {problem!r} {asked}')
    problem = worker_launch.login_problem('anthropic', 'personal', None, TWO, read_login('me@acme.test', []), 'mine')
    check('is not mine' in problem, f'a work account in that folder is still refused: {problem!r}')
    problem = worker_launch.login_problem('openai', 'personal', None, TWO, read_login('me@home.test', []), 'mine')
    check('registers no personal codex login' in problem, f'a Codex account is not read, so the entry decides: {problem!r}')
    problem = worker_launch.login_problem('anthropic', 'personal', 'mac', TWO, read_login('me@home.test', []), 'mine')
    check('registers no personal claude login' in problem, f'a named machine keeps to its entry: {problem!r}')
    own.rmdir()
    problem = worker_launch.login_problem('anthropic', 'personal', None, TWO, read_login('me@home.test', []), 'mine')
    check('registers no personal claude login' in problem, f'no folder, no login: {problem!r}')
registry.unlink()

state, run = fake_hc(codex_starts=True, origin=WORK, email='me@acme.test')
rc, result = worker_launch.launch(args('server', boundary='personal'), run=run, sleep=lambda s: None)
check(rc == 2 and not state['runs'], f'boundary: --boundary disagreeing with the repo must refuse: {result}')

# Simon, 2026-12-08: "use cloud as much as possible instead of codex": Claude first, Codex only as fallback.
ident.write_text(json.dumps({**IDENT, 'workerProviderOrder': ['anthropic', 'openai']}))
log.unlink(missing_ok=True)
state, run = fake_hc(codex_starts=True)
rc, result = worker_launch.launch(args(), run=run, sleep=lambda s: None)
check(rc == 0 and result['provider'] == 'anthropic' and not result['fallback_from']
      and any('claude-launch.py' in part for part in state['runs'][0]),
      f'claude-first order: claude was not started first, or codex ran: {result} {state["runs"]}')

# A worker starts at its role's model and effort, never the session default (2026-12-22: every launch named neither).
policy = worker_launch.agent_setup.model_policy()['roles']
cmd = state['runs'][0]
flags = cmd[next(i for i, part in enumerate(cmd) if part.endswith('claude-launch.py')) + 1:-1]
check(result['role'] == 'implementer' and flags == ['--model', 'sonnet', '--effort', policy['implementer']['effort'], '--autocompact', '250k'],
      f'an implementing worker did not start on the mid tier at its effort: {result} {flags}')
lead_state, lead_run = fake_hc(codex_starts=True)
lead_args = args()
lead_args.role = 'lead'
rc, lead = worker_launch.launch(lead_args, run=lead_run, sleep=lambda s: None)
check(rc == 0 and '--model' in lead_state['runs'][0]
      and lead_state['runs'][0][lead_state['runs'][0].index('--model') + 1] == 'opus'
      and '--autocompact' not in lead_state['runs'][0],
      f'--role lead did not start on the top tier: {lead}')

# Money, access and stored-data work leads by itself, from the files of a PR the brief only numbers.
def gh_files(rc, out='', err=''):
    calls = []
    def gh(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, rc, out, err)
    return gh, calls

def role_of(gh, **kw):
    a = args()
    a.name, a.brief = 'pr12-legend', 'Continue PR #412 and fix the legend'
    for key, value in kw.items():
        setattr(a, key, value)
    return worker_launch.worker_role(a, gh)

for path in ('app/billing/renew.ts', 'server/auth/session.ts', 'db/migrations/1.sql'):
    check(role_of(gh_files(0, 'src/legend.ts\n' + path)[0]) == ('lead', '#412: ' + path), f'a PR changing {path} did not lead')
check(role_of(gh_files(0, 'src/legend.ts\ntests/billing.test.ts')[0]) == ('implementer', None), 'a legend PR was lifted')
check(role_of(gh_files(1, err='HTTP 502')[0])[0] == 'lead', 'an unreadable PR must count as deep')
check(role_of(gh_files(1, err='GraphQL: Could not resolve to a PullRequest')[0])[0] == 'implementer',
      'a number that is no PR lifted the launch')
for origin, brief, cmd in ((dict(repo='own/app'), 'Continue PR #412', ['412', '-R', 'own/app']),
                           (dict(project_origin='git@github.com:own/app.git'), 'Rework PR 412', ['412', '-R', 'own/app'])):
    gh, gh_calls = gh_files(0, 'app/billing/renew.ts')
    check(role_of(gh, cwd=None, brief=brief, **origin)[0] == 'lead' and gh_calls[0][3:6] == cmd, f'read another repository: {gh_calls}')
gh, gh_calls = gh_files(0, 'src/legend.ts')
check(role_of(gh, cwd='/gone')[0] == 'lead' and not gh_calls, 'a PR in an unknown repository was read from the launcher checkout')
check(role_of(gh, name='fix-2630', brief='Continue the rework') == ('implementer', None) and gh_calls[0][3] == '2630',
      'the PR in a worker name was not read')
check(role_of(gh, brief='Check ' + ' '.join(f'#{n}' for n in range(400, 407)))[0] == 'lead', 'PRs past the read limit were ignored')
gh, gh_calls = gh_files(0)
check(role_of(gh, task_tier='deep')[0] == 'lead' and role_of(gh, role='implementer') == ('implementer', None) and not gh_calls,
      '--task-tier deep must lead, an explicit --role must win, and neither reads the PR')

native = state['runs'][0]
launch_id = next(arg.removeprefix('launch_id=') for arg in native if arg.startswith('launch_id='))
check('AGENT_CLAUDE_FIRST_TASK=' + launch_id + ':' + hashlib.sha256(native[-1].encode()).hexdigest() in native,
      'native Claude worker lost the hash of its complete first task')

# 2026-12-09: the registry named the box by its ssh alias while Herdr named it otherwise, so `hc run --on` failed
# machine_unknown. --on resolves through the registry: ssh gets the alias, hc gets Herdr's own name.
known_hosts = Path(home) / 'known-hosts'
known_hosts.write_text('fixture trusted public host key\n')
known_hosts.chmod(0o600)
registry.write_text(json.dumps({'machines': [{'name': 'box', 'herdr': 'box-ssh', 'ssh': 'box-ssh',
    'ssh_options': {'HostKeyAlias': 'box', 'UserKnownHostsFile': str(known_hosts)}, 'subscriptions': [
    {'agent': 'claude', 'boundary': 'personal'}]}]}))
state, base = fake_hc(codex_starts=True)


def with_herdr(cmd, **kw):
    if cmd[:3] == ['hc', 'machine', 'ls']:
        return subprocess.CompletedProcess(cmd, 0, json.dumps({'machines': [{'name': 'box-vps', 'host': 'box-ssh'}]}), '')
    return base(cmd, **kw)


rc, result = worker_launch.launch(args('box'), run=with_herdr, sleep=lambda s: None)
launched = state['runs'][0] if state['runs'] else []
check(rc == 0 and launched[launched.index('--on') + 1] == 'box-vps',
      f'herdr name: hc run --on must use Herdr\'s name: {launched} {result}')
check(result.get('address') == 'box-vps/t7', 'launch output includes the native Herdr address, not allocator name')
check(any(c[0] == 'ssh' and 'box-ssh' in c for c in state['probes']), f'herdr name: ssh must use the alias: {state["probes"]}')
check(all('HostKeyAlias=box' in c and 'UserKnownHostsFile='+str(known_hosts) in c
          and 'StrictHostKeyChecking=yes' in c for c in state['probes'] if c[0] == 'ssh'),
      'remote boundary/login probes must share registry SSH trust options')
with mock.patch.object(worker_launch.machine_allocator, 'ssh_argv', side_effect=ValueError('invalid fixture route')):
    no_run = mock.Mock()
    check(worker_launch.remote_home('box',no_run) == '' and worker_launch.on_machine('box','true',no_run) is None,
          'invalid private metadata escaped the worker transport boundary')
    with NATIVE_UPDATE_ADMISSION('box','/fixture/codex-launch.py') as admitted:
        check(not admitted,'invalid private metadata admitted a worker')
    check(not no_run.called,'invalid private metadata retried without declared trust settings')
with mock.patch.object(worker_launch, 'registry_machine', return_value={'name': 'box', 'ssh': 'box', 'runs': ['none']}):
    no_run = mock.Mock()
    try:
        worker_launch.targets('box', no_run)
        check(False, 'a launch on a machine Simon ruled out was not refused')
    except ValueError as why:
        check('ruled out' in str(why) and not no_run.called, f'ruled-out launch: {why}')
registry.unlink()

# priority at launch: a capped machine's heavy-step hold matches the worker by its checkout (2026-12-10)
pri = argparse.Namespace(name='pip-2101', cwd='/w/pip', on=None, priority='high', label='Pip #2101')
check(worker_launch.record_priority(pri, 'work', now_ts=1000) == 'high', 'priority: --priority high is recorded')
rows = worker_launch.machine_allocator.read_worker_priorities(1001)
check([(r['worker'], r['priority'], r['cwd'], r['boundary']) for r in rows] == [('pip-2101', 'high', '/w/pip', 'work')],
      f'priority: worker row {rows}')
check(worker_launch.record_priority(argparse.Namespace(name='x', cwd='/w/x', on=None), 'work') is None,
      'priority: no --priority and no --label records nothing')

ident.write_text('{}')
os.environ['CLAUDECODE'] = '1'
check(worker_launch.order() == ['anthropic'], f'no order: a Claude chat must inherit claude: {worker_launch.order()}')

# A provider a lead writes into a brief decides nothing (28 Dec 2026: every launch of a day ran on Claude while Codex, first
# in the order, stood idle). His own typed words, a role one provider does and a program that continues a session decide.
import decision_owner
ident.write_text(json.dumps(IDENT))
# What he typed, each a whole message of his. Every example here is invented.
TYPED = ('Provider: claude', 'use Claude only for this one', 'Start this one on codex, please', 'Codex only', 'Claude only.',
         'why does it run on codex when codex is slow', 'stop using only claude', 'not claude only, use both',
         "don't use claude for this one", 'we also have a codex plan', 'Claude takes every single job, the other plan just sits there',
         'move the Claude workers to the other subscription', 'switch from Claude to the other plan',
         'keep Claude for the orchestrator', 'use the Claude Chrome extension to check it', 'start with the Claude login problem',
         'run a codex review on it too', 'fix the claude only label on the plan page', 'make the review step gpt only')
def reader(*messages):
    return lambda words, whole_words=False, accept=None: next((
        m for m in messages if (whole_words or len(words) >= 12) and ' '.join(words.lower().split()) in m.lower()
        and (accept is None or accept(m))), '')


typed_words = mock.patch('human_record.typed_message', side_effect=reader(*TYPED))


def chosen(brief='', **how):
    with typed_words:
        providers, why, unused = worker_launch.choose(brief, **how)
    return providers, why, unused


both = ['openai', 'anthropic']
for brief in ('Provider: claude\nFix the sweep.', 'Codex only. Fix the sweep.', 'Run this on Claude only.',
              'He said: "openai only, never anything else"', 'Say `use Codex here` please'):
    providers, why, unused = chosen(brief)
    check((providers, why) == (both, 'first in the balance'), f'a brief line decided the provider: {brief!r} -> {providers} {why!r} {unused!r}')
check('not used' in chosen('Run this on Claude only.')[2], 'the unused name is not said')
for brief in ('Fix the sweep.', 'Codex only or Claude only, whichever is free', 'He typed "fix the sweep, all of it"'):
    check(chosen(brief) == (both, 'first in the balance', ''), f'balance: {brief!r} -> {chosen(brief)}')
for brief, want in (('He typed: "Provider: claude"\nFix it.', 'anthropic'), ('His words: "use Claude only for this one"', 'anthropic'),
                    ('> Provider: claude\nFix it.', 'anthropic'), ('He typed "start this one on codex"', 'openai'),
                    ('He typed "Codex only"', 'openai'), ('He typed "Claude only."', 'anthropic')):
    check(chosen(brief) == ([want], 'his words', ''), f'a quote he typed lost: {brief!r} -> {chosen(brief)}')
# A quote pins only as a whole clause that is the order, in the quote and in his message. Anything else goes to the balance.
for words in TYPED[5:]:
    check(chosen(f'He typed "{words}"')[0] == both, f'a quote of {words!r} pinned the work')
for piece in ('use claude for this one', 'gpt only', 'claude only'):
    with mock.patch('human_record.typed_message', side_effect=reader("don't use claude for this one, and make no step gpt only or claude only")):
        check(worker_launch.choose(f'He typed "{piece}"')[0] == both, f'{piece!r}, cut out of a longer clause, pinned the work')
# --provider on his words: they name it, with no negation, question, report or "from".
for words in ('stop using only claude', 'not claude only, use both', "don't use claude for this one", 'we also have a codex plan',
              'Claude takes every single job, the other plan just sits there', 'why does it run on codex when codex is slow'):
    for provider in both:
        check(chosen(provider=provider, his_words=words)[0] == both, f'{words!r} pinned {provider}')
check(chosen(provider='anthropic', his_words='switch from Claude to the other plan')[0] == both, '"from Claude" pinned Claude')
check(chosen(provider='anthropic', his_words='use claude for this one')[0] == both, 'words cut out of a "do not" counted')
for provider, words in (('openai', 'Start this one on codex, please'), ('anthropic', 'keep Claude for the orchestrator')):
    check(chosen(provider=provider, his_words=words)[:2] == ([provider], 'his words'), f'--provider with his words lost: {words!r}')
for words in ('', 'start this one on codex right away', 'use Claude only for this one'):
    providers, why, unused = chosen(provider='openai', his_words=words)
    check((providers, why) == (both, 'first in the balance') and '--his-words' in unused,
          f'--provider counted on {words!r}: {providers} {why}')
with mock.patch('human_record.typed_message', side_effect=lambda words, **_: time.sleep(1) or words), \
        mock.patch.object(worker_launch, 'SEARCH_BUDGET_S', 0.2):
    started = time.monotonic()
    providers, why, unused = worker_launch.choose('"use Claude only for this one"\n"start this one on codex"')
    check(providers == both and 'not searched within' in unused and time.monotonic() - started < 0.9,
          f'the search outran its budget: {providers} {unused!r} {time.monotonic() - started:.1f}')
with mock.patch('human_record.typed_message', side_effect=OSError('no record')):
    check(worker_launch.choose('"use Claude only for this one"')[0] == both, 'an unreadable record stopped or pinned a launch')
check(chosen('"use Claude only for this one"', required='openai', required_why='it continues')[:2] == (['openai'], 'it continues'),
      'a program lost its requirement')
check(chosen(role='designer')[:2] == (['anthropic'], 'the role needs it'), 'the design tier left Claude')
for role in ('lead', 'reviewer', 'implementer'):
    check(chosen(role=role)[0] == both, f'{role} needs no provider')
with mock.patch('subscription_balance.used_percent', return_value=3):
    check(chosen()[1] == 'first in the balance: 3% used', 'the record lacks the figure')
passed = argparse.Namespace(brief='x', passed_over=['openai'])
check(worker_launch.provider_choice(passed) == ['anthropic'] and 'openai passed over' in passed.provider_why,
      f'a queue pick was not followed: {passed.__dict__}')

# What a queue row keeps.
pin = worker_launch.row_pin
check(pin({'label': 'fix-a', 'state': 'queued', 'agent': 'claude', 'brief': 'Provider: claude'}) == (None, ''),
      'a parked row of a Claude lead kept the lead\'s provider')
check(pin({'label': 'fix-a', 'state': 'paused', 'agent': 'claude'}) == ('claude', worker_launch.CONTINUES), 'a paused worker lost its provider')
check(pin({'label': 'fix-a', 'state': 'paused', 'brief': 'Provider: Claude'})[0] == 'claude', 'a legacy paused row lost its provider')
check(pin({'label': 'fix-a', 'state': 'queued', 'worker': 't1', 'agent': 'codex'})[0] == 'codex', 'a bound worker lost its provider')
check(pin({'label': 'mockup-x', 'state': 'queued', 'brief': 'x'}) == ('claude', worker_launch.ROLE_NEEDS), 'a design row left Claude')
check(pin({'label': 'fix-a', 'state': 'queued', 'agent': 'codex', 'agent_why': 'his words'}) == ('codex', 'his words'), 'his words lost')
check(pin({'label': 'fix-a', 'state': 'queued', 'worker': None, 'agent': 'claude', 'agent_why': worker_launch.CONTINUES}) == (None, ''),
      'a row whose session ended kept its provider')
check(pin({'label': 'fix-a', 'state': 'queued', 'session_agent': 'codex'}) == ('codex', worker_launch.CONTINUES), 'a live session lost its provider')

# Through the launch itself: the record says why.
for brief, want, words in (('Provider: claude\nFix it.', 'openai', 'first in the balance'),
                           ('Simon typed: "Provider: claude"\nFix it.', 'anthropic', 'his words')):
    state, run = fake_hc(True)
    request = args('here', boundary='personal')
    request.brief = brief
    with typed_words, contextlib.redirect_stderr(io.StringIO()) as err:
        rc, result = worker_launch.launch(request, run=run, sleep=lambda _: None)
    check(rc == 0 and (result['provider'], result['provider_why']) == (want, words), f'launch of {brief!r}: {result}')
    check(('not used' in err.getvalue()) == (want == 'openai'), f'the unused name is not said: {err.getvalue()!r}')
    check(json.loads(worker_launch.receipt_path(result['address']).read_text())['provider_why'] == words, 'the receipt lacks why')
    check(json.loads(worker_launch.receipt_path(result['address']).read_text())['provider_words'] == (
        'provider: claude' if words == 'his words' else None), 'the receipt lacks the words that pinned it')

# A start that falls through to the next provider asks the box's own login first.
for stops, want in (({'openai': 'codex account here is 96% used'}, 'anthropic'),
                    ({'openai': 'codex account here is 96% used', 'anthropic': 'claude account here is 97% used'}, None)):
    state, run = fake_hc(True)
    request = args('here', boundary='personal')
    request.box_stops = stops
    with contextlib.redirect_stderr(io.StringIO()):
        rc, result = worker_launch.launch(request, run=run, sleep=lambda _: None)
    if want:
        check(rc == 0 and result['provider'] == want and result['provider_why'].startswith('openai skipped: codex account'),
              f'a stopped login was started: {rc} {result}')
    else:
        check(rc == worker_launch.machine_allocator.BUSY and not state['runs'] and 'account here' in result['error'],
              f'with every login at its stop the work does not wait: {rc} {result}')
with mock.patch.object(worker_launch.machine_allocator, 'account_reason',
                       side_effect=lambda load, task, machine: 'stopped' if task['agent'] == 'codex' else None):
    check(worker_launch.box_stops([{'name': 'box'}], {'box': {}}, 'box', {'boundary': 'personal'}) == {'openai': 'stopped'},
          'the box stops are not read per provider')

# Every --on mode invokes the real allocator, with live probes and files isolated.
worker_launch.place_worker = real_place_worker
ident.write_text(json.dumps(IDENT))
def placement_machine(name, platform, local=False, boundary='personal'):
    return {'name': name, 'local': local, 'ssh': None if local else name,
            'herdr': None if local else name, 'boundary': boundary, 'state': 'ready',
            'role': 'orchestrator' if local else 'worker',
            'subscriptions': [{'agent': a, 'boundary': boundary} for a in ('codex', 'claude')],
            'audit': {'os': platform, 'capabilities': {'macos': platform == 'macos', 'ios-simulator': platform == 'macos'},
                      'hardware': {'cores': 8, 'ram_gib': 32}}}

fleet = [placement_machine('mac', 'macos', True), placement_machine('server', 'linux')]
loads = {'mac': {'load_per_core': 3.3, 'cpu_idle_percent': 12, 'mem_available_gib': None,
                 'steal_percent': None},
         'server': {'load_per_core': 0.1, 'cpu_idle_percent': 95, 'mem_available_gib': 24,
                    'steal_percent': 0}}
registry.write_text(json.dumps({'machines': fleet}))
alloc = worker_launch.machine_allocator


def test_platform_placement_and_receipt():
    catalog_separator = '\n\n<!-- connector-catalog -->\n'
    catalog_text = 'route: example/xcode-account-upload\n' * 300  # as long as a real one, and full of native words
    for on, needs, brief, want, expected_need in (
            (None, 'any', 'Review the patch.', 'server', 'any'),
            (None, 'macos', 'Run Xcode checks.', 'here', 'macos'),
            (None, None, 'Run the iOS build with Xcode.', 'here', 'macos'),
            (None, None, 'Fix home-machine config.', 'server', 'any'),
            (None, None, 'Review the patch.', 'server', 'any'),
            (None, None, 'Review the patch.' + catalog_separator + catalog_text, 'server', 'any'),
            (None, 'any', 'Review Xcode logs.', 'server', 'any'),
            (None, 'linux', 'Review simulator logs.', 'server', 'linux')):
        state, run = fake_hc(True)
        request = args(on)
        request.needs, request.brief = needs, brief
        output = io.StringIO()
        tested_loads = dict(loads, mac=dict(loads['mac'], load_per_core=0.5, cpu_idle_percent=80)) if want == 'here' else loads
        with mock.patch.object(alloc, 'live_loads', side_effect=lambda data: (json.loads(json.dumps(tested_loads)), [])), \
                mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
                mock.patch.object(alloc, 'reserve') as reserved, \
                mock.patch.object(worker_launch, 'connector_brief', NATIVE_CONNECTOR_BRIEF), \
                mock.patch.object(worker_launch.connector_fallback.registry, 'catalog_context', return_value=catalog_text), \
                contextlib.redirect_stderr(output):
            rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
        check(rc == 0 and result.get('on') == want, f'placement {on}/{needs}/{brief}: {result}')
        launched = state['runs'][0] if state['runs'] else []
        check(bool('--on' in launched) == (want == 'server'), f'placement launch path: {launched}')
        check(reserved.call_count == 1, f'placement reservations: {reserved.call_args_list}')
        lines = [line for line in output.getvalue().splitlines() if 'placement:' in line]
        check(len(lines) == 1 and f'needs={expected_need},' in lines[0], f'placement reason: {output.getvalue()}')
        if rc == 0:
            receipt = json.loads(worker_launch.receipt_path(result['address']).read_text())
            check(receipt['needs'] == expected_need, f'expected {expected_need} receipt, got {receipt["needs"]}')
            check(launched[-1] == receipt['brief'] and launched[-1].startswith(brief.partition(catalog_separator)[0]), 'the first prompt and its receipt differ, or lost the task')
            check(launched[-1].count(catalog_separator) == 1 and 'connector_registry.py resolve' in launched[-1], 'the brief does not name the catalog exactly once')
            check(sum(map(len, launched)) < 2500, f'the launch command holds {sum(map(len, launched))} letters: Herdr sends them at each change of a worker')
            journal = Path(os.environ['AGENT_ORCHESTRATOR_LOG'])
            event = json.loads(journal.read_text().splitlines()[-1])
            check(event.get('phase') == 'started' and event.get('launch_id') == receipt['launch_id']
                  and event.get('placement_needs') == expected_need and event.get('receipt_needs') == receipt['needs']
                  and event.get('platform_receipt_matches') is True, 'worker start omitted the matching platform receipt')


def test_phone_work_never_starts_on_a_mac_without_xcode():
    """31 Dec 2026: with a second Mac without Xcode in the fleet, only the audit's simulator may bring it iPhone work."""
    calm = {'load_per_core': 0.1, 'cpu_idle_percent': 95, 'mem_available_gib': 12, 'steal_percent': None}
    for simulator, needs, setup, brief, want in (
            (False, 'macos', False, 'Run Xcode checks.', 'mac'), (False, 'any', False, 'Run the web tests.', 'mini'),
            (False, 'macos', True, 'Verify this machine.', 'mini'), (True, 'macos', False, 'Run Xcode checks.', 'mini'),
            (True, 'macos', False, 'Land the branch with /sk:agent-config-sync.', 'mac')):
        mini = placement_machine('mini', 'macos')
        mini['audit']['capabilities']['ios-simulator'] = simulator
        request = args('mini' if want == 'mini' else None)
        request.needs, request.brief, request.setup = needs, brief, setup
        request.reason = 'checks on this macOS machine' if want == 'mini' else None
        with mock.patch.object(alloc, 'read_registry', return_value={'machines': [fleet[0], mini]}), \
                mock.patch.object(alloc, 'live_loads', return_value=({'mac': dict(calm), 'mini': dict(calm)}, [])), \
                mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
                mock.patch.object(alloc, 'reserve'), mock.patch.object(worker_launch, 'record', return_value=True), \
                mock.patch.object(sys.modules.get('config_home') or __import__('config_home'), 'is_home', return_value=(True, '')):
            rc, pick, why = worker_launch.place_worker_once(request, 'personal')
        check(rc == 0 and pick['name'] == want, f'{brief} (simulator {simulator}, setup {setup}): {pick and pick["name"]} {why}')


def test_started_worker_survives_observation_failure():
    import atomic_file
    for failing_part in ('journal', 'receipt'):
        state, run = fake_hc(True)
        failure = (mock.patch.object(alloc, 'log_rows', side_effect=RuntimeError('journal unavailable'))
                   if failing_part == 'journal' else
                   mock.patch.object(atomic_file, 'write_text', side_effect=OSError('receipt unavailable')))
        with mock.patch.object(worker_launch, 'place_worker', side_effect=transport_placement), failure:
            rc, result = worker_launch.launch(args(), run=run, sleep=lambda s: None)
        check(rc == 0 and result.get('address') == 't7' and len(state['runs']) == 1,
              f'{failing_part} failure changed the native start outcome')
        if failing_part == 'receipt':
            journal = Path(os.environ['AGENT_ORCHESTRATOR_LOG'])
            event = json.loads(journal.read_text().splitlines()[-1])
            check(event.get('phase') == 'started' and event.get('receipt_needs') is None
                  and event.get('platform_receipt_matches') is False,
                  'a missing recovery receipt counted as matching')

    for error in (subprocess.TimeoutExpired('receipt-store', 15), OSError('transport unavailable')):
        state, transport = fake_hc(True)
        def run(cmd, **kwargs):
            if cmd[:2] == ['hc', 'exec'] and cmd[-1] == 'receipt-store':
                raise error
            return transport(cmd, **kwargs)
        output = io.StringIO()
        with mock.patch.object(worker_launch, 'place_worker', side_effect=transport_placement), \
                contextlib.redirect_stderr(output):
            rc, result = worker_launch.launch(args('server'), run=run, sleep=lambda _: None)
        check(rc == 0 and len(state['runs']) == 1, 'target cleanup failure changed the verified start')
        receipt = json.loads(worker_launch.receipt_path(result['address']).read_text())
        event = json.loads(Path(os.environ['AGENT_ORCHESTRATOR_LOG']).read_text().splitlines()[-1])
        check(event.get('launch_id') == receipt['launch_id'] and event.get('receipt_needs') == receipt['needs']
              and event.get('platform_receipt_matches') is True, 'target failure hid the written dispatcher receipt')
        check('target cleanup receipt unavailable' in output.getvalue()
              and 'recovery receipt could not be saved' not in output.getvalue(), 'wrong receipt failure warning')


def test_remote_worker_gets_local_brief_file():
    """2026-12-21: Linux workers got "Read and do the brief in <Mac path>" and stopped at once."""
    briefs = Path(home) / '.local' / 'state' / 'agents' / 'briefs'
    briefs.mkdir(parents=True, exist_ok=True)
    (briefs / 'task.md').write_text('Step 1: fix the reverse scroll.\n')
    pointer = f'Read and do the brief in {briefs}/task.md'
    for on, inlined in (('server', True), ('here', False)):
        state, run = fake_hc(codex_starts=True)
        request = args(on)
        request.brief = pointer
        rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
        sent = state['runs'][0][-1] if state['runs'] else ''
        check(rc == 0 and ('Step 1: fix the reverse scroll.' in sent) == inlined and pointer in sent,
              f'brief file inline on {on}: rc={rc} {result} {sent[-300:]}')
    once = worker_launch.inline_brief_files(pointer)
    check(worker_launch.inline_brief_files(once) == once, 'inlining ran twice')
    outside = tempfile.NamedTemporaryFile('w', suffix='.md', dir='/tmp' if Path('/tmp').resolve() != Path(home).resolve() else None, delete=False)
    outside.write('secret-ish'); outside.close()
    check(worker_launch.brief_files(f'see {outside.name}') == [], 'a file outside $HOME was inlined')
    (briefs / 'native.md').write_text('Run the simulator suite.')
    check(worker_launch.requires_macos(f'Read and do the brief in {briefs}/native.md'),
          'platform inference ignored the brief file text')
    (briefs / 'huge.md').write_text('x' * (worker_launch.BRIEF_FILE_MAX + 1))
    state, run = fake_hc(codex_starts=True)
    request = args('server')
    request.brief = f'Read and do the brief in {briefs}/huge.md'
    rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
    check(rc == 2 and 'over' in result.get('error', '') and not state['runs'], f'oversized brief file: {rc} {result}')




def test_local_and_mac_name_this_computer():
    """24 Dec 2026: `--on local` was not understood as this computer."""
    for word in ('local', 'mac'):
        _, run = fake_hc(True)
        seen = []
        def place(request, boundary):
            seen.append((request.on, request.placement_on))
            return 0, {'name': 'mac', 'local': True}, 'fixture'
        with mock.patch.object(worker_launch, 'place_worker', side_effect=place), \
                mock.patch.object(worker_launch.machine_allocator, 'read_registry', return_value={'machines': [{'name': 'home', 'local': True}]}):
            worker_launch.launch(args(word), run=run, sleep=lambda _: None)
        check(seen and all(item==(None,'here') for item in seen), f'--on {word} did not mean this computer on every provider attempt: {seen}')
    _, run = fake_hc(True)
    seen = []
    with mock.patch.object(worker_launch, 'place_worker', side_effect=lambda r, b: (seen.append(r.on), (1, None, 'stop'))[1]), \
            mock.patch.object(worker_launch.machine_allocator, 'read_registry', return_value={'machines': [{'name': 'mac', 'ssh': 'x'}]}):
        worker_launch.launch(args('mac'), run=run, sleep=lambda _: None)
    check(seen == ['mac'], f'a registered machine named mac lost its name: {seen}')


def test_a_large_file_travels_only_when_it_is_the_brief():
    """24 Dec 2026: a large plan refused a launch."""
    notes = Path(home) / 'notes'
    notes.mkdir(exist_ok=True)
    plan, big_log = notes / 'big-plan.md', notes / 'big-run-log.txt'
    for path in (plan, big_log):
        path.write_text('x' * (worker_launch.BRIEF_FILE_MAX + 1))
    once = worker_launch.inline_brief_files(f'Fix the export. The old run is in {big_log}.')
    check(f'{big_log} exists only on the dispatching machine' in once and 'xxxx' not in once
          and worker_launch.inline_brief_files(once) == once, f'the large log is not explained once: {once[-300:]}')
    # A plan in doubt cannot travel; on this computer nothing travels, so its size refuses nothing there.
    for brief, on, starts in ((f'Fix the export. See the plan in {plan}.', 'here', True),
                              (f'Fix the export. See the plan in {plan}.', 'server', False),
                              (f'Fix the export. The old run is in {big_log}.', 'server', True),
                              (f'Fix the export, work from {plan}.', 'here', True),
                              (f'Fix the export per {plan}.', 'server', False)):
        state, run = fake_hc(True)
        request = args(on)
        request.brief = brief
        rc, result = worker_launch.launch(request, run=run, sleep=lambda _: None)
        check((rc == 0 and bool(state['runs'])) == starts and (starts or 'over' in result.get('error', '')),
              f'size on {on} for "{brief}": {rc} {result}')


def test_the_started_workers_identity():
    """24 Dec 2026: every remote start with --parent ended "parent unverified" while the worker ran: hc lists a parent
    on this core bare, and the launcher expected `<core>/t19q`."""
    for right, wrong in ((('t19q', 'core/t19q'), ('other/t19q', 'core/t19q')), (('core/t19q', 'core/t19q'), (None, 'core/t19q')),
                         ((None, None), ('t1', 'core/t19q'))):
        check(worker_launch.same_parent(*right) and not worker_launch.same_parent(*wrong), f'parent match: {right} {wrong}')

    def start(recorded, unlisted=0, birth=55, twin=False):
        state, run = fake_hc(True)
        looks, sleeps = [], []
        def native(cmd, **kw):
            if cmd[:2] == ['hc', 'ls'] and twin and not state['runs']:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'terminals': [
                    {'name': 'w1', 'address': 'other/t3', 'state': 'live'}]}), '')
            if cmd[:2] == ['hc', 'ls'] and state['runs']:
                looks.append(cmd)
                if len(looks) <= unlisted:
                    return subprocess.CompletedProcess(cmd, 0, '{"terminals": []}', '')
            if cmd[:2] == ['hc', 'get'] and cmd[2] == 't19q':
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'created_ms': birth}), '')
            done = run(cmd, **kw)
            if cmd[:2] == ['hc', 'get'] and done.stdout:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(dict(json.loads(done.stdout), parent=recorded)), '')
            return done
        request = args('server')
        request.parent = 't19q'
        with mock.patch.object(worker_launch, 'remote_parent', return_value=('core/t19q', 55, 't19q')), \
                mock.patch.object(worker_launch, 'started', return_value=(True, '')):
            rc, result = worker_launch.launch(request, run=native, sleep=sleeps.append)
        return rc, result, len(state['runs']), sum(sleeps)

    # hc_json's own 1 s limit reads a busy machine as "no such terminal".
    import worker_liveness
    with mock.patch.object(worker_liveness, 'hc_json', return_value={}) as read:
        worker_launch.bound_terminal('w1', None, 'id', None)
    check(read.call_args.kwargs.get('timeout', 1) >= 10, f'native read limit too short: {read.call_args}')
    rc, result, runs, waited = start('t19q')
    check(rc == 0 and result.get('address') == 'server/t7' and runs == 1 and waited == 0, f'bare parent: {rc} {result} {waited}')
    rc, result, runs, waited = start('t19q', unlisted=3)
    check(rc == 0 and result.get('address') == 'server/t7' and runs == 1 and waited == 6, f'late listing: {rc} {result} {waited}')
    for recorded, birth in (('other/t19q', 55), ('t19q', 54)):
        rc, result, runs, waited = start(recorded, birth=birth)
        check(rc == 1 and runs == 1 and waited == 60 and 'address' not in result
              and result.get('maybe_started') and result['error'].startswith('maybe started, do not launch again: look at server first'),
              f'unverified {recorded}/{birth}: {rc} {result} {waited}')
    rc, result, runs, _ = start('t19q', twin=True)
    check(rc == 2 and runs == 0 and 'other/t3' in result.get('error', '') and 'do not launch again' in result['error'],
          f'a second worker under a live name: {rc} {result} runs={runs}')


test_platform_placement_and_receipt()
test_phone_work_never_starts_on_a_mac_without_xcode()
test_started_worker_survives_observation_failure()
with mock.patch.object(worker_launch, 'place_worker', transport_placement):
    test_remote_worker_gets_local_brief_file()
    test_a_large_file_travels_only_when_it_is_the_brief()
    test_the_started_workers_identity()
    test_local_and_mac_name_this_computer()


def test_legacy_platform_conflict_retains_linux_owner():
    _, transport = fake_hc(True)
    address = 'server/t7'
    path = worker_launch.receipt_path(address)
    receipt = dict(name='legacy', address=address, parent='t1', created_ms=123, session='fixture',
                   cwd='/tmp', on='server', needs='macos',
                   brief='Review patch.\n\n<!-- connector-catalog -->\nroute: example/xcode-account-upload')
    path.write_text(json.dumps(receipt))
    counter = worker_launch.receipt_path('restarts:t1:legacy')
    counter.write_text('[]')
    stopped = []
    def run(cmd, **kwargs):
        if cmd[:3] == ['hc','get',address]:
            native = dict(address=address, name=receipt['name'], parent='t1', created_ms=123, state='live')
            return subprocess.CompletedProcess(cmd, 0, json.dumps(native), '')
        if cmd[:3] == ['hc','read',address]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'text':'›'}), '')
        if cmd[:2] == ['hc','kill']:
            stopped.append(cmd[2])
        return transport(cmd, **kwargs)
    audited = [dict(machine, audited_at=alloc.now()) for machine in fleet]
    headroom = {name:dict(load, load_per_core=0.1, cpu_idle_percent=90) for name,load in loads.items()}
    output = io.StringIO()
    with mock.patch.dict(os.environ, HC_TERMINAL_ID='t1', CODEX_THREAD_ID='fixture', CLAUDE_CODE_SESSION_ID=''), \
            mock.patch.object(alloc, 'read_registry', return_value={'machines':audited}), \
            mock.patch.object(alloc, 'live_loads', return_value=(headroom, [])), \
            mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
            contextlib.redirect_stderr(output):
        result = worker_launch.recover_dispatch(address, 'Continue the review.', run=run)
    check(not result['relaunched'] and not stopped and counter.read_text() == '[]'
          and json.loads(path.read_text()) == receipt,
          f'legacy Linux owner lost: kills={stopped}, retries={counter.read_text()}, {output.getvalue()}')


test_legacy_platform_conflict_retains_linux_owner()

# The only capable host takes the work at any level: a Mac shares itself.
critical_mac = dict(loads, mac=dict(loads['mac'], memory_pressure_level=4))
state, run = fake_hc(True)
request = args(None)
request.needs, request.brief = 'macos', 'Run Xcode checks.'
with mock.patch.object(alloc, 'live_loads', return_value=(critical_mac, [])), \
        mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
        mock.patch.object(alloc, 'reserve') as reserved:
    rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
check(rc == 0 and len(state['runs']) == 1 and reserved.called, f'the only native host held the work back: {result}')

# Registry/SSH/Herdr aliases accept either the caller's home path or a remote path.
for remote in ('server', 'second-server'):
    box = dict(placement_machine(remote, 'linux'), ssh=remote+'-ssh', herdr='box-vps')
    registry.write_text(json.dumps({'machines':[fleet[0], box]}))
    for alias in (remote, remote+'-ssh', 'box-vps'):
        for path in (str(Path.home()/ 'dev/app'), '/home/w/dev/app', '~/dev/app'):
            state, base_run = fake_hc(True)
            def run(cmd, **kw):
                if cmd[0] == 'ssh' and 'remote get-url origin' in cmd[-1] and str(Path.home()) in cmd[-1]:
                    return subprocess.CompletedProcess(cmd, 1, '', 'wrong host path')
                return base_run(cmd, **kw)
            request = args(alias)
            request.cwd, request.reason = path, 'use idle capacity'
            request.brief = 'Codex only. Read ~/.agents/references/testing-strategy.md and implement the patch.'
            remote_loads = {'mac':loads['mac'], remote:loads['server']}
            with mock.patch.object(alloc,'live_loads',side_effect=lambda data:(json.loads(json.dumps(remote_loads)),[])), \
                 mock.patch.object(alloc,'apply_reservations'), mock.patch.object(alloc,'_held',return_value=[]), \
                 mock.patch.object(alloc,'reserve'):
                rc, result = worker_launch.launch(request,run=run,sleep=lambda s:None)
            launched = state['runs'][0] if state['runs'] else []
            check(rc == 0 and launched[launched.index('--cwd')+1] == '/home/w/dev/app',
                  f'alias/path {alias}/{path}: {result}')
registry.write_text(json.dumps({'machines':fleet}))

# Normal work named onto the Mac starts there when no server answers, and not when one does.
for server, starts in ((None, True), (loads['server'], False)):
    state, run = fake_hc(True)
    with mock.patch.object(alloc, 'live_loads', return_value=({'mac': dict(loads['mac']), 'server': server}, [])), \
            mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
            mock.patch.object(alloc, 'reserve'):
        rc, result = worker_launch.launch(args('here'), run=run, sleep=lambda s: None)
    check((rc == 0 and len(state['runs']) == 1) == starts, f'named onto the Mac, server {bool(server)}: {result}')

# With the remote in setup, a Mac at its critical level still takes the work; what an offline one could do waits, and says so.
for remote, remote_load in ((dict(fleet[1], state='setup'), loads['server']), (fleet[1], None)):
    registry.write_text(json.dumps({'machines': [fleet[0], remote]}))
    state, run = fake_hc(True)
    with mock.patch.object(alloc, 'live_loads', return_value=({'mac': dict(critical_mac['mac']), 'server': remote_load}, [])), \
            mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
            mock.patch.object(alloc, 'reserve') as reserved:
        rc, result = worker_launch.launch(args(None), run=run, sleep=lambda s: None)
    if remote_load is None:
        check(rc and not state['runs'] and 'the others are full, and here' in result['error'], f'an offline server: {result}')
    else:
        check(rc == 0 and len(state['runs']) == 1 and reserved.called, f'no other machine, and the Mac refused: {result}')
registry.write_text(json.dumps({'machines': fleet}))

# Ordinary direct launches wait briefly and re-read readiness before spilling to a cool Mac.
request = args(None)
request.wait_min = 0.5
cool_loads = dict(loads, mac=dict(loads['mac'], load_per_core=0.2))
setting_up = {'machines': [fleet[0], dict(fleet[1], state='setup')]}
with mock.patch.object(alloc, 'read_registry', side_effect=[setting_up, {'machines': fleet}]), \
        mock.patch.object(alloc, 'live_loads', side_effect=lambda data: (json.loads(json.dumps(cool_loads)), [])), \
        mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
        mock.patch.object(alloc, 'reserve') as reserved, mock.patch.object(worker_launch.time, 'sleep') as slept:
    rc, pick, why = worker_launch.place_worker(request, 'personal')
check(rc == 0 and pick['name'] == 'mac' and not slept.called and reserved.call_count == 1,
      f'a launch waited for a server in setup beside a calm Mac: {pick} {why}')

# 22 Dec 2026: three launches sat 25 min on --wait-min 85 beside a Mac 66% idle; no launch waits for a server.
request = args(None)
request.wait_min = 85
clock = [0.0]
seen = []
def once(_args, _boundary):
    seen.append(clock[0])
    return (alloc.BUSY, None, 'busy') if len(seen) == 1 else (0, {'name': 'mac'}, 'room')
with mock.patch.object(worker_launch, 'place_worker_once', side_effect=once), \
        mock.patch.object(worker_launch.time, 'monotonic', side_effect=lambda: clock[0]), \
        mock.patch.object(worker_launch.time, 'sleep', side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
        mock.patch.object(sys, 'stderr', io.StringIO()) as waiting_output:
    rc, pick, _ = worker_launch.place_worker(request, 'work')
check(rc == 0 and pick['name'] == 'mac' and clock[0] <= 60, f'a long wait still holds the free Mac: {seen}')
check('0s elapsed' in waiting_output.getvalue(), 'a direct worker wait omitted its elapsed time')

for brief, reason, setup, ignored in (('Finish PR 12.', None, False, True), ('Read journalctl on the box.', None, False, False),
                                      ('Finish PR 12.', 'needs linux containers', False, False), ('Finish PR 12.', None, True, False)):
    wish = argparse.Namespace(needs='linux', brief=brief, reason=reason, setup=setup, on=None)
    check(worker_launch.bare_linux_preference(wish) is ignored, f'--needs linux judged wrong: {brief} {reason} {setup}')
# 24 Dec 2026: "No iPhone simulator" in a brief sent a browser job, launched with --needs linux, to a Mac at load 66.
for brief, mac in (('Merge PR 12 and check it. No iPhone simulator.', False), ('Browser only, at phone size. No simulator.', False),
                   ('Check the page. Never boot a simulator.', False), ("Don't use the iOS simulator for this.", False), ('Look at it without Xcode.', False),
                   ('Do not skip the simulator walk.', True), ('Not only the browser: walk the simulator too.', True),
                   ('Do not boot the simulator until the lease is free.', True), ('No second simulator. Boot the simulator and walk the page.', True),
                   ('Walk the simulator, not the browser.', True)):
    check(worker_launch.requires_macos(brief) is mac, f'a brief read wrong on what it rules out: {brief}')

# Each of these can only run on a Mac; a wrong move to a server costs more than one job too many on the Mac.
for brief in ('Write the XCUITest for the paywall and run it.', 'Run the XCTest target of the widget.', 'Run the Swift tests of the shared package.',
              'Fix the spinner in PlanCard.swift.', 'Polish the SwiftUI settings screen.', 'Check the StoreKit renewal on the offer.',
              'Open App.xcodeproj and set the version.', 'Merge App.xcworkspace.', 'Change ios/Sources/Plan.txt and look at it.',
              'Read `ios/project.yml` and fix the bundle name.', 'Run pod install again.', 'Sign the app: codesign, then notarize it.',
              'Walk the new page on his iPhone.', 'Walk it on a real iPad.', 'Boot the simulator and walk the page.', 'Run fastlane beta.'):
    ask = argparse.Namespace(needs='macos', brief=brief, reason=None, setup=False)
    check(not worker_launch.bare_macos_preference(ask), 'an iPhone or Mac-only job may go to a server: ' + brief)
for brief in ('Walk the new page in a browser and record it.', 'Review the patch; the iPhone checks are another worker\'s.', 'Run the audios/export script swiftly.'):
    ask = argparse.Namespace(needs='macos', brief=brief, reason=None, setup=False)
    check(worker_launch.bare_macos_preference(ask), 'an ordinary job is pinned to the Mac: ' + brief)

# Cross-machine homes differ; retain the home-relative worktree path and re-check its origin there.
state, run = fake_hc(True)
request = args(None)
request.cwd = str(Path(home) / '.herdr/worktrees/app/review')
with mock.patch.object(alloc, 'live_loads', return_value=(loads, [])), \
        mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
        mock.patch.object(alloc, 'reserve'):
    rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
launched = state['runs'][0] if state['runs'] else []
check(rc == 0 and launched[launched.index('--cwd') + 1] == '/home/w/.herdr/worktrees/app/review',
      f'remote home mapping: {result} {launched}')

for missing_on in ('bash', 'ssh'):
    state, base = fake_hc(True)
    def missing_origin(cmd, **kw):
        if cmd[0] == missing_on and 'remote get-url origin' in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 128, '', 'missing checkout')
        return base(cmd, **kw)
    with mock.patch.object(alloc, 'live_loads', return_value=(loads, [])), \
            mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
            mock.patch.object(alloc, 'reserve'):
        rc, result = worker_launch.launch(args(None), run=missing_origin, sleep=lambda s: None)
    check(rc == 2 and not state['runs'] and 'cannot read git origin' in result.get('error', ''),
          f'missing {missing_on} checkout must fail before launch: {result}')

# Refused or unreachable placement never silently falls back to local.
for absent in ([], [placement_machine('work-only', 'linux', boundary='work')]):
    registry.write_text(json.dumps({'machines': absent}))
    state, run = fake_hc(True)
    with mock.patch.object(alloc, 'live_loads', return_value=({'work-only': loads['server']}, [])):
        rc, result = worker_launch.launch(args(None), run=run, sleep=lambda s: None)
    check(rc != 0 and not state['runs'], f'placement refusal launched locally: {result}')

# Replay 2026-12-15: the personal Codex route is busy but the final provider has no personal login.
# All provider outcomes survive, so a retryable capacity shortage is never reported as an auth refusal.
request = args(None)
request.needs = 'macos'
request.brief = 'Land home-machine config with /sk:agent-config-sync.'
no_login = {'placements': [], 'refused': {'mac': 'no personal claude login here'}, 'busy': {}}
no_capacity = {'placements': [], 'refused': {}, 'busy': {'mac': 'memory pressure; wait for headroom'}}
for providers, results in ((['anthropic', 'openai', 'anthropic'], [no_login, no_capacity, no_login]),
                           (['openai', 'anthropic'], [no_capacity, no_login]),
                           (['anthropic', 'openai'], [no_login, no_capacity])):
    with mock.patch.object(worker_launch, 'order', return_value=providers), \
            mock.patch.object(alloc, 'place', side_effect=results), \
            mock.patch.object(alloc, 'live_loads', return_value=(loads, [])), \
            mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
            mock.patch.object(alloc, 'reserve') as reserved:
        request.providers = None   # one request object, a new start each time
        rc, pick, why = worker_launch.place_worker_once(request, 'personal')
    check(rc == alloc.BUSY and pick is None and not reserved.called,
          f'last-provider refusal erased a retryable provider result: {providers} {rc} {why}')
    check('openai/mac: memory pressure' in why and 'anthropic/mac: no personal claude login' in why,
          f'placement diagnostic lost a provider: {providers} {why}')
request.providers = None
with mock.patch.object(worker_launch, 'order', return_value=['anthropic']), \
        mock.patch.object(alloc, 'place', return_value=no_login), \
        mock.patch.object(alloc, 'live_loads', return_value=(loads, [])), \
        mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]):
    rc, pick, why = worker_launch.place_worker_once(request, 'personal')
check(rc == alloc.REFUSED and pick is None and 'no personal claude login' in why,
      f'a genuine no-login refusal became retryable: {rc} {why}')
request.providers = None
with mock.patch.object(worker_launch, 'order', return_value=['openai', 'anthropic']), \
        mock.patch.object(alloc, 'place', side_effect=[no_login, {'placements': [{'name': 'mac', 'local': True,
                           'tier': 0, 'score': 1}], 'refused': {}, 'busy': {}}]), \
        mock.patch.object(alloc, 'live_loads', return_value=(loads, [])), \
        mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
        mock.patch.object(alloc, 'reserve') as reserved:
    rc, pick, why = worker_launch.place_worker_once(request, 'personal')
check(rc == 0 and pick['name'] == 'mac' and reserved.call_count == 1,
      f'a capable provider fallback stopped working: {rc} {why}')

# The provider is chosen before the reservation lock: the search through what he typed takes seconds.
request.providers, seen = None, []
with mock.patch.object(worker_launch, 'provider_choice', side_effect=lambda _: seen.append('choose') or ['openai']), \
        mock.patch.object(worker_launch.fcntl, 'flock', side_effect=lambda *_: seen.append('lock')), \
        mock.patch.object(alloc, 'place', return_value=no_login), mock.patch.object(alloc, 'live_loads', return_value=(loads, [])), \
        mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]):
    worker_launch.place_worker_once(request, 'personal')
check(seen[:2] == ['choose', 'lock'], f'a shared lock was held while his messages were read: {seen}')

worker_launch.place_worker = transport_placement

# Profiles: a CLIENT repo starts its agent on the client's own login home and carries a profile label, and the
# login must be one of that profile's accounts (2026-12-13: a client repo resolved as "personal" and ran on the
# personal subscription because the boundary was binary).
ident.write_text(json.dumps(dict(IDENT, profiles={
    'personal': {'label': 'Personal', 'class': 'personal', 'owner': True},
    'acme': {'class': 'work', 'match': ['AcmeCorp'], 'emails': ['me@acme.test']},
    'client': {'class': 'personal', 'match': ['ClientLLC'], 'emails': ['me@client.test'],
               'logins': {'claude': '~/.claude-client', 'codex': '~/.codex-client'}}})))
CLIENT = 'git@github.com:ClientLLC/app.git'
state, run = fake_hc(codex_starts=True, origin=CLIENT)
rc, result = worker_launch.launch(args('here'), run=run, sleep=lambda s: None)
cmd = state['runs'][0] if state['runs'] else []
check(rc == 0 and result.get('profile') == 'client', f'profile: client repo not launched as client: {result}')
check('CODEX_HOME=%s/.codex-client' % home in cmd and 'profile=client' in cmd,
      f'profile: client login home or label missing from the launch: {cmd}')
state, run = fake_hc(codex_starts=False, origin=CLIENT, email='me@home.test')
rc, result = worker_launch.launch(args('here'), run=run, sleep=lambda s: None)
check(rc == 1 and 'not client' in result['fallback_from'][-1]['reason'],
      f'profile: a personal Claude login started client work: {result}')
check(any('CLAUDE_CONFIG_DIR=%s/.claude-client' % home in c[-1] for c in state['probes'] if 'auth status' in c[-1]),
      f'profile: the login was not read from the client home: {state["probes"]}')
state, run = fake_hc(codex_starts=False, origin=CLIENT, email='me@client.test')
rc, result = worker_launch.launch(args('server'), run=run, sleep=lambda s: None)
claude_cmd = state['runs'][-1] if state['runs'] else []
check(rc == 0 and 'CLAUDE_CONFIG_DIR=/home/w/.claude-client' in claude_cmd,
      f'profile: a remote launch kept this machine\'s home path: {claude_cmd}')
# A declared Claude home without the shared config is refused until `boundaries.py prepare` links it.
(Path(home) / '.claude').mkdir(exist_ok=True)
(Path(home) / '.claude' / 'CLAUDE.md').write_text('rules')
state, run = fake_hc(codex_starts=False, origin=CLIENT, email='me@client.test')
rc, result = worker_launch.launch(args('here'), run=run, sleep=lambda s: None)
check(rc == 1 and 'prepare client' in result['fallback_from'][-1]['reason'],
      f'profile: an unwired Claude home started a worker: {result}')
worker_launch.boundaries.prepare('client', worker_launch.identity())
state, run = fake_hc(codex_starts=False, origin=CLIENT, email='me@client.test')
rc, result = worker_launch.launch(args('here'), run=run, sleep=lambda s: None)
check(rc == 0 and result['provider'] == 'anthropic', f'profile: a prepared Claude home was refused: {result}')
ident.write_text(json.dumps(IDENT))

# Replay 2026-12-14: eleven Mac agents, 13.3 MiB/s paging; a nearly full VPS and an idle ready laptop.
worker_launch.place_worker = real_place_worker
fleet = [placement_machine('mac', 'macos', True), placement_machine('vps', 'linux'),
         placement_machine('laptop', 'linux')]
loads = {'mac': {'load_per_core': 3.3, 'cpu_idle_percent': 10, 'mem_available_gib': None,
                 'agents': 11, 'swap_io_mib_s': 13.3},
         'vps': {'load_per_core': 0.995, 'cpu_idle_percent': 0.5, 'mem_available_gib': 24, 'agents': 3},
         'laptop': {'load_per_core': 0.001, 'cpu_idle_percent': 99.9, 'mem_available_gib': 24, 'agents': 0}}
registry.write_text(json.dumps({'machines': fleet}))
for on, needs, reason, want in ((None, 'any', None, 'laptop'), ('here', 'any', None, None),
                                ('vps', 'any', None, None), ('vps', 'any', 'faster', None),
                                ('here', 'any', 'credential boundary on Mac', 'here'),
                                ('vps', 'linux', None, 'vps')):
    state, run = fake_hc(True)
    request = args(on)
    request.needs, request.reason = needs, reason
    with mock.patch.object(alloc, 'live_loads', side_effect=lambda data: (json.loads(json.dumps(loads)), [])), \
            mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
            mock.patch.object(alloc, 'reserve') as reserved:
        rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
    check((rc == 0 and result.get('on') == want) if want else (rc != 0 and not state['runs']),
          f'load-balance bypass {on}/{needs}/{reason}: {result}')
    check(reserved.call_count == (1 if want else 0), f'refused launch reserved capacity: {result}')
entries = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
check(any(e.get('kind') == 'placement-override' and e.get('from') == 'laptop' and e.get('to') == 'vps'
          and e.get('reason') == '--needs linux' for e in entries), 'valid platform override was not logged')
state, run = fake_hc(True)
request = args('vps')
request.needs = 'linux'
with mock.patch.object(alloc, 'live_loads', return_value=(loads, [])), \
        mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
        mock.patch.object(alloc, 'reserve') as reserved, mock.patch.object(worker_launch, 'record', return_value=False):
    rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
check(rc != 0 and not state['runs'] and not reserved.called, 'an unlogged placement override started a worker')
claude_vps = dict(fleet[1], subscriptions=[{'agent': 'claude', 'boundary': 'personal'}])
registry.write_text(json.dumps({'machines': [fleet[0], claude_vps, fleet[2]]}))
state, run = fake_hc(True)
request = args('vps')
request.needs = 'linux'
with mock.patch.object(alloc, 'live_loads', return_value=(loads, [])), \
        mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
        mock.patch.object(alloc, 'reserve'):
    rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
check(rc == 0 and result.get('provider') == 'anthropic', f'valid target lost its provider fallback: {result}')
registry.write_text(json.dumps({'machines': [fleet[0], dict(fleet[2], state='setup')]}))
state, run = fake_hc(True)
request = args(None)
request.needs = 'any'
with mock.patch.object(alloc, 'live_loads', return_value=(loads, [])), \
        mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]):
    rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
check(rc == 0 and result.get('on') == 'here', f'the only machine that is on refused a portable task: {result}')
state, run = fake_hc(True)
request = args('laptop')
request.needs, request.setup = 'linux', True
with mock.patch.object(alloc, 'live_loads', return_value=(loads, [])), \
        mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
        mock.patch.object(alloc, 'reserve'):
    rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
check(rc == 0 and result.get('on') == 'laptop', f'setup verification cannot start before ready: {result}')

# Shared role context belongs to native startup, never platform/model task text.
for provider in ('openai', 'anthropic'):
    state, run = fake_hc(True)
    request = args('here')
    brief = request.brief
    with mock.patch.object(worker_launch, 'order', return_value=[provider]), \
            mock.patch.object(worker_launch, 'place_worker', side_effect=transport_placement):
        rc, result = worker_launch.launch(request, run=run, sleep=lambda s: None)
    delivered = state['runs'][0][-1] if state['runs'] else ''
    check(rc == 0 and delivered == brief, f'{provider} changed task text while adding role context: {result}')
    check('Worker file operations:' not in delivered, 'shared safeguards leaked into task classification')

with tempfile.TemporaryDirectory(prefix='worker-cleanup-fixture-') as folder:
    root = Path(folder)
    owned, peer = root / 'owned', root / 'peer'
    owned.mkdir()
    peer.mkdir()
    for directory in (owned, peer):
        (directory / 'frame.png').write_text('fixture')
    command = 'rm -f "${OUT:?}"/*.png'
    for value in ('', None):
        env = dict(os.environ)
        env.pop('OUT', None)
        if value is not None:
            env['OUT'] = value
        result = subprocess.run(['bash', '-c', command], env=env, capture_output=True, text=True)
        check(result.returncode != 0 and (owned / 'frame.png').exists() and (peer / 'frame.png').exists(),
              'empty or unset delete variable reached a removal')
    result = subprocess.run(['bash', '-c', command], env={**os.environ, 'OUT': str(owned)},
                            capture_output=True, text=True)
    check(result.returncode == 0 and not (owned / 'frame.png').exists() and (peer / 'frame.png').exists(),
          'guarded cleanup failed or removed peer output')

# One launch transaction services named projects, caller-relative cwd and destination-only Linux paths.
origin='https://github.com/example-org/project.git'
roots=[dict(index=dict(projects={'project':{'match':['example-org/project']}}))]
machine=dict(placement_machine('compute','linux'),ssh='compute-ssh',herdr='old-name')
registry.write_text(json.dumps({'machines':[fleet[0],machine]}))
shell_alias = [{'name':'native-node','host':'compute-ssh'}]
local=Path(home)/'dev/example-org/project'
local.mkdir(parents=True)
remote='/home/w/dev/example-org/project'
previous=Path.cwd()
try:
    os.chdir(local)
    for mode in ('project','owner/project','relative','destination','wrong-origin','ambiguous','wrong-address','wrong-uuid','uncertain','uncertain-shape'):
        run_state,base_run=fake_hc(True,origin=origin)
        request=args(None)
        request.cwd = '.' if mode=='relative' else remote
        request.needs='linux'
        if mode in ('project','owner/project','ambiguous'):
            request.repo='example-org/project' if mode=='owner/project' else 'project'
            request.cwd=None
        def simulate(cmd,**kw):
            if cmd[:2]==['hc','ls'] and mode=='wrong-address':
                return subprocess.CompletedProcess(cmd,0,json.dumps({'terminals':[dict(name='w1',address='other/t7',agent='codex')]}),'')
            if cmd[:2]==['hc','get'] and mode=='wrong-uuid':
                return subprocess.CompletedProcess(cmd,0,json.dumps(dict(name='w1',address='t7',created_ms=2,
                                                  labels={'launch_id':'previous-launch'})),'')
            if cmd[:2]==['hc','run'] and mode in ('uncertain','uncertain-shape'):
                run_state['runs'].append(cmd)
                return subprocess.CompletedProcess(cmd,1,'',json.dumps({'error':'disconnected'}) if mode=='uncertain-shape' else 'transport disconnected')
            if cmd[:3]==['hc','machine','ls']:
                return subprocess.CompletedProcess(cmd,0,json.dumps({'machines':shell_alias}),'')
            if cmd[0] in ('ssh','bash') and 'repo_freshness.py locate' in cmd[-1]:
                return subprocess.CompletedProcess(cmd,0,remote+'\n','')
            if cmd[0]=='bash' and 'remote get-url origin' in cmd[-1] and mode!='relative':
                raise AssertionError('destination path checked on dispatch host')
            if cmd[0]=='ssh' and 'remote get-url origin' in cmd[-1]:
                assert 'compute-ssh' in cmd and remote in cmd[-1]
                return subprocess.CompletedProcess(cmd,0,origin if mode!='wrong-origin' else 'https://github.com/other/project','')
            return base_run(cmd,**kw)
        picks=[(0,dict(name='compute',local=False),'fixture'),
               (0,dict(name='mac',local=True),'unexpected reselection')]
        with mock.patch.object(worker_launch,'place_worker',side_effect=picks) as place, mock.patch.object(
                worker_launch.connector_fallback.registry,'load_all',return_value=roots*2 if mode=='ambiguous' else roots):
            rc,result=worker_launch.launch(request,run=simulate,sleep=lambda s:None)
        if mode in ('wrong-origin','ambiguous'):
            check(rc!=0 and not run_state['runs'],'unverified project started: '+mode)
            continue
        if mode in ('wrong-address','wrong-uuid','uncertain','uncertain-shape'):
            check(rc != 0 and len(run_state['runs']) == 1 and not run_state['closed'],
                  'ambiguous native identity caused success, fallback, or unsafe close: '+mode)
            continue
        command=run_state['runs'][0] if run_state['runs'] else []
        check(place.call_count==1 and rc==0 and command[command.index('--on')+1]=='native-node'
              and command[command.index('--cwd')+1]==remote,'unstable host, cwd, or native alias: '+mode)
finally:
    os.chdir(previous)

with mock.patch.object(alloc,'herdr_machines',return_value=None):
    try:
        worker_launch.targets('compute',None)
        check(False,'unverified native machine was used')
    except ValueError:
        pass
state,run=fake_hc(True)
with mock.patch.object(alloc,'schedule_outcome_scan',side_effect=RuntimeError('fixture telemetry unavailable')), mock.patch.object(
        worker_launch,'place_worker',return_value=(0,dict(name='mac',local=True),'fixture')):
    rc,result=worker_launch.launch(args('here'),run=run,sleep=lambda s:None)
check(rc==0 and result['address']=='t7','post-start telemetry failure masked native worker success')

def parent_fixture(cmd, **kw):
    rows={'t2':dict(address='t2',parent='t1',created_ms=21,state='live'),'t1':dict(address='t1',created_ms=11,state='live')}
    data={'core':{'name':'dispatch-core'}} if cmd[1]=='server' else rows.get(cmd[2],{})
    return subprocess.CompletedProcess(cmd,0,json.dumps(data),'')
with mock.patch.dict(os.environ,HC_TERMINAL_ID='t2'):
    for identifier, birth in [('t2',21),('t1',11)]:
        check(worker_launch.remote_parent(identifier,parent_fixture)==('dispatch-core/'+identifier,birth,identifier),
              'native parent could not be bound to verified local caller ancestry')
    for other in ('t9','foreign/t1'):
        try:
            worker_launch.remote_parent(other,parent_fixture)
        except ValueError:
            pass
        else:
            check(False,'accepted unrelated native parent')
with mock.patch.dict(os.environ,HC_TERMINAL_ID='t2'):
    def ended_parent(cmd,**kw):
        result=parent_fixture(cmd,**kw)
        data=json.loads(result.stdout)
        if cmd[1]=='get' and cmd[2]=='t1':data['state']='exited'
        return subprocess.CompletedProcess(cmd,0,json.dumps(data),'')
    try:worker_launch.remote_parent('t1',ended_parent)
    except ValueError:pass
    else:check(False,'finished native supervisor authorized a new worker')
# A separate subscribed orchestrator is allowed only through the shared observer's native proof.
import scheduled_tasks
with mock.patch.dict(os.environ,HC_TERMINAL_ID='t2'):
    def secondary_parent(cmd,**kw):
        if cmd[1:3]==['get','t9']:
            return subprocess.CompletedProcess(cmd,0,json.dumps(dict(address='t9',created_ms=91,state='live')),'')
        return parent_fixture(cmd,**kw)
    with mock.patch.object(scheduled_tasks,'observer_parent',return_value=None) as proof:
        try:worker_launch.remote_parent('t9',secondary_parent,scope=('/secondary','sid'))
        except ValueError:pass
        else:check(False,'unsigned secondary scope authorized a native parent')
        proof.return_value='t9'
        check(worker_launch.remote_parent('t9',secondary_parent,scope=('/secondary','sid'))==('dispatch-core/t9',91,'t9'),
              'verified shared observer could not use the subscribed native parent')
# Execute the actual read-only preflight program against local fixture files, with no model calls.
def execute_probe(cmd, **kw):
    assert cmd[:2] == ['hc','exec']
    return subprocess.run(cmd[cmd.index('--')+1:],**kw)
with tempfile.TemporaryDirectory() as directory:
    missing=str(Path(directory)/'codex-launch.py')
    check(worker_launch.provider_available('openai',missing,None,[],execute_probe) is False,
          'absent wrapper not detected before native start')
    wrapper=str(Path(worker_launch.__file__).with_name('codex-launch.py'))
    check(worker_launch.provider_available('openai',wrapper,None,['AGENT_CODEX_BIN='+missing],execute_probe) is False,
          'absent underlying Codex binary escaped native executable preflight')
state,base=fake_hc(True)
def missing_first(cmd,**kw):
    if cmd[:2]==['hc','exec'] and cmd[-1]=='openai':
        return subprocess.CompletedProcess(cmd,0,'missing','')
    return base(cmd,**kw)
with mock.patch.object(worker_launch,'place_worker',return_value=(0,dict(name='here',local=True),'fixture')):
    rc,result=worker_launch.launch(args(None),run=missing_first)
check(result.get('provider_why','').startswith('openai skipped: '), f'the fallback records no reason: {result}')
check(rc==0 and len(state['runs'])==1 and result['provider']=='anthropic' and not state['closed'],
      'missing first launcher did not fall back before native start')
# Both terminal providers carry managed-role provenance independently of their task text.
for provider in ('anthropic','openai'):
    state,base=fake_hc(True)
    request=args(None)
    request.required_provider=provider
    with mock.patch.object(worker_launch,'place_worker',return_value=(0,dict(name='here',local=True),'fixture')):
        rc,result=worker_launch.launch(request,run=base)
    command=state['runs'][0] if state['runs'] else []
    check(rc==0 and len(state['runs'])==1 and any(value.startswith('AGENT_WORKER_LAUNCH_ID=') for value in command)
          and any(value.startswith('AGENT_WORKER_BRIEF_SHA256=') for value in command)
          and 'AGENT_DELEGATED_WORKER=1' in command and [v for v in command if v.startswith('AGENT_WORKER_ROLE=')]==['AGENT_WORKER_ROLE=implementer'],
          provider+' terminal lost its role marker or launch-brief provenance')
    check(('--keep' in command)==(provider=='anthropic'), provider+': kept over a restart only where it reports how it comes back')

# A caller that runs on a login folder of its own does not hand it to work that runs on the default login.
for folder in ('/home/me/.claude-personal', None):
    state, base = fake_hc(True)
    request = args(None)
    request.required_provider, request.priority = 'anthropic', 'high'
    with mock.patch.object(worker_launch, 'place_worker', return_value=(0, dict(name='here', local=True), 'fixture')), \
            mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': folder} if folder else {}):
        if not folder:
            os.environ.pop('CLAUDE_CONFIG_DIR', None)
        rc, result = worker_launch.launch(request, run=base)
    command = state['runs'][0] if state['runs'] else []
    after = command[command.index('--outlive-parent') + 1:] if command else []
    asked = [c[-1] for c in state['probes'] if 'auth status' in c[-1]]
    unset = ['-u', 'CLAUDE_CONFIG_DIR'] if folder else []
    check(rc == 0 and after[:len(unset) + 2] == ['env', *unset, 'AGENT_DELEGATED_WORKER=1'],
          f'the worker starts on the default login, caller on {folder}: rc={rc} {after[:4]}')
    check('AGENT_TASK_PRIORITY=high' in after, "the worker's heavy steps do not know its priority")
    check(asked and asked[0].startswith('env -u CLAUDE_CONFIG_DIR ') == bool(folder),
          f'the login read is the one the worker starts on, caller on {folder}: {asked}')

# A destination with a broken role page is refused before any native worker starts, with its reason.
state,base=fake_hc(True)
def missing_worker_page(cmd,**kw):
    if cmd[:2]==['hc','exec'] and '-c' in cmd and 'wrapper.stat()' in cmd[cmd.index('-c')+1]:
        return subprocess.CompletedProcess(cmd,0,'worker-page-unavailable: fixture page missing','')
    return base(cmd,**kw)
with mock.patch.object(worker_launch,'place_worker',return_value=(0,dict(name='here',local=True),'fixture')):
    rc,result=worker_launch.launch(args(None),run=missing_worker_page)
check(rc!=0 and not state['runs'] and result.get('fallback_from') and
      all('fixture page missing' in row['reason'] for row in result['fallback_from']),
      'broken destination page started an instructionless worker or lost its refusal reason')

# An explicitly registered checkout may live outside the conventional development folders.
with tempfile.TemporaryDirectory() as directory:
    folder=Path(directory)/'unusual-folder'
    folder.mkdir()
    subprocess.run(['git','init','-q',str(folder)],check=True)
    subprocess.run(['git','-C',str(folder),'remote','add','origin',origin],check=True)
    config=Path(directory)/'gitconfig'
    subprocess.run(['git','config','--file',str(config),'maintenance.repo',str(folder)],check=True)
    with mock.patch.dict(os.environ,GIT_CONFIG_GLOBAL=str(config)):
        check(worker_launch.registered_checkout(origin,None,None)==str(folder.resolve()),
              'registered checkout with a nonmatching folder name was missed')
check(not worker_launch.same_origin(origin,'git@foreign.example:o/r.git'),'foreign non-GitHub origin matched')
# Direct preflight refusal releases this new transaction alone, including another reservation with the same name.
request=args(None)
request.brief='Codex only. Fix the unit check.'
registry.write_text(json.dumps({'machines':[fleet[0],machine]}))
epoch=worker_launch.time.time()
prior=dict(name='compute',expires=epoch+600,task=dict(worker_name=request.name,launch_id='other-launch'))
alloc._write_rows(alloc.reservations_path(),[prior])
state,base_run=fake_hc(True)
def refused(cmd,**kw):
    if cmd[0]=='ssh' and 'remote get-url origin' in cmd[-1]:
        return subprocess.CompletedProcess(cmd,128,'','absent')
    return base_run(cmd,**kw)
with mock.patch.object(worker_launch,'place_worker',real_place_worker),mock.patch.object(
        alloc,'live_loads',side_effect=lambda data:({'mac':None,'compute':dict(cool_loads['server'])},[])):
    rc,_=worker_launch.launch(request,run=refused,sleep=lambda s:None)
check(rc!=0 and not state['runs'] and alloc._rows(epoch)==[prior],'failed preflight leaked or removed another reservation')

def test_native_step_placement():
    # Only the required native stage is pinned; one future simulator step does not pin source work.
    source = 'Fix the reverse scroll on the web page.\nWrite the unit test.\nLast, check it once in the iPhone simulator.'
    check(worker_launch.platform_need(argparse.Namespace(brief=source, needs=None)) == 'any',
          'a future native step pinned all source work')
    check(worker_launch.platform_need(argparse.Namespace(brief=source, needs='macos', reason=None)) == 'any',
          'an explicit Mac flag pinned the source phase because of a later native check')
    for brief in ('Run XCUITest on the iPhone simulator.', 'Build the iPhone app with Xcode.',
                  'Run Swift tests for ios/App.xcodeproj.', 'Run the StoreKit simulator tests.'):
        check(worker_launch.platform_need(argparse.Namespace(brief=brief, needs=None)) == 'macos',
              'a wholly native job escaped its native requirement: ' + brief)
    for brief in (
            'Mac evidence runner. Run local-stack captures and timing here, one stack at a time.\nUse the ios-simulator capture recipe (Xcode setup pending); no product edits.',
            '# simulator-check\nUser: "fix the layout".\nYou run only iPhone and iPad simulators and the local stack. Do not change product code.\nCreate your own simulator and record every screen.',
            'Standing: never merge; take a heavy lease for each simulator/stack run.\nTask: Mac-only evidence server workers could not produce.\n1. iPhone simulator screens and before/after capture.\n2. Old iPhone build walk against the new backend.'):
        check(worker_launch.platform_need(argparse.Namespace(brief=brief, needs='macos', reason=None)) == 'macos',
              'an evidence-only recorded job escaped native placement: ' + brief)
    for marker in ('Swift', 'ios/App/Chat.swift', 'App.xcodeproj', 'StoreKit', 'pods', 'signing', 'a plugged-in iPhone'):
        brief = 'Fix the crash in the app.\nInspect the report.\nEdit ' + marker
        for needs in (None, 'macos'):
            check(worker_launch.platform_need(argparse.Namespace(brief=brief, needs=needs, reason=None)) == 'macos',
                  'a source marker escaped Mac placement: ' + marker)
    for on, told in (('server', True), ('here', False)):
        state, run = fake_hc(True)
        request = args(on)
        request.brief = source
        with mock.patch.object(worker_launch, 'place_worker', side_effect=transport_placement):
            rc, result = worker_launch.launch(request, run=run, sleep=lambda _: None)
        sent = state['runs'][0][-1] if state['runs'] else ''
        check(rc == 0 and ('--stage native' in sent) == told,
              'a remote mixed-stage worker did not get an actionable native handoff: ' + str(result))


test_native_step_placement()


# A Mac label is an eligibility requirement only when the task names its native work or home-only login.
for brief, reason, wanted in (
        ('Build the iPhone app and upload to TestFlight.', None, 'macos'),
        ('Create your own iPhone Duo simulator.', None, 'macos'),
        ('Local gates: project generation and one Release build.', None, 'macos'),
        ('Run the web walk. The iPhone checks run beside you; do not touch their simulator.', 'server throttled', 'any'),
        ('Record browser films and screenshots.', 'browser needs this Mac: server throttled', 'any'),
        ('Review code and run touched unit tests.', None, 'any'),
        ('Read signed-in service data.', 'login only on this Mac', 'macos'),
        ('Run /sk:agent-config-update.', None, 'any')):
    request = args(None)
    request.needs, request.brief, request.reason = 'macos', brief, reason
    check(worker_launch.platform_need(request) == wanted, f'Mac eligibility misread: {brief} {reason}')

# Explicit execution size overrides the text fallback and survives the recovery receipt constraints.
request = args(None)
request.brief = 'Later the reviewer runs a browser walk on another machine.'
request.job = 'small'
request.queue_constraints = {'size': 'big'}
with mock.patch.object(alloc, 'live_loads', return_value=(loads, [])), \
        mock.patch.object(alloc, 'apply_reservations'), mock.patch.object(alloc, '_held', return_value=[]), \
        mock.patch.object(alloc, 'reserve'), mock.patch.object(alloc, 'place', return_value={
            'placements': [{'name': 'mac', 'local': True, 'tier': 0, 'score': 1}], 'refused': {}, 'busy': {}}) as placed:
    worker_launch.place_worker_once(request, 'personal')
    check(placed.call_args.args[2]['size'] == 'small', 'declared --job lost to inferred or queue size')
    check(request.placement_evidence['task']['size'] == 'small' and 'load_before' in request.placement_evidence,
          'per-start evidence omitted declared size or the historical load snapshot')

# The resource gate is independent of the launch size; a small label cannot bypass an occupied stack lease.
import importlib.util
_spec = importlib.util.spec_from_file_location('capacity_contract', Path(__file__).with_name('local-capacity.test.py'))
_capacity = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_capacity)
import unittest
class SmallJobStackLease(_capacity.StackTests):
    def runTest(self):
        now = worker_launch.time.time()
        self.host['activity'] = {'/w/a': now, '/w/b': now}
        self.running('/w/a', '/w/b')
        self.full('/w/a', '/w/b')
        with self.assertRaisesRegex(_capacity.gate.Busy, 'local dev stacks in use'):
            _capacity.gate.stack_acquire(self.root, 'declared-small-job', '/w/new')
        self.assertNotIn('/w/new', _capacity.gate.read_stack_leases(self.root))

_result = unittest.TestResult()
# The borrowed class runs without its module's setup: the host's own free memory and paging never decide it.
with mock.patch.object(_capacity.gate.host_platform, 'memory_capacity', return_value={}), \
        mock.patch.object(_capacity.gate.host_platform, 'swap_pages', return_value=None), \
        mock.patch.object(_capacity.gate, 'machine_stack_leases', return_value={}), \
        mock.patch.object(_capacity.gate, 'PARK', Path('/nonexistent/offline/session_park.py')):
    SmallJobStackLease().run(_result)
check(_result.wasSuccessful(), 'a stated small job bypassed the existing saturated stack cap: ' + str(_result.errors + _result.failures))

# A registered-project launch that finds no slot still supplies its verified source checkout.
state, run = fake_hc(True)
request = args(None)
request.repo = 'me/side'
with mock.patch.object(worker_launch, 'registered_origin', return_value=origin), \
        mock.patch.object(worker_launch, 'registered_checkout', return_value='/tmp/source-checkout') as source_lookup, \
        mock.patch.object(worker_launch, 'place_worker', return_value=(alloc.BUSY, None, 'all full')):
    rc, result = worker_launch.launch(request, run=run, sleep=lambda _: None)
check(rc == alloc.BUSY and result.get('queue_context', {}).get('cwd') == '/tmp/source-checkout',
      'a registered-project BUSY result lost its verified source root')
check(source_lookup.call_count == 1, 'registered BUSY source resolution was skipped or repeated')

# BUSY is accepted durably, not started, and repeating the same CLI request does not duplicate the job.
import work_queue
with tempfile.TemporaryDirectory() as backlog:
    context = dict(cwd=backlog, boundary='personal', project_origin=origin)
    with mock.patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(Path(backlog) / 'machines.json')), \
            mock.patch.object(work_queue, 'claim_for_hand_launch', return_value=(None, None)), \
            mock.patch.object(work_queue, 'agent_terminals', return_value=[]), \
            mock.patch.object(worker_launch, 'launch', side_effect=lambda args: (alloc.BUSY, {'error': 'all full', 'queue_context': dict(context)})):
        for _ in range(2):
            rc = worker_launch.main(['--name', 'busy-cli', '--cwd', backlog, '--job', 'small',
                                     '--role', 'implementer', 'Fix a script; later a browser walk runs elsewhere.'])
            check(rc == 0, 'a full-fleet job failed instead of being durably accepted')
        queued = alloc.read_parked()
        check(len(queued) == 1 and queued[0]['size'] == 'small', 'the busy CLI duplicated or lost --job')
        check(work_queue.asked_by_name(queued[0]), 'the queued named launch lost its mark')
        # 24 Dec 2026: the caller read "queued" as started. The JSON stays the last stdout line, both say NOT STARTED.
        with mock.patch.dict(os.environ, HC_TERMINAL_ID='t5'), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            worker_launch.main(['--name', 'busy-cli', '--cwd', backlog, '--priority', 'high', 'Fix a script.'])
        told = json.loads(out.getvalue().strip().splitlines()[-1])
        line = err.getvalue().strip().splitlines()[-1]
        for words in ('NOT STARTED', 'all full', 'by itself', 'paused', '10 min'):
            check(words in told.get('next', '') and words in line, f'the queued launch does not say {words!r}: {told} / {line}')
        check(told.get('started') is False and alloc.read_parked()[0].get('asked_by') == 't5',
              f'the queued launch lost its caller: {told}')
        with mock.patch.dict(os.environ, HC_TERMINAL_ID='t10', AGENT_SEATS=seat_fleet), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            worker_launch.main(['--name', 'busy-cli', '--cwd', backlog, '--priority', 'high', 'Fix a script.'])
        held = alloc.read_parked()[0]
        check((held.get('asked_by'), held.get('asked_area')) == ('t10', 'pr-checks'), f'the row lost the area of its caller: {held}')
        # A hand launch that claimed a waiting row and found no room marks that row too.
        work_queue.write([dict(label='claimed-row', state='queued')])
        worker_launch.queue_when_full(args(), {'error': 'all full'}, 'x', 'claimed-row')
        check(work_queue.asked_by_name(alloc.read_parked()[0]), 'a claimed row was not marked as asked by name')
        for pinned, want in (({}, (None, None)), ({'agent': 'claude', 'agent_why': 'his words'}, ('claude', 'his words'))):
            work_queue.write([])
            worker_launch.queue_when_full(argparse.Namespace(name='pinned', label=None, priority='high', job='small', brief='x'),
                                          {'error': 'all full', 'queue_context': dict(context), 'pin': pinned}, 'Provider: claude\nx')
            row = alloc.read_parked()[0]
            check((row.get('agent'), row.get('agent_why')) == want, f'a queued row stores the provider of its lead: {row}')
        # A plan too large to travel: the busy launch is queued for this computer, not dropped.
        work_queue.write([])
        (Path(backlog) / 'machines.json').write_text(json.dumps({'machines': [{'name': 'home-box', 'local': True}]}))
        plan = Path(home) / 'notes' / 'big-plan.md'
        worker_launch.queue_when_full(argparse.Namespace(name='pinned', label=None, priority='high', job='small', brief='x'),
                                      {'error': 'all full', 'queue_context': dict(context)},
                                      f'Fix it. See the plan in {plan}.', None)
        row = (alloc.read_parked() or [{}])[0]
        check(row.get('machine') == 'home-box' and row.get('brief') == f'Fix it. See the plan in {plan}.',
              f'a launch whose plan cannot travel was not queued here: {row}')


# A start by name leaves a note of where it stood and never waits for its turn. A restart, a takeover
# and machine setup are no new work.
state, run = fake_hc(True)
mine = dict(terms=[], claim=None)
for by_name, setup, succeeds, noted in ((None, False, '', False), (mine, True, '', False), (mine, False, 'box/t1', False), (mine, False, '', True)):
    request = args(None)
    request.by_name, request.setup, request.past_queue, request.label, request.priority = by_name, setup, 'money-fault', None, None
    with mock.patch.object(work_queue, 'start_by_name', return_value=({'past_queue': 'money-fault'}, 'money-fault', 'more value waits')) as note, \
            mock.patch.dict(os.environ, WORKER_SUCCEEDS=succeeds), \
            mock.patch.object(worker_launch, 'place_worker', side_effect=lambda a, b: (alloc.BUSY, None, 'full at ' + str(a.priority))) as place:
        rc, result = worker_launch.launch(request, run=run, sleep=lambda _: None)
    check(note.called == noted and place.called and rc == alloc.BUSY, f'a start by name went wrong: {by_name} {setup} {succeeds}')
    check(result['error'] == 'full at ' + ('live' if noted else 'None'), f'a money fault did not get the first level: {result}')
    check(bool(result.get('queue_context')), f'a start that found no place is not queued: {result}')
with tempfile.TemporaryDirectory() as backlog, mock.patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(Path(backlog) / 'machines.json')), \
        mock.patch.object(work_queue, 'claim_for_hand_launch', return_value=(None, None)), \
        mock.patch.object(work_queue, 'agent_terminals', return_value=None), contextlib.redirect_stdout(io.StringIO()), \
        mock.patch.object(worker_launch, 'launch', return_value=(0, {'address': 't9'})) as launched:
    worker_launch.main(['--name', 'x', '--cwd', backlog, '--past-queue', 'he waits for it', 'Fix a script.'])
    check((launched.call_args[0][0].by_name, launched.call_args[0][0].past_queue) == (dict(terms=None, claim=None), 'he waits for it'), 'main lost the reason')


def test_destination_worker_page_fallback_is_classified_only_from_task():
    import agent_runtime
    import agent_setup
    task = 'Fix one script and run its unit tests.'
    with tempfile.TemporaryDirectory() as directory:
        root=Path(directory);(root/'contracts').mkdir()
        (root/'contracts/agent_roles.json').write_text(json.dumps({'roles':[{'role':'worker','skill':'work-worker'}]}))
        page=root/'skills/sk/skills/work-worker/SKILL.md';page.parent.mkdir(parents=True)
        page.write_text('# Worker\nPayment access simulator build tests.\n\n## File operations\n\nKeep the fixture files safe.')
        wrapped=agent_setup.worker_page_brief(task,root)
        with mock.patch.object(worker_launch,'brief_files',return_value=[]) as files:
            check(worker_launch.native_parts(wrapped)==[task],'role text entered platform inference')
            check(files.call_args.args[0]==task,'role file links entered inference file reads')
        state,run=fake_hc(True);request=args('here');request.brief=wrapped
        with mock.patch.object(worker_launch,'place_worker',side_effect=transport_placement), \
             mock.patch.object(worker_launch,'order',return_value=['openai']):
            rc,result=worker_launch.launch(request,run=run,sleep=lambda _:None)
        check(rc==0 and state['runs'][0][-1]==task,'sender retained a recovered role envelope in task inference or dispatch')
        env={'AGENT_DELEGATED_WORKER':'1','AGENT_WORKER_LAUNCH_ID':'launch','AGENT_WORKER_BRIEF_SHA256':'task-digest'}
        with mock.patch.object(agent_runtime,'ROOT',root),mock.patch.object(agent_runtime,'project_hooks',return_value=True), \
             contextlib.redirect_stderr(io.StringIO()) as notice:
            delivered=agent_runtime.worker_page_delivery([task],root,env)
        check(delivered[-1].count('Payment access simulator build tests.')==1,'destination project-hook start did not add exactly one canonical page')
        check(notice.getvalue().count('worker page delivered in task brief')==1,'destination did not announce brief delivery once')
        with mock.patch.object(agent_runtime,'project_hooks',return_value=False):
            check(agent_runtime.worker_page_delivery([task],root,dict(env))==[task],'no-project-hook start changed its task brief')
        for provider,words in (('anthropic',[task]),('openai',['exec','helper'])):
            child=agent_runtime.worker_environment(words,env,provider)
            check(child.get('AGENT_WORKER_PAGE_DELIVERY')!='brief','helper or Claude inherited brief delivery')


test_destination_worker_page_fallback_is_classified_only_from_task()

# Remote config drafting keeps the normal fleet policy; landing remains native.
check(worker_launch.platform_need(argparse.Namespace(brief='Draft and test /sk:agent-config-update.', needs=None)) == 'any',
      'config drafting was pinned to the home machine')
check(worker_launch.platform_need(argparse.Namespace(brief='Land the reviewed branch with /sk:agent-config-sync.', needs=None)) == 'macos',
      'config landing escaped the home machine')
state, run = fake_hc(True)
request = args('server')
request.brief = 'Draft and test /sk:agent-config-update.'
with mock.patch.object(worker_launch, 'place_worker', side_effect=transport_placement):
    rc, result = worker_launch.launch(request, run=run, sleep=lambda _: None)
sent = state['runs'][0][-1] if state['runs'] else ''
check(rc == 0 and 'config_land_queue.py adopt' in sent and 'no_push' in sent,
      'remote config draft lacks its home adoption handoff')

for config_brief in ('Fix home-machine config.', 'Repair ~/.agents and run its affected tests.'):
    state, run = fake_hc(True)
    request = args('server')
    request.brief = config_brief
    with mock.patch.object(worker_launch, 'place_worker', side_effect=transport_placement), mock.patch.object(worker_launch,'config_draft',return_value=True):
        rc, result = worker_launch.launch(request, run=run, sleep=lambda _: None)
    sent = state['runs'][0][-1] if state['runs'] else ''
    check(rc == 0 and 'config_land_queue.py adopt' in sent and 'no_push' in sent,
          'a plain config brief lacks the home adoption handoff: ' + config_brief)

# A product task may name a shared config tool without becoming a config draft.
state, run = fake_hc(True)
request=args('server');request.brief='Fix the product form. Run python3 ~/.agents/bin/port-slot.sh before its tests.'
with mock.patch.object(worker_launch,'place_worker',side_effect=transport_placement):
    rc,result=worker_launch.launch(request,run=run,sleep=lambda _:None)
sent=state['runs'][0][-1] if state['runs'] else ''
check(rc==0 and worker_launch.CONFIG_STEP not in sent,'a product tool path became a config draft')
check(worker_launch.platform_need(request)=='any','a product config-tool path became Mac-only')

with mock.patch.object(worker_launch.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'https://github.com/example/config.git\n','')):
    check(worker_launch.config_draft(args('server')),'verified config checkout did not receive handoff')
with mock.patch.object(worker_launch.subprocess,'run',side_effect=[subprocess.CompletedProcess([],0,'https://github.com/example/product.git\n',''),subprocess.CompletedProcess([],0,'https://github.com/example/config.git\n','')]):
    check(not worker_launch.config_draft(args('server')),'product checkout became config')

import quota_resume as quota_identity
selected=dict(provider='anthropic',account='you@acme.example',organization='org-b',used=10,assumed=False)
with mock.patch.object(worker_launch,'registry_machine',return_value=None), \
        mock.patch.object(worker_launch.boundaries,'unwired',return_value=[]), \
        mock.patch.object(worker_launch.boundaries,'profiles',return_value={'side':{'emails':['you@acme.example']}}), \
        mock.patch.object(worker_launch,'profile_env',return_value=[]), \
        mock.patch.object(quota_identity,'profile_login_matches',return_value=True), \
        mock.patch.object(worker_launch,'on_machine',return_value=subprocess.CompletedProcess([],0,json.dumps(dict(loggedIn=True,email='you@acme.example',orgId='org-b')),'')) as status:
    check(worker_launch.login_problem('anthropic','work','box',{},None,'side',selected_plan=selected)=='',
          'the native login check accepts the selected plan organization')
    status.return_value=subprocess.CompletedProcess([],0,json.dumps(dict(loggedIn=True,email='you@acme.example',orgId='org-a')),'')
    check('selected quota plan changed' in worker_launch.login_problem('anthropic','work','box',{},None,'side',selected_plan=selected),
          'same-address organization drift after placement never starts on the other plan')
    import subscription_balance as quota_balance
    with mock.patch.object(quota_balance,'used_percent',return_value=88), mock.patch.object(quota_balance,'preferred',return_value={}):
        check('10% used' in worker_launch.balance_why('anthropic',selected), 'launch usage names the selected plan rather than the caller local plan')
        check('% used' not in worker_launch.balance_why('anthropic',dict(selected,used=None)),
              'an admitted identity with an unknown week never borrows another plan usage')

def test_a_provider_fallback_places_again_and_releases_only_its_old_reservation():
    for explicit,drift in ((False,False),(True,False),(False,True)):
        registry.write_text(json.dumps({'machines':[placement_machine('mac','macos',True),placement_machine('server','linux')]}))
        state,base=fake_hc(True)
        def runner(cmd,**kw):
            if cmd[0] in ('hc','bash') and 'claude auth status' in cmd[-1]:
                org='org-b' if cmd[0]=='hc' or drift else 'org-a'
                return subprocess.CompletedProcess(cmd,0,json.dumps(dict(loggedIn=True,email='me@home.test',orgId=org)),'')
            return base(cmd,**kw)
        with tempfile.TemporaryDirectory() as raw:
            path=Path(raw)/'slots.json'
            peer=dict(name='peer',expires=time.time()+600,task=dict(launch_id='unrelated-launch'))
            path.write_text(json.dumps([peer]))
            seen=[]
            def place(request,boundary):
                providers=worker_launch.provider_choice(request)
                provider=providers[0]
                old=json.loads(path.read_text())
                if seen:
                    check(old==[peer], 'fallback must release the old provider reservation before fresh placement, retaining peers')
                fixed=getattr(request,'fallback_on',None)
                name='mac' if provider=='openai' or fixed or drift else 'server'
                organization='org-a' if name=='mac' else 'org-b'
                plan=dict(provider=provider,account='me@home.test',organization=organization,used=88 if name=='mac' else 10,
                          loss_score=0.5 if name=='mac' else 300,assumed=False)
                pick=dict(name=name,local=name=='mac',balance_plan={} if drift and provider=='anthropic' else plan,
                          account_login=dict(account='me@home.test',organization=organization),
                          login=dict(agent=worker_launch.AGENT_KIND[provider],boundary=boundary))
                request.owns_reservation=True
                request.placed_provider=provider
                path.write_text(json.dumps(old+[dict(name=name,expires=time.time()+600,task=dict(launch_id=request.launch_id,agent=pick['login']['agent']))]))
                seen.append((provider,name))
                return 0,pick,'fresh fixture placement'
            with mock.patch.object(worker_launch,'place_worker',side_effect=place), \
                    mock.patch.object(worker_launch,'order',return_value=['openai','anthropic']), \
                    mock.patch.object(worker_launch,'provider_available',side_effect=lambda provider,*a,**kw:provider=='anthropic'), \
                    mock.patch.object(alloc,'reservations_path',return_value=path):
                code,result=worker_launch.launch(args('here' if explicit else None),run=runner,sleep=lambda _:None)
            wanted='mac' if explicit or drift else 'server'
            if drift:
                check(code!=0 and not state['runs'] and seen==[('openai','mac'),('anthropic','mac')],
                      'a login change after the floor probe cannot spend a worker reserve even with no ranked weekly plan')
                check(json.loads(path.read_text())==[peer], 'the refused fallback releases its own fresh reservation and preserves peers')
                continue
            check(code==0 and result.get('on')==('here' if explicit else 'server') and seen==[('openai','mac'),('anthropic',wanted)],
                  f'fallback re-enters placement for its provider and preserves an explicit machine: {seen} {result}')
            check(result.get('balance_plan',{}).get('organization')==('org-a' if explicit else 'org-b'),
                  'the fallback launch carries the plan selected by its own fresh placement')


test_a_provider_fallback_places_again_and_releases_only_its_old_reservation()

if FAILS:
    print('worker_launch.test: FAIL\n  ' + '\n  '.join(FAILS))
    sys.exit(1)
print('worker_launch.test: PASS')
