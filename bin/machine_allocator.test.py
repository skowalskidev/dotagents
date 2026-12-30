#!/usr/bin/env python3
"""machine_allocator.py: hard filters, busy machines, proportional spread, big-task fallback, learning."""
import ast
import argparse
import hashlib
import types
import importlib.util
import copy
import json
import os
import re
from pathlib import Path
import subprocess
import select
import time
import sys
import uuid
import tempfile
import unittest
from unittest import mock
import contextlib
import io
import atexit
import shutil
_own = tempfile.mkdtemp(prefix='test-state-')  # never this machine's own records
os.environ.update(AGENT_DOOR_STATE=_own + '/agent_door_state', AGENT_CPU_SAMPLES=_own + '/cpu.json')
atexit.register(shutil.rmtree, _own, True)

SOURCE = Path(__file__).with_name('machine_allocator.py')
spec = importlib.util.spec_from_file_location('machine_allocator', SOURCE)
alloc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(alloc)

_HERDR = Path(tempfile.mkdtemp()) / 'herdr.json'
_HERDR.write_text('null')  # Herdr unreadable in tests: never shell out to the real `hc machine ls`
os.environ['AGENT_ALLOCATOR_HERDR_FIXTURE'] = str(_HERDR)
os.environ["AGENT_HEAVY_HOLD_FILE"] = os.path.join(tempfile.mkdtemp(), "heavy-hold.json")  # never this machine's hold
os.environ['AGENT_ORCHESTRATOR_LOG'] = str(_HERDR.with_name('orchestrator-log.jsonl'))  # never the real state log
os.environ['AGENT_ADMISSION_PACING'] = 'off'  # AdmissionPacing turns it on against a temp registry
os.environ['AGENT_IDENTITY_FILE'] = '/nonexistent/identity.local.json'  # no fixture reads this machine's profiles

MAC_CAPS = {'macos': True, 'ios-simulator': True, 'android-emulator': True}
LINUX_CAPS = {'macos': False, 'ios-simulator': False, 'android-emulator': False, 'apt': True}


def machine(name, os_name, caps, cores, ram, boundary, subs, runs=None, local=False):
    full = {cap: False for cap in alloc.host_platform.REASONS}
    full.update(caps)
    return {'name': name, 'local': local, 'ssh': None if local else name, 'herdr': None if local else name,
            'boundary': boundary, 'runs': runs, 'subscriptions': subs, 'state': 'ready',
            'audit': {'os': os_name, 'machine': 'x', 'capabilities': full,
                      'hardware': {'cores': cores, 'ram_gib': ram, 'disk_free_gib': 100, 'gpu': None}}}


WORK_CLAUDE = {'agent': 'claude', 'boundary': 'work'}
PERSONAL_CLAUDE = {'agent': 'claude', 'boundary': 'personal'}
MAC = machine('mac', 'macos', MAC_CAPS, 8, 24, 'personal', [WORK_CLAUDE, PERSONAL_CLAUDE], local=True)
LINUX = machine('box', 'linux', LINUX_CAPS, 4, 16, 'work', [WORK_CLAUDE])
IDLE_MAC = {'load_per_core': 0.2, 'mem_available_gib': None, 'steal_percent': None, 'agents': 1}
BUSY_MAC = {'load_per_core': 3.3, 'mem_available_gib': None, 'steal_percent': None, 'agents': 20}
IDLE_LINUX = {'load_per_core': 0.1, 'mem_available_gib': 13, 'steal_percent': 0.2, 'agents': 0}


def task(boundary='work', kind='general', size='small', agent='claude'):
    return {'boundary': boundary, 'kind': kind, 'size': size, 'agent': agent}


def sleep_path(directory):
    """Inspect the oldest captured fixture reference; the old slot seeds migration tests only."""
    paths=sorted(directory.glob('sleep-submit-*.json'),key=lambda p:(json.loads(p.read_text())['submitted'],p.name))
    return paths[0] if paths else directory/'sleep-submit.json'


HC_HERE = alloc.HC_LOCAL                              # verbs that reach no other machine
DOORS = {'run_hc', 'ssh_argv', 'run_process'}
STARTS = {'run', 'Popen', 'popen', 'call', 'check_output', 'check_call', 'system', 'execvp', 'split'}
LOGINS = ('ssh', 'scp', 'sftp', 'rsync')
BEFORE = {'env', 'timeout', 'nice', 'nohup', 'sudo', 'caffeinate', 'taskpolicy', 'exec'}   # programs that start the one after them
TYPED = re.compile(r'(?:^|[;&|(]\s*|\b(?:%s)\s(?:\S+\s)*?)(?:\S*/)?(?:(?:ssh|scp|sftp)\s+(?!-V)\S|hc\s+(?:exec|run|send|file|get|read|put|kill|keys|label|wait)\s)' % '|'.join(BEFORE), re.M)


def side_doors(path, seen={}):
    """[(line, words)] where a file starts ssh, or an `hc` command that can reach another machine, beside alloc.ssh_argv and alloc.run_hc."""
    def name(f):
        return f.attr if isinstance(f, ast.Attribute) else getattr(f, 'id', '')
    def parsed(file):
        if file not in seen:
            tree = ast.parse(file.read_text())
            seen[file] = tree, DOORS | {f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
                                        and any(name(x) in DOORS for x in ast.walk(f) if isinstance(x, (ast.Attribute, ast.Name)))}
        return seen[file]
    tree, through = parsed(path)
    held = {t.id: n.value.value for n in ast.walk(tree) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
            and isinstance(n.value.value, str) for t in n.targets if isinstance(t, ast.Name)}
    def word(n):
        said = 'hc' if isinstance(n, ast.Call) and name(n.func) == 'hc_bin' else held.get(n.id) if isinstance(n, ast.Name) else n.value if isinstance(n, ast.Constant) else None
        return said.rpartition('/')[2] if isinstance(said, str) and ' ' not in said else said
    up = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
    modules = {a.asname or a.name: path.with_name(a.name + '.py') for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    def passes(f):
        if isinstance(f, ast.BoolOp):                 # (run or run_hc)(...): the stand-in of a test, else the door
            return passes(f.values[-1])
        owner = modules.get(getattr(getattr(f, 'value', None), 'id', None))
        return name(f) in (parsed(owner)[1] if owner and owner.is_file() else through)
    def within(n):
        while n in up and not isinstance(n, ast.FunctionDef):
            n = up[n]
        return n
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and name(n.func) in STARTS and not passes(n.func):   # a command typed as one text
            texts = [x for a in [*n.args, *([n.func.value] if name(n.func) == 'split' and isinstance(n.func, ast.Attribute) else [])]
                     for x in ast.walk(a) if isinstance(x, ast.Constant) and isinstance(x.value, str) and TYPED.search(x.value)]
            out += [(x.lineno, [x.value[:60]]) for x in texts]
        if not (isinstance(n, (ast.List, ast.Tuple)) and n.elts):
            continue
        words = [word(e) for e in n.elts]
        at = next((i for i, w in enumerate(words) if w in ('hc', *LOGINS)), None) if words[0] in BEFORE else 0
        if at is None or words[at] not in ('hc', *LOGINS):
            continue
        tool, words = words[at], words[at:]
        if tool == 'hc' and len(words) > 1 and words[1] in HC_HERE:
            continue
        if tool == 'rsync' and getattr(within(n), 'name', '') in through:   # its way out is the ssh command it is given
            continue
        inner = n
        while not isinstance(up[inner], (ast.Call, ast.stmt)):
            inner = up[inner]
        by = up[inner]
        if isinstance(by, ast.Call) and (name(by.func) == 'CompletedProcess' or tool == 'hc' and passes(by.func)):
            continue
        if isinstance(by, ast.Assign):
            f, names = within(by), {x.id for x in by.targets if isinstance(x, ast.Name)}
            uses = [c for c in ast.walk(f) if isinstance(c, ast.Call) and c.args and (passes(c.func) or name(c.func) in STARTS)
                    and any(isinstance(x, ast.Name) and x.id in names for x in ast.walk(c.args[0]))]
            if getattr(f, 'name', '') == 'ssh_argv' or tool == 'hc' and uses and all(passes(c.func) for c in uses):
                continue
        elif isinstance(by, (ast.If, ast.For)):       # a pattern a text is compared with
            continue
        out.append((n.lineno, words[:4]))
    return out


class SleepQuiet(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp.name = str(Path(self.tmp.name).resolve())
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name)
        identity=path/'sleep-identity.json'
        identity.write_text(json.dumps({'sleepPlacement':{'source':'worker-a','destination':'worker-b'}}))
        env = mock.patch.dict(os.environ, {
            'AGENT_IDENTITY_FILE': str(identity),
            'AGENT_MACHINE_REGISTRY': str(path / 'machines.json'),
            'AGENT_HEAVY_HOLD_FILE': str(path / 'heavy-hold.json'),
            'AGENT_ORCHESTRATOR_LOG': str(path / 'orchestrator-log.jsonl'),
            'AGENT_SENDS_STORE': str(path / 'agent-sends.jsonl'),
            'TRANSCRIPT_INDEX_HOME': str(path / 'transcript-index')})
        env.start()
        self.addCleanup(env.stop)
        self.laptop = dict(LINUX, name='laptop', role='worker', herdr='bedroom')
        self.server = dict(LINUX, name='server', role='worker', herdr='always-on')
        self.fleet = {'machines': [self.laptop, self.server]}
        alloc.write_registry(self.fleet)
        self.loads = {m['name']: dict(IDLE_LINUX) for m in self.fleet['machines']}
        self.aliases = {'source': 'bedroom', 'destination': 'always-on'}
        # Pure fallback coverage in old tests; no subscription model or live remote reads.
        judge = mock.patch('haiku_judge.judge',return_value=dict(ok=None,source='stub',reason='fixture'))
        judge.start()
        self.addCleanup(judge.stop)
        sends = mock.patch('agent_sends._remotes',return_value=[])
        sends.start()
        self.addCleanup(sends.stop)

    def test_a_fresh_audit_of_one_machine_leaves_the_others_in_the_registry(self):
        """26 Dec 2026: live_loads with one machine in hand wrote that one back as the whole registry; both servers were gone."""
        alloc.write_registry(dict(self.fleet, cpu_models={'m': 1}))
        before = alloc.read_registry()
        one = copy.deepcopy(before['machines'][0])

        def audit(machine):
            machine.update(audit=dict(machine.get('audit') or {}, os='fresh'), audited_at='now', role='not mine to write')
            return True
        with mock.patch.object(alloc, 'probe_load', return_value={'cores': 999, 'ram_gib': 1}), \
                mock.patch.object(alloc, 'worker_census', return_value=None), mock.patch.object(alloc, 'audit', audit):
            _, changed = alloc.live_loads({'machines': [one]})
        after = alloc.read_registry()
        self.assertEqual(changed, [one['name']])
        self.assertEqual([m['name'] for m in after['machines']], [m['name'] for m in before['machines']])
        self.assertGreater(len(after['machines']), 1)
        self.assertEqual((after['machines'][0]['audit']['os'], after['machines'][0]['audited_at']), ('fresh', 'now'))
        self.assertEqual(after['machines'][0].get('role'), before['machines'][0].get('role'))
        self.assertEqual((after['machines'][1:], after['cpu_models']), (before['machines'][1:], {'m': 1}))
        row = json.loads(Path(os.environ['AGENT_ORCHESTRATOR_LOG']).read_text().splitlines()[-1])
        self.assertEqual((row['t'], row['lost'], row['kept']), ('registry-saved', 0, len(before['machines'])))

    def test_nothing_reaches_a_sleeping_machine_through_either_door(self):
        self.laptop['ssh'], self.server['ssh'] = 'user@laptop.invalid', 'user@server.invalid'
        alloc.write_registry(self.fleet)
        order = dict(machine='laptop', quiet=True, until=None, ordered_at=time.time() - 3 * 3600, event_id='e1')
        alloc._write_rows(alloc.quiet_order_path(), order)
        ran = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, 'ran', '')
        fresh = mock.patch.object(alloc, '_AT_THE_DOOR', set())   # each program run notes its own tries
        fresh.start()
        self.addCleanup(fresh.stop)
        far = [['hc', 'exec', '--on', 'bedroom', '--', 'true'], ['hc', 'send', 'bedroom/t3', 'hello'], ['hc', 'get', 'laptop/t3', '--json'],
               ['hc', 'file', 'read', '--on=bedroom', '/x'], ['hc', 'exec', '--on', 'user@laptop.invalid', 'x'], ['hc', 'events', '--on', 'laptop'], ['hc', 'run', '--bg', '--on', 'bedroom', '--', 'x']]
        def ssh(target, passed=contextlib.nullcontext):
            try:
                with passed():
                    return alloc.ssh_argv(target)[-1]
            except alloc.RuledOut as error:
                return str(error)
        raw = {k: v for k, v in self.laptop.items() if k != '_quiet_order'}
        for target in ('laptop', 'bedroom', self.laptop['ssh'], 'Root@LAPTOP.invalid', 'laptop.invalid', raw):
            self.assertEqual(ssh(target), alloc.ASLEEP, target)
            self.assertEqual(ssh(target, alloc.for_his_order), alloc.ASLEEP, 'three hours after the order its own move is over too')
        for argv in far:
            for passed in (contextlib.nullcontext, alloc.for_his_order):
                with passed():
                    got = alloc.run_hc(argv, ran)
                self.assertEqual((got.returncode, got.stderr), (125, alloc.ASLEEP), argv)
        with self.assertRaises(subprocess.CalledProcessError):
            alloc.run_hc(far[0], ran, check=True)
        self.assertEqual([alloc.run_hc(x, ran).stdout for x in (['hc', 'ls', '--json'], ['hc', 'get', 't3'], ['hc', 'exec', '--on', 'always-on', '--', 'hc', 'get', 'bedroom/t3'])], ['ran'] * 3)
        rows = [json.loads(line) for line in Path(os.environ['AGENT_ORCHESTRATOR_LOG']).read_text().splitlines()]
        self.assertEqual([(r['machine'], r['passed']) for r in rows if r['t'] == 'asleep-door'], [('laptop', False)], 'one line per program, not one per try')
        with mock.patch.object(alloc, 'log_rows', side_effect=OSError), mock.patch.object(alloc, '_AT_THE_DOOR', set()):
            self.assertEqual(ssh('laptop'), alloc.ASLEEP, 'a note that fails opens nothing')
        alloc._write_rows(alloc.quiet_order_path(), dict(order, ordered_at=time.time() - 60))
        self.assertEqual((ssh('laptop'), ssh('laptop', alloc.for_his_order)), (alloc.ASLEEP, self.laptop['ssh']), 'the order itself and its move')
        with alloc.for_his_order():
            self.assertEqual(alloc.run_hc(far[0], ran).returncode, 0)
        self.assertEqual(alloc.run_hc(far[0], ran).returncode, 125, 'the pass ends with its bracket')
        alloc._write_rows(alloc.quiet_order_path(), dict(order, quiet=False))
        self.assertEqual((ssh('laptop'), alloc.run_hc(far[0], ran).stdout), (self.laptop['ssh'], 'ran'), 'he is awake')

    def test_awake_reaches_the_sleeping_machine_eight_hours_later(self):
        self.laptop['ssh'], self.server['ssh'] = 'user@laptop.invalid', 'user@server.invalid'
        alloc.write_registry(self.fleet)
        order = dict(machine='laptop', destination='server', quiet=True, until=None, ordered_at=time.time() - 8 * 3600, event_id='e1')
        alloc._write_rows(alloc.quiet_order_path(), order)
        asleep = alloc.machine_alias(alloc.read_registry(), 'laptop')
        self.assertTrue(alloc.closed(asleep))
        wake = dict(quiet=False, ordered_at=time.time(), event_id='wake')
        ran = mock.Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(wake), ''))
        with mock.patch('herdr.subprocess.run', ran):   # typed beside the sleeping machine: the words are read there
            got = alloc.read_sleep_source(types.SimpleNamespace(source_machine='laptop', session='s', transcript='/t', cwd='/c', zone='UTC', quiet_sources=()), alloc.read_registry())
        self.assertEqual(got, wake)
        took = lambda packet: subprocess.CompletedProcess([], 0, json.dumps({k: packet[k] for k in ('event_id', 'quiet')}), '')
        with mock.patch('decision_ledger._relay_sig', return_value='s'):
            for plan in (dict(order, quiet=False, event_id='wake', ordered_at=time.time()), order):   # the lift; an order that machine never got
                self.assertTrue(alloc.push_hold(asleep, dict(plan), run=lambda argv, **kw: took(json.loads(kw['input'])), quiet=True), plan)
            self.assertFalse(alloc.push_hold(asleep, dict(priority='normal'), run=lambda *a, **k: self.fail('a heavy hold went to the sleeping machine')))
        self.assertTrue(alloc.closed(asleep), 'the pass is over')

    def test_a_sleep_order_the_machine_refuses_is_retried_ever_more_rarely_and_a_lift_at_once(self):
        for quiet, tries in ((True, 4), (False, 60)):   # one pass a minute for an hour
            alloc._write_rows(alloc.quiet_order_path(), dict(machine='laptop', destination='server', quiet=quiet, until=None, ordered_at=1000,
                                                             event_id='e1', delivery_pending=True))
            with mock.patch.object(alloc, 'push_hold', return_value=False) as asked:
                for minute in range(60):
                    with mock.patch.object(alloc, 'now', return_value=2000 + 60 * minute):
                        self.assertTrue(alloc.retry_quiet_delivery(self.fleet)[0].startswith('sleep admission pending'))
            self.assertEqual(asked.call_count, tries, quiet)

    def test_a_move_still_open_after_two_hours_ends_without_a_question(self):
        import machine_allocator as native   # the module the move itself reads
        import subscription_switch as switch
        for pending in (False, True):
            alloc._write_rows(alloc.quiet_order_path(), dict(machine='laptop', destination='server', quiet=True, until=None, ordered_at=time.time() - 3 * 3600,
                                                             event_id='e1', delivery_pending=pending, handover_pending=True))
            row = dict(address='bedroom/t1', step='launched', sleep_order='e1')
            with mock.patch.object(native, 'this_role', return_value='orchestrator'), mock.patch.object(switch.quota_resume, 'state', return_value=Path(self.tmp.name)), \
                    mock.patch.object(switch, 'sleep_rows', return_value={('bedroom/t1', 1): row}), mock.patch.object(switch, 'cancel_released_orders', return_value=False), \
                    mock.patch.object(switch, 'pending_retirements', return_value=[row]), \
                    mock.patch('worker_launch.targets', side_effect=AssertionError('asked')), contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertTrue(switch.pending_sleep_handover())
                self.assertEqual(switch.cmd_sleep_handover(None), 0)
                self.assertFalse(switch.pending_sleep_handover(), 'no pass all night for what waits until he wakes')
            self.assertIn('bedroom/t1 stays there', said.getvalue())
            order = alloc.read_quiet(alloc.quiet_order_path())
            self.assertEqual((order['handover_pending'], order['delivery_pending']), (False, pending))

    def test_a_landing_leaves_a_sleeping_machine_out(self):
        import settings_split
        self.laptop['ssh'], self.server['ssh'] = 'user@laptop.invalid', 'user@server.invalid'
        alloc.write_registry(self.fleet)
        alloc._write_rows(alloc.quiet_order_path(), dict(machine='laptop', quiet=True, until=None, ordered_at=time.time() - 9000, event_id='e1'))
        went = []
        def ran(argv, **kw):
            went.append(argv[-2])
            return subprocess.CompletedProcess(argv, 0, 'a -> b\n', '')
        with mock.patch('connector_registry.export_catalogs', return_value={}):
            lines = dict(settings_split.remotes(ran))
        self.assertEqual((went, lines['laptop']), ([self.server['ssh']], alloc.ASLEEP))

    def test_no_program_opens_a_way_beside_the_door(self):
        here = Path(__file__).resolve().parent
        files = [f for folder in (here, here.parent / 'hooks') for f in sorted(folder.glob('*.py')) if '.test.' not in f.name]
        self.assertGreater(len(files), 100)
        self.assertEqual({f.name: found for f in files if (found := side_doors(f))}, {}, 'go through machine_allocator.ssh_argv or run_hc')
        users = [(f.name, f.read_text().count('for_his_order():')) for f in files if 'for_his_order' in f.read_text()]
        self.assertEqual(users, [('machine_allocator.py', 0), ('subscription_switch.py', 1)], 'only the move')
        self.assertEqual(Path(alloc.__file__).read_text().count('for_his_order(math.inf):'), 2, 'the delivery of an order, and the words he typed there')
        for n, text in enumerate(("import subprocess\nsubprocess.run(['ssh', 'x', 'true'])", "def f(run):\n    run(['hc', 'exec', '--on', 'x', 'true'])",
                                  "def f(run):\n    cmd = ['hc', 'send', 'x/t1']\n    cmd += ['hi']\n    run(cmd, timeout=3)",
                                  "import subprocess as s\ndef f(cmd=('scp', 'a', 'b')):\n    s.Popen(cmd)", "A = ['ssh', 'x']",
                                  "import subprocess\nsubprocess.run(['rsync', 'x:/a', 'b'])",
                                  "import os\nos.system('ssh x true')", "import subprocess\nsubprocess.run('cd /x && scp a b:', shell=True)",
                                  "def f(run):\n    run(['bash', '-c', 'hc exec --on x -- true'])", "def f(run):\n    run('hc exec --on x true'.split())",
                                  "def f(run):\n    run(['/usr/bin/ssh', 'x'])", "def f(run):\n    run(['env', 'A=1', 'ssh', 'x'])", "def f(run):\n    run(['timeout', '5', 'hc', 'get', 'x/t1'])",
                                  "HC = 'hc'\ndef f(run):\n    run([HC, 'get', 'x/t1'])", "def f(run):\n    run([hc_bin(), 'exec', '--on', 'x'])",
                                  "import os\nos.execvp('ssh', ['ssh', 'x'])", "import machine_allocator\ndef run(c):\n    return machine_allocator.run_hc(c)\nrun(['ssh', 'x'])")):
            made = Path(self.tmp.name) / f'side{n}.py'
            made.write_text(text + '\n')
            self.assertTrue(side_doors(made), text)
        shell = re.compile(r'^\s*(?!#|echo\b)(?:.*[;&|(]\s*)?(?:ssh|scp|sftp|hc (?:exec|run|send|file|read|get|kill|keys|label)) ')
        lines = [(f.name, n) for folder in (here, here.parent / 'hooks') for f in sorted(folder.glob('*.sh'))
                 for n, line in enumerate(f.read_text().splitlines(), 1) if shell.match(line) and '.test.' not in f.name]
        self.assertEqual({name for name, _ in lines}, {'remote-box-preflight.sh'}, 'only the check of a new box, which prints commands for him')

    def test_a_message_elsewhere_asks_the_sleeping_machine_nothing(self):
        self.laptop['ssh'], self.server['ssh'] = 'user@laptop.invalid', 'user@server.invalid'
        alloc.write_registry(self.fleet)
        alloc._write_rows(alloc.quiet_order_path(), dict(machine='laptop', quiet=True, until=None, ordered_at=time.time() - 60, event_id='e1'))
        names = [dict(name='bedroom', id='a'), dict(name='always-on', id='b'), dict(name='new-name', id='a')]
        for listed, address, passes in ((names, 'always-on/t1', True), (names, 't1', True), (names, 'bedroom/t1', False),
                                        (names, 'new-name/t1', False), (names, 'unknown/t1', False), (names[1:], 'always-on/t1', False),
                                        (None, 't1', True), (None, 'always-on/t1', False)):
            with mock.patch.object(alloc, 'herdr_machines', return_value=listed), \
                    mock.patch.object(alloc.subprocess, 'run', side_effect=AssertionError('nobody is asked')), \
                    alloc.start_order_guard('other', native_address=address) as allowed:
                self.assertEqual(allowed, passes, address)

    def sleep(self, at=100, delivered=True):
        return alloc.apply_sleep_order(dict(quiet=True, until=None, ordered_at=at, event_id='sleep-'+str(at)), self.fleet, self.aliases,
                                       push=lambda *a, **kw: delivered)

    def test_the_end_of_an_order_runs_the_cleanup_pass_once_the_machine_knows(self):
        with mock.patch.object(alloc, 'kick_cleanup') as kick:
            self.sleep()
            alloc.apply_sleep_order(dict(quiet=False, ordered_at=102, event_id='awake'), self.fleet, self.aliases, push=lambda *a, **kw: False)
            kick.assert_not_called()
            with mock.patch.object(alloc, 'push_hold', return_value=True):
                alloc.retry_quiet_delivery(self.fleet)
            kick.assert_called_once_with('Wake')
            kick.reset_mock()
            self.sleep(at=103)
            kick.assert_not_called()
            alloc.apply_sleep_order(dict(quiet=False, ordered_at=104, event_id='awake-again'), self.fleet, self.aliases, push=lambda *a, **kw: True)
            kick.assert_called_once_with('Wake')

    def test_quiet_admission(self):
        order, delivered = self.sleep(delivered=False)
        self.assertFalse(delivered)
        fleet = alloc.read_registry()['machines']
        for priority in alloc.PRIORITIES:
            for setup in (True, False):
                job = dict(task(), priority=priority, prefer='laptop', setup=setup)
                self.assertEqual([p['name'] for p in alloc.place(fleet,self.loads,job)['placements']], ['server'])
                self.assertFalse(alloc.place(fleet[:1], self.loads, job)['placements'])
        row = dict(task(), label='queued', machine='laptop', state='queued')
        self.assertFalse(alloc.queued_placement(row, fleet, self.loads)['placements'])
        picks, _, _ = alloc.fill_decision(fleet, self.loads, [row], [], {}, time.time())
        self.assertFalse(picks)
        cap = alloc.capacity_rows(fleet, self.loads, [row])[0]
        self.assertTrue(cap['quiet'])
        self.assertFalse(cap['free'])
        self.assertTrue(all(alloc.hold_reason(order, level, 101, [0,0,0], 4) for level in alloc.PRIORITIES))
        alloc.apply_sleep_order(dict(quiet=False, ordered_at=102, event_id='awake'), self.fleet, self.aliases, push=lambda *a, **kw: True)
        self.assertFalse(alloc.quiet_active(alloc.read_registry()['machines'][0].get('_quiet_order')))
        with self.assertRaises(ValueError):
            self.sleep(at=99)

    def test_a_move_off_a_quiet_machine_ends_and_asks_it_at_most_once_a_minute(self):
        # 25 Dec 2026: three stopped agents could not be moved, so the machine he slept beside was asked 2,715 times in seven hours.
        import types
        import machine_allocator as native   # the module the move itself reads
        import subscription_switch as switch
        state, asked, now = Path(self.tmp.name), [], time.time()
        rows = {}
        def listing(*command, **_):
            asked.append(command)
            return types.SimpleNamespace(returncode=0, stdout='{"terminals": []}', stderr='')
        with mock.patch.object(switch.quota_resume, 'state', return_value=state), mock.patch.object(switch, 'hc', side_effect=listing), \
                mock.patch.object(native, 'this_role', return_value='orchestrator'), \
                mock.patch('worker_launch.targets', side_effect=lambda name, run: (name, dict(laptop='bedroom', server='always-on')[name])), \
                mock.patch.object(switch, 'sleep_rows', side_effect=lambda order=None: rows if order else {}):
            run = lambda: switch.cmd_sleep_handover(types.SimpleNamespace(session=None))
            def order(age, step, pending=False):
                rows.clear()
                rows[1] = dict(address='bedroom/t1', step=step, source_birth=1)
                asked.clear()
                (state / 'sleep-handover-looked').unlink(missing_ok=True)
                alloc._write_rows(alloc.quiet_order_path(), dict(quiet=True, until=None, ordered_at=now - age, event_id='s%d%s' % (age, step), machine='bedroom',
                                                                 destination='always-on', delivery_pending=pending, handover_pending=True))
            left = lambda: alloc.read_quiet(alloc.quiet_order_path())
            order(60, 'seen')
            self.assertTrue(switch.pending_sleep_handover())
            run()
            self.assertEqual((len(asked), switch.pending_sleep_handover(), left()['handover_pending']), (1, False, True), 'asked, then a minute of silence')
            os.utime(state / 'sleep-handover-looked', (now - 61, now - 61))
            self.assertTrue(switch.pending_sleep_handover())
            order(1801, 'seen')
            self.assertEqual((run(), asked, left()['handover_pending'], alloc.quiet_active(left())), (0, [], False, True), 'over without a question, and the order stands')
            self.assertFalse(switch.pending_sleep_handover())
            ended = [json.loads(line) for line in (state / 'orchestrator-log.jsonl').read_text().splitlines() if 'sleep-handover-ended' in line]
            self.assertEqual([r['remaining'] for r in ended], [['bedroom/t1']])
            for step in switch.MOVING:
                order(1801, step)
                run()
                self.assertEqual((len(asked), left()['handover_pending']), (1, True), 'a move under way is finished: ' + step)
            order(1801, 'seen', pending=True)
            run()
            self.assertEqual(len(asked), 1, 'heavy work there is not stopped yet')

    def test_a_freed_slot_and_a_queue_event_launch_nothing_on_a_quiet_machine(self):
        # 2026-12-24: the cleanup ended two idle agents on a machine he had ordered quiet, and the queue filled both slots.
        row = dict(task(), label='queued', state='queued')
        def pick(agents):
            loads = {'laptop': dict(self.loads['laptop'], agents=agents)}
            machines = alloc.read_registry()['machines'][:1]
            window = alloc.fill_decision(machines, loads, [row], [], {}, 1000)[2]
            filled = alloc.fill_decision(machines, loads, [row], [], window, 1200)[0]
            return [p['name'] for p in alloc.queued_placement(row, machines, loads)['placements']], filled
        self.assertEqual(pick(0)[0], ['laptop'], 'control: without the order the free slot is taken')
        self.sleep()
        self.assertEqual(pick(99), ([], []))
        self.assertEqual(pick(0), ([], []), 'the freed slot was filled')
        alloc.apply_sleep_order(dict(quiet=False, ordered_at=102, event_id='awake'), self.fleet, self.aliases, push=lambda *a, **kw: True)
        self.assertEqual(pick(0)[0], ['laptop'], 'it takes work again after the order ended')

    def test_explicit_placement_override(self):
        import worker_launch
        from types import SimpleNamespace
        self.sleep()
        args = SimpleNamespace(brief='test', name='worker', needs='linux', on='bedroom', priority='live',
                               setup=True, reason='capacity exception', label='test')
        with mock.patch.object(worker_launch.machine_allocator,'live_loads',return_value=(self.loads,[])), \
                mock.patch.object(worker_launch, 'order', return_value=['anthropic']):
            code, picked, reason = worker_launch.place_worker_once(args, 'work')
        self.assertEqual(code, alloc.REFUSED)
        self.assertIsNone(picked)
        self.assertIn('quiet', reason)

    def test_verified_gate_delivery(self):
        import decision_ledger
        local = dict(self.laptop, local=True)
        alloc.write_registry({'machines':[local,self.server]})
        packet = dict(event_id='night', quiet=True, ordered_at=100, until=None, machine='laptop')
        def deliver(packet):
            output = io.StringIO()
            with mock.patch('sys.stdin', io.StringIO(json.dumps(packet))), contextlib.redirect_stdout(output):
                result = alloc.receive_quiet()
            return result, json.loads(output.getvalue()) if output.getvalue() else None
        with mock.patch.dict(os.environ, {'DECISION_LEDGER_HOME':self.tmp.name, 'AGENT_HERDR_UPDATE_STATE':self.tmp.name}):
            self.assertEqual(deliver(dict(packet, sig='unverified')),(alloc.REFUSED,None))
            packet['sig'] = decision_ledger._relay_sig(packet)
            self.assertEqual(deliver(packet),(0,dict(event_id='night',quiet=True)))
            self.assertTrue(alloc.quiet_active(alloc.read_hold()))
            awake = dict(packet, event_id='morning',quiet=False,ordered_at=200)
            awake['sig'] = decision_ledger._relay_sig(awake)
            self.assertEqual(deliver(awake),(0,dict(event_id='morning',quiet=False)))
            self.assertEqual(deliver(packet),(alloc.REFUSED,None))

    def test_fresh_relay_provisioning_and_native_refusal(self):
        import decision_ledger
        root=Path(self.tmp.name)
        home=root/'home'
        worker=root/'worker'
        source=dict(self.laptop,local=True,ssh='source')
        config=home/'.config/agents/machines.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'machines':[dict(source,local=False)]}))
        alloc.write_registry({'machines':[source]})
        record=dict(quiet=True,until=None,event_id='night',ordered_at=10,machine=source['name'])
        def receive(argv,**kwargs):
            output,errors=io.StringIO(),io.StringIO()
            with mock.patch.dict(os.environ,{'DECISION_LEDGER_HOME':str(worker/'.agents/state')}), \
                    mock.patch('sys.stdin',io.StringIO(kwargs['input'])),contextlib.redirect_stdout(output),contextlib.redirect_stderr(errors):
                rc=alloc.receive_quiet()
            return subprocess.CompletedProcess(argv,rc,output.getvalue(),errors.getvalue())
        remote=dict(source,local=False)
        real_run=subprocess.run
        def provision(argv,**kwargs):
            self.assertEqual(argv[:-1],alloc.ssh_argv(remote,timeout=10))
            return real_run(['sh','-c',argv[-1]],input=kwargs['input'],capture_output=True,env=dict(os.environ,HOME=str(worker)))
        with mock.patch.dict(os.environ,{'HOME':str(home),'DECISION_LEDGER_HOME':str(home/'.agents/state'),
                                        'AGENT_HERDR_UPDATE_STATE':str(root/'update')}):
            self.assertFalse(alloc.push_hold(remote,record,receive,quiet=True))
            self.assertIn('relay-key-sync',record['delivery_reason'])
            with mock.patch.object(subprocess,'run',side_effect=provision):
                self.assertEqual(decision_ledger.relay_key_sync(),[source['name']+': synced'])
            self.assertTrue(alloc.push_hold(remote,record,receive,quiet=True))
            self.assertTrue(alloc.quiet_active(alloc.read_hold()))

    def test_direct_dispatch_reopens_after_release(self):
        import worker_liveness as wl
        self.sleep()
        calls=[]
        def run(argv,**kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv,0,json.dumps(dict(started=True,status='done',turn=2)),'')
        with mock.patch.object(wl,'state_dir',return_value=Path(self.tmp.name)):
            self.assertFalse(wl.dispatch('bedroom/t2','[from test] next',run=run)['delivered'])
            self.assertFalse(calls)
            import machine_allocator as native
            listed = [dict(name='bedroom',id='quiet-core'),dict(name='renamed',id='quiet-core'),dict(name='server-route',id='server-core')]
            with mock.patch.object(native,'herdr_machines',return_value=listed), \
                    mock.patch.object(native,'route_identity',side_effect=AssertionError('the sleeping machine is not asked')):
                self.assertFalse(wl.dispatch('renamed/t2','[from test] next',run=run)['delivered'])
                self.assertFalse(wl.dispatch('unresolved/t2','[from test] next',run=run)['delivered'])
                self.assertFalse(calls)
                self.assertTrue(wl.dispatch('server-route/t2','[from test] next',run=run)['delivered'])
            calls.clear()
            alloc.apply_sleep_order(dict(quiet=False,ordered_at=101,event_id='wake'),self.fleet,self.aliases,
                                   push=lambda *a,**k:True)
            self.assertTrue(wl.dispatch('bedroom/t2','[from test] next',run=run)['delivered'])
            self.assertTrue(any(argv[1]=='send' for argv in calls))

    def test_active_event_retries_before_capacity(self):
        import argparse, work_queue, subscription_switch
        events = []
        self.sleep(delivered=False)
        args = argparse.Namespace(drain_capacity=True,event_id='event',session='test',json=True)
        with mock.patch.object(work_queue.alloc, 'recover_sleep_references',side_effect=lambda:events.append('references')), \
                mock.patch.object(work_queue.alloc,'this_role',return_value='orchestrator'), \
                mock.patch.object(work_queue.alloc,'retry_quiet_delivery',side_effect=lambda _:events.append('delivery')), \
                mock.patch.object(subscription_switch,'cmd_sleep_handover',side_effect=lambda _:events.append('handover') or 75), \
                mock.patch.object(work_queue,'machines_by_name',return_value={'server':self.server}), \
                mock.patch.object(work_queue,'reconcile_event',side_effect=lambda _:events.append('capacity') or {}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(work_queue.cmd_reconcile(args),75)
        self.assertEqual(events,['references','delivery','handover','capacity'])

    def test_clock_retries_a_pending_order_when_queue_is_empty(self):
        import scheduled_tasks
        root = Path(self.tmp.name)
        self.sleep(delivered=False)
        _, directory = alloc.event_session(root,'observer')
        directory.mkdir(parents=True)
        with mock.patch('machine_allocator.read_parked',return_value=[]), \
                mock.patch.object(scheduled_tasks,'request_queued_placement',return_value=True) as retry:
            scheduled_tasks.dispatch_subscribed_work(root,'observer',{'watch':'fixture'},300,directory,{})
        retry.assert_called_once_with(root,'observer',{'watch':'fixture'},300)

    def test_log_failure_isolated(self):
        self.sleep()
        fleet = alloc.read_registry()['machines']
        import orchestrator_log
        rows = alloc.capacity_rows(fleet, self.loads, [])
        with mock.patch.object(orchestrator_log, '_append', side_effect=OSError('log unavailable')):
            alloc.log_rows(rows)
        self.assertFalse(alloc.place(fleet[:1], self.loads, task())['placements'])
        self.assertEqual(alloc.place(fleet, self.loads, task())['placements'][0]['name'], 'server')

    def test_typed_intent(self):
        import datetime
        from zoneinfo import ZoneInfo
        zone = ZoneInfo('Asia/Bangkok')
        at = datetime.datetime(2026, 12, 17, 23, 0, tzinfo=zone).timestamp()
        for phrase in ("goodnight", "I’m going to sleep.", "heading to bed"):
            self.assertEqual(alloc.sleep_intent(phrase, at), dict(quiet=True, until=None))
        for phrase in ('"goodnight"', 'When I say goodnight', '<hc>goodnight</hc>', 'Test: I am awake', "I'm not going to sleep"):
            # With the reader unavailable, ambiguous cues may remain pending but never change placement.
            self.assertIn(alloc.sleep_intent(phrase, at),(None,{'pending':True}))
        wake = datetime.datetime(2026, 12, 18, 7, 30, tzinfo=zone).timestamp()
        self.assertEqual(alloc.sleep_intent('Going to bed until 7:30 am', at, zone.key), dict(quiet=True,until=wake))
        self.assertFalse(alloc.quiet_active({'quiet': True, 'until': wake}, wake))
        self.assertEqual(alloc.sleep_intent("I'm awake", wake), dict(quiet=False))

    def test_a_reread_lifts_only_an_order_that_was_none(self):
        """"noisy" about an agent's talk closed a machine; the same words read again with today's question open it."""
        import types
        sent = []
        row = dict(event_id='sleep-100')
        def reread(intent, rows=(row,), session_event='sleep-100'):
            verdict = dict(ok=intent in ('sleep', 'wake'), reason='talk', data=dict(intent=intent)) if intent else dict(ok=None)
            out = io.StringIO()
            with mock.patch.object(alloc, 'this_role', return_value='orchestrator'), \
                    mock.patch('human_record.standing_events', return_value=list(rows)), \
                    mock.patch('human_record.verify_standing_event', return_value=True), \
                    mock.patch.object(alloc, 'native_sleep_words', return_value="you are awfully noisy"), \
                    mock.patch('haiku_judge.judge', return_value=verdict), \
                    mock.patch.object(alloc, 'push_hold', side_effect=lambda m, r, quiet: sent.append((m['name'], r['quiet'], r['ordered_at'])) or True), \
                    contextlib.redirect_stdout(out):
                code = alloc.cmd_sleep_reread(types.SimpleNamespace(session='s', transcript='t', cwd='c'))
            return code, alloc.quiet_active(alloc.read_quiet(alloc.quiet_order_path())), out.getvalue()
        self.sleep()
        self.assertEqual(reread('sleep')[:2], (0, True))   # a real order stands
        self.assertEqual(reread(None)[:2], (alloc.BUSY, True))   # no answer lifts nothing
        self.assertEqual(reread('none', rows=())[:2], (alloc.BUSY, True))   # another session's words lift nothing
        self.assertEqual(sent, [])
        code, quiet, said = reread('none')
        self.assertEqual((code, quiet, sent), (0, False, [('laptop', False, 100)]), said)
        self.assertIn('Lifted on laptop', said)
        self.assertEqual(reread('none')[:2], (0, False))
        self.assertEqual(len(sent), 1)

    def test_sleep_words_meaning_and_controls(self):
        import datetime
        from zoneinfo import ZoneInfo
        zone = ZoneInfo('Asia/Bangkok')
        at = datetime.datetime(2026, 12, 17, 23, 0, tzinfo=zone).timestamp()
        phrases = {
            "and move from worker-a because i will sleep and it is loud but i will leave the lid open": 'sleep',
            "worker-a is loud": 'sleep',
            "That fan noise is keeping me up": 'sleep',
            "Please keep things quiet while I head off to bed": 'sleep',
            "I'm done sleeping, carry on": 'wake',
            "It is a normal work day again": 'wake',
            "Run the acceptance suite on worker-a now": 'wake',
            "ok it's ok to use worker-a too": 'wake',
            "build it on worker-a": 'wake',
            "stop running things on worker-a": 'sleep',
            "the worker-a fans are driving me crazy": 'sleep',
            "keep worker-a silent": 'sleep',
            "nothing heavy on worker-a tonight": 'sleep',
            "worker-a is free again": 'wake',
            "Can you check whether the worker is loud?": 'none',
            "Tomorrow I sleep early": 'none',
            "Yesterday I went to bed early": 'none',
            "The night mode test failed, fix it": 'none',
        }
        def answer(kind, data, **kwargs):
            self.assertEqual(kind,'sleep-words')
            self.assertEqual(data['machines'],['worker-a'])
            return dict(ok=True,source='stub',data=dict(intent=phrases[data['message']],until=''))
        with mock.patch('haiku_judge.judge',side_effect=answer) as judge:
            for phrase,intent in phrases.items():
                with self.subTest(phrase=phrase):
                    result = alloc.sleep_intent(phrase,at,zone.key)
                    expected = {'quiet':True,'until':None} if intent=='sleep' else {'quiet':False} if intent=='wake' else None
                    self.assertEqual(result,expected)
            self.assertEqual(judge.call_count,len(phrases))
        # Ordinary work and work on another source never start the judge.
        # Even a wrong model cannot act on pasted or agent-only text.
        for text in ('run the tests and build it', 'bring it up to date', 'build it on worker-ab', 'Please use worker-b for the test', '> I am going to sleep', '<hc from="t7">I am awake</hc>',
                     '```text\nworker-a is loud\n```', '<pasted_content>Goodnight</pasted_content>',
                     '[from worker] I am awake'):
            with mock.patch('haiku_judge.judge',return_value=dict(ok=True,data=dict(intent='sleep'))) as judge:
                self.assertIsNone(alloc.sleep_intent(text,at))
                judge.assert_not_called()
        with mock.patch('haiku_judge.judge',return_value=dict(ok=False,source='stub',data=dict(intent='none',until=''))):
            self.assertIsNone(alloc.sleep_intent('goodnight',at))
        with mock.patch('haiku_judge.judge',return_value=dict(ok=False,source='stub')), mock.patch.object(alloc,'log_rows') as log:
            self.assertIsNone(alloc.sleep_intent('goodnight',at), 'a plain no fell back to the sentence list')
            log.assert_not_called()
        with mock.patch('haiku_judge.judge',return_value=dict(ok=None,source='timeout')), \
                mock.patch.object(alloc,'log_rows') as log:
            self.assertEqual(alloc.sleep_intent('goodnight',at),{'quiet':True,'until':None})
            self.assertEqual(alloc.sleep_intent('worker-a is loud',at),{'pending':True})
            self.assertEqual(log.call_count,2)
            self.assertEqual(log.call_args.args[0][0]['t'],'sleep-intent-fallback')
        for end,wake in [('7:45 am',datetime.datetime(2026,12,18,7,45,tzinfo=zone).timestamp()),
                         ('tomorrow at 13:15',datetime.datetime(2026,12,18,13,15,tzinfo=zone).timestamp()),
                         ('for 2 hours',at+7200), ('2026-12-18T01:00:00+07:00',at+7200)]:
            message='I need sleep, keep it quiet until '+end
            with mock.patch('haiku_judge.judge',return_value=dict(ok=True,source='stub',data=dict(intent='sleep',until=end))):
                self.assertEqual(alloc.sleep_intent(message,at,zone.key),{'quiet':True,'until':wake})
                self.assertFalse(alloc.quiet_active({'quiet':True,'until':wake},wake))
        # A model cannot invent a morning expiry or a time absent from his own words.
        with mock.patch('haiku_judge.judge',return_value=dict(ok=True,source='stub',data=dict(intent='sleep',until='7 am'))):
            result=alloc.sleep_intent('I need sleep',at,zone.key)
            self.assertEqual(result,{'quiet':True,'until':None})
            self.assertTrue(alloc.quiet_active(result,at+3*86400))

    def test_a_wake_sentence_typed_while_an_agent_works_is_his(self):
        import human_record
        for words in ("im working as normal now it's a normal workday", "it's a normal work day", 'so work as normal and worker-a is ok too'):
            self.assertTrue(alloc.sleep_cue(words, ['worker-a']), words)
        self.assertFalse(alloc.sleep_cue('do the system update later', ['worker-a']))
        words, sid = 'so work as normal and worker-a is ok too', str(uuid.uuid4())
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            queued = dict(type='queued_command', prompt=words, origin={'kind': 'human'}, humanTurn=True, commandMode='prompt')
            cases = (('typed at the prompt', dict(type='user', promptSource='typed', cwd=str(root)), True),
                     ('typed mid-run', dict(type='attachment', attachment=queued, cwd=str(root)), True),
                     ('sent by an agent', dict(type='attachment', attachment=dict(queued, origin={'kind': 'peer'}), cwd=str(root)), False),
                     ('not a turn of his', dict(type='attachment', attachment=dict(queued, humanTurn=False), cwd=str(root)), False),
                     ('another folder', dict(type='attachment', attachment=queued, cwd='/elsewhere'), False),
                     ('not typed', dict(type='user', promptSource='sdk', cwd=str(root)), False))
            for name, native, his in cases:
                raw = json.dumps(native).encode() + b'\n'
                path = root / 'native.jsonl'
                path.write_bytes(raw)
                event = dict(ts='2026-01-02T03:04:05Z', message=words, event_id='e', source_offset=0, source_length=len(raw))
                with mock.patch.object(human_record, 'standing_events', return_value=[event]), \
                        mock.patch.object(human_record, 'verify_standing_event', return_value=True):
                    self.assertEqual(alloc.native_sleep_frame(sid, path, root) == event, his, name)

    def test_sleep_timeout_keeps_reference_and_caps_model_calls(self):
        import datetime, uuid, types, hashlib, worker_liveness
        import subscription_switch
        sid=str(uuid.uuid4());root=Path(self.tmp.name)
        identity=root/'identity.json'
        identity.write_text(json.dumps({'sleepPlacement':dict(self.aliases,timeZone='Asia/Bangkok')}))
        local=dict(self.laptop,local=True)
        hub=dict(MAC,name='lead',role='orchestrator',local=False,herdr='lead')
        alloc.write_registry({'machines':[local,self.server,hub]})
        _,directory=alloc.event_session(root,sid)
        directory.mkdir(parents=True)
        stamp=datetime.datetime.now(datetime.timezone.utc).isoformat()
        words='worker-a is loud, I will sleep, move the work'
        frame=dict(message=words,ts=stamp,event_id='native-sleep-fixture')
        ref=dict(session=sid,cwd=str(root),transcript='/fixture/native',submitted=time.time(),turn_id='',
                 terminal='t2',terminal_birth=7,generation='first',digest=hashlib.sha256(words.encode()).hexdigest(),expect='')
        alloc._write_rows(sleep_path(directory),ref)
        def transport(argv,**kwargs):
            self.assertEqual(argv[:4],['hc','exec','--on','lead'])
            output=io.StringIO()
            with contextlib.redirect_stdout(output):
                code=alloc.main(argv[argv.index('sleep-order'):])
            return types.SimpleNamespace(returncode=code,stdout=output.getvalue())
        timeout=dict(ok=None,source='timeout',reason='fixture')
        clock=[time.time()]
        native=dict(address='t2',created_ms=7,state='live',cwd=str(root))
        def notice(argv):
            return native if argv[0]=='get' else dict(started=True,status='working',turn=2)
        with mock.patch.dict(os.environ,{'AGENT_IDENTITY_FILE':str(identity)}), \
                mock.patch.object(alloc,'this_role',return_value='orchestrator'), \
                mock.patch.object(alloc,'native_sleep_frame',return_value=frame), \
                mock.patch.object(alloc,'native_sleep_words',return_value=words), \
                mock.patch.object(alloc,'push_hold',return_value=True), \
                mock.patch.object(subscription_switch,'cmd_sleep_handover',return_value=0), \
                mock.patch.object(alloc.subprocess,'run',side_effect=transport), \
                mock.patch.object(alloc.time,'time',side_effect=lambda:clock[0]), \
                mock.patch.object(worker_liveness,'hc_json',side_effect=notice) as delivery:
            with mock.patch('haiku_judge.judge',side_effect=[timeout,dict(ok=True,source='stub',data=dict(intent='sleep',until=''))]) as judge:
                self.assertEqual(alloc.sleep_submit_status(root,sid,directory),alloc.BUSY)
                self.assertEqual(alloc.read_quiet(sleep_path(directory)),ref)
                self.assertFalse(alloc.read_quiet(alloc.quiet_order_path()))
                clock[0]+=60
                self.assertEqual(alloc.sleep_submit_status(root,sid,directory),0)
                self.assertEqual(judge.call_count,2)
                self.assertFalse((sleep_path(directory)).exists())
                self.assertTrue(alloc.quiet_active(alloc.read_quiet(alloc.quiet_order_path())))
            # The third unanswered reading emits one native-session notice, then removes only its receipt.
            ref=dict(ref,generation='second')
            alloc._write_rows(sleep_path(directory),ref)
            start=clock[0]
            with mock.patch('haiku_judge.judge',return_value=timeout) as judge:
                for elapsed in (0,1,59,60,61,299):
                    clock[0]=start+elapsed
                    self.assertEqual(alloc.sleep_submit_status(root,sid,directory),alloc.BUSY)
                    self.assertEqual(alloc.read_quiet(sleep_path(directory)),ref)
                self.assertEqual(judge.call_count,2)
                clock[0]=start+300
                native['cwd']='/changed-folder'  # The same native session still gets its notice after cd.
                self.assertEqual(alloc.sleep_submit_status(root,sid,directory),0)
                self.assertFalse(list(directory.glob('sleep-submit*.json')))
                self.assertEqual(judge.call_count,3)
                sends=[call.args[0] for call in delivery.call_args_list if call.args[0][0]=='send']
                self.assertEqual(len(sends),1)
                self.assertEqual(sends[0][-1],'[from sleep-placement] '+alloc.SLEEP_UNREAD_NOTICE)
                self.assertEqual(alloc.sleep_submit_status(root,sid,directory),0)
                self.assertEqual(len([call for call in delivery.call_args_list if call.args[0][0]=='send']),1)
            # The next native message is not silenced by the previous budget; a definite neither clears it.
            ref=dict(ref,generation='third')
            alloc._write_rows(sleep_path(directory),ref)
            with mock.patch('haiku_judge.judge',return_value=dict(ok=False,source='stub')) as judge:
                self.assertEqual(alloc.sleep_submit_status(root,sid,directory),0)
                judge.assert_called_once()
                self.assertFalse((sleep_path(directory)).exists())

    def test_unread_sleep_survives_next_message_and_drains_oldest_first(self):
        import datetime, uuid, types, worker_liveness, subscription_switch
        root=Path(self.tmp.name);sid=str(uuid.uuid4())
        native=root/'login/sessions/2026/12/24'/('rollout-start-'+sid+'.jsonl')
        native.parent.mkdir(parents=True)
        native.write_text(json.dumps(dict(type='session_meta',payload=dict(id=sid,cwd=str(root),
                          source='cli',originator='codex_cli_rs')))+'\n')
        identity=root/'identity.json'
        identity.write_text(json.dumps({'sleepPlacement':dict(self.aliases,timeZone='Asia/Bangkok')}))
        alloc.write_registry({'machines':[dict(self.laptop,local=True),self.server,
                              dict(MAC,name='lead',role='orchestrator',local=False,herdr='lead')]})
        _,directory=alloc.event_session(root,sid)
        messages=['going to sleep, keep worker-a quiet','and finish the PRs tonight']
        def capture(message,number):
            turn='turn-'+str(number)
            stamp=datetime.datetime.fromtimestamp(time.time()+number/100,datetime.timezone.utc).isoformat()
            with native.open('a') as stream:
                for row in [dict(type='turn_context',payload=dict(turn_id=turn,cwd=str(root))),
                            dict(type='response_item',timestamp=stamp,payload=dict(type='message',role='user',
                                 content=[dict(type='input_text',text=message)]))]:
                    stream.write(json.dumps(row)+'\n')
            return alloc.capture_sleep_reference(dict(prompt=message,cwd=str(root),session_id=sid,
                       turn_id=turn,transcript_path=str(native),hook_event_name='UserPromptSubmit'))
        seen=[]
        def judge(kind,data,**kwargs):
            seen.append(data['message'])
            return dict(ok=True,source='stub',data=dict(intent='sleep' if data['message']==messages[0] else 'none',until=''))
        def transport(argv,**kwargs):
            self.assertEqual(argv[:4],['hc','exec','--on','lead'])
            if seen==messages[:1]:
                self.assertTrue(all(not p.exists() for p in first))
                self.assertEqual(len(list(directory.glob('sleep-submit*.json'))),1)
            with contextlib.redirect_stdout(io.StringIO()):
                code=alloc.main(argv[argv.index('sleep-order'):])
            return types.SimpleNamespace(returncode=code,stdout='fixture')
        with mock.patch.dict(os.environ,{'AGENT_DELEGATED_WORKER':'0','AGENT_PROMPT_BACKGROUND':'0',
                    'HC_TERMINAL_ID':'t2','CODEX_THREAD_ID':sid,'CLAUDE_CODE_SESSION_ID':'',
                    'AGENT_IDENTITY_FILE':str(identity)}), \
                mock.patch.object(worker_liveness,'hc_json',return_value=dict(address='t2',created_ms=7,
                                  state='live',cwd=str(root),argv=['codex'])), \
                mock.patch.object(alloc,'codex_sleep_homes',return_value={root/'login'}), \
                mock.patch.object(alloc,'this_role',return_value='orchestrator'), \
                mock.patch.object(alloc,'start_event_drainer'), \
                mock.patch.object(alloc,'push_hold',return_value=True), \
                mock.patch.object(subscription_switch,'cmd_sleep_handover',return_value=0), \
                mock.patch.object(alloc.subprocess,'run',side_effect=transport), \
                mock.patch('haiku_judge.judge',side_effect=judge):
            self.assertTrue(capture(messages[0],1))
            first={p:p.read_bytes() for p in directory.glob('sleep-submit*.json')}
            self.assertTrue(capture(messages[1],2))
            self.assertEqual(len(list(directory.glob('sleep-submit*.json'))),2,'a later message erased the unread order')
            self.assertTrue(all(p.read_bytes()==content for p,content in first.items()))
            self.assertEqual(alloc.sleep_submit_status(root,sid,directory),0)
            self.assertEqual(seen,messages)
            self.assertTrue(alloc.quiet_active(alloc.read_quiet(alloc.quiet_order_path())))
            self.assertFalse(list(directory.glob('sleep-submit*.json')))
            # A later wake must pass an unanswered older input, then retire that superseded input without a notice.
            self.assertTrue(capture('worker-a is loud',3))
            self.assertTrue(capture('wake worker-a',4))
            with mock.patch('haiku_judge.judge',side_effect=[dict(ok=None,source='timeout'),
                    dict(ok=True,source='stub',data=dict(intent='wake',until=''))]) as reads:
                self.assertEqual(alloc.sleep_submit_status(root,sid,directory),alloc.BUSY)
                self.assertFalse(alloc.quiet_active(alloc.read_quiet(alloc.quiet_order_path())))
                self.assertEqual(len(list(directory.glob('sleep-submit*.json'))),1)
                self.assertEqual(alloc.sleep_submit_status(root,sid,directory),0)
                self.assertFalse(list(directory.glob('sleep-submit*.json')))
                self.assertEqual(reads.call_count,2)
                self.assertFalse(list(directory.glob('sleep-notice-*.json')))

    def test_his_new_order_never_waits_behind_old_texts_nobody_can_prove(self):
        """25 Dec 2026: two scheduled texts of the day before stood in front of his order, so it took force 101 s after he typed it."""
        import datetime, uuid, types, worker_liveness, subscription_switch
        root=Path(self.tmp.name);sid=str(uuid.uuid4())
        native=root/'login/sessions/2026/12/25'/('rollout-start-'+sid+'.jsonl')
        native.parent.mkdir(parents=True)
        words="take work away from worker-a because i want to sleep and it's load"
        turn=lambda text,number:[json.dumps(row)+'\n' for row in [dict(type='turn_context',payload=dict(turn_id='turn-%d'%number,cwd=str(root))),
            dict(type='response_item',timestamp=datetime.datetime.fromtimestamp(time.time(),datetime.timezone.utc).isoformat(),
                 payload=dict(type='message',role='user',content=[dict(type='input_text',text=text)]))]]
        native.write_text(json.dumps(dict(type='session_meta',payload=dict(id=sid,cwd=str(root),source='cli',originator='codex_cli_rs')))+'\n')
        alloc.write_registry({'machines':[dict(self.laptop,local=True),self.server,dict(MAC,name='lead',role='orchestrator',local=False,herdr='lead')]})
        _,directory=alloc.event_session(root,sid)
        identity=root/'identity.json'
        identity.write_text(json.dumps({'sleepPlacement':dict(self.aliases,timeZone='Asia/Bangkok')}))
        payload=lambda text,number:dict(prompt=text,cwd=str(root),session_id=sid,turn_id='turn-%d'%number,transcript_path=str(native),
                                        hook_event_name='UserPromptSubmit')
        refs=lambda:list(directory.glob('sleep-submit*.json'))
        runs,seen,handover=[],[],[alloc.BUSY]
        def judge(kind,data,**kwargs):
            seen.append(data['message'])
            return dict(ok=True,source='stub',data=dict(intent='sleep',until=''))
        def transport(argv,**kwargs):
            out=io.StringIO()
            with contextlib.redirect_stdout(out):
                code=alloc.main(argv[argv.index('sleep-order'):])
            runs.append((code,out.getvalue()))
            return types.SimpleNamespace(returncode=code,stdout=out.getvalue())
        with mock.patch.dict(os.environ,{'AGENT_DELEGATED_WORKER':'0','AGENT_PROMPT_BACKGROUND':'0','HC_TERMINAL_ID':'t2',
                    'CODEX_THREAD_ID':sid,'CLAUDE_CODE_SESSION_ID':'','AGENT_IDENTITY_FILE':str(identity)}), \
                mock.patch.object(worker_liveness,'hc_json',return_value=dict(address='t2',created_ms=7,state='live',cwd=str(root),argv=['codex'])), \
                mock.patch.object(alloc,'codex_sleep_homes',return_value={root/'login'}), \
                mock.patch.object(alloc,'this_role',return_value='orchestrator'), mock.patch.object(alloc,'start_event_drainer'), \
                mock.patch.object(alloc,'push_hold',return_value=True), \
                mock.patch.object(subscription_switch,'cmd_sleep_handover',side_effect=lambda args:handover[0]), \
                mock.patch.object(alloc.subprocess,'run',side_effect=transport), mock.patch('haiku_judge.judge',side_effect=judge):
            for number,text in enumerate(('read the report of the night run','list what must stand by tonight')):
                self.assertTrue(alloc.capture_sleep_reference(payload(text,number)))
            import scheduled_tasks
            timed='Restart check: ask whether worker-a may sleep tonight, then say so in one line'
            scheduled_tasks.save(root,[dict(id='f6b0aac8',session=sid,prompt=timed,status='done')])
            before=refs()
            self.assertEqual(alloc.capture_sleep_reference(payload(timed+'\n',7)),'','the text of a timer is nobody\'s order')
            self.assertEqual(refs(),before)
            scheduled_tasks.save(root,[dict(id='f6b0aac8',session=str(uuid.uuid4()),prompt=words,status='pending')])
            self.assertFalse(scheduled_tasks.is_scheduled(root,payload(words,3)),'a timer of another chat takes nothing from his words')
            for path in refs():
                alloc._write_rows(path,dict(alloc.read_quiet(path),submitted=time.time()-20*3600))
            with native.open('a') as stream:
                stream.writelines(turn(words,3))
            self.assertTrue(alloc.capture_sleep_reference(payload(words,3)))
            self.assertEqual(alloc.next_sleep_reference(directory)['turn_id'],'turn-3','a step by hand took an old text')
            self.assertEqual(alloc.sleep_submit_status(root,sid,directory),0,runs)
            self.assertIn('Sleep admission closed on',runs[0][1],'his order was not the first one read')
            self.assertEqual(runs[0][0],alloc.BUSY,'the handover was still running')
            self.assertEqual(seen,[words])
            self.assertTrue(alloc.quiet_active(alloc.read_quiet(alloc.quiet_order_path())))
            self.assertFalse(refs(),'the old texts were kept and would be read again')
            self.assertEqual([code for code,_ in runs[1:]],[0,0])
            log=[json.loads(line)['t'] for line in Path(os.environ['AGENT_ORCHESTRATOR_LOG']).read_text().splitlines()]
            self.assertEqual(log.count('sleep-reference-dropped'),2)
            # A young text without proof stays: its line may still be on the way.
            self.assertTrue(alloc.capture_sleep_reference(payload('good night',4)))
            self.assertEqual(alloc.sleep_submit_status(root,sid,directory),alloc.BUSY)
            self.assertEqual(len(refs()),1)
            refs()[0].unlink()
            # Asked by hand with nothing waiting, it names the order that stands.
            said=io.StringIO()
            with contextlib.redirect_stdout(said):
                self.assertEqual(alloc.main(['sleep-order','--session',sid,'--transcript',str(native),'--cwd',str(root),'--expect','sleep']),0)
            self.assertIn('stands on laptop',said.getvalue())

    def test_sleep_model_calls_are_spaced_over_five_minutes(self):
        directory=Path(self.tmp.name)
        start=time.time();clock=[start]
        timeout=dict(ok=None,source='timeout')
        with mock.patch.object(alloc.time,'time',side_effect=lambda:clock[0]), \
                mock.patch('haiku_judge.judge',return_value=timeout) as judge:
            for elapsed,expected in [(0,1),(1,1),(5,1),(59,1),(60,2),(61,2),(299,2),(300,3)]:
                clock[0]=start+elapsed
                result=alloc.sleep_intent('worker-a is loud',start,machines=['worker-a'],budget=(directory,'a'*32))
                self.assertEqual(judge.call_count,expected,('model calls spent too early',elapsed))
                self.assertEqual(result,{'unread':True} if elapsed==300 else {'pending':True})

    def test_long_native_sleep_from_hook_through_gate_and_wake(self):
        """Real native receipt, word reader, CLI, order store and admission; transports/model isolated."""
        import datetime, uuid, types, hashlib
        import worker_liveness, subscription_switch
        sid=str(uuid.uuid4());root=Path(self.tmp.name)
        native=root/'login/sessions/2026/12/17'/('rollout-start-'+sid+'.jsonl')
        native.parent.mkdir(parents=True)
        identity=root/'identity.json'
        identity.write_text(json.dumps({'sleepPlacement':dict(source='quiet-a',destination='always-on',timeZone='Asia/Bangkok')}))
        local=dict(self.laptop,name='worker-a',herdr='quiet-a',local=True)
        hub=dict(MAC,name='lead',role='orchestrator',local=False,herdr='lead')
        alloc.write_registry({'machines':[local,self.server,hub]})
        _,directory=alloc.event_session(root,sid)
        sequence=0
        def native_rows(message, flags=None, echo=False):
            nonlocal sequence
            sequence+=1
            stamp=datetime.datetime.fromtimestamp(time.time()+sequence/100,datetime.timezone.utc).isoformat()
            meta=dict(type='session_meta',payload=dict(id=sid,cwd=str(root),source='cli',originator='codex_cli_rs'))
            turn=dict(type='turn_context',payload=dict(turn_id='turn-'+str(sequence),cwd=str(root)))
            response=dict(type='response_item',timestamp=stamp,payload=dict(type='message',role='user',
                          content=[dict(type='input_text',text=message)],**(flags or {})))
            rows=[meta,turn]
            if echo:
                rows.append(dict(type='response_item',payload=dict(type='message',role='assistant',
                                 content=[dict(type='output_text',text=message)])))
            rows.append(response)
            native.write_text(''.join(json.dumps(r)+'\n' for r in rows))
            return dict(prompt=message,cwd=str(root),session_id=sid,turn_id=turn['payload']['turn_id'],
                        transcript_path=str(native),hook_event_name='UserPromptSubmit')
        def transport(argv,**kwargs):
            self.assertEqual(argv[:4],['hc','exec','--on','lead'])
            with contextlib.redirect_stdout(io.StringIO()):
                code=alloc.main(argv[argv.index('sleep-order'):])
            return types.SimpleNamespace(returncode=code,stdout='fixture')
        with mock.patch.dict(os.environ,{'AGENT_DELEGATED_WORKER':'0','AGENT_PROMPT_BACKGROUND':'0',
                    'HC_TERMINAL_ID':'t2','CODEX_THREAD_ID':sid,'CLAUDE_CODE_SESSION_ID':'',
                    'AGENT_IDENTITY_FILE':str(identity)}), \
                mock.patch.object(worker_liveness,'hc_json',return_value=dict(address='t2',created_ms=7,
                                  state='live',cwd=str(root),argv=['codex'])), \
                mock.patch.object(alloc,'codex_sleep_homes',return_value={root/'login'}), \
                mock.patch.object(alloc,'this_role',return_value='orchestrator'), \
                mock.patch.object(alloc,'start_event_drainer') as drain, \
                mock.patch.object(alloc,'push_hold',return_value=True) as push, \
                mock.patch.object(subscription_switch,'cmd_sleep_handover',return_value=0) as move, \
                mock.patch.object(alloc.subprocess,'run',side_effect=transport):
            message=('Please finish the checks already running and move away from worker-a because I will sleep. '
                     'It is loud beside me, but the lid will stay open so the work can be handed over safely.')
            payload=native_rows(message)
            with mock.patch('haiku_judge.judge',return_value=dict(ok=True,source='stub',data=dict(intent='sleep',until=''))) as judge:
                self.assertFalse(alloc.capture_sleep_reference(dict(payload,prompt='run the tests and build it')))
                self.assertFalse((sleep_path(directory)).exists())
                self.assertTrue(alloc.trigger_event(payload))
                judge.assert_not_called()  # capture is fast, no model on the hook deadline
                self.assertNotIn(message,(sleep_path(directory)).read_text())
                self.assertTrue(drain.called)
                self.assertEqual(alloc.sleep_submit_status(root,sid,directory),0)
                judge.assert_called_once()
                self.assertEqual(judge.call_args.args[1]['message'],message)
                self.assertIn('quiet-a',judge.call_args.args[1]['machines'])
            self.assertFalse((sleep_path(directory)).exists())
            push.assert_called_once();move.assert_called_once()
            current=alloc.read_quiet(alloc.quiet_order_path())
            self.assertTrue(alloc.quiet_active(current,time.time()+2*86400))
            self.assertTrue(alloc.hold_reason(current,'live',time.time(),[0,0,0],4))
            self.assertFalse(alloc.place(alloc.read_registry()['machines'][:1],self.loads,task())['placements'])
            with alloc.start_order_guard('worker-a') as admitted:
                self.assertFalse(admitted)
            # Questions and future plans are acknowledged once, not retried for fifteen minutes.
            for text in ('Will worker-a be loud when I sleep?', 'Tomorrow I sleep early'):
                self.assertTrue(alloc.trigger_event(native_rows(text)))
                with mock.patch('haiku_judge.judge',return_value=dict(ok=True,source='stub',data=dict(intent='none',until=''))):
                    self.assertEqual(alloc.sleep_submit_status(root,sid,directory),0)
                self.assertEqual(alloc.read_quiet(alloc.quiet_order_path())['event_id'],current['event_id'])
                self.assertFalse((sleep_path(directory)).exists())
            # Relayed native input, an unlabeled agent send, and an echoed reply cannot wake it.
            for flags,echo,agent in [({'origin':{'kind':'agent'}},False,False),({},True,False),({},False,True)]:
                self.assertTrue(alloc.trigger_event(native_rows('Run the acceptance suite on worker-a now',flags,echo)))
                with mock.patch('haiku_judge.judge') as judge, \
                        mock.patch('agent_sends.not_his',return_value='agent send' if agent else ''):
                    result=alloc.sleep_submit_status(root,sid,directory)
                    judge.assert_not_called()
                self.assertEqual(alloc.read_quiet(alloc.quiet_order_path())['event_id'],current['event_id'])
                self.assertIn(result,(0,alloc.BUSY))
            # Later typed work on the source releases the whole source, as agreed with the parent.
            self.assertTrue(alloc.trigger_event(native_rows('Run the acceptance suite on worker-a now')))
            with mock.patch('haiku_judge.judge',return_value=dict(ok=True,source='stub',data=dict(intent='wake',until=''))):
                self.assertEqual(alloc.sleep_submit_status(root,sid,directory),alloc.BUSY)
            self.assertFalse(alloc.quiet_active(alloc.read_quiet(alloc.quiet_order_path())))
            with alloc.start_order_guard('worker-a') as admitted:
                self.assertTrue(admitted)
            self.assertEqual(move.call_count,1)

    def test_native_first_turn_and_timezone(self):
        import datetime, human_record
        import uuid
        from zoneinfo import ZoneInfo
        sid = str(uuid.uuid4())
        home = Path(self.tmp.name)/'login'
        repo = Path(self.tmp.name)
        path = home/'sessions/2026/12/17'/('rollout-start-'+sid+'.jsonl')
        path.parent.mkdir(parents=True)
        at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        def write(*rows):
            path.write_text(''.join(json.dumps(r)+'\n' for r in rows))
        meta = dict(type='session_meta',payload=dict(id=sid,cwd=str(repo),source='cli',originator='codex_cli_rs'))
        turn = dict(type='turn_context',payload=dict(turn_id='turn',cwd=str(repo)))
        words = 'Goodnight until 7:30 am'
        event = dict(type='event_msg',timestamp=at,payload=dict(type='user_message',message=words,turn_id='turn'))
        response = dict(type='response_item',timestamp=at,payload=dict(type='message',role='user',
                         content=[dict(type='input_text',text=words)]))
        with mock.patch.object(alloc,'codex_sleep_homes',return_value={home}):
            write(meta,turn,response)
            self.assertIsNone(alloc.sleep_order(sid,str(path),str(repo)))
            write(meta,turn,response,event)
            order = alloc.sleep_order(sid,str(path),str(repo),zone='Asia/Bangkok')
            self.assertEqual(datetime.datetime.fromtimestamp(order['until'],ZoneInfo('Asia/Bangkok')).hour,7)
            self.assertEqual(order,alloc.sleep_order(sid,str(path),str(repo),zone='Asia/Bangkok'))
            self.assertIsNone(alloc.sleep_order(sid,str(path),str(home)))
            write(dict(meta,payload=dict(meta['payload'],source={'subagent':'review'})),turn,response,event)
            self.assertIsNone(alloc.sleep_order(sid,str(path),str(repo)))
            for flags in ({'origin':{'kind':'agent'}},{'promptSource':'queued'},{'turn_id':'other'},{'is_meta':True}):
                write(meta,turn,response,dict(event,payload=dict(event['payload'],**flags)))
                self.assertIsNone(alloc.sleep_order(sid,str(path),str(repo)))
            write(meta,turn,response,event)
            import hashlib, worker_liveness
            payload = dict(prompt=words,session_id=sid,cwd=str(repo),transcript_path=str(path),
                           hook_event_name='UserPromptSubmit',turn_id='turn')
            _, directory=alloc.event_session(repo,sid)
            native=dict(address='t1',created_ms=17,state='live',argv=['codex'],cwd=str(repo))
            with mock.patch.object(worker_liveness,'hc_json',return_value=native), mock.patch.object(alloc,'start_event_drainer'), \
                    mock.patch.dict(os.environ,{'HC_TERMINAL_ID':'t1','AGENT_DELEGATED_WORKER':'0','AGENT_PROMPT_BACKGROUND':'0','CODEX_THREAD_ID':sid}):
                self.assertTrue(alloc.capture_sleep_reference(payload))
                ref = alloc.read_quiet(sleep_path(directory))
                self.assertEqual(ref['terminal_birth'],17)
                self.assertTrue(alloc.sleep_order(sid,str(path),str(repo),ref)['quiet'])
                second = dict(type='turn_context',payload=dict(turn_id='later',cwd=str(repo)))
                write(meta,turn,response,event,second,dict(event,payload=dict(event['payload'],turn_id='later',message='hello')))
                native.update(created_ms=33,cwd='/other',state='exited')
                self.assertTrue(alloc.sleep_order(sid,str(path),str(repo),ref)['quiet'])
                self.assertFalse(alloc.capture_sleep_reference(payload))
                native.update(state='live',cwd=str(repo),argv=['codex',words])
                self.assertFalse(alloc.capture_sleep_reference(payload))
                native.update(argv=['codex'])
                self.assertFalse(alloc.capture_sleep_reference(dict(payload,via='relay')))
                with mock.patch.dict(os.environ,{'HC_TERMINAL_ID':''}):
                    self.assertFalse(alloc.capture_sleep_reference(payload))
                for flags in ({'via':'relay'},{'from':'t7'}):
                    write(meta,turn,response,dict(event,payload=dict(event['payload'],**flags)))
                    self.assertIsNone(alloc.sleep_order(sid,str(path),str(repo),ref))
        with mock.patch.object(alloc,'codex_sleep_homes',return_value={home/'different'}):
            with self.assertRaises(ValueError):
                alloc.sleep_order(sid,str(path),str(repo))
        # Actual source-frame parser and re-reader with just its authenticated home layout isolated.
        import re
        path = repo/re.sub('[^A-Za-z0-9]','-',str(repo))/(sid+'.jsonl')
        path.parent.mkdir()
        row = dict(type='user',sessionId=sid,cwd=str(repo),isSidechain=False,origin={'kind':'human'},
                   turnOrigin='human',promptSource='typed',timestamp=at,uuid=str(uuid.uuid4()),
                   message=dict(role='user',content='Goodnight'))
        with mock.patch.object(human_record,'_standing_path',return_value=(path,repo)):
            write(row)
            self.assertTrue(alloc.sleep_order(sid,str(path),str(repo))['quiet'])
            claude_ref=dict(ref,transcript=str(path),turn_id='',digest=hashlib.sha256(b'Goodnight').hexdigest())
            alloc._write_rows(sleep_path(directory),claude_ref)
            later=dict(row,uuid=str(uuid.uuid4()),message=dict(role='user',content='later work'))
            write(row,later)
            self.assertTrue(alloc.sleep_order(sid,str(path),str(repo),claude_ref)['quiet'])
            with mock.patch.object(human_record,'standing_events',side_effect=AssertionError('read from the start of the chat')):
                self.assertTrue(alloc.sleep_order(sid,str(path),str(repo),claude_ref)['quiet'])
            with mock.patch.object(alloc,'PROOF_TAIL',1):  # further back than the end that is read first
                self.assertTrue(alloc.sleep_order(sid,str(path),str(repo),claude_ref)['quiet'])
            write(dict(row,via='relay'),later)
            self.assertIsNone(alloc.sleep_order(sid,str(path),str(repo),claude_ref))
            blocks = [dict(type='text',text='Goodnight'),dict(type='image',source={})]
            write(dict(row,message=dict(role='user',content=blocks)))
            self.assertTrue(alloc.sleep_order(sid,str(path),str(repo))['quiet'])
            self.assertFalse(human_record.standing_events(str(path),sid,str(repo)))
            write(dict(row,message=dict(role='user',content=blocks+[dict(type='tool_result',content='Goodnight')])))
            self.assertIsNone(alloc.sleep_order(sid,str(path),str(repo)))
            write(dict(row,promptSource='queued'))
            self.assertIsNone(alloc.sleep_order(sid,str(path),str(repo)))

    def test_sleep_event_relay_and_final_interlocks(self):
        import types, quota_resume, herdr_update
        import machine_allocator as native
        import uuid
        from unittest import mock
        sid = str(uuid.uuid4())
        directory = alloc.event_session(self.tmp.name,sid)[1]
        payload=dict(prompt='goodnight',cwd=self.tmp.name,session_id=sid,hook_event_name='UserPromptSubmit')
        hub=dict(MAC,role='orchestrator',local=False,herdr='lead')
        worker=dict(self.laptop,local=True)
        with mock.patch.dict(os.environ,{'AGENT_DELEGATED_WORKER':'0','HC_TERMINAL_ID':'t2','AGENT_PROMPT_BACKGROUND':'0','CODEX_THREAD_ID':sid}), \
                mock.patch('worker_liveness.hc_json',return_value=dict(address='t2',created_ms=7,state='live',
                           cwd=self.tmp.name,argv=['codex'])), mock.patch.object(alloc,'start_event_drainer') as drain:
            self.assertTrue(alloc.trigger_event(payload))
            self.assertTrue((sleep_path(directory)).exists())
            self.assertNotIn('goodnight',(sleep_path(directory)).read_text())
            self.assertFalse(alloc.capture_sleep_reference(dict(payload,agent_id='worker')))
            drain.assert_called_once()
        ref=alloc.read_quiet(sleep_path(directory));ref['transcript']='/native/transcript'
        alloc._write_rows(sleep_path(directory),ref)
        with mock.patch.object(alloc,'read_registry',return_value={'machines':[hub,worker]}), \
                mock.patch.object(alloc.subprocess,'run',return_value=types.SimpleNamespace(returncode=75,stdout='held')) as call:
            self.assertEqual(alloc.sleep_submit_status(Path(self.tmp.name),sid,directory),75)
            self.assertEqual(call.call_args.args[0][:4],['hc','exec','--on','lead'])
            self.assertTrue((sleep_path(directory)).exists())
        record,_=self.sleep()
        holder=dict(address='worker',status='idle',step='none')
        for alias in ('laptop','bedroom',self.laptop['ssh']):
            fleet=alloc.read_registry()['machines']
            fleet[0]['ssh']='laptop-ssh'
            alias='laptop-ssh' if alias==self.laptop['ssh'] else alias
            self.assertEqual(alloc.route_live([dict(holder,machine=alias)],fleet,self.loads)['to'],'orchestrator')
        # Same native event never rearms a finished transfer.
        alloc._write_rows(alloc.quiet_order_path(),dict(record,handover_pending=False))
        self.assertFalse(self.sleep()[0]['handover_pending'])
        alloc._write_rows(alloc.heavy_hold_file().with_name('sleep-order.json'),record)
        with mock.patch.dict(os.environ,{'AGENT_HERDR_UPDATE_STATE':self.tmp.name}), \
                mock.patch.object(quota_resume,'hc') as fire:
            self.assertEqual(quota_resume.resume_one({},False),'pending admission')
            fire.assert_not_called()
        with native.start_order_guard('laptop') as allowed:
            self.assertFalse(allowed)

    def test_awake_publication_during_completed_sleep_cleanup(self):
        import concurrent.futures, threading, uuid
        import worker_liveness
        root=Path(self.tmp.name)
        sid=str(uuid.uuid4())
        directory=alloc.event_session(root,sid)[1]
        payload=dict(prompt='goodnight',cwd=str(root),session_id=sid,hook_event_name='UserPromptSubmit',
                     transcript_path=str(root/'native.jsonl'))
        worker=dict(self.laptop,local=True)
        hub=dict(MAC,role='orchestrator',local=False,herdr='lead')
        compared, wrote_or_contended = threading.Event(),threading.Event()
        publisher = threading.local()
        flock = alloc.fcntl.flock
        def observed_flock(fd,operation):
            if getattr(publisher,'active',False) and operation == alloc.fcntl.LOCK_EX:
                try:
                    flock(fd,operation | alloc.fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    wrote_or_contended.set()
            return flock(fd,operation)
        read=alloc.read_quiet
        count=0
        def race(path):
            nonlocal count
            current=read(path)
            if path==sleep_path(directory):
                count+=1
                if count==2:
                    compared.set()
                    self.assertTrue(wrote_or_contended.wait(3))
            return current
        with mock.patch.dict(os.environ,{'AGENT_DELEGATED_WORKER':'0','HC_TERMINAL_ID':'t2','CODEX_THREAD_ID':sid}), \
                mock.patch.object(worker_liveness,'hc_json',return_value=dict(address='t2',created_ms=7,state='live',
                                  cwd=str(root),argv=['codex'])),mock.patch.object(alloc,'start_event_drainer'), \
                mock.patch.object(alloc,'read_registry',return_value={'machines':[hub,worker]}), \
                mock.patch.object(alloc.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'ok','')):
            self.assertTrue(alloc.capture_sleep_reference(payload))
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool, mock.patch.object(alloc,'read_quiet',side_effect=race), \
                    mock.patch.object(alloc.fcntl,'flock',side_effect=observed_flock):
                old=pool.submit(alloc.sleep_submit_status,root,sid,directory)
                self.assertTrue(compared.wait(3))
                def submit_awake():
                    publisher.active=True
                    result=alloc.capture_sleep_reference(dict(payload,prompt="I’m awake"))
                    wrote_or_contended.set()
                    return result
                new=pool.submit(submit_awake)
                self.assertEqual(old.result(timeout=4),0)
                self.assertTrue(new.result(timeout=4))
            self.assertEqual(read(sleep_path(directory))['expect'],'awake')
            self.assertEqual(alloc.sleep_submit_status(root,sid,directory),0)
            self.assertFalse((sleep_path(directory)).exists())

    def test_handover_census_real_git_and_native_argv(self):
        """Run native argument vectors, Git transfer, proven pickup and a launch-first crash against two homes."""
        import hashlib, types
        import machine_allocator as native
        import subscription_switch as switch
        import worker_launch as wl
        import boundaries
        root=Path(self.tmp.name)
        homes={host:root/host for host in ('bedroom','always-on')}
        for home in homes.values():
            home.mkdir()
        git_env=dict(os.environ,GIT_AUTHOR_NAME='Fixture',GIT_COMMITTER_NAME='Fixture',
                     GIT_AUTHOR_EMAIL='fixture@example.test',GIT_COMMITTER_EMAIL='fixture@example.test')
        real_run=subprocess.run
        def git(cwd,*cmd):
            return real_run(['git','-C',str(cwd),*map(str,cmd)],env=git_env,check=True,
                            capture_output=True,text=True).stdout.strip()
        origin=root/'project.git'
        git(root,'init','--bare',origin)
        source=homes['bedroom']/'repo'
        git(root,'init','-b','main',source)
        (source/'.gitignore').write_text('.context/\n')
        git(source,'add','.gitignore');git(source,'commit','-m','main');git(source,'remote','add','origin',origin)
        git(source,'push','-u','origin','main')
        git(source,'switch','-c','work')
        (source/'code').write_text('work');git(source,'add','code');git(source,'commit','-m','work')
        git(source,'push','-u','origin','work')
        dest=homes['always-on']/'repo'
        git(root,'clone','-b','main',origin,dest)
        source_addr='bedroom/t2'; dest_addr='always-on/t3'
        source_term=dict(address='t2',agent='codex',state='live',status='working',name='source',
                         turn=1,created_ms=17,parent='t5',cwd=str(source),labels={'profile':'example','launch_id':'source-launch'})
        source_receipt=dict(address='t2',created_ms=17,parent='t5',native_parent='t5',cwd=str(source),
                            needs='linux',provider='openai',profile='example',launch_id='source-launch',boundary='work',queue_constraints={})
        import scheduled_tasks, worker_liveness, work_queue
        scope = types.SimpleNamespace(root=str(source),session='clock-scope')
        _, ownerdir=native.event_session(source,scope.session)
        ownerdir.mkdir(parents=True)
        (ownerdir/'subscription').write_text(str(source))
        (ownerdir.parent/'observation-owner').write_text(ownerdir.name)
        (ownerdir/'observation.json').write_text(json.dumps(dict(parent='t1',birth=7,watch='unique',ended=False)))
        term={source_addr:source_term,'bedroom/t5':dict(address='t5',created_ms=11,state='live'),
              't1':dict(address='t1',created_ms=7,state='live',cwd=str(source)),
              'tc':dict(address='tc',created_ms=9,state='live',parent='t1',name='obs-unique',die_with_parent=True,
                   argv=['python3',str(Path(scheduled_tasks.__file__).resolve()),'fleet-watch',str(source),scope.session])}
        # Each remote helper reads only its own temporary native table.
        tmpbin=root/'fixture-tools';tmpbin.mkdir()
        corecmd=tmpbin/'hc'
        corecmd.write_text('#!/usr/bin/env python3\nimport json,os,sys\nfrom pathlib import Path\n'
                           "home=Path.home(); a=sys.argv[1:]\n"
                           "if a[:2]==['server','status']: print(json.dumps({'core':{'id':home.name}}))\n"
                           "elif a[0]=='get':print(json.dumps(json.loads((home/'terminals.json').read_text()).get(a[1],{})))\n"
                           "else: sys.exit(2)\n")
        corecmd.chmod(0o700)
        git_env.update(PATH=str(tmpbin)+os.pathsep+git_env['PATH'])
        crash = {'start':True,'git':True,'kill':False,'release':False}

        src_receipt=homes['bedroom']/'.agents/state/worker-launches'/(hashlib.sha256(b't2').hexdigest()+'.json')
        src_receipt.parent.mkdir(parents=True);src_receipt.write_text(json.dumps(source_receipt))
        # Only temporary homes host synthetic worker state. Remote helpers import the reviewed code.
        for home in homes.values():
            (home/'.agents').mkdir(exist_ok=True)
            (home/'.agents/bin').symlink_to(SOURCE.parent)
        held=[]
        def completed(argv,contents='',code=0):
            return subprocess.CompletedProcess(argv,code,contents if isinstance(contents,str) else json.dumps(contents),'')
        # The disposable endpoints never change their OS UID or core. Measure each
        # transport once, then return that exact native output for repeated probes.
        endpoint_results = {}
        def endpoint(kind,host):
            if (kind,host) not in endpoint_results:
                endpoint_results[kind,host]=real_run(native.ROUTE_PROBE,capture_output=True,text=True,
                                                    env=dict(git_env,HOME=str(homes[host])))
            return endpoint_results[kind,host]
        def transport(cmd,**opts):
            if cmd[0]=='ssh':
                host = next((h for n,h in [('laptop','bedroom'),('server','always-on')] if n in cmd),None)
                if cmd[-1] == 'printf %s "$HOME"':
                    return completed(cmd,str(homes[host]))
                if cmd[-1] == __import__('shlex').join(native.ROUTE_PROBE):
                    return endpoint('ssh',host)
                raise AssertionError('unexpected SSH command')
            if cmd[0]!='hc':
                return real_run(cmd,**opts)
            if cmd[1:3]==['server','status']:
                return completed(cmd,{'core':{'id':'the-hub','name':'hub'}})
            if cmd[1]=='exec':
                host=cmd[cmd.index('--on')+1]
                argv=cmd[cmd.index('--')+1:] if '--' in cmd else cmd[cmd.index('-i')+1:]
                if argv == native.ROUTE_PROBE:
                    return endpoint('native',host)
                (homes[host]/'terminals.json').write_text(json.dumps({a.rsplit('/',1)[-1]:v for a,v in term.items()
                                                                      if a.startswith(host+'/')}))
                if argv[-2:-1] and str(argv[-2]).endswith('.accepted'):
                    self.assertNotEqual((term.get(source_addr) or {}).get('created_ms'),17,'release raced original source')
                    if crash['release']:
                        crash['release']=False
                        return completed(cmd,code=1)
                if argv==['hc','ls','--all','--json']:
                    return completed(cmd,{'terminals':[dict(v,address=a.split('/')[-1]) for a,v in term.items()
                                                        if a.startswith(host+'/')]})
                if argv[0] not in ('python3','cat','test'):
                    raise AssertionError(f'native exec requires a real program, got {argv!r}')
                if '-c' in argv and switch.REMOTE_CHECKPOINT in argv and crash['git']:
                    crash['git']=False
                    argv = [arg.replace("tracking = subprocess.run", "raise SystemExit('interrupted after worktree add')\ntracking = subprocess.run")
                            if arg == switch.REMOTE_CHECKPOINT else arg for arg in argv]
                result = real_run(argv,cwd=homes[host],input=opts.get('input'),capture_output=True,text=True,
                                  env=dict(git_env,HOME=str(homes[host]),PYTHONDONTWRITEBYTECODE='1'))
                if result.returncode and any('def checkpoint_payload(' in arg for arg in argv) and not (source/'uncommitted').exists():
                    self.fail('disposable source probe failed: '+result.stderr[-900:]+' Git status: '+git(source,'status','--porcelain'))
                return result
            if cmd[1]=='get':
                addr=cmd[2]
                return completed(cmd,term.get(addr,{}),0 if addr in term else 1)
            if cmd[1]=='ls':
                return completed(cmd,{'terminals':[dict(v,address=a) for a,v in term.items()]})
            if cmd[1]=='send':
                if dest_addr in cmd:
                    self.assertEqual(cmd[2:6],['--json','--if','idle',dest_addr])
                    self.assertEqual(term[dest_addr]['status'],'idle')
                    suffix = '.cancelled' if ('cancelled' in cmd[-1] or 'completed the task' in cmd[-1]) else '.accepted'
                    self.assertTrue(Path(term[dest_addr]['cwd'],'.context/resume.md'+suffix).exists())
                    return completed(cmd,dict(turn=1,status='idle',started=True))
                assert cmd[2:6]==['--json','--if','working',source_addr]
                import re
                challenge=re.search(r'--challenge ([0-9a-f]{32})',cmd[-1])[1]
                note=source/'.context/resume.md';note.parent.mkdir(exist_ok=True);note.write_text('one exact next step')
                # Herdr queued the checkpoint behind the active turn. The worker's real
                # ack command runs on the source and stamps that next working turn.
                source_term.update(turn=2)
                (homes['bedroom']/'terminals.json').write_text(json.dumps(dict(t2=source_term)))
                rc=real_run([sys.executable,str(SOURCE.with_name('subscription_switch.py')),'sleep-ack','--birth','17',
                             '--challenge',challenge,'--note',str(note)],capture_output=True,text=True,
                             env=dict(git_env,HOME=str(homes['bedroom']),AGENT_HOME=str(homes['bedroom']/'.agents'),
                                      SUBSCRIPTION_SWITCH_HC=str(corecmd),HC_TERMINAL_ID='t2'))
                self.assertEqual(rc.returncode,0,rc.stderr)
                source_term.update(status='idle',turn=3)
                return completed(cmd,dict(turn=1,started=True,status='working'))
            if cmd[1]=='kill':
                self.assertEqual(term[cmd[2]]['turn'],3,'retiring a resumed native source')
                held.append(cmd[2]);term.pop(cmd[2])
                if crash['kill']:
                    raise work_queue.ReconcileDeadline()
                return completed(cmd)
            if cmd[1]=='run':
                if crash.pop('lost',False):
                    raise subprocess.TimeoutExpired(cmd,60)
                if crash.pop('refused',False):
                    return completed(cmd, {'error':{'kind':'spawn_failed'}},1)
                labels={k:v for i,x in enumerate(cmd) if x=='--label' for k,v in [cmd[i+1].split('=',1)]}
                term[dest_addr]=dict(address='t3',created_ms=31,turn=1,status='working',state='live',agent='codex',
                    name=cmd[cmd.index('--name')+1],parent='hub/t1',cwd=cmd[cmd.index('--cwd')+1],labels=labels)
                if crash['start']:
                    crash['start']=False
                    raise subprocess.TimeoutExpired(cmd,60)
                self.fail('duplicate native start')
            raise AssertionError(f'unhandled native vector {cmd[:4]}')
        self.laptop.update(audited_at=alloc.now(),ssh='laptop')
        self.server.update(ssh='server',subscriptions=[dict(agent='codex',boundary='work')])
        hub=dict(MAC,role='orchestrator',local=True)
        self.fleet['machines'].append(hub);alloc.write_registry(self.fleet)
        self.sleep()
        directory=root/'migrations';directory.mkdir()
        launch_real=wl.launch
        destination_admitted=False
        def launch(args, **options):
            with contextlib.ExitStack() as api:
                for name,value in [('place_worker',(0,dict(name='server',local=False), 'verified test placement')),
                        ('destination_cwd',args.cwd),('checkout_origin',str(origin)),('sync_worker_catalog',True),
                        ('connector_brief',args.brief),('launcher_path','synthetic-subscription-launcher'),
                        ('profile_env',[]),('provider_available',True),('login_problem',''),
                        ('started',(True,'')),('record_priority',None)]:
                    api.enter_context(mock.patch.object(wl,name,return_value=value))
                api.enter_context(mock.patch.object(wl,'update_admission',side_effect=lambda *a:contextlib.nullcontext(destination_admitted)))
                # In this fixture the native launcher is the sole model substitution.
                rc,res=launch_real(args,run=transport,sleep=lambda *_:None,**options)
                if not destination_admitted:
                    self.assertEqual(rc,75,res)
                    return rc,res
                self.assertEqual(rc,1,res)
                if not res.get('spawn_refused'):
                    self.assertIn('unavailable',res['error'])
                return rc,res
        with contextlib.ExitStack() as api:
            api.enter_context(mock.patch.dict(os.environ,{'HC_TERMINAL_ID':'tc','AGENT_HOME':str(root),'HOME':str(root),
                        'DECISION_LEDGER_HOME':str(root/'keys')}))
            saved_hc_json=worker_liveness.hc_json
            api.enter_context(mock.patch.object(worker_liveness,'hc_json',
                              side_effect=lambda command, run=transport, timeout=1:saved_hc_json(command,transport,timeout)))
            with mock.patch.dict(os.environ,{'HC_TERMINAL_ID':'t1','CODEX_THREAD_ID':scope.session,
                                 'CODEX_SESSION_ID':scope.session,'CLAUDE_CODE_SESSION_ID':scope.session}):
                scheduled_tasks.remember_subscription(source,scope.session,ownerdir,term['t1'])
            self.assertIsNotNone(scheduled_tasks.subscription_binding(ownerdir))
            work_queue.write([dict(label='resume this job',decision_id='claim-1',state='running',worker=source_addr,to='laptop')])

            api.enter_context(mock.patch.object(switch.quota_resume,'state',return_value=directory))
            api.enter_context(mock.patch.object(subprocess,'run',side_effect=transport))
            api.enter_context(mock.patch.object(wl,'receipt_path',side_effect=lambda a:root/('receipt-'+a.replace('/','-'))))
            api.enter_context(mock.patch.object(wl,'identity',return_value={}))
            api.enter_context(mock.patch.object(boundaries,'profile_of',return_value='example'))
            api.enter_context(mock.patch.object(boundaries,'profiles',return_value={'example':{'class':'work'}}))
            api.enter_context(mock.patch.object(native,'live_loads',return_value=(self.loads,[])))
            api.enter_context(mock.patch.object(native,'herdr_machines',return_value=[{'name':'bedroom'},{'name':'always-on'}]))
            api.enter_context(mock.patch.object(native,'schedule_outcome_scan'))
            api.enter_context(mock.patch.object(wl,'launch',side_effect=launch))
            api.enter_context(mock.patch.object(switch,'hc',side_effect=lambda *a,**kw:transport(['hc',*a])))
            api.enter_context(mock.patch.object(switch,'HANDOVER_S',float('inf')))   # these orders carry times of 1970
            api.enter_context(mock.patch.object(native,'ORDER_REACH_S',float('inf')))
            api.enter_context(mock.patch.object(switch,'HANDOVER_GAP_S',0))
            switch.record(address=source_addr, source_birth=1, step='closed', sleep_order='previous-night',pickup_verified=True)
            legacy = dict(source_receipt)
            del legacy['profile']
            src_receipt.write_text(json.dumps(legacy))
            source_term['status']='blocked'
            self.assertEqual(switch.cmd_sleep_handover(scope),75)
            self.assertFalse((homes['bedroom']/'.agents/state/quota/acks/t2').exists())
            source_term['status']='working'
            self.assertEqual(switch.cmd_sleep_handover(scope),75)  # fresh checkpoint requested
            profile_proof = json.loads(src_receipt.with_suffix('.17.profile.json').read_text())
            self.assertEqual((profile_proof['launch_id'],profile_proof['profile'],profile_proof['boundary']),
                             ('source-launch','example','work'))
            self.assertEqual(json.loads(src_receipt.read_text()),legacy)
            ack = homes['bedroom']/'.agents/state/quota/acks/t2'
            valid_ack = ack.read_text()
            ack.write_text('CHECKPOINTED obsolete /old/.context/resume.md')
            self.assertEqual(switch.cmd_sleep_handover(scope),75)
            self.assertNotIn(dest_addr,term)
            ack.write_text(valid_ack)
            source_term.update(turn=4)
            self.assertEqual(switch.cmd_sleep_handover(scope),75)
            self.assertEqual(next(iter(switch.sleep_rows(alloc.read_quiet(alloc.quiet_order_path())).values()))['step'],'asked')
            source_term.update(turn=3)
            for unverifiable in ({'needs':'macos'}, {'needs':None}, {'profile':None,'boundary':None}):
                src_receipt.write_text(json.dumps(dict(source_receipt, **unverifiable)))
                self.assertEqual(switch.cmd_sleep_handover(scope),75)
                self.assertNotIn(dest_addr,term)
                self.assertFalse(held)
            src_receipt.write_text(json.dumps(source_receipt))
            signed=ownerdir/'observation-subscription.json'
            original=signed.read_text()
            signed.write_text(json.dumps(dict(json.loads(original),birth=11)))
            self.assertEqual(switch.cmd_sleep_handover(scope),75)
            self.assertNotIn(dest_addr,term)
            signed.write_text(original)
            self.assertEqual(switch.cmd_sleep_handover(scope),75)
            order=alloc.read_quiet(alloc.quiet_order_path())
            self.assertEqual(next(iter(switch.sleep_rows(order).values()))['step'],'checkpointed')
            self.assertTrue(list((dest/'.claude/worktrees').glob('rebalance-*')))
            self.assertEqual(switch.cmd_sleep_handover(scope),75)
            self.assertEqual(next(iter(switch.sleep_rows(order).values()))['step'],'prepared')
            self.assertNotIn(dest_addr,term)
            destination_admitted=True
            original_advance = switch.advance
            def crash_admitted(row,step,**facts):
                original_advance(row,step,**facts)
                if facts.get('start_state') == 'admitted':
                    raise work_queue.ReconcileDeadline()
            with mock.patch.object(switch,'advance',side_effect=crash_admitted), self.assertRaises(work_queue.ReconcileDeadline):
                switch.cmd_sleep_handover(scope)
            self.assertNotIn(dest_addr,term)
            crash['refused'] = True
            self.assertEqual(switch.cmd_sleep_handover(scope),75)
            self.assertEqual(next(iter(switch.sleep_rows(order).values()))['start_state'],'refused')
            self.assertNotIn(dest_addr,term)
            if getattr(self,'ambiguous_start',False):
                crash['lost']=True
                for _ in range(4):
                    self.assertEqual(switch.cmd_sleep_handover(scope),75)
                unresolved=next(iter(switch.sleep_rows(order).values()))
                self.assertEqual((unresolved['step'],unresolved['retained_owner']),('launch-held',source_addr))
                self.assertNotIn(dest_addr,term)
                self.assertFalse(held)
                return
            self.assertEqual(switch.cmd_sleep_handover(scope),75)  # destination starts, no pickup yet
            order=alloc.read_quiet(alloc.quiet_order_path());row=next(iter(switch.sleep_rows(order).values()))
            self.assertIn(dest_addr,term)
            self.assertEqual(held,[])
            checkout=Path(row['target_note']).parent.parent
            self.assertEqual(git(checkout,'rev-parse','--symbolic-full-name','@{upstream}'),'refs/remotes/origin/work')
            self.assertEqual(row['step'],'launching')
            self.assertFalse(wl.receipt_path(dest_addr).exists())
            self.assertEqual(switch.cmd_sleep_handover(scope),75)
            row=next(iter(switch.sleep_rows(order).values()))
            self.assertEqual(row['step'],'awaiting-pickup')
            self.assertEqual(row['native_parent'],'hub/t1')
            self.assertEqual(row['source_supervisor'],'bedroom/t5')
            self.assertEqual(len([a for a in term if a.startswith('always-on/')]),1)
            def reconcile_clock(expected=0):
                spawn=mock.Mock()
                process=types.SimpleNamespace(Popen=spawn,DEVNULL=subprocess.DEVNULL)
                with mock.patch.object(scheduled_tasks,'subprocess',process):
                    scheduled_tasks.dispatch_subscribed_work(source,scope.session,{'watch':'unique'},100,ownerdir,{})
                spawn.assert_called_once()
                command=spawn.call_args.args[0]
                self.assertEqual(command[:3],[sys.executable,str(SOURCE.with_name('work_queue.py').resolve()),'reconcile'])
                self.assertIn('--drain-capacity',command)
                # Run the clock's emitted CLI through its normal argument parser in the disposable transport.
                with mock.patch.dict(os.environ,spawn.call_args.kwargs['env']), \
                        mock.patch.object(work_queue,'reconcile_event',return_value={'held':'no queue work'}):
                    self.assertEqual(work_queue.main(command[2:]),expected)
            def pickup():
                local=homes['always-on']/'.agents/state/worker-launches'/(hashlib.sha256(b't3').hexdigest()+'.json')
                with mock.patch.dict(os.environ,{'HC_TERMINAL_ID':'t3'}),mock.patch.object(switch,'detail',return_value=term[dest_addr]), \
                        mock.patch.object(wl,'receipt_path',return_value=local),mock.patch.object(Path,'cwd',return_value=checkout):
                    return switch.cmd_pickup(types.SimpleNamespace(note=row['target_note'],head=row['source_head'],
                         branch=row['source_branch'],launch_id=row['launch_id'],challenge=row['challenge']))
            self.assertEqual(pickup(),75)
            term[dest_addr]['status'] = 'idle'
            def change_destination_after_intent(row,step,**facts):
                original_advance(row,step,**facts)
                if step=='kill-requested':
                    git(checkout,'switch','-c','diverged-after-pickup')
            with mock.patch.object(switch,'advance',side_effect=change_destination_after_intent):
                self.assertEqual(switch.cmd_sleep_handover(scope),75)
            self.assertEqual(git(checkout,'branch','--show-current'),'diverged-after-pickup')
            self.assertFalse(held)
            self.assertEqual(native.read_parked()[0]['worker'],source_addr)
            git(checkout,'switch','work')
            if getattr(self,'cancel_before_kill',False):
                # Stop exactly after persisting closing, before the native kill-requested phase.
                original_advance=switch.advance
                def interrupt(row,step,**facts):
                    original_advance(row,step,**facts)
                    if step=='closing':
                        raise work_queue.ReconcileDeadline()
                with mock.patch.object(switch,'advance',side_effect=interrupt), self.assertRaises(work_queue.ReconcileDeadline):
                    switch.cmd_sleep_handover(scope)
                (checkout/'unique-work').write_text('preserve this edit')
                alloc.apply_sleep_order(dict(quiet=False,ordered_at=101,event_id='cancel-wake'),self.fleet,self.aliases,
                                        push=lambda *a,**k:True)
                self.assertTrue(switch.pending_sleep_handover())
                term[dest_addr]['status']='blocked'
                reconcile_clock(expected=75)
                self.assertTrue(switch.pending_sleep_handover())
                term[dest_addr]['status']='idle'
                reconcile_clock()
                self.assertFalse(switch.pending_sleep_handover())
                old=next(iter(switch.sleep_rows(order).values()))
                self.assertEqual((old['step'],old['retained_owner'],old['paused_successor']),('cancelled',source_addr,dest_addr))
                self.assertEqual(pickup(),76)
                self.assertNotIn('retirement_checks',old)
                self.assertEqual(native.read_parked()[0]['worker'],source_addr)
                self.assertTrue((checkout/'unique-work').is_file())
                self.assertFalse(held)
                return
            for bad in ({'parent':None},{'cwd':'/another-checkout'},{'created_ms':32}):
                original=dict(term[dest_addr]);term[dest_addr].update(bad)
                self.assertEqual(switch.cmd_sleep_handover(scope),75)
                self.assertFalse(held)
                term[dest_addr]=original
            term['bedroom/t5']['created_ms']=32
            self.assertEqual(switch.cmd_sleep_handover(scope),75)
            self.assertFalse(held)
            term['bedroom/t5']['created_ms']=11
            (source/'uncommitted').write_text('must survive')
            self.assertEqual(switch.cmd_sleep_handover(scope),75)
            self.assertFalse(held)
            (source/'uncommitted').unlink()
            # The old worker resumes during transfer preparation, before the final native check.
            actual_claims = work_queue.owned_claims
            def resume_source(address):
                snapshot=actual_claims(address)
                source_term.update(turn=4,status='working')
                return snapshot
            with mock.patch.object(work_queue,'owned_claims',side_effect=resume_source):
                self.assertEqual(switch.cmd_sleep_handover(scope),75)
            self.assertFalse(held)
            self.assertEqual(pickup(),75)
            self.assertEqual(native.read_parked()[0]['worker'],source_addr)
            # Independent control: restore the clean, original checkpoint. The source disappears
            # after kill, the clock is interrupted before the reply, and the release transport fails once.
            source_term.update(turn=3,status='idle')
            crash.update(kill=True,release=True)
            with self.assertRaises(work_queue.ReconcileDeadline):
                switch.cmd_sleep_handover(scope)
            self.assertEqual(pickup(),75)
            self.assertEqual(native.read_parked()[0]['worker'],source_addr)
            self.assertEqual(held,[source_addr])
            if getattr(self,'complete_after_retirement',False):
                with mock.patch.object(native,'probe_load',return_value=None), mock.patch.object(
                        work_queue,'take_next',return_value=(None,'idle: fixture',[],{})):
                    self.assertEqual(work_queue.main(['report','--worker',source_addr,'--status','done']),0)
                self.assertFalse(native.read_parked())
                crash['release']=False
                self.assertEqual(switch.cmd_sleep_handover(scope),0)
                self.assertEqual(pickup(),76)
                completed = next(iter(switch.sleep_rows(order).values()))
                self.assertEqual(completed['step'],'source-completed')
                self.assertEqual(completed['completed_claims'],[['claim-1','resume this job',None]])
                self.assertFalse(Path(str(row['target_note'])+'.accepted').exists())
                return
            if getattr(self,'wake_after_retirement',False):
                # This new shell uses the old display ID. It is outside the agent census and must survive.
                term[source_addr]=dict(address='t2',name='new-shell',agent='shell',created_ms=81,state='live')
            self.assertEqual(switch.cmd_sleep_handover(scope),75)
            self.assertEqual(next(iter(switch.sleep_rows(order).values()))['step'],'assigned')
            self.assertEqual(pickup(),75)
            if getattr(self,'wake_after_retirement',False):
                alloc.apply_sleep_order(dict(quiet=False,ordered_at=101,event_id='new-awake'),self.fleet,self.aliases,
                                        push=lambda *a,**k:True)
                self.assertTrue(switch.pending_sleep_handover())
                reconcile_clock()
            else:
                term[dest_addr]['status']='blocked'
                self.assertEqual(switch.cmd_sleep_handover(scope),75)
                self.assertIn('accepting',next(iter(switch.sleep_rows(order).values()))['held'])
                term[dest_addr]['status']='idle'
                self.assertEqual(switch.cmd_sleep_handover(scope),0)
            self.assertEqual(held,[source_addr])
            self.assertEqual(pickup(),0)
            self.assertEqual(next(iter(switch.sleep_rows(order).values()))['step'],'closed')
            assigned = native.read_parked()
            self.assertEqual([(r['worker'],r['decision_id']) for r in assigned],[(dest_addr,'claim-1')])
            _, remaining, _ = work_queue.apply_report(assigned,{},dest_addr,'done',label='resume this job',defer=True)
            self.assertFalse(remaining)
            events=[json.loads(l) for l in (root/'orchestrator-log.jsonl').read_text().splitlines()]
            self.assertEqual([r['order'] for r in events if r['t']=='sleep-handover-retired'],[order['event_id']])
            if getattr(self,'wake_after_retirement',False):
                self.assertFalse(switch.pending_sleep_handover())
                self.assertFalse(any(e.get('owners_verified') for e in events))
                return
            census=[r for r in events if r['t']=='sleep-handover-census'][-1]
            self.assertEqual((census['census'],census['verified_push_pickup'],census['remaining']),(1,1,0))
            self.assertTrue(census['owners_verified'])


    def test_ambiguous_start_retains_original_without_retry(self):
        self.ambiguous_start = True
        self.test_handover_census_real_git_and_native_argv()

    def test_source_completion_before_queue_transfer(self):
        self.complete_after_retirement = True
        self.test_handover_census_real_git_and_native_argv()

    def test_wake_cancels_pre_retirement_candidate_on_actual_clock(self):
        self.cancel_before_kill=True
        self.test_handover_census_real_git_and_native_argv()

    def test_expired_candidates_bound_uncertain_ownership(self):
        import subscription_switch as switch
        from types import SimpleNamespace
        root=Path(self.tmp.name)
        old=dict(event_id='night')
        awake=dict(event_id='wake',quiet=False)
        alloc._write_rows(alloc.quiet_order_path(),awake)
        with mock.patch.object(switch.quota_resume,'state',return_value=root), \
                mock.patch.object(switch,'retirement_route',return_value=['core',7]),mock.patch.object(switch,'hc') as calls:
            base=dict(address='bedroom/t2',source_birth=17,sleep_order='night',destination='server',
                      successor='server/t3',successor_name='paused',destination_route=['core',7],source_route=['core',7])
            switch.record(**base,step='prepared')
            expired=dict(quiet=True,event_id='night',until=0)
            self.assertTrue(switch.pending_sleep_handover(expired))
            self.assertFalse(switch.cancel_released_orders({},expired))
            self.assertEqual(next(iter(switch.sleep_rows(old).values()))['step'],'cancelled')
            calls.assert_not_called()
            switch.record(**dict(base,destination_route=['different-core',7]),step='awaiting-pickup')
            for pending in (True,True,False):
                self.assertEqual(switch.cancel_released_orders({},awake),pending)
            held=next(iter(switch.sleep_rows(old).values()))
            self.assertEqual((held['step'],held['retained_owner'],held['paused_successor']),('cancel-held','bedroom/t2','server/t3'))
            calls.assert_not_called()
            # A close journal from the previous version may already have sent kill.
            switch.record(**base,step='closing',pickup_verified=True)
            calls.return_value=SimpleNamespace(returncode=0,stdout=json.dumps({'terminals':[{'address':'t2'}]}))
            with mock.patch.object(switch,'detail',return_value=dict(address='t2',created_ms=17,state='live')):
                self.assertFalse(switch.pending_cancellations(awake))
                for pending in (True,True,False):
                    self.assertEqual(switch.finish_retirements({}),pending)
            self.assertTrue(all(c.args[0]=='exec' for c in calls.call_args_list))
            held=next(iter(switch.sleep_rows(old).values()))
            self.assertEqual((held['step'],held['retained_owner'],held['paused_successor']),('retirement-held','bedroom/t2','server/t3'))
            self.assertFalse(switch.pending_sleep_handover(awake))
            switch.record(**base,step='kill-requested',pickup_verified=True)
            with mock.patch.object(switch,'retirement_route',side_effect=switch.Held('source unavailable')):
                for pending in (True,True,False):
                    self.assertEqual(switch.finish_retirements({}),pending)
            held=next(iter(switch.sleep_rows(old).values()))
            self.assertEqual((held['step'],held['retained_owner'],held['paused_successor']),
                             ('retirement-held','bedroom/t2','server/t3'))


    def test_verified_retirement_finishes_release_after_wake(self):
        self.wake_after_retirement=True
        self.test_handover_census_real_git_and_native_argv()


class MeasuredCpuPlacement(unittest.TestCase):
    def test_observer_reports_unknown_hosts_and_measured_overload_without_dispatch(self):
        import worker_liveness
        import work_queue
        data={'machines':[MAC,LINUX]}
        with tempfile.TemporaryDirectory() as d:
            parked=Path(d)/'parked.json'
            parked.write_text('[]')
            with mock.patch.object(alloc,'read_registry',return_value=data), \
                 mock.patch.object(alloc,'parked_path',return_value=parked), \
                 mock.patch.object(worker_liveness,'hc_json',return_value={'terminals':[]}), \
                 mock.patch.object(alloc,'probe_load',side_effect=lambda m: None if m['local'] else
                                   dict(IDLE_LINUX,load_per_core=1.501,cpu_idle_percent=30)), \
                 mock.patch.object(alloc,'apply_reservations'), \
                 mock.patch.object(work_queue,'quota_hold',return_value=False), \
                 mock.patch.object(alloc,'reserve',side_effect=AssertionError('observer dispatched')):
                readings={r['part']:r for r in alloc.observation_readings(Path(d))}
                self.assertEqual(readings['fleet']['values'],dict(all_machine_signals=False,measured_machines=1,required_machines=2,queue_eligibility_complete=False))
                with mock.patch.object(alloc,'probe_load',side_effect=lambda _:dict(IDLE_LINUX,load_per_core=1.501,cpu_idle_percent=30)):
                    full={r['part']:r for r in alloc.observation_readings(Path(d))}
                self.assertTrue(full['fleet']['values']['all_machine_signals'])
                self.assertEqual(full['balancer/box']['result'],'fail')
                with mock.patch.object(alloc,'read_registry',return_value={'machines':[]}):
                    empty={r['part']:r for r in alloc.observation_readings(Path(d))}
                self.assertIsNone(empty['fleet']['values']['all_machine_signals'])
        self.assertEqual(readings['balancer/mac']['result'],'unknown')
        remote=readings['balancer/box']
        self.assertEqual(remote['result'],'fail')
        self.assertEqual([remote['values'][k] for k in ('cpu_percent','load_per_vcpu','free_ram_gib','active_tasks')],
                         [70,1.501,13,0])
        self.assertEqual(readings['queue']['values']['queued'],0)
    def test_sampler_counts_only_unassigned_verified_destination_work(self):
        import contextlib
        import worker_liveness
        import work_queue
        import worker_launch
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            root = Path(d)
            dest = root/'destination'
            dest.mkdir()
            for path in (root, dest):
                subprocess.run(['git', 'init', '-q', str(path)], check=True)
                subprocess.run(['git', '-C', str(path), 'remote', 'add', 'origin', 'fixture-source'], check=True)
            parked = root/'queue.json'
            machine = dict(LINUX, local=True)
            data = {'machines':[machine]}
            stack.enter_context(mock.patch.object(alloc, 'registry_path', return_value=root/'registry.json'))
            stack.enter_context(mock.patch.object(alloc, 'read_registry', return_value=data))
            stack.enter_context(mock.patch.object(alloc, 'parked_path', return_value=parked))
            hc = stack.enter_context(mock.patch.object(worker_liveness, 'hc_json', return_value={'terminals':[]}))
            native = stack.enter_context(mock.patch.object(alloc, 'probe_load', side_effect=lambda _: dict(
                IDLE_LINUX, cores=4, cpu_idle_percent=99, ram_sampled_at=time.time())))
            stack.enter_context(mock.patch.object(work_queue, 'provider_hold', return_value=False))
            stack.enter_context(mock.patch.object(work_queue, 'quota_hold', return_value=False))
            stack.enter_context(mock.patch.object(work_queue, 'paused', return_value=''))  # his live pause is not the fixture's
            stack.enter_context(mock.patch.object(alloc, 'reserve', side_effect=AssertionError('observation dispatched')))
            checkout = stack.enter_context(mock.patch.object(work_queue, 'checkout_origins', wraps=work_queue.checkout_origins))
            queued = dict(label='review', cwd=str(dest), project_root=d, agent='claude', agent_why='his words', boundary='work', state='queued')
            active = dict(queued,label='already assigned')
            # Explicitly held head with diverse labels, eligible work after row 128, duplicate and consumed identities.
            pending = [dict(queued,label=f'held {i}',discovery_hold='awaiting current source') for i in range(130)]
            ready = [dict(queued,label=f'candidate {i}') for i in range(150)]
            refused = [dict(queued,label='wrong pin',machine='elsewhere'), dict(queued,label='other scope',boundary='personal'),
                       dict(queued,label='wrong platform',platform='macos'), dict(queued,label='no login',agent='codex')]
            parked.write_text(json.dumps(pending + ready + refused + [ready[0],active,dict(active,state='running',worker='t6')]))
            def sample(publish=None):
                return {r['part']:r for r in alloc.observation_readings(root, publish=publish)}
            measured = sample()['balancer/box']['values']
            self.assertEqual((measured['eligible'],measured['cores'],measured['active_tasks']), (150,4,0))
            self.assertEqual(measured['assigned_tasks'], 1)
            self.assertEqual(len(measured['eligible_ids']),150)
            self.assertEqual(checkout.call_count, 2)
            # 24 Dec 2026: behind a queue pause only what an agent asked for by name stays eligible, so the clock
            # still starts it.
            whole = parked.read_text()
            named = dict(ready[1], auto_launch=True)
            parked.write_text(json.dumps([ready[0], named]))
            self.assertEqual(sample()['balancer/box']['values']['eligible'], 2)
            with mock.patch.object(work_queue, 'paused', return_value='paused until later'):
                self.assertEqual(sample()['balancer/box']['values']['eligible_ids'], [alloc.observed_task_key(named)])
                self.assertIs(work_queue.quota_hold.call_args[0][0], True)
                excepted = dict(ready[0], label='merge-2001')
                parked.write_text(json.dumps([excepted, ready[1]]))
                with mock.patch.object(work_queue, 'excepted', return_value={'2001'}):
                    self.assertEqual(sample()['balancer/box']['values']['eligible_ids'], [alloc.observed_task_key(excepted)])
            # 28 Dec 2026: what waits for a server and what holds it, for the alarm of a calm one.
            machine.update(role='worker', dedicated=True)
            big = dict(ready[2], label='held back', discovery_hold='awaiting source')
            parked.write_text(json.dumps(ready[:3] + refused + [big]))
            def waits():
                v = sample()['balancer/box']['values']
                return v.get('waiting'), v.get('held_by')
            self.assertEqual(waits(), (3, 'nothing: it has room and the queue has not started them'))
            with mock.patch.object(work_queue, 'paused', return_value='paused until later'), \
                 mock.patch.object(work_queue, 'pause_owner', return_value='pause by t9'):
                self.assertEqual(waits(), (3, 'pause by t9'), 'a pause hides no waiting work')
                with mock.patch.object(alloc, 'fill_reason', return_value='agent cap: 2 of 2'), \
                     mock.patch.object(work_queue, 'passes_pause', return_value=True):
                    self.assertEqual(waits(), (3, 'agent cap: 2 of 2'), 'a launch by name waits for the cap, not for the pause')
            with mock.patch.object(work_queue, 'quota_hold', return_value=True):
                self.assertIn('quota', waits()[1])
            with mock.patch.object(work_queue, 'provider_hold', return_value=True):
                self.assertEqual(waits(), (3, 'quota: the login it starts on is at its stop'))
            parked.write_text(json.dumps([dict(ready[0], label='merge-2001')]))
            with mock.patch.object(work_queue, 'kept_reading', return_value=dict(at=time.time(), let_through_at=0, prs={('r', str(n)): 't1' for n in range(99)})):
                self.assertIn('pull requests in work', waits()[1], 'the cap of the queue is named')
            anyone = dict(ready[0], label='names no agent')
            anyone.pop('agent')
            parked.write_text(json.dumps([anyone]))
            with mock.patch.object(work_queue, 'other_agents', return_value=['claude']), \
                 mock.patch('agent_setup.current_provider', return_value='openai'):
                self.assertEqual(waits()[0], 1, 'any provider it may use counts')
                with mock.patch.object(work_queue, 'provider_hold', side_effect=lambda agent: agent != 'claude'):
                    self.assertEqual(waits()[1], 'nothing: it has room and the queue has not started them', 'a login at its stop hands the row to the next')
                with mock.patch.object(work_queue, 'provider_hold', return_value=True):
                    self.assertEqual(waits(), (1, 'quota: the login it starts on is at its stop'))
            broken = dict(ready[0], label='broken')
            parked.write_text(json.dumps([broken] + ready[:2]))
            with mock.patch.object(work_queue, 'own_hold', side_effect=lambda r, ts, real=work_queue.own_hold: {}['x'] if r['label'] == 'broken' else real(r, ts)):
                self.assertEqual(waits()[0], 2, 'a row that raises hides itself alone')
            for refused_too in (dict(ready[0], label='no boundary', boundary=None), dict(ready[0], label='waits for facts', constraints_pending='unread')):
                parked.write_text(json.dumps([refused_too]))
                self.assertEqual(waits(), (0, None), 'what no pick would start is not counted')
            nowhere = dict(ready[0], label='no checkout there', cwd=str(dest / 'gone'), project_root=str(dest / 'gone'))
            parked.write_text(json.dumps([nowhere, ready[1]]))
            self.assertEqual(waits()[0], 1)
            with mock.patch.object(alloc, 'fill_reason', return_value='agent cap: 2 of 2'):
                self.assertEqual(waits(), (1, 'agent cap: 2 of 2'), 'without room the same rows count as with it')
                with mock.patch.object(work_queue, 'checkout_origins', side_effect=OSError):
                    self.assertEqual(waits(), (None, None), 'checkouts that were not read are no count')
            parked.write_text(json.dumps(refused + [big]))
            self.assertEqual(waits(), (0, None), 'work this server can never take is no reason to call it idle; 0 is counted')
            machine.pop('role'), machine.pop('dedicated')
            parked.write_text(whole)
            # A requeued row whose worker ended can name no project: held, it counts as queued and hides nothing else.
            unplaced = dict(label='ended worker', agent='claude', agent_why='his words', boundary='work', state='queued', discovery_hold='no done report')
            parked.write_text(json.dumps(ready + [unplaced]))
            readings = sample()
            self.assertEqual((readings['queue']['values']['queued'], readings['balancer/box']['values']['eligible']), (151,150))
            unplaced.pop('discovery_hold')
            parked.write_text(json.dumps(ready + [unplaced]))
            # It can start nowhere, so it is named and hides nothing (until 25 Dec 2026 it hid all 150).
            named = sample()['balancer/box']['values']
            self.assertEqual((named['eligible'], named['no_checkout']), (150, ['ended worker']))
            # A folder whose origin nobody can read is named too, and hides nothing (until 26 Dec 2026 it hid the machine).
            bare = Path(root).parent / 'no-origin'
            subprocess.run(['git','init','-q',str(bare)],check=True)
            parked.write_text(json.dumps(ready + [dict(ready[0], label='unread folder', cwd=str(bare), project_root=str(bare))]))
            named = sample()['balancer/box']['values']
            self.assertEqual((named['eligible'], named['eligibility_reason']), (150, 'unreadable source origin'))
            parked.write_text(json.dumps(ready))
            subprocess.run(['git','-C',str(dest),'remote','set-url','origin','fixture-other'],check=True)
            self.assertEqual(sample()['balancer/box']['values']['eligible'],0)
            subprocess.run(['git','-C',str(root),'remote','remove','origin'],check=True)
            missing_source = sample()['balancer/box']['values']
            self.assertIsNone(missing_source['eligible'])
            self.assertEqual(missing_source['eligibility_reason'], 'unreadable source origin')
            subprocess.run(['git','-C',str(root),'remote','add','origin','fixture-source'],check=True)
            # Census and target transport failures keep physical evidence, and setup excludes capacity.
            machine.update(local=False)
            with mock.patch.object(worker_launch,'targets',side_effect=ValueError('unverified route')):
                self.assertIsNone(sample()['balancer/box']['values']['eligible'])
            machine['state'] = 'setup'
            values = sample()['balancer/box']['values']
            self.assertEqual((values['admission'],values['available'],values['eligible']),('setup',False,0))
            machine.update(state='ready', local=True, _quiet_order={'quiet':True})
            with mock.patch.object(alloc,'log_rows') as cap_log:
                for inventory in ({'terminals':[]}, {}):
                    hc.return_value = inventory
                    values = sample()['balancer/box']['values']
                    self.assertEqual((values['admission'],values['available'],values['eligible']),('quiet',False,0))
                    cap = cap_log.call_args.args[0][0]
                    self.assertEqual((cap['machine'],cap['quiet'],cap['free']),('box',True,False))
                self.assertEqual(cap_log.call_count,2)
                hc.return_value = {'terminals':[]}
                machine['_quiet_order']['until'] = time.time()-1
                self.assertEqual(sample()['balancer/box']['values']['admission'],'ready')
                self.assertEqual(cap_log.call_count,2)
            machine['_quiet_order'].pop('until')
            with mock.patch.object(work_queue.alloc,'read_registry',return_value=data), \
                 mock.patch.object(work_queue.alloc,'registry_path',return_value=root/'registry.json'), \
                 mock.patch.object(work_queue.alloc,'live_loads',return_value=({'box':dict(IDLE_LINUX)},[])), \
                 mock.patch.object(work_queue.alloc,'log_rows') as cap_log:
                ts = time.time()
                claim = dict(label='unlaunched', state='running', to='box', started_at=ts)
                load = work_queue.fleet_loads({'box':machine}, [claim], ts)['box']
                cap = cap_log.call_args.args[0][0]
                self.assertEqual((cap['quiet'],cap['free'],load['reserved_workers']), (True,False,1))
            machine.pop('_quiet_order')
            native.side_effect = lambda _: {'load_per_core':1.9}
            hc.side_effect = OSError('inventory unavailable')
            parked.write_text('malformed')
            streamed = []
            readings = sample(streamed.append)
            self.assertEqual(readings['balancer/box']['result'], 'fail')
            self.assertEqual(readings['balancer/box']['values']['load_per_vcpu'],1.9)
            self.assertIsNone(readings['balancer/box']['values']['eligible'])
            self.assertEqual(readings['workers']['result'], 'unknown')
            self.assertFalse(readings['fleet']['values']['all_machine_signals'])
            self.assertIn('eligible', readings['fleet']['missing_signals']['box'])
            self.assertIn('native host', readings['fleet']['eligibility_reasons']['box'])
            self.assertTrue(any(r['part']=='balancer/box' and r['result']=='fail' for r in streamed))
            parked.unlink()
            self.assertEqual(sample()['queue']['values']['queued'],0)


    def test_sampler_journals_sparse_native_load_and_holds_admission(self):
        import worker_liveness
        host = alloc.host_platform
        with mock.patch.object(host,'_cpu_times',return_value=[10]*8), mock.patch.object(host,'swap_pages',return_value=None):
            _, idle, _ = host._linux_cpu(interval=0)
        self.assertIsNone(idle)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            registry, fixture = root/'machines.json', root/'load.json'
            machine = dict(LINUX, local=True)
            registry.write_text(json.dumps({'machines':[machine]}))
            (root/'parked.json').write_text('[]')
            order = root/'sleep-order.json'
            with mock.patch.dict(os.environ, {'AGENT_MACHINE_REGISTRY':str(registry), 'AGENT_HOST_LOAD_FIXTURE':str(fixture),
                                               'AGENT_ALLOCATOR_PROBE_FIXTURE':'', 'AGENT_HEAVY_HOLD_FILE':str(root/'hold')}), \
                 mock.patch.object(worker_liveness,'hc_json') as hc, mock.patch.object(alloc,'log_rows') as journal:
                for cpu, ram, per_core, census in ((idle,8,.2,True), (idle,8,1.9,False), (80,None,.2,True)):
                    with self.subTest(cpu=cpu, ram=ram, per_core=per_core, census=census):
                        fixture.write_text(json.dumps(dict(cores=4, cpu_idle_percent=cpu, mem_available_gib=ram,
                                                           load_per_core=per_core, ram_sampled_at=time.time())))
                        hc.return_value = {'terminals':[]} if census else {}
                        for quiet in (True, False):
                            order.write_text(json.dumps(dict(machine='box', quiet=quiet, ordered_at=1)))
                            journal.reset_mock()
                            readings = {r['part']:r for r in alloc.observation_readings(root)}
                            host_row = readings['balancer/box']
                            self.assertEqual(host_row['result'], 'fail' if per_core>1.5 else 'unknown')
                            self.assertIn('cpu_percent' if cpu is None else 'free_ram_gib',host_row['missing_signals'])
                            self.assertFalse(readings['fleet']['values']['all_machine_signals'])
                            if quiet:
                                receipt, = journal.call_args.args[0]
                                self.assertEqual((receipt['t'],receipt['machine'],receipt['quiet'],receipt['free']),
                                                 ('cap','box',True,False))
                                self.assertEqual(host_row['values']['eligible'],0)
                            else:
                                journal.assert_not_called()
                                self.assertIsNone(host_row['values']['available'])
                                self.assertIsNone(host_row['values']['eligible'])
                # Not read on his word is no gap, although the record knows its cores; a machine nobody could read stays one.
                registry.write_text(json.dumps({'machines':[dict(machine, audit=dict(os='linux', hardware=dict(cores=4)))]}))
                hc.return_value = {'terminals':[]}
                with mock.patch.object(alloc,'probe_load',return_value=None):
                    for quiet, result in ((True,'pass'), (False,'unknown')):
                        order.write_text(json.dumps(dict(machine='box', quiet=quiet, ordered_at=1)))
                        host_row = {r['part']:r for r in alloc.observation_readings(root)}['balancer/box']
                        self.assertEqual((host_row['values']['cores'], host_row['result']), (4, result), quiet)

    def test_sampler_verifies_distinct_remote_paths_in_one_connection(self):
        import shlex
        import worker_launch
        import work_queue
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            subprocess.run(['git','init','-q',d],check=True)
            subprocess.run(['git','-C',d,'remote','add','origin','fixture:source'],check=True)
            # Git resolves every existing nested directory to its real checkout. A missing
            # exact checkout can use the root only for the ordinary stalled follow-up.
            rows = []
            for i in range(137):
                cwd = root / f"directory {i} '"
                cwd.mkdir()
                rows.append(dict(label=f'task {i}', cwd=str(cwd), project_root=d, agent='claude', agent_why='his words', boundary='work'))
            rows.extend([dict(rows[0],label='missing',cwd=str(root/'absent')),
                         dict(rows[0],label='root fallback',cwd=str(root/'absent'),stalled_followup=True)])
            loads = {'box':dict(IDLE_LINUX,cores=4,cpu_idle_percent=99,active_workers=0,ram_sampled_at=time.time())}
            remote_batches = []
            real_run = subprocess.run
            def transport(argv, **kwargs):
                if argv[0] == 'ssh':
                    remote_batches.append(json.loads(kwargs['input'])['paths'])
                    return real_run(shlex.split(argv[-1]), **kwargs)
                return real_run(argv, **kwargs)
            with mock.patch.object(work_queue,'provider_hold',return_value=False), \
                 mock.patch.object(alloc, 'registry_path',return_value=root/'registry.json'), \
                 mock.patch.object(worker_launch,'targets',return_value=('box','box')) as target, \
                 mock.patch.object(worker_launch,'remote_home',return_value=str(Path.home())) as home, \
                 mock.patch.object(subprocess,'run',side_effect=transport):
                result = alloc.observed_eligible('box',rows,{'box':LINUX},loads,time.time(),None,root,time.monotonic()+35)
            self.assertEqual(result['eligible'], 138)
            self.assertEqual(len(remote_batches), 1)
            self.assertEqual(len(remote_batches[0]), 139)
            self.assertEqual((target.call_count,home.call_count),(1,1))

    def test_checkout_batch_bounds_remote_git_after_reader_loss(self):
        import shlex
        import worker_launch
        import work_queue
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            paths = [str(root/f'{i:03}') for i in range(40)]
            for path in paths:
                Path(path).mkdir()
            log = root/'calls'
            gate = root/'release'
            git = root/'git'
            git.write_text('#!' + sys.executable + '\n' + (
                'import os, sys, time\n'
                'from pathlib import Path\n'
                'p = Path(sys.argv[2])\n'
                'with open(os.environ["FIXTURE_CALLS"], "a") as f:\n'
                '    print(p.name, os.getpid(), file=f, flush=True)\n'
                'if p.name == os.environ["FIXTURE_SLOW"]:\n'
                '    end = time.monotonic() + 8\n'
                '    while not Path(os.environ["FIXTURE_GATE"]).exists() and time.monotonic() < end:\n'
                '        time.sleep(.01)\n'
                'print("fixture-source")\n'))
            git.chmod(0o700)
            env = dict(os.environ, PATH=d+os.pathsep+os.environ['PATH'], FIXTURE_CALLS=str(log),
                       FIXTURE_SLOW='000', FIXTURE_GATE=str(gate))
            with subprocess.Popen([sys.executable,'-c',work_queue.ORIGIN_BATCH], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True) as endpoint:
                try:
                    endpoint.stdin.write(json.dumps(dict(paths=paths,budget_seconds=5)))
                    endpoint.stdin.close()
                    end = time.monotonic()+4
                    while not log.exists() and time.monotonic() < end:
                        time.sleep(.01)
                    self.assertTrue(log.exists(), 'first Git read must be in flight')
                    endpoint.stdout.close()
                    gate.touch()
                    self.assertEqual(endpoint.wait(timeout=4), 0)
                    self.assertEqual([line.split()[0] for line in log.read_text().splitlines()], ['000'])
                finally:
                    if endpoint.poll() is None:
                        endpoint.kill()
                        endpoint.wait()

            # The caller deadline also applies inside a remote endpoint that survives disconnection.
            # Let the simulated transport run past its own requested timeout, as a detached peer can.
            log.unlink()
            gate.unlink()
            env['FIXTURE_SLOW'] = '001'
            rows = [dict(label=Path(path).name, cwd=path, project_root=d, boundary='work', agent='claude', agent_why='his words')
                    for path in paths]
            loads = {'box':dict(IDLE_LINUX,cores=4,cpu_idle_percent=99,active_workers=0,ram_sampled_at=time.time())}
            run = subprocess.run
            def detached(argv, **kwargs):
                if argv[0] == 'ssh':
                    argv = shlex.split(argv[-1])
                    kwargs['timeout'] = 6
                return run(argv, env=env, **kwargs)
            with mock.patch.object(work_queue,'provider_hold',return_value=False), \
                 mock.patch.object(alloc,'registry_path',return_value=root/'registry.json'), \
                 mock.patch.object(worker_launch,'targets',return_value=('box','box')), \
                 mock.patch.object(worker_launch,'remote_home',return_value=str(Path.home())), \
                 mock.patch.object(subprocess,'run',side_effect=detached):
                start = time.monotonic()
                result = alloc.observed_eligible('box', rows, {'box':LINUX}, loads, time.time(), None, root, start+2)
            self.assertLess(time.monotonic()-start, 4)
            self.assertEqual(result["eligible"], 1)  # what was read in time counts; the reason names the rest
            self.assertEqual(result['eligible_ids'],[alloc.observed_task_key(rows[0])])
            self.assertEqual(result['eligibility_reason'],'unreadable destination origin')
            calls = [line.split() for line in log.read_text().splitlines()]
            self.assertEqual([name for name, pid in calls], [root.name,'000','001'])
            with self.assertRaises(ProcessLookupError):
                os.kill(int(calls[-1][1]), 0)
            # A client timeout may bring back a partial final line. Retain the completed reply only.
            lost = subprocess.TimeoutExpired('fixture', 1, output=b'[0,"fixture-source"]\n[1,')
            response = work_queue.checkout_origins(paths, None, mock.Mock(side_effect=lost), time.monotonic()+1)
            self.assertEqual(response, dict.fromkeys(paths, None) | {paths[0]:'fixture-source'})

    @staticmethod
    def fleet():
        import copy
        fleet=[copy.deepcopy(MAC),copy.deepcopy(LINUX),machine('slow-laptop','linux',LINUX_CAPS,4,7,'shared',[WORK_CLAUDE])]
        models={}
        for m,model,physical,score in zip(fleet,('Apple M2','AMD EPYC 9355P','Intel Core i7-7500U'),(8,4,2),(2634,2629,1219)):
            m['audit']['hardware'].update(cpu_model=model,physical_cores=physical,max_mhz=3500)
            models[alloc.cpu_model_key(model)]=dict(suite='geekbench6',single_core_score=score,
                source_url='https://browser.geekbench.com/v6/cpu/123',max_mhz=3500)
            m['_cpu_models']=models
        fleet[2]['dedicated']=True
        return fleet

    @staticmethod
    def loads():
        return {'mac':dict(IDLE_MAC,cpu_idle_percent=50,swap_io_mib_s=0),
                'box':dict(IDLE_LINUX,cpu_idle_percent=60,swap_io_mib_s=0),
                'slow-laptop':dict(IDLE_LINUX,mem_available_gib=5,cpu_idle_percent=99,swap_io_mib_s=0)}

    def test_priority_replays_old_laptop_beside_faster_boxes_with_headroom(self):
        for priority in ('high','live'):
            self.assertEqual(alloc.place(self.fleet(),self.loads(),dict(task(),priority=priority))['placements'][0]['name'],'box')
            loads=self.loads();loads['mac'].update(load_per_core=1.2,cpu_idle_percent=1)
            self.assertEqual(alloc.place(self.fleet(),loads,dict(task(),priority=priority))['placements'][0]['name'],'box')

    def test_server_first_replays_vps_asus_mac_at_all_priorities(self):
        fleet = self.fleet()
        loads = self.loads()
        loads['mac'].update(load_per_core=35/8)
        loads['box'].update(load_per_core=2.2/4, cpu_idle_percent=75, cpu_busy_percent=25,
                            mem_available_gib=11, swap_used_percent=96, swap_io_mib_s=0)
        loads['slow-laptop'].update(load_per_core=9/4, load5_per_core=.4, cpu_idle_percent=20,
                                    cpu_busy_percent=80, mem_available_gib=5)
        for level in alloc.PRIORITIES:
            result = alloc.queued_placement(dict(task(), label='fix', priority=level, to='slow-laptop'), fleet, loads)
            self.assertEqual([p['name'] for p in result['placements']], ['box'])
            self.assertEqual(set(result['busy']), {'slow-laptop'})
        self.assertGreater(alloc.dedicated_slots(4, 15.6), alloc.dedicated_slots(4, 7.1))
        loads['slow-laptop']['load_per_core'] = .4
        loads['box']['load_per_core'] = 1.51
        self.assertEqual(alloc.place(fleet, loads, task())['placements'][0]['name'], 'slow-laptop')

    def test_background_and_normal_use_expected_throughput(self):
        self.assertEqual(alloc.place(self.fleet(),self.loads(),dict(task(),priority='low'))['placements'][0]['name'],'box')
        self.assertEqual(alloc.place(self.fleet(),self.loads(),task())['placements'][0]['name'],'box')
        slow=self.fleet()[2]
        self.assertEqual(alloc.cpu_speed(slow)['capacity'],2*1219/1000)  # two physical cores, not four threads

    def test_hard_guards_and_urgent_cpu_room_still_bind(self):
        for profile in ({'dedicated':True},{'cpu_budget':1,'role':'worker'}):
            fleet=self.fleet()[:2];fleet[1].update(profile)
            fleet[1]['_cpu_models']['amd epyc 9355p']['single_core_score']=3000
            loads=self.loads();loads['box'].update(cpu_idle_percent=0,load_per_core=1,load5_per_core=1)
            self.assertEqual(alloc.place(fleet,loads,dict(task(),priority='high'))['placements'][0]['name'],'mac')
        loads=self.loads();loads['mac']['swap_io_mib_s']=20;loads['box']['mem_available_gib']=.2
        self.assertEqual(alloc.place(self.fleet(),loads,dict(task(),priority='high'))['placements'][0]['name'],'slow-laptop')
        self.assertEqual(alloc.place(self.fleet(),self.loads(),dict(task(kind='ios'),priority='high'))['placements'][0]['name'],'mac')
        fleet=self.fleet();fleet[0]['runs']=['personal'];fleet[1]['runs']=['personal']
        self.assertEqual(alloc.place(fleet,self.loads(),dict(task(),priority='high'))['placements'][0]['name'],'slow-laptop')

    def test_high_big_task_keeps_strong_rule_before_single_core_speed(self):
        fleet=self.fleet();fleet[2]['_cpu_models']['intel core i7-7500u']['single_core_score']=3000
        self.assertEqual(alloc.place(fleet,self.loads(),dict(task(size='big'),priority='high'))['placements'][0]['name'],'box')

    def test_version_mixing_is_rejected_and_clock_fallback_is_labelled(self):
        fleet=self.fleet();slow=fleet[2]
        row=slow['_cpu_models']['intel core i7-7500u'];row['suite']='geekbench7'
        self.assertTrue(alloc.cpu_speed(slow)['estimated'])
        self.assertIn('clock',alloc.cpu_speed(slow)['method'])
        row['suite']='geekbench6';row['source_url']='https://browser.geekbench.com/v7/cpu/123'
        self.assertFalse(alloc.valid_cpu_score(row))
        slow['audit']['hardware']['max_mhz']=None
        self.assertIsNone(alloc.cpu_speed(slow))

    def test_default_audit_is_hardware_only_and_override_requires_suspect_evidence(self):
        import copy
        m=self.fleet()[1]
        with mock.patch.object(alloc,'probe_audit',return_value=copy.deepcopy(m['audit'])) as probe:
            self.assertTrue(alloc.audit(m));probe.assert_called_once_with(m)
        m['speed_override']=dict(method='python-cpu-duty-v1',cpu_fraction=.5,reason='placements run slower',
            cpu_model='AMD EPYC 9355P',measured_at=alloc.now())
        self.assertEqual(alloc.cpu_speed(m)['single'],2629/2000)
        m['speed_override']['reason']=''
        self.assertEqual(alloc.cpu_speed(m)['single'],2629/1000)
        m['speed_override'].update(reason='slow',measured_at='2000-01-01T00:00:00Z')
        self.assertEqual(alloc.cpu_speed(m)['single'],2629/1000)

    def test_unpinned_queue_prioritizes_fastest_window_then_slow_background(self):
        fleet=self.fleet();loads=self.loads()
        for load in loads.values(): load.update(cpu_idle_percent=95,load_per_core=.02,mem_available_gib=13)
        rows=[dict(agent='claude',agent_why='his words',boundary='work',label='bulk',state='queued',priority='low',at=1,machine=None),dict(agent='claude',agent_why='his words',boundary='work',label='P1',state='queued',priority='high',at=2,machine=None)]
        window={m['name']:dict(free_since=1000,last=1100) for m in fleet}
        picks,_,_=alloc.fill_decision(fleet,loads,rows,[],window,1130)
        self.assertEqual([(p['label'],p['to']) for p in picks],[('P1','box'),('bulk','slow-laptop')])

    def test_registry_cache_is_one_per_model_and_status_shows_score(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as raw, mock.patch.dict(os.environ,AGENT_MACHINE_REGISTRY=str(Path(raw)/'machines.json')):
            fleet=self.fleet();data=dict(machines=fleet,cpu_models=fleet[0]['_cpu_models'])
            alloc.write_registry(data)
            stored=json.loads(Path(raw,'machines.json').read_text())
            self.assertNotIn('_cpu_models',stored['machines'][0])
            read=alloc.read_registry();self.assertIs(read['machines'][0]['_cpu_models'],read['machines'][1]['_cpu_models'])
            with mock.patch.object(alloc,'read_registry',return_value=read),mock.patch.object(alloc,'sync_herdr_names',return_value=[]), \
                    mock.patch.object(alloc,'live_loads',return_value=(self.loads(),[])),mock.patch.object(alloc,'log_rows'),mock.patch.object(alloc,'read_parked',return_value=[]):
                output=io.StringIO()
                with contextlib.redirect_stdout(output): alloc.cmd_status(SimpleNamespace(json=True))
                self.assertEqual(json.loads(output.getvalue())[2]['cpu_speed']['physical_cores'],2)


    def test_clock_never_masquerades_as_gb6_without_a_conversion_reference(self):
        fleet=self.fleet()
        for row in fleet[0]['_cpu_models'].values(): row.pop('max_mhz')
        fleet[2]['_cpu_models'].pop('intel core i7-7500u')
        self.assertIsNone(alloc.cpu_speed(fleet[2]))
        self.assertEqual(alloc.place(fleet,self.loads(),dict(task(),priority='high'))['placements'][0]['name'],'box')

    def test_busy_fleet_uses_expected_throughput(self):
        fleet=self.fleet()
        fleet[2].pop('dedicated')
        loads=self.loads()
        for name,idle in (('mac',3),('box',4),('slow-laptop',1)):
            loads[name].update(cpu_idle_percent=idle,load_per_core=.5)
        for level in ('high','low'):
            self.assertEqual(alloc.place(fleet,loads,dict(task(),priority=level))['placements'][0]['name'], 'mac' if level == 'high' else 'box')


class ThroughputRegression(unittest.TestCase):
    def test_reported_placement_replay_and_worker_spread(self):
        fleet = MeasuredCpuPlacement.fleet()[1:]
        fleet[0].update(role='worker', cpu_budget=1)
        loads = {'box': dict(IDLE_LINUX, cpu_idle_percent=64.7, cpu_instant_steal_percent=21.7,
                            steal_percent=21.7, swap_io_mib_s=0, swap_total_gib=8,
                            swap_free_gib=2, active_workers=0, mem_available_gib=11.7),
                 'slow-laptop': dict(IDLE_LINUX, cpu_idle_percent=90, mem_available_gib=5,
                                    swap_io_mib_s=0, active_workers=0)}
        fast = alloc.expected_throughput(fleet[0], loads['box'])
        slow = alloc.expected_throughput(fleet[1], loads['slow-laptop'])
        self.assertGreater(fast['effective_capacity'], slow['effective_capacity'])
        for priority in ('low', 'normal', 'high'):
            result = alloc.place(fleet, loads, dict(task(), priority=priority))
            self.assertEqual(result['placements'][0]['name'], 'box')
        loads['box'].update(active_workers=4, mem_available_gib=5)
        self.assertEqual(alloc.place(fleet, loads, task())['placements'][0]['name'], 'slow-laptop')
        self.assertIsNone(alloc.budget_reason(fleet[0], dict(loads['box'],load_per_core=4.3/4)))

    def test_live_counts_aliases_and_capacity_line(self):
        fleet = [dict(LINUX, name='vps', ssh='vps-ssh', herdr='vps-live'), dict(MAC)]
        data = {'machines':fleet}
        for alias in ('vps', 'vps-ssh', 'vps-live'):
            self.assertEqual(alloc.machine_alias(data, alias)['name'], 'vps')
        counts = alloc.active_worker_counts(data, [
            dict(address='vps-live/t1',agent='codex',state='live',status='working'),
            dict(address='vps-live/t2',agent='codex',state='live',status='done'),
            dict(address='t3',agent='claude-code',state='live',status='working')])
        self.assertEqual(counts['vps'], ['vps-live/t1'])
        self.assertEqual(counts['mac'], ['t3'])
        self.assertIn('Tasks / capacity:', alloc.capacity_line(fleet, {'vps':dict(IDLE_LINUX,active_workers=1)}))


class SSHTransport(unittest.TestCase):
    def test_bad_metadata_only_refuses_its_own_machine_and_hold(self):
        bad = dict(LINUX, name='bad', ssh_options={'UserKnownHostsFile':'/missing/trust-file'})
        good = dict(LINUX, name='good', ssh='good')
        load = dict(IDLE_LINUX, cores=4, ram_gib=16)
        with mock.patch.object(alloc, '_fixture', return_value=(None, False)), \
             mock.patch.object(alloc, 'audit_stale', return_value=False), \
             mock.patch.object(alloc.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, json.dumps(load), '')) as run:
            loads, changed = alloc.live_loads({'machines':[bad,good]})
            self.assertIsNone(loads['bad'])
            sample_at=loads['good'].pop('ram_sampled_at')
            self.assertLess(abs(alloc.time.time()-sample_at),5)
            self.assertEqual(loads['good'], load)
            self.assertEqual(changed, [])
            self.assertEqual(run.call_count, 1)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop('AGENT_ALLOCATOR_PROBE_FIXTURE', None)
                self.assertFalse(alloc.push_hold(bad, {'priority':'normal'}, run=run))
                self.assertTrue(alloc.push_hold(good, {'priority':'normal'}, run=run))
            self.assertEqual(run.call_count, 2)

    def test_ambiguous_string_routes_are_rejected_without_changing_explicit_rows(self):
        one = dict(LINUX, name='shared', ssh='user@one.invalid')
        two = dict(LINUX, name='two', ssh='shared')
        with mock.patch.object(alloc, 'read_registry', return_value={'machines':[one,two]}):
            with self.assertRaisesRegex(ValueError, 'ambiguous'): alloc.ssh_argv('shared')
            self.assertEqual(alloc.ssh_argv(one)[-1], 'user@one.invalid')
            self.assertEqual(alloc.ssh_argv(two)[-1], 'shared')

    def test_no_reading_is_taken_from_a_machine_he_ordered_quiet(self):
        box = dict(LINUX, name='bed', herdr='bed', ssh='user@bed.invalid')
        ran = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '{"cores": 4}', ''))
        with mock.patch.object(alloc.subprocess, 'run', ran):
            asleep = dict(box, _quiet_order=dict(quiet=True, until=None))
            self.assertEqual((alloc.probe_load(asleep), alloc.audit(dict(asleep))), (None, False))
            ran.assert_not_called()
            for order in (dict(quiet=False), dict(quiet=True, until=1), None):  # awake, a night that is over, no order
                self.assertEqual(alloc.probe_load(dict(box, _quiet_order=order))['cores'], 4, order)
        registry = {'machines': [dict(box, _quiet_order=dict(quiet=True, until=None)), dict(LINUX, name='gone', herdr='away', runs=['none']), dict(LINUX, name='desk')]}
        self.assertEqual(alloc.left_alone(registry), {'bed': 'quiet on his order', 'gone': 'ruled out in the registry', 'away': 'ruled out in the registry'})

    def test_no_background_reader_asks_a_machine_he_ordered_quiet(self):
        # 25 Dec 2026: a new reader of where the chats work asked only for the registry's switch and reached a sleeping machine at 09:34.
        import agent_sends, connector_registry, decision_ledger, machine_allocator as alloc, work_queue as wq, worker_launch
        from types import SimpleNamespace
        desk = dict(LINUX, name='desk', local=True)
        bed, two = (dict(LINUX, name=n, herdr=n, ssh='user@%s.invalid' % n, boundary='work') for n in ('bed', 'two'))
        machines = lambda quiet: {'machines': [desk, dict(bed, _quiet_order=dict(quiet=quiet, until=None)), two]}
        asked = []
        def on_machine(on, command, run):
            asked.append(on)
            return SimpleNamespace(returncode=0, stdout=json.dumps({'t1': dict(folder='/w/a', repo='app', branch='feat/a', at=5)})
                                   if 'working-on' in command else '')
        def hc(*argv, **_):
            asked.append(argv[2])
            return 0, ''
        def identity(machine, native, run, deadline):
            asked.append(native or machine['name'])
            return (native or machine['name'], 1)
        terms = [dict(address=n + '/t1', state='live', cwd='/home/me/app') for n in ('bed', 'two')]
        spaces = SimpleNamespace(returncode=0, stdout=json.dumps(dict(spaces=[dict(id=n, folder='/w/' + n, machine=n) for n in ('bed', 'two')])))
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / '.config/agents').mkdir(parents=True)
            (Path(tmp) / '.config/agents/machines.json').write_text(json.dumps(dict(machines=[bed, two])))
            load = importlib.util.spec_from_file_location('reaper_asleep', SOURCE.with_name('session-reaper.py'))
            reaper = importlib.util.module_from_spec(load)
            load.loader.exec_module(reaper)
            def readers(quiet, ts):
                reg = machines(quiet)
                users = lambda branch: wq.branch_in_use('/w/app', branch, terms, {m['name']: m for m in reg['machines']})
                def ran(read):
                    del asked[:]
                    got = read()
                    return got, 'bed' in str(asked), 'two' in str(asked)
                with mock.patch.object(alloc, 'read_registry', return_value=reg), mock.patch.object(worker_launch, 'on_machine', on_machine), \
                        mock.patch.object(wq, 'folders_path', return_value=Path(tmp) / 'folders.json'), mock.patch.object(wq, 'log_line'), \
                        mock.patch('monitoring_only.origin_slug', return_value='o/app'), mock.patch.object(wq, 'other_repo', return_value=False), \
                        mock.patch.object(connector_registry, 'session_boundary', return_value='work'), \
                        mock.patch.object(decision_ledger.Path, 'home', return_value=Path(tmp)), mock.patch.object(alloc, 'route_identity', identity), \
                        mock.patch.object(reaper, 'hc', hc), mock.patch.object(reaper.subprocess, 'run', return_value=spaces):
                    return dict(folders=ran(lambda: wq.read_folders(terms, ts, run=object())), branch=ran(lambda: users('feat/a')),
                                other=ran(lambda: users('feat/b')), spaces=ran(lambda: reaper.stale_spaces(True)),
                                names=ran(lambda: alloc.herdr_name(two, [dict(name='bed'), dict(name='two')])),
                                sync=ran(lambda: alloc.sync_herdr_names(reg, [dict(name='two')])),
                                sends=agent_sends._remotes(), orders=decision_ledger.relay_machines(Path(tmp)))
            awake, asleep = readers(False, 1000.0), readers(True, 9000.0)
        for name in ('folders', 'branch', 'other', 'spaces', 'names', 'sync'):
            self.assertEqual((awake[name][1:], asleep[name][1]), ((True, True), False), name)
            if name != 'branch':   # there the quiet machine's stored answer is enough, so the question to the other one may be cancelled
                self.assertTrue(asleep[name][2], name)
        self.assertEqual((awake['sends'], awake['orders'], asleep['sends'], asleep['orders']), (['bed', 'two'], ['bed', 'two'], ['two'], ['two']))
        self.assertIn('bed is quiet, bed/t1 worked on it last', asleep['branch'][0])
        self.assertIsNone(asleep['other'][0], 'the branch of nobody there is free')

    def test_every_call_to_another_machine_knows_the_sleep_order(self):
        # A new reader that asks other machines has to ask `left_alone` too, or say here why it may not matter.
        import ast
        said = ('left_alone', 'quiet_active', '_quiet_order')
        given = {  # its machine comes from a caller that has asked, or from one order about that machine
            'agent_door.py': {'_elsewhere'}, 'agent_sends.py': {'_asked'}, 'claude_login.py': {'probe', 'sweep'}, 'config_land_queue.py': {'adopt'},
            'decision_ledger.py': {'_deliver'}, 'guarded_rollback.py': {'owner_elsewhere'},
            'machine_allocator.py': {'read_sleep_source', 'submit_sleep_reference', 'route_identity'},
            'session_rotate.py': {'ack_text', 'clear_ack', 'process_table', 'file_exists'},   # its hc() itself refuses a left machine
            'subscription_switch.py': {'target_receipt', 'retry_absent_start', 'write_target_stamp', 'ack_file', 'owner_receipt',
                                       'file_exists', 'cancel_released_orders'},
            'work_queue.py': {'target_inventory'},
            'worker_launch.py': {'checkout_origin', 'login_problem', 'capture_cleanup_receipt', 'registered_checkout', 'provider_available'}}
        silent = {}
        for path in sorted(SOURCE.parent.glob('*.py')):
            if path.name.endswith('.test.py'):
                continue
            text = path.read_text()
            tree = ast.parse(text)
            for top in (n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))):
                for n in ast.walk(top):
                    listed = isinstance(n, ast.List) and [getattr(e, 'value', None) for e in n.elts[:2]] == ['hc', 'exec']
                    name = isinstance(n, ast.Call) and getattr(n.func, 'attr', getattr(n.func, 'id', ''))
                    if listed or name == 'on_machine' or name == 'hc' and n.args and getattr(n.args[0], 'value', None) == 'exec':
                        if not any(w in ast.get_source_segment(text, top) for w in said):
                            silent.setdefault(path.name, set()).add(top.name)
                        break
        self.assertEqual(silent, given)

    def test_nothing_connects_to_a_machine_simon_ruled_out(self):
        out = dict(LINUX, name='box-1', herdr='box', ssh='user@box.invalid', runs=['none'])
        used = dict(LINUX, name='two', herdr='two', ssh='user@two.invalid')
        ran = mock.Mock(return_value=subprocess.CompletedProcess([], 0, 'ran', ''))
        with mock.patch.object(alloc, 'read_registry', return_value={'machines': [out, used]}):
            for target in (out, 'box-1', 'box', 'user@box.invalid'):
                with self.assertRaisesRegex(alloc.RuledOut, 'skipped: ruled out'): alloc.ssh_argv(target)
            self.assertEqual(alloc.ssh_argv('two')[-1], 'user@two.invalid')
            with mock.patch.object(alloc.subprocess, 'run', ran):
                self.assertIsNone(alloc._remote(out, '--load-json'))
                self.assertIsNone(alloc.route_identity(out, 'box', ran, time.monotonic() + 5))
                for argv in (['exec', '--on', 'box', 'true'], ['exec', '--timeout', '5', '--on=box-1', '--', 'true'],
                             ['run', '--on', 'box', 'claude'], ['put', 'box/t1', 'a'], ['kill', 'box/t1'],
                             ['get', 'box/t1', '--json'], ['read', 'box/t1b', '--lines', '0'], ['label', 'box/t1', 'a=b'],
                             ['send', '--wait', 'box/t1', 'hello'], ['send', '--json', '--', 'box/t1', 'hello'], ['wait', 'box/t1'], ['keys', 'box/t1', 'enter']):
                    got = alloc.run_hc(['hc', *argv])
                    self.assertEqual((got.returncode, got.stderr), (125, 'skipped: ruled out'), argv)
                with self.assertRaises(subprocess.CalledProcessError):
                    alloc.run_hc(['hc', 'get', 'box/t1'], check=True)
                ran.assert_not_called()
                for argv in (['exec', '--on', 'two', '--', 'echo', '--on', 'box'], ['ls', '--json'], ['kill', 't1'],
                             ['send', 't1', 'box/t1 is still there'], ['get', 'two/t1'], ['label', 't1', 'told=box/t1']):
                    self.assertEqual(alloc.run_hc(['hc', *argv]).stdout, 'ran', argv)
        with mock.patch.object(alloc, 'read_registry', side_effect=ValueError), mock.patch.object(alloc.subprocess, 'run', ran):
            self.assertEqual((alloc.run_hc(['hc', 'get', 'two/t1']).returncode, alloc.run_hc(['hc', 'get', 't1']).stdout), (125, 'ran'))

    def test_every_script_talks_to_a_terminal_through_the_gate(self):
        """A raw call here is how a ruled-out machine still got reads and messages (23 Dec 2026)."""
        verbs = 'get|read|label|send|wait|keys|interrupt|keep|rm|kill|put|attach|file'
        raw = re.compile(r"""(?<!run_hc\()(?<!_hc\()\[\s*(?:hc_bin\(\)|['"]hc['"])\s*,\s*['"](?:%s)['"]""" % verbs)
        # Each hands its list to a function that goes through run_hc: _run, _hc_quick, call, snapshot.read.
        through = {'agent_roles.py': 7, 'claude_login.py': 6, 'obligations.py': 2, 'machine_status.py': 1}
        found = {}
        for path in sorted(Path(alloc.__file__).parent.glob('*.py')):
            if not path.name.endswith('.test.py'):
                hits = len(raw.findall(path.read_text()))
                if hits:
                    found[path.name] = hits
        self.assertEqual(found, through, 'a new raw hc call: use machine_allocator.run_hc')

    def test_stable_route_retains_strict_host_identity_and_no_interactive_auth(self):
        with tempfile.TemporaryDirectory() as directory:
            known = Path(directory) / 'known-hosts'
            known.write_text('fixture trusted public key\n')
            known.chmod(0o600)
            box = dict(LINUX, ssh='worker@example.ts.net', ssh_options={
                'HostKeyAlias': 'worker', 'UserKnownHostsFile': str(known)})
            argv = alloc.ssh_argv(box, timeout=8)
            self.assertEqual(argv[-1], 'worker@example.ts.net')
            for option in ('BatchMode=yes', 'ConnectTimeout=8', 'StrictHostKeyChecking=yes',
                           'HostKeyAlias=worker', 'UserKnownHostsFile='+str(known)):
                self.assertIn(option, argv)
            with mock.patch.object(alloc, 'read_registry', return_value={'machines': [box]}):
                for alias in ('box', 'worker@example.ts.net'):
                    self.assertEqual(alloc.ssh_argv(alias, timeout=8), argv)
            with mock.patch.object(alloc.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{}', '')) as call:
                self.assertEqual(alloc._remote(box, '--load-json'), {})
                self.assertEqual(call.call_args.args[0][:-1], alloc.ssh_argv(box))
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop('AGENT_ALLOCATOR_PROBE_FIXTURE', None)
                run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
                self.assertTrue(alloc.push_hold(box, {'priority': 'normal'}, run=run))
                self.assertEqual(run.call_args.args[0][:-1], alloc.ssh_argv(box))

    def test_registry_cannot_inject_commands_or_weaken_host_key_policy(self):
        for options in ({'ProxyCommand':'sh -c bad'}, {'StrictHostKeyChecking':'no'},
                        {'BatchMode':'no'}, {'UserKnownHostsFile':'/dev/null'},
                        {'HostKeyAlias':'worker\nProxyCommand=bad'}, {'Port':'22 -oProxyCommand=bad'},
                        ['-o', 'StrictHostKeyChecking=no']):
            with self.subTest(options=options), self.assertRaises(ValueError):
                alloc.ssh_argv(dict(LINUX, ssh_options=options))
        for target in ('-oProxyCommand=bad', 'worker;bad', 'worker bad', 'worker\nbad'):
            with self.subTest(target=target), self.assertRaises(ValueError):
                alloc.ssh_argv(dict(LINUX, ssh=target))

    def test_private_trust_file_must_exist_and_be_owned_without_shared_write(self):
        with tempfile.TemporaryDirectory() as directory:
            known = Path(directory) / 'known-hosts'
            box = dict(LINUX, ssh_options={'UserKnownHostsFile': str(known)})
            with self.assertRaises(ValueError): alloc.ssh_argv(box)
            known.write_text('fixture trusted public key\n')
            known.chmod(0o666)
            with self.assertRaises(ValueError): alloc.ssh_argv(box)
            known.chmod(0o600)
            self.assertIn('UserKnownHostsFile='+str(known), alloc.ssh_argv(box))


class HardFilters(unittest.TestCase):
    def test_full_swap_warns_without_low_available_memory(self):
        load = dict(IDLE_LINUX, swap_total_gib=8.0, swap_free_gib=33 / 1024)
        self.assertIsNone(alloc.thrash_reason(load, dict(LINUX, dedicated=True)))
        self.assertTrue(alloc.place([LINUX], {'box': load}, task())['placements'])
        self.assertIn('available RAM', alloc.thrash_reason(dict(load, mem_available_gib=.1), LINUX))
        for change in ({'swap_free_gib': 1.0}, {'swap_total_gib': 0},
                       {'swap_total_gib': None}, {'swap_free_gib': None}):
            self.assertIsNone(alloc.thrash_reason(dict(load, **change), LINUX))

    def test_stale_swap_with_normal_pressure_is_go(self):
        # 2026-12-16: 24 GiB Mac, memory_pressure 54% free, kernel level normal, 6.5 GiB available, swap 9.6/11 GiB
        # (88%) left over from an earlier squeeze. A swap-percent line deferred heavy work here for over 2 hours.
        today = dict(IDLE_MAC, cpu_idle_percent=60, load_per_core=0.9, ram_gib=24, mem_available_gib=6.5,
                     memory_pressure_level=1, swap_io_mib_s=0.2, swap_total_gib=11.0, swap_free_gib=1.4)
        self.assertIsNone(alloc.thrash_reason(today, MAC))
        self.assertIsNone(alloc.busy_reason(MAC, today))
        self.assertTrue(alloc.place([MAC], {'mac': today}, task(boundary='personal'))['placements'])
        self.assertIsNone(alloc.thrash_reason(dict(today, swap_free_gib=0.3), MAC))  # 97% swap, still normal

    def test_real_thrash_defers(self):
        # 2026-12-15: the same Mac at load 240-350 with kernel pressure warn, 17.7/18 GiB swap.
        thrash = dict(IDLE_MAC, cpu_idle_percent=60, load_per_core=300 / 8, ram_gib=24, mem_available_gib=1.5,
                      memory_pressure_level=2, swap_io_mib_s=0.5, swap_total_gib=18.0, swap_free_gib=0.3)
        self.assertIsNone(alloc.thrash_reason(thrash, MAC))  # it states its level: warn and little RAM refuse nothing
        critical = dict(thrash, memory_pressure_level=4)
        self.assertEqual(alloc.place([MAC], {'mac': critical}, task(boundary='personal'))['placements'], [])
        unread = dict(thrash, memory_pressure_level=None, load_per_core=1)  # no level: the measured lines apply
        self.assertIn('available RAM 1.5', alloc.thrash_reason(unread, MAC))
        self.assertIn('swap paging', alloc.thrash_reason(dict(unread, mem_available_gib=6.5, swap_io_mib_s=9.0), MAC))
        linux = dict(IDLE_LINUX, ram_gib=16, mem_available_gib=6, psi_memory_some10=35.0,
                     swap_total_gib=8.0, swap_free_gib=0.5)
        self.assertIn('PSI', alloc.thrash_reason(linux, LINUX))
        self.assertIsNone(alloc.thrash_reason(dict(linux, psi_memory_some10=0.0), LINUX))

    def test_mac_pressure_pauses_heavy_admission(self):
        measured = {'mem_available_gib': 5.4, 'swap_io_mib_s': 0.6}
        self.assertIn('pressure critical', alloc.thrash_reason(dict(measured, memory_pressure_level=4), MAC))
        self.assertIn('pressure critical', alloc.thrash_reason({'memory_pressure_level': 4}, MAC))
        for reading in ({'memory_pressure_level': 2}, dict(measured, memory_pressure_level=2, swap_io_mib_s=4.0),
                        dict(measured, memory_pressure_level=2, mem_available_gib=3.9)):
            self.assertIsNone(alloc.thrash_reason(reading, MAC))
        self.assertIsNone(alloc.thrash_reason({'memory_pressure_level': 1}, MAC))

    def test_warn_with_ram_and_no_paging_is_go(self):
        # 2026-12-21/22: 24 GiB Mac at kernel warn, 5.2-5.4 GiB available, 39-44% free, 0.6 MiB/s paging. Warn alone
        # refused a walk boot twice (~1 h each) and a simulator claim.
        today = dict(IDLE_MAC, cpu_idle_percent=60, load_per_core=0.9, ram_gib=24, mem_available_gib=5.4,
                     memory_pressure_level=2, swap_io_mib_s=0.6, swap_total_gib=7.0, swap_free_gib=1.5)
        self.assertIsNone(alloc.thrash_reason(today, MAC))
        self.assertIsNone(alloc.thrash_reason(dict(today, swap_io_mib_s=None), MAC))  # paging unmeasured, RAM read
        self.assertTrue(alloc.place([MAC], {'mac': today}, task(boundary='personal'))['placements'])

    def test_ios_task_on_linux_only_fleet_is_refused_with_a_reason(self):
        result = alloc.place([LINUX], {'box': IDLE_LINUX}, task(kind='ios'))
        self.assertEqual(result['placements'], [])
        self.assertIn('Mac host', result['refused']['box'])

    def test_ios_task_goes_to_the_mac(self):
        result = alloc.place([MAC, LINUX], {'mac': IDLE_MAC, 'box': IDLE_LINUX}, task(kind='ios'))
        self.assertEqual([p['name'] for p in result['placements']], ['mac'])

    def test_work_machine_never_runs_personal_tasks(self):
        result = alloc.place([LINUX], {'box': IDLE_LINUX}, task(boundary='personal'))
        self.assertIn('work machine does not run personal tasks', result['refused']['box'])

    def test_personal_machine_runs_work_tasks_with_a_work_login(self):
        result = alloc.place([MAC], {'mac': IDLE_MAC}, task(boundary='work'))
        self.assertEqual([p['name'] for p in result['placements']], ['mac'])

    def test_subscription_never_crosses_boundary(self):
        personal_only = machine('p', 'linux', LINUX_CAPS, 8, 32, 'personal', [PERSONAL_CLAUDE])
        result = alloc.place([personal_only], {'p': IDLE_LINUX}, task(boundary='work'))
        self.assertIn('no work claude login', result['refused']['p'])

    def test_shared_machine_runs_both_when_it_holds_both_logins(self):
        shared = machine('s', 'linux', LINUX_CAPS, 8, 32, 'shared', [WORK_CLAUDE, PERSONAL_CLAUDE])
        for boundary in ('work', 'personal'):
            with self.subTest(boundary=boundary):
                self.assertEqual(alloc.place([shared], {'s': IDLE_LINUX}, task(boundary))['placements'][0]['name'], 's')

    def test_runs_narrows_the_default(self):
        no_work = machine('n', 'linux', LINUX_CAPS, 8, 32, 'personal', [WORK_CLAUDE], runs=['personal'])
        self.assertIn('does not run work', alloc.place([no_work], {'n': IDLE_LINUX}, task())['refused']['n'])

    def test_runs_never_widens_a_work_machine_to_personal(self):
        widened = machine('w', 'linux', LINUX_CAPS, 8, 32, 'work', [PERSONAL_CLAUDE], runs=['personal'])
        self.assertIn('does not run personal', alloc.place([widened], {'w': IDLE_LINUX}, task('personal'))['refused']['w'])

    def test_a_profiles_own_login_on_this_machine_places_its_work_here_only(self):
        import boundaries
        hub = machine('hub', 'linux', LINUX_CAPS, 8, 32, 'shared', [WORK_CLAUDE], local=True)
        away = machine('away', 'linux', LINUX_CAPS, 8, 32, 'shared', [WORK_CLAUDE])
        spent = {'claude': {'seven_day': {'pct': 100.0, 'resets_at': 4102444800}}}
        with mock.patch.object(boundaries, 'own_login_classes', return_value=['personal']):
            result = alloc.place([hub, away], {'hub': IDLE_LINUX, 'away': IDLE_LINUX}, task('personal'))
            self.assertEqual([p['name'] for p in result['placements']], ['hub'])
            self.assertIn('no personal claude login', result['refused']['away'])
            self.assertIn('no personal codex login', alloc.place([hub], {'hub': IDLE_LINUX},
                          task('personal', agent='codex'))['refused']['hub'])
            with mock.patch('subscription_balance.machine_stop', return_value='spent'):
                load = dict(IDLE_LINUX, accounts=spent)
                self.assertIsNone(alloc.account_reason(load, task('personal'), hub),
                                  'the default login\'s meter says nothing about the profile\'s own login')
                self.assertEqual(alloc.account_reason(load, task('work'), hub), 'spent')
                self.assertEqual(alloc.account_reason(load, task('personal'), away), 'spent')

    def test_placement_names_the_login_to_start_with(self):
        result = alloc.place([MAC], {'mac': IDLE_MAC}, task(boundary='work'))
        self.assertEqual(result['placements'][0]['login'], {'agent': 'claude', 'boundary': 'work'})

    def test_a_saturated_machine_moves_an_eligible_task_when_it_saves_time(self):
        hot = {'load_per_core': 6.0, 'load5_per_core': 5.0, 'mem_available_gib': None, 'steal_percent': None, 'agents': 9}
        loads = {'mac': hot, 'box': dict(IDLE_LINUX, load5_per_core=0.1)}
        moved = alloc.move_decision([MAC, LINUX], loads, task(), 'mac', remaining_s=1800, handoff_s=300)
        self.assertTrue(moved['move'])
        self.assertEqual(moved['to'], 'box')
        self.assertLess(moved['move_s'], moved['stay_s'])
        short = alloc.move_decision([MAC, LINUX], loads, task(), 'mac', remaining_s=60, handoff_s=300)
        self.assertFalse(short['move'])  # the handoff costs more than the squeeze
        burst = dict(hot, load5_per_core=0.4)
        self.assertFalse(alloc.move_decision([MAC, LINUX], dict(loads, mac=burst), task(), 'mac', 1800)['move'])
        self.assertIn('pinned', alloc.move_decision([MAC, LINUX], loads, task(), 'mac', 1800, pinned='holds a simulator')['reason'])
        ios = alloc.move_decision([MAC, LINUX], loads, task(kind='ios'), 'mac', 1800)
        self.assertFalse(ios['move'])  # the Linux box cannot run the iOS simulator
        self.assertIn('no other eligible machine', ios['reason'])

    def test_balance_places_at_dispatch_steals_queued_work_and_lets_running_work_finish(self):
        hot = {'load_per_core': 6.0, 'load5_per_core': 5.0, 'mem_available_gib': None, 'steal_percent': None, 'agents': 9}
        loads = {'mac': hot, 'box': dict(IDLE_LINUX, load5_per_core=0.1)}
        # a dispatch to an overloaded machine goes to the idle one
        self.assertEqual(alloc.place([MAC, LINUX], loads, task())['placements'][0]['name'], 'box')
        # a queued task moves when its machine overloads
        queued = alloc.balance_decision([MAC, LINUX], loads, task(), 'mac', 'queued', remaining_s=600)
        self.assertTrue(queued['move'])
        self.assertEqual(queued['to'], 'box')
        # a running task without a clean checkpoint stays, whatever the load
        running = alloc.balance_decision([MAC, LINUX], loads, task(), 'mac', 'running', remaining_s=3600,
                                         checkpoint_clean=False, saturated_for_s=1200)
        self.assertFalse(running['move'])
        self.assertIn('let it finish', running['reason'])
        # a long running task at a clean checkpoint on a long-saturated source moves
        ready = alloc.balance_decision([MAC, LINUX], loads, task(), 'mac', 'running', remaining_s=3600,
                                       checkpoint_clean=True, saturated_for_s=1200, handoff_s=300, setup_s=0, rebuild_s=0)
        self.assertTrue(ready['move'])
        # a pinned or Mac-only queued task never leaves
        self.assertFalse(alloc.balance_decision([MAC, LINUX], loads, task(kind='ios'), 'mac', 'queued', 600)['move'])

    def test_rebalance_observes_only_accepted_migrations_and_keeps_queue_open(self):
        hot = dict(IDLE_MAC, load_per_core=6, load5_per_core=5)
        data = {'machines': [MAC, LINUX]}
        running = ['--from', 'mac', '--label', 'fix', '--boundary', 'work', '--agent', 'claude',
                   '--state', 'running', '--remaining-s', '3600', '--checkpoint-clean',
                   '--saturated-for-s', '1200', '--handoff-s', '20', '--setup-s', '20',
                   '--rebuild-s', '10', '--priority', 'high']

        def run(args):
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                status = alloc.main(args)
            return status, json.loads(stream.getvalue())

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                'AGENT_ORCHESTRATOR_LOG': str(Path(tmp) / 'log.jsonl'),
                'AGENT_MACHINE_REGISTRY': str(Path(tmp) / 'registry.json')}), mock.patch.object(
                    alloc, 'read_registry', return_value=data), mock.patch.object(
                    alloc, 'live_loads', side_effect=lambda _: ({'mac': dict(hot), 'box': dict(IDLE_LINUX)}, [])):
            self.assertEqual(run(['rebalance', '--event', 'idle'])[1]['load_before']['mac']['load_per_core'], 6)
            self.assertEqual(run(['rebalance', *running, '--setup-s', '20000'])[0], 1)
            self.assertEqual(run(['rebalance', *running, '--kind', 'ios'])[0], 1)
            self.assertEqual(run(['rebalance', *running, '--boundary', 'personal'])[0], 1)
            status, decision = run(['rebalance', *running])
            self.assertEqual(status, 0)
            self.assertGreater(decision['predicted_load_after']['box']['load_per_core'],
                               decision['load_before']['box']['load_per_core'])
            loads = {'mac': dict(hot), 'box': dict(IDLE_LINUX)}
            pick = lambda placed, at=loads, **kw: alloc.log_queued_placement(  # noqa: E731
                dict(label='x'), dict(placements=placed, refused={}, busy={'mac': 'load 6'}), data['machines'], at, **kw)
            chosen, empty = pick([dict(name='box')]), pick([])
            self.assertEqual((sorted(chosen['load_before']), sorted(chosen['predicted_load_after'])), (['box', 'mac'], ['box']))
            self.assertEqual((sorted(empty['load_before']), empty['predicted_load_after'], empty['busy']),
                             (['box', 'mac'], {}, {'mac': 'load 6'}), 'nothing was placed, so no load changes')
            again, moved = pick([], first=empty), pick([], dict(loads, mac=dict(hot, load_per_core=7)), first=empty)
            self.assertEqual((again['load_from'], 'load_before' in again), (empty['decision_id'], False))
            self.assertEqual((moved['load_before']['mac']['load_per_core'], 'load_from' in moved), (7, False),
                             'a new reading is always written out')
            self.assertEqual(run(['should-move', *running])[0], 0)
            key = ['--decision-id', decision['decision_id']]
            with self.assertRaisesRegex(SystemExit, 'accepted migration'):
                run(['rebalance-finish', *key, '--actual-s', '10'])
            self.assertEqual(run(['rebalance-accept', *key])[0], 0)
            self.assertIn('waiting for completion', run(['should-move', *running])[1]['reason'])
            self.assertEqual(run(['rebalance-finish', *key, '--actual-s', '20000'])[0], 0)
            self.assertIn('observed total', run(['rebalance', *running])[1]['reason'])
            self.assertEqual(run(['rebalance', '--label', 'next', '--boundary', 'work', '--agent', 'claude'])[0], 0)
            for invalid in ('nan', 'inf', '-1'):
                with self.assertRaises(ValueError):
                    alloc.duration(invalid)

    def test_split_only_independent_long_slices(self):
        long_ = [{'name': 'a', 'files': ['x.py'], 'est_s': 1200}, {'name': 'b', 'files': ['y.py'], 'est_s': 1500}]
        self.assertTrue(alloc.split_decision(long_)['split'])
        shared = [dict(long_[0]), dict(long_[1], files=['x.py'])]
        self.assertIn('share files', alloc.split_decision(shared)['reason'])
        short = [dict(long_[0]), dict(long_[1], est_s=300)]
        self.assertFalse(alloc.split_decision(short)['split'])

    def test_roles_need_exactly_one_orchestrator_and_show_prints_them(self):
        one = {'machines': [dict(MAC, role='orchestrator', local=True), dict(LINUX, role='worker')]}
        self.assertEqual(alloc.validate_roles(one), '')
        self.assertEqual(alloc.this_role(one), 'orchestrator')
        none = {'machines': [dict(MAC, role='worker'), dict(LINUX, role='worker')]}
        self.assertIn('found 0', alloc.validate_roles(none))
        two = {'machines': [dict(MAC, role='orchestrator'), dict(LINUX, role='orchestrator')]}
        self.assertIn('found 2', alloc.validate_roles(two))
        self.assertIn('no role', alloc.validate_roles({'machines': [dict(MAC)]}))
        with mock.patch.object(alloc, 'read_registry', return_value=one):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(alloc.cmd_show(None), 0)
        self.assertRegex(out.getvalue(), r'orchestrator')
        self.assertRegex(out.getvalue(), r'worker')

    def test_placement_reports_the_live_load_it_was_picked_at(self):
        result = alloc.place([MAC], {'mac': IDLE_MAC}, task(), count=2)
        self.assertEqual(result['placements'][0]['load_per_core'], IDLE_MAC['load_per_core'])
        self.assertGreater(result['placements'][1]['load_per_core'], IDLE_MAC['load_per_core'])  # after the reserve

    def test_unreachable_machine_is_refused(self):
        self.assertEqual(alloc.place([LINUX], {'box': None}, task())['refused']['box'], 'unreachable')


class SetupBeforeWork(unittest.TestCase):
    """Simon, 2026-12-11: "i cant believe you didnt setup asus fully first then once fully capable added normal tasks
    to ti". A machine in setup takes only setup jobs; regular work waits for every verify row to pass."""

    def setUp(self):
        self.box = dict(LINUX, state='setup')

    def test_regular_task_on_a_setup_machine_is_refused(self):
        result = alloc.place([self.box], {'box': IDLE_LINUX}, task())
        self.assertEqual(result['placements'], [])
        self.assertIn('machine in setup', result['refused']['box'])

    def test_unmarked_machine_counts_as_setup(self):
        box = {k: v for k, v in LINUX.items() if k != 'state'}
        self.assertIn('machine in setup', alloc.place([box], {'box': IDLE_LINUX}, task())['refused']['box'])

    def test_regular_task_goes_to_the_ready_machine_instead(self):
        result = alloc.place([MAC, self.box], {'mac': IDLE_MAC, 'box': IDLE_LINUX}, task())
        self.assertEqual([p['name'] for p in result['placements']], ['mac'])

    def test_setup_job_places_on_the_setup_machine(self):
        result = alloc.place([self.box], {'box': IDLE_LINUX}, dict(task(), setup=True))
        self.assertEqual([p['name'] for p in result['placements']], ['box'])

    def test_pass_table_with_a_failing_or_partial_row_is_not_ready(self):
        table = ('| Row | Verdict | Evidence |\n|---|---|---|\n| 1 CI gate list | PARTIAL | admin-unit OOM |\n'
                 '| 2 Agent e2e | PASS | ok |\n| 4b Config suite | FAIL (5) | 5 fail |\n'
                 '| 6 Load | PASS on steal, FAIL on memory | OOM |\n')
        self.assertEqual(len(alloc.failing_rows(table)), 3)

    def test_all_pass_table_has_no_failing_rows(self):
        table = '| Row | Verdict | Evidence |\n|---|---|---|\n| 1 | PASS | a |\n| 2 | PASS | b |\n'
        self.assertEqual(alloc.failing_rows(table), [])


class LoadAndCapacity(unittest.TestCase):
    def test_overloaded_machine_takes_no_task(self):
        result = alloc.place([MAC, LINUX], {'mac': BUSY_MAC, 'box': IDLE_LINUX}, task())
        self.assertEqual(result['placements'][0]['name'], 'box')
        self.assertIn('per core over 1.5', result['busy']['mac'])  # past its cores: ranked behind the free server

    def test_a_machine_over_its_limit_is_never_offered_as_free(self):
        rows = alloc.capacity_rows([dict(MAC, audit=MAC.get('audit') or {'os': 'darwin'}), dict(LINUX, audit=LINUX.get('audit') or {'os': 'linux'})],
                                   {'mac': dict(BUSY_MAC, swap_io_mib_s=10.0), 'box': IDLE_LINUX}, [])
        self.assertEqual({r['machine']: (r['over'], r['free']) for r in rows}['mac'], (True, False))
        self.assertFalse([r for r in rows if r['over'] and r['free']])

    def test_both_saturated_without_thrash_still_places_on_the_least_saturated(self):
        # Simon 2026-12-02: "it would be fine for both the computers to be maxed out" - queue only on thrash
        mac = dict(IDLE_MAC, cpu_idle_percent=5, swap_io_mib_s=0.0)
        box = dict(IDLE_LINUX, cpu_idle_percent=3, psi_memory_some10=0.0)  # worker full: under worker_full_idle_percent
        result = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, task())
        self.assertEqual(result['placements'][0]['name'], 'mac')  # both past their lines: more CPU left wins
        self.assertTrue(result['saturated'])
        self.assertEqual(set(result['busy']), {'mac', 'box'})
        thrash = alloc.place([MAC, LINUX], {'mac': dict(mac, swap_io_mib_s=10.0), 'box': dict(box, mem_available_gib=1)}, task())
        self.assertEqual(thrash['placements'], [])  # both past the throughput peak: queue

    def test_a_saturated_mac_and_an_idle_server_send_the_next_three_to_the_server(self):
        mac = dict(IDLE_MAC, cpu_idle_percent=5, swap_io_mib_s=0.0, load_per_core=3.0)
        box = dict(IDLE_LINUX, cpu_idle_percent=92, mem_available_gib=12)
        result = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, task(), count=3)
        self.assertEqual([p['name'] for p in result['placements']], ['box', 'box', 'box'])

    def test_remote_first_a_linux_task_goes_to_a_busy_server_while_the_mac_is_idle(self):
        # 2026-12-02: the Mac orchestrator hit load 586 while the server sat near 1 per core; a web e2e ran on the Mac
        box = dict(IDLE_LINUX, cpu_idle_percent=10, psi_memory_some10=0.0)  # 90% CPU: past the busy line, still filling
        mac = dict(IDLE_MAC, cpu_idle_percent=95, swap_io_mib_s=0.0)
        result = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, task())
        self.assertEqual(result['placements'][0]['name'], 'box')
        self.assertFalse(result['spill'])
        self.assertFalse(result['placements'][0]['orchestrator'])

    def test_remote_first_an_ios_native_task_stays_on_the_mac(self):
        result = alloc.place([MAC, LINUX], {'mac': dict(IDLE_MAC, cpu_idle_percent=95), 'box': IDLE_LINUX},
                             dict(task(kind='ios'), stage='native'))
        self.assertEqual(result['placements'][0]['name'], 'mac')
        self.assertFalse(result['spill'])  # no worker was eligible, so this is not a spill

    def test_remote_first_spills_to_the_mac_when_the_server_thrashes_or_is_full(self):
        mac = dict(IDLE_MAC, cpu_idle_percent=80, swap_io_mib_s=0.0)
        for box, why in ((dict(IDLE_LINUX, cpu_idle_percent=60, psi_memory_some10=41), 'memory stall'),
                         (dict(IDLE_LINUX, cpu_idle_percent=2), 'worker full')):
            with self.subTest(why=why):
                result = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, task())
                self.assertEqual(result['placements'][0]['name'], 'mac')
                self.assertTrue(result['spill'])
                self.assertIn(why, result['busy']['box'])

    def test_remote_first_fills_the_server_then_the_mac_up_to_100_with_no_extra_cap(self):
        # Simon 2026-12-02: "There shouldn't be a cap ... still allow it to be to 100"; only thrash stops the Mac
        box = dict(IDLE_LINUX, cpu_idle_percent=60, mem_available_gib=60)
        mac = dict(IDLE_MAC, cpu_idle_percent=90, swap_io_mib_s=0.0, mem_available_gib=None)
        result = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, task(), count=12)
        names = [p['name'] for p in result['placements']]
        first_mac = names.index('mac')
        self.assertEqual(names[:first_mac], ['box'] * first_mac)  # server fills first (4 cores: 25% each, 60 -> 0)
        self.assertGreaterEqual(first_mac, 2)
        for p in result['placements']:
            if p['orchestrator'] and p['tier'] == 1:
                # while the server still had room, the Mac never took work: every Mac spill came after the server filled
                self.assertTrue(all(n == 'box' for n in names[:first_mac]))
        self.assertGreaterEqual(names.count('mac'), 6)  # the Mac goes past 70% busy: no reserve cap
        thrash = alloc.place([MAC, LINUX], {'mac': dict(mac, swap_io_mib_s=10.0), 'box': dict(box, cpu_idle_percent=0)},
                             task(), count=3)
        self.assertEqual([p['name'] for p in thrash['placements']], ['box'] * 3)  # a thrashing Mac takes nothing

    def test_audit_lists_the_server_browser_and_a_playwright_task_goes_there(self):
        box = machine('box', 'linux', dict(LINUX_CAPS, playwright=True, **{'headless-browser': True}), 4, 16, 'work',
                      [WORK_CLAUDE])
        loads = {'mac': dict(IDLE_MAC, cpu_idle_percent=95), 'box': dict(IDLE_LINUX, cpu_idle_percent=50)}
        rows, flags = alloc.balance_audit([MAC, box], loads, [])
        self.assertIn('playwright', next(r for r in rows if r['name'] == 'box')['capabilities'])
        result = alloc.place([MAC, box], loads, task(kind='web-e2e'))
        self.assertEqual(result['placements'][0]['name'], 'box')
        mac = machine('mac', 'macos', dict(MAC_CAPS, chrome=True, **{'headless-browser': True}), 8, 24, 'personal',
                      [WORK_CLAUDE, PERSONAL_CLAUDE], local=True)
        bare = alloc.place([mac, LINUX], loads, task(kind='web-e2e'))  # a server with no browser: refused, Mac runs it
        self.assertIn('headless browser', bare['refused']['box'])
        self.assertEqual(bare['placements'][0]['name'], 'mac')

    def test_a_server_task_needing_a_prod_read_stays_on_the_server_and_brokers_the_read(self):
        mac = dict(MAC, audit=dict(MAC['audit'], inventory={'connectors': ['work:supabase.read'], 'logins': ['gh'],
                                                            'browser_profiles': None}))
        loads = {'mac': dict(IDLE_MAC, cpu_idle_percent=95), 'box': dict(IDLE_LINUX, cpu_idle_percent=60)}
        result = alloc.place([mac, LINUX], loads, dict(task(), needs=['connector:supabase.read', 'browser-session:read']))
        self.assertEqual(result['placements'][0]['name'], 'box')
        self.assertEqual(result['placements'][0]['broker'], ['connector:supabase.read', 'browser-session:read'])
        # a login the task must ACT with (push, open a PR) is never brokered: it runs where the login is
        acts = alloc.place([mac, LINUX], loads, dict(task(), needs=['login:gh']))
        self.assertEqual(acts['placements'][0]['name'], 'mac')
        self.assertIn('login:gh', acts['refused']['box'])
        reads = alloc.place([mac, LINUX], loads, dict(task(), needs=['login:gh:read']))
        self.assertEqual(reads['placements'][0]['broker'], ['login:gh:read'])
        # a capability need is never brokered: a docker-only task with no docker on the server goes to the Mac
        docker = alloc.place([mac, LINUX], loads, dict(task(), needs=['docker']))
        self.assertIn('docker', docker['refused']['box'])
        # nobody holds the connector: refused everywhere, never silently brokered
        none = alloc.place([mac, LINUX], loads, dict(task(), needs=['connector:stripe.read']))
        self.assertEqual(none['placements'], [])

    def test_balance_audit_flags_linux_work_on_the_mac_while_the_server_has_room(self):
        # 2026-12-02 22:06: a web Playwright e2e ran on the Mac while the server sat near idle
        loads = {'mac': dict(IDLE_MAC, cpu_idle_percent=10), 'box': dict(IDLE_LINUX, cpu_idle_percent=80)}
        procs = [('chrome-headless-shell', 140.0), ('node', 300.0), ('Xcode', 90.0)]
        queued = [{'name': 'mac', 'task': task(), 'label': 'web build'}]
        _, flags = alloc.balance_audit([MAC, LINUX], loads, procs, queued)
        self.assertTrue(any(f.startswith('MISPLACED: chrome-headless-shell') for f in flags), flags)
        self.assertFalse(any('node' in f or 'Xcode' in f for f in flags))  # names only; node is too generic
        self.assertIn('MOVE QUEUED: web build from mac to box (worker has room)', flags)
        # a full Mac with nothing named still gets flagged while the server has room
        _, plain = alloc.balance_audit([MAC, LINUX], dict(loads, mac=dict(IDLE_MAC, cpu_idle_percent=2)),
                                       [('node', 300.0)])
        self.assertTrue(plain and plain[0].startswith('IMBALANCED: orchestrator mac is full'), plain)
        full = dict(loads, box=dict(IDLE_LINUX, cpu_idle_percent=2))
        self.assertEqual(alloc.balance_audit([MAC, LINUX], full, procs, queued)[1], [])  # server full: Mac is right
        waits = dict(loads, box=dict(loads['box'], heavy=dict(wait_s=900.0, run_s=100.0, kinds={})))
        self.assertEqual(alloc.balance_audit([MAC, LINUX], waits, procs, queued)[1], [], 'steps wait 15 minutes there: the Mac is right')

    def test_a_stale_audit_version_reaudits_on_the_next_read(self):
        old = dict(LINUX, audited_at='2026-12-02T00:00:00Z')
        ts = alloc.datetime.datetime(2026, 12, 2, 2, tzinfo=alloc.datetime.timezone.utc).timestamp()
        self.assertTrue(alloc.audit_stale(old, ts))  # no audit_version: older than this config, over an hour
        fresh = dict(old, audit=dict(LINUX['audit'], audit_version=alloc.host_platform.AUDIT_VERSION))
        self.assertFalse(alloc.audit_stale(fresh, ts))
        self.assertTrue(alloc.audit_stale(fresh, ts + 2 * 86400))

    def test_a_big_task_never_lands_on_a_weak_worker_while_a_strong_machine_exists(self):
        # 22 Dec 2026: stacks and browser runs on the weakest box ended in 7 kernel OOM kills.
        mac = machine('mac', 'macos', MAC_CAPS, 16, 64, 'personal', [WORK_CLAUDE, PERSONAL_CLAUDE], local=True)
        result = alloc.place([mac, LINUX], {'mac': dict(IDLE_MAC, cpu_idle_percent=90),
                                            'box': dict(IDLE_LINUX, cpu_idle_percent=99)}, task(size='big'))
        self.assertEqual(result['placements'][0]['name'], 'mac')
        self.assertIn('small jobs only', result['busy']['box'])

    def test_past_every_line_the_machine_with_cpu_left_wins_and_an_offline_mac_brokers_nothing(self):
        # Codex judge 2026-12-03: worker at 100%, Mac at 86% -> the Mac's remaining CPU takes the next task
        result = alloc.place([MAC, LINUX], {'mac': dict(IDLE_MAC, cpu_idle_percent=14, swap_io_mib_s=0.0),
                                            'box': dict(IDLE_LINUX, cpu_idle_percent=0)}, task())
        self.assertEqual(result['placements'][0]['name'], 'mac')
        self.assertTrue(result['saturated'])
        mac = dict(MAC, audit=dict(MAC['audit'], inventory={'connectors': [], 'logins': ['gh'], 'browser_profiles': 1}))
        offline = alloc.place([mac, LINUX], {'mac': None, 'box': IDLE_LINUX}, dict(task(), needs=['login:gh:read']))
        self.assertEqual(offline['placements'], [])
        self.assertIn('login:gh:read', offline['refused']['box'])

    def test_tonights_overload_queues_general_work_and_native_waits_for_memory(self):
        # Replay 2026-12-03: Mac load 90 per core paging 14.7 MiB/s; server 1.98 per core with no idle CPU.
        mac = dict(BUSY_MAC, load_per_core=90.0, cpu_idle_percent=2, swap_io_mib_s=14.7)
        box = dict(IDLE_LINUX, load_per_core=2.01, cpu_idle_percent=1)
        general = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, task())
        self.assertEqual(general['placements'], [])  # queued: the --wait-min caller starts it when headroom returns
        self.assertIn('mac', general['busy'])
        self.assertIn('overloaded', general['busy']['box'])
        native = dict(task(kind='ios'), stage='native')
        self.assertEqual(alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, native)['placements'], [])
        calm = dict(mac, swap_io_mib_s=0.0, load_per_core=1.5, cpu_idle_percent=20)  # memory back, CPU busy
        self.assertEqual(alloc.place([MAC, LINUX], {'mac': calm, 'box': box}, native)['placements'][0]['name'], 'mac')
        # a server at 100% CPU but its queue near its cores still fills before anything queues
        full = dict(IDLE_LINUX, load_per_core=1.1, cpu_idle_percent=0)
        self.assertEqual(alloc.place([LINUX], {'box': full}, task())['placements'][0]['name'], 'box')

    def test_moderate_steal_discounts_and_low_ram_refuses(self):
        self.assertIsNone(alloc.busy_reason(LINUX, dict(IDLE_LINUX, steal_percent=20)))
        self.assertTrue(alloc.place([LINUX], {'box': dict(IDLE_LINUX, steal_percent=20)}, task())['placements'])
        self.assertEqual(alloc.place([LINUX], {'box': dict(IDLE_LINUX, mem_available_gib=2)}, task())['placements'], [])

    def test_swap_paging_marks_a_thrashing_machine_busy_and_swap_in_use_does_not(self):
        # 2026-12-03: the Mac paged 7-17 MiB/s at 94% swap while new work kept landing on it
        thrash = dict(IDLE_MAC, swap_io_mib_s=10.0, swap_used_percent=94)
        result = alloc.place([MAC], {'mac': thrash}, task())
        self.assertEqual(result['placements'], [])
        self.assertIn('memory thrash', result['busy']['mac'])
        # after the squeeze: swap files still 94% used, paging 0 -> takes work again
        after = dict(IDLE_MAC, swap_io_mib_s=0.0, swap_used_percent=94)
        self.assertEqual(alloc.place([MAC], {'mac': after}, task())['placements'][0]['name'], 'mac')

    def test_measured_idle_overrides_an_inflated_macos_load_average(self):
        # macOS counts I/O-blocked threads: load 2.5/core at 60% idle is not busy; load 0.2/core at 5% idle is
        self.assertIsNone(alloc.busy_reason(MAC, dict(IDLE_MAC, load_per_core=2.5, cpu_idle_percent=60)))
        self.assertIn('CPU idle 5%', alloc.busy_reason(MAC, dict(IDLE_MAC, cpu_idle_percent=5)))
        # 2026-12-18: load 33-53 on 8 cores at 53% idle refused Simon's priority stack for 25 minutes
        for load in (33, 53):
            self.assertIsNone(alloc.cpu_backlog_reason(MAC, dict(IDLE_MAC, load_per_core=load / 8, cpu_idle_percent=53)))
        self.assertIsNone(alloc.cpu_backlog_reason(MAC, dict(IDLE_MAC, load_per_core=4.1, cpu_idle_percent=5)))
        self.assertIn('overloaded', alloc.cpu_backlog_reason(LINUX, dict(IDLE_LINUX, load_per_core=4.1, cpu_idle_percent=53)))

    def test_an_ios_code_stage_places_off_the_mac_and_the_native_stage_stays(self):
        loads = {'mac': BUSY_MAC, 'box': IDLE_LINUX}
        self.assertEqual(alloc.place([MAC, LINUX], loads, dict(task(kind='ios'), stage='code'))['placements'][0]['name'], 'box')
        native = alloc.place([MAC, LINUX], loads, dict(task(kind='ios'), stage='native'))
        self.assertIn('box', native['refused'])  # the simulator step never goes to Linux
        self.assertEqual([p['name'] for p in native['placements']], ['mac'])  # load alone keeps nothing off the Mac
        thrash = alloc.place([MAC, LINUX], {'mac': dict(BUSY_MAC, swap_io_mib_s=10.0), 'box': IDLE_LINUX},
                             dict(task(kind='ios'), stage='native'))
        self.assertEqual(thrash['placements'], [])  # a thrashing Mac: the native step queues

    def test_headroom_ranks_a_loaded_mac_below_an_idle_server(self):
        # live readings, 2026-12-03: the Mac thrashing (Activity Monitor: idle 0-5%, swap 13 GB) and the server idle;
        # then the same server under 8x `yes` and under a 9.5 GiB memory hog (ground truth loads)
        mac_now = dict(IDLE_MAC, load_per_core=100.0, cpu_idle_percent=20, swap_io_mib_s=10.0)
        box_idle = dict(IDLE_LINUX, load_per_core=0.22, cpu_idle_percent=92, psi_cpu_some10=6.6,
                        psi_memory_some10=0.0, mem_available_gib=8.3, swap_io_mib_s=0.0)
        box_cpu = dict(box_idle, load_per_core=1.45 * 0.6, cpu_idle_percent=0, psi_cpu_some10=83)
        box_mem = dict(box_idle, cpu_idle_percent=10, psi_memory_some10=41, mem_available_gib=1.7)
        hw = {'ram_gib': 16, 'cores': 4}
        self.assertLess(alloc.headroom(mac_now, {'ram_gib': 24}, 1.5), alloc.headroom(box_idle, hw, 1.0))
        result = alloc.place([MAC, LINUX], {'mac': mac_now, 'box': box_idle}, task())
        self.assertEqual(result['placements'][0]['name'], 'box')
        self.assertIn('memory thrash', result['busy']['mac'])
        for load, why in ((box_cpu, 'CPU idle 0%'), (box_mem, 'CPU idle 10%')):
            self.assertIn(why, alloc.busy_reason(LINUX, load))
        self.assertIn('memory stall', alloc.busy_reason(LINUX, dict(box_mem, cpu_idle_percent=50)))
        self.assertIsNone(alloc.busy_reason(LINUX, box_idle))

    def test_count_spreads_in_proportion_to_capacity(self):
        big = machine('big', 'linux', LINUX_CAPS, 16, 64, 'work', [WORK_CLAUDE])
        small = machine('small', 'linux', LINUX_CAPS, 4, 16, 'work', [WORK_CLAUDE])
        result = alloc.place([big, small], {'big': dict(IDLE_LINUX, mem_available_gib=60),
                                            'small': dict(IDLE_LINUX)}, task(), count=5)
        self.assertEqual([p['name'] for p in result['placements']], ['big'] * 5, 'the weakest fills last')
        big['role'] = small['role'] = 'worker'
        crowded = alloc.place([big, small], {'big': dict(IDLE_LINUX, mem_available_gib=8, active_workers=16),
                                             'small': dict(IDLE_LINUX)}, task(), count=1)
        self.assertEqual(crowded['placements'][0]['name'], 'small', 'and takes small jobs once the strong one is full')

    def test_big_task_waits_for_a_strong_machine_and_falls_back_only_without_one(self):
        big = machine('big', 'linux', LINUX_CAPS, 16, 64, 'work', [WORK_CLAUDE])
        weak = machine('weak', 'linux', LINUX_CAPS, 2, 4, 'work', [WORK_CLAUDE])
        idle_weak = dict(IDLE_LINUX, load_per_core=0.0, mem_available_gib=4)
        ok = alloc.place([big, weak], {'big': dict(IDLE_LINUX, load_per_core=0.6, mem_available_gib=50),
                                       'weak': idle_weak}, task(size='big'))
        self.assertEqual(ok['placements'][0]['name'], 'big')
        self.assertFalse(ok['fallback'])
        fb = alloc.place([big, weak], {'big': dict(IDLE_LINUX, load_per_core=1.2), 'weak': idle_weak},
                         task(size='big'))
        self.assertEqual(fb['placements'][0]['name'], 'big')
        alone = alloc.place([big, weak], {'big': None, 'weak': idle_weak}, task(size='big'))
        self.assertEqual(alone['placements'][0]['name'], 'weak')

    def test_low_free_ram_share_lowers_the_score(self):
        a = machine('a', 'linux', LINUX_CAPS, 8, 32, 'work', [WORK_CLAUDE])
        b = machine('b', 'linux', LINUX_CAPS, 8, 32, 'work', [WORK_CLAUDE])
        result = alloc.place([a, b], {'a': dict(IDLE_LINUX, mem_available_gib=6),
                                      'b': dict(IDLE_LINUX, mem_available_gib=28)}, task())
        self.assertEqual(result['placements'][0]['name'], 'b')

    def test_exactly_at_the_busy_line_is_busy(self):
        self.assertIn('load 1.00 per core', alloc.busy_reason(LINUX, dict(IDLE_LINUX, load_per_core=1.0)))

    def test_strength_comes_from_hardware_not_current_speed(self):
        # A loaded-but-not-busy Mac keeps its strength; only its free share drops.
        result = alloc.place([MAC], {'mac': dict(IDLE_MAC, load_per_core=0.8)}, task(size='big'))
        self.assertEqual(result['placements'][0]['strength'], 1.0)

    def reserved_replay(self, name, ram, available, statuses, turn=3):
        """22 Dec 2026 09:3xZ: placements under RESERVE_MINUTES old, their workers in `statuses`, one new launch."""
        machine = dict(LINUX, name=name, herdr=name, dedicated=name == 'small-server', role='worker',
                       audit=dict(LINUX['audit'], hardware=dict(LINUX['audit']['hardware'], ram_gib=ram)))
        data = {'machines': [machine]}
        terminals = [dict(address='%s/t%d' % (name, i), name='ob-%d' % i, agent='claude-code', state='live',
                          status=status, turn=turn) for i, status in enumerate(statuses) if status]
        rows = [dict(name=name, expires=2000, task={'worker_name': 'ob-%d' % i}) for i in range(len(statuses))]
        load = dict(IDLE_LINUX, ram_gib=ram, mem_available_gib=available, cpu_idle_percent=95, load_per_core=.05)
        with mock.patch.object(alloc, 'probe_load', return_value=load), \
             mock.patch.object(alloc, 'audit_stale', return_value=False), \
             mock.patch.object(alloc, 'apply_pacing'), mock.patch.object(alloc, '_reserved', return_value=rows), \
             tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / 'workers.json'
            fixture.write_text(json.dumps({'terminals': terminals}))
            with mock.patch.dict(os.environ, {'AGENT_ALLOCATOR_WORKERS_FIXTURE': str(fixture)}):
                loads, _ = alloc.live_loads(data)
                alloc.apply_reservations(data, loads, 1000)
        return alloc.thrash_reason(loads[name], machine), loads[name]

    def test_idle_started_workers_are_not_charged_twice(self):
        # MemAvailable already excludes a started worker's memory; both servers refused all work on 12.0 and 4.0 GiB
        # of bookings for workers sitting at an idle prompt.
        for name, ram, available, count in (('server', 15.6, 13.4, 3), ('small-server', 7.1, 4.8, 1)):
            with self.subTest(machine=name):
                reason, load = self.reserved_replay(name, ram, available, ['done'] * count)
                self.assertIsNone(reason)
                self.assertEqual(load['mem_available_gib'], available)
                self.assertEqual((load['active_workers'], load['idle_workers']), (0, count))

    def test_workers_not_yet_started_keep_their_booking(self):
        for label, statuses, turn in (('not listed yet', [None] * 3, 0), ('at first prompt', ['done'] * 3, 0),
                                      ('turn unknown', ['done'] * 3, None)):
            with self.subTest(label):
                reason, _ = self.reserved_replay('server', 15.6, 13.4, statuses, turn)
                self.assertIn('13.4 GiB measured; 12.0 GiB committed plus 4 GiB floor', reason)

    def test_idle_workers_never_hide_measured_low_ram(self):
        reason, _ = self.reserved_replay('server', 15.6, 2.0, ['done'] * 3)
        self.assertIn('available RAM 2.0', reason)

    def test_refusal_reading_records_the_measured_and_booked_split(self):
        data = {'machines': [dict(MAC)]}
        self.assertTrue(MAC.get('local'))
        terminals = [dict(address='t1', name='busy', agent='claude-code', state='live', status='working', turn=0),
                     dict(address='t2', name='watcher', agent='claude-code', state='live', status='done', turn=2)]
        rows = [dict(name='mac', expires=2000, task={'worker_name': n}) for n in ('busy', 'watcher', 'starting')]
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / 'workers.json'
            fixture.write_text(json.dumps({'terminals': terminals}))
            with mock.patch.dict(os.environ, {'AGENT_ALLOCATOR_WORKERS_FIXTURE': str(fixture)}), \
                 mock.patch.object(alloc, 'read_registry', return_value=data), \
                 mock.patch.object(alloc, '_reserved', return_value=rows):
                self.assertEqual(alloc.refusal_reading({'mem_available_gib': 5.31}, 4.0, 8, 0.613),
                                 dict(available_gib=5.3, committed_gib=4, paging_mib_s=0.61,
                                      working_agents=1, idle_agents=1))
            with mock.patch.object(alloc, 'read_registry', return_value=data), \
                 mock.patch.object(alloc, 'worker_census', return_value=None):
                unread = alloc.refusal_reading({'mem_available_gib': 5.31}, 4.0, 8, None)
                self.assertEqual((unread['available_gib'], unread['committed_gib'], unread['idle_agents']),
                                 (5.3, None, None))


class MacRefusesNoStartOnLoad(unittest.TestCase):
    """A processor line of ours refuses nothing on the Mac; Linux servers keep theirs (Simon, 30 Dec 2026)."""
    # the builder refused that night: 2.7 load per core, busy, level normal, no server able to take it
    HOT = dict(IDLE_MAC, load_per_core=2.7, cpu_idle_percent=5, memory_pressure_level=1, mem_available_gib=9)

    def test_the_refused_builder_starts_when_no_server_can_take_it(self):
        alone = alloc.place([MAC, LINUX], {'mac': dict(self.HOT), 'box': None}, task())
        self.assertEqual([p['name'] for p in alone['placements']], ['mac'], alone['busy'])
        self.assertIsNone(alloc.fill_reason(MAC, dict(self.HOT), [MAC]))

    def test_a_free_server_still_goes_first(self):
        calm_cpu = dict(self.HOT, cpu_idle_percent=60)  # over its cores, the processor measured idle: ranked as open
        for mac in (dict(self.HOT), calm_cpu):
            free = alloc.place([MAC, LINUX], {'mac': mac, 'box': dict(IDLE_LINUX)}, task())
            self.assertEqual(free['placements'][0]['name'], 'box', free['busy'])

    def test_a_loaded_mac_starts_one_at_a_time_and_none_at_critical(self):
        two = alloc.place([MAC], {'mac': dict(self.HOT)}, task(), count=2)
        self.assertEqual(len(two['placements']), 1)
        self.assertIn('not seen at work', two['busy']['mac'])
        critical = alloc.place([MAC], {'mac': dict(self.HOT, memory_pressure_level=4)}, task())
        self.assertEqual(critical['placements'], [])

    def test_an_idle_processor_line_refuses_no_low_start_and_names_no_refusal_on_the_mac(self):
        fleet, down = [MAC, LINUX], {'box': None}
        short = {'box': dict(IDLE_LINUX, mem_available_gib=0.5)}  # a server that is there but has no memory for it
        low = alloc.place(fleet, dict(short, mac=dict(self.HOT, load_per_core=0.5)), dict(task(), priority='low'))
        self.assertEqual(self.names(low), ['mac'], low['busy'])
        critical = alloc.place(fleet, dict(down, mac=dict(self.HOT, memory_pressure_level=4)), task())
        self.assertIn('critical', critical['busy']['mac'])

    def test_only_the_kernel_level_refuses_memory_on_the_mac(self):
        for reading in (dict(self.HOT, memory_pressure_level=2, mem_available_gib=1.5),
                        dict(self.HOT, mem_available_gib=1.5), dict(self.HOT, memory_pressure_level=2, swap_io_mib_s=9.0),
                        dict(self.HOT, memory_pressure_level=2, mem_available_gib=None)):
            with self.subTest(reading=reading):
                self.assertIsNone(alloc.thrash_reason(reading, MAC))
                self.assertEqual(self.names(alloc.place([MAC], {'mac': dict(reading)}, task())), ['mac'])
        self.assertIn('critical', alloc.thrash_reason(dict(self.HOT, memory_pressure_level=4), MAC))
        self.assertIn('available RAM 1.5', alloc.thrash_reason(dict(IDLE_LINUX, mem_available_gib=1.5), LINUX))

    def test_a_paging_mac_starts_one_at_a_time(self):
        paging = dict(IDLE_MAC, memory_pressure_level=1, mem_available_gib=9, swap_io_mib_s=9.0)
        two = alloc.place([MAC], {'mac': paging}, task(), count=2)
        self.assertEqual(self.names(two), ['mac'], two['busy'])

    def names(self, result):
        return [p['name'] for p in result['placements']]

    def test_past_its_agent_count_the_mac_starts_one_at_a_time(self):
        six = dict(IDLE_MAC, active_workers=6, memory_pressure_level=1, mem_available_gib=9)
        two = alloc.place([MAC], {'mac': dict(six)}, task(), count=2)
        self.assertEqual(len(two['placements']), 1, two['busy'])
        self.assertIn('agent cap: 7 of 6 agents here; the last start is not seen at work', two['busy']['mac'])
        self.assertEqual(alloc.place([MAC], {'mac': dict(six, memory_pressure_level=4)}, task())['placements'], [])

    def test_unread_agents_hold_the_mac_to_one_start_at_a_time(self):
        unread = alloc.place([MAC, LINUX], {'mac': dict(IDLE_MAC, agents_unread=True), 'box': None}, task(), count=2)
        self.assertEqual([p['name'] for p in unread['placements']], ['mac'], unread['busy'])

    def test_a_linux_orchestrator_keeps_its_load_line(self):
        lead = dict(LINUX, role='orchestrator')
        result = alloc.place([lead], {'box': dict(IDLE_LINUX, load_per_core=1.2, cpu_idle_percent=50)}, task())
        self.assertEqual(result['placements'], [])
        self.assertIn('orchestrator load 1.20', result['busy']['box'])


class RemoteFirstRefusals(unittest.TestCase):
    def test_setup_or_unreachable_workers_do_not_remove_the_mac_budget(self):
        hot = dict(IDLE_MAC, load_per_core=2.4, cpu_idle_percent=50)
        for remote, load in ((dict(LINUX, state='setup'), IDLE_LINUX), (LINUX, None),
                             (dict(LINUX, subscriptions=[]), IDLE_LINUX)):
            with self.subTest(remote=remote, load=load):
                result = alloc.place([MAC, remote], {'mac': dict(hot), 'box': load}, task(), count=2)
                self.assertEqual([p['name'] for p in result['placements']], ['mac'])  # one start, then read
                self.assertIn('not seen at work', result['busy']['mac'])
                for idle in (50, 5):  # a busy processor keeps no native work off the Mac either
                    native = alloc.place([MAC, remote], {'mac': dict(hot, cpu_idle_percent=idle), 'box': load},
                                         dict(task(kind='ios'), stage='native'))
                    self.assertEqual([p['name'] for p in native['placements']], ['mac'])

    def test_setup_and_budget_refusals_take_the_mac_until_a_remote_is_ready(self):
        laptop = dict(LINUX, name='laptop', state='setup')
        vps = dict(LINUX, name='vps', cpu_budget=0.5)
        loads = lambda: {'mac': dict(IDLE_MAC, load_per_core=2.4, cpu_idle_percent=50),  # noqa: E731
                         'laptop': dict(IDLE_LINUX), 'vps': dict(IDLE_LINUX, load15_per_core=0.6)}
        alone = alloc.place([MAC, laptop, vps], loads(), task())
        self.assertEqual([p['name'] for p in alone['placements']], ['mac'])
        self.assertIn('machine in setup', alone['refused']['laptop'])
        self.assertIn('provider CPU budget', alone['busy']['vps'])
        ready = alloc.place([MAC, dict(laptop, state='ready'), vps], loads(), task())
        self.assertEqual(ready['placements'][0]['name'], 'laptop')

    def test_a_calm_mac_takes_the_job_at_once_when_every_server_is_full(self):
        box = dict(LINUX, cpu_budget=0.5)
        loads = {'mac': IDLE_MAC, 'box': dict(IDLE_LINUX, load15_per_core=0.6)}
        now = alloc.place([MAC, box], loads, task())
        self.assertEqual((now['placements'][0]['name'], now['spill']), ('mac', True))


class SoonestFinish(unittest.TestCase):
    """Simon, 24 Dec 2026: the load balancer is "optimized towards the KPIs" and "dynamic", on one machine or on many."""

    def heavy(self, wait, run=120.0, **kinds):
        return dict(wait_s=wait, run_s=run, runs=50, steps=2, kinds=kinds, slow=[0, 0])

    def pick(self, box, mac, **over):
        web = dict(playwright=True, **{'headless-browser': True})
        fleet = [dict(m, audit=dict(m['audit'], capabilities=dict(m['audit']['capabilities'], **web))) for m in (MAC, LINUX)]
        result = alloc.place(fleet, {'mac': dict(IDLE_MAC, **mac), 'box': dict(IDLE_LINUX, **box)}, dict(task(), **over))
        return result['placements'][0]['name'], result

    def test_the_machine_that_finishes_first_wins_whichever_it_is(self):
        name, result = self.pick(dict(heavy=self.heavy(300)), dict(heavy=self.heavy(5)))
        self.assertEqual((name, result['spill']), ('mac', False), 'steps wait 5 minutes on the server')
        self.assertEqual(self.pick(dict(heavy=self.heavy(5)), dict(heavy=self.heavy(300)))[0], 'box')
        self.assertEqual(self.pick(dict(heavy=self.heavy(12)), dict(heavy=self.heavy(8)))[0], 'box',
                         'within a tenth is the same: his Mac stays free')
        put = result['placements'][0]
        self.assertEqual(put['finish_s'], put['soonest_s'])
        self.assertGreater(result['finish']['box']['finish_s'], put['finish_s'])

    def test_a_crowded_machine_counts_as_slower(self):
        busy = dict(heavy=self.heavy(5), load_per_core=0.95, cpu_idle_percent=20)
        self.assertEqual(self.pick(busy, dict(heavy=self.heavy(5)))[0], 'mac')

    def test_the_kind_measured_on_a_machine_beats_the_model(self):
        slow, fast = {'browser-test': [40, 900.0]}, {'browser-test': [40, 200.0]}
        self.assertEqual(self.pick(dict(heavy=self.heavy(5, **slow)), dict(heavy=self.heavy(5, **fast)), kind='web-e2e')[0], 'mac')
        self.assertEqual(self.pick(dict(heavy=self.heavy(5, **slow)), dict(heavy=self.heavy(5, **fast)))[0], 'box')

    def test_waiting_mac_only_work_keeps_the_mac_for_itself(self):
        loads = dict(heavy=self.heavy(300)), dict(heavy=self.heavy(5))
        self.assertEqual(self.pick(*loads, mac_waits=True)[0], 'box')
        rows = [dict(label='a', platform='macos'), dict(label='b', platform='any')]
        self.assertTrue(alloc.mac_waits(rows))
        self.assertFalse(alloc.mac_waits([dict(rows[0], discovery_hold='waits for his word'), dict(rows[0], state='running'), rows[1]]))

    def test_no_measurement_at_all_still_places(self):
        self.assertEqual(self.pick({}, {})[0], 'box')

    def test_the_mac_opens_again_two_minutes_after_an_overload_while_it_is_calm(self):
        import admission_pacing as pace
        t = dict(pace.DEFAULTS)
        s = pace.observe({}, .9, 2.0, 1000, t)
        self.assertTrue(s['backlog'])
        for at in (1030, 1090, 1149):   # the CPU is idle, so the Mac's load average (disk waits) is not read
            s = pace.observe(s, .3, None, at, t)
            self.assertTrue(s['backlog'], at)
        self.assertFalse(pace.observe(s, .3, None, 1150, t)['backlog'])
        again = pace.observe(s, .9, 1.4, 1149, t)
        self.assertTrue(pace.observe(again, .3, None, 1160, t)['backlog'], 'a hot reading starts the wait again')


class ProviderCpuBudget(unittest.TestCase):
    """A burstable VPS (cpu_budget) stops taking work once its 15-minute load per core reaches the budget, so the
    sustained CPU stays under the provider's credit baseline (2026-12-07: ~85% for 5 h on a 4-vCPU Hostinger box,
    then a throttle to 30% from 22:30 to 03:30)."""
    BOX = dict(LINUX, cpu_budget=0.5)
    MAC_ROOM = dict(IDLE_MAC, cpu_idle_percent=80, swap_io_mib_s=0.0)

    def test_sustained_load_at_the_budget_routes_work_to_the_mac(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=40, psi_memory_some10=0.0, load15_per_core=0.5)
        result = alloc.place([MAC, self.BOX], {'mac': self.MAC_ROOM, 'box': box}, task())
        self.assertEqual(result['placements'][0]['name'], 'mac')
        self.assertIn('provider CPU budget', result['busy']['box'])
        self.assertIn('provider CPU budget', alloc.busy_reason(self.BOX, box))

    def test_under_the_budget_the_box_still_fills_first(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=40, psi_memory_some10=0.0, load15_per_core=0.49)
        result = alloc.place([MAC, self.BOX], {'mac': self.MAC_ROOM, 'box': box}, task())
        self.assertEqual(result['placements'][0]['name'], 'box')

    def test_a_throttled_box_takes_nothing_even_when_every_machine_is_past_its_line(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=10, psi_memory_some10=0.0, load15_per_core=0.3, steal_percent=61, cpu_average_window_s=300)
        mac = dict(self.MAC_ROOM, cpu_idle_percent=2)
        result = alloc.place([MAC, self.BOX], {'mac': mac, 'box': box}, task())
        self.assertEqual(result['placements'][0]['name'], 'mac')
        self.assertIn('CPU steal', result['busy']['box'])

    def test_no_budget_keeps_the_max_out_default(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=40, psi_memory_some10=0.0, load15_per_core=0.9)
        result = alloc.place([MAC, LINUX], {'mac': self.MAC_ROOM, 'box': box}, task())
        self.assertEqual(result['placements'][0]['name'], 'box')
        self.assertIsNone(alloc.budget_reason(LINUX, box))

    def test_a_mac_past_its_core_count_takes_server_work_no_server_can(self):
        # 2026-12-08: the Mac at load 524 on 8 cores while web stacks ran on it
        box = dict(IDLE_LINUX, cpu_idle_percent=40, psi_memory_some10=0.0, load15_per_core=0.6)
        hot_mac = dict(self.MAC_ROOM, load_per_core=1.2)
        result = alloc.place([MAC, self.BOX], {'mac': hot_mac, 'box': box}, task())
        self.assertEqual([p['name'] for p in result['placements']], ['mac'])  # no server can: its load refuses nothing
        cool_mac = dict(self.MAC_ROOM, load_per_core=0.8)
        self.assertEqual(alloc.place([MAC, self.BOX], {'mac': cool_mac, 'box': box}, task())['placements'][0]['name'],
                         'mac')

    def test_a_mac_past_its_core_count_still_takes_mac_only_work(self):
        hot_mac = dict(self.MAC_ROOM, load_per_core=1.5)
        result = alloc.place([MAC, self.BOX], {'mac': hot_mac, 'box': dict(IDLE_LINUX, load15_per_core=0.1)},
                             dict(task(kind='ios'), stage='native'))
        self.assertEqual(result['placements'][0]['name'], 'mac')

    def test_the_slice_quota_is_the_same_number(self):
        self.assertEqual(alloc.cpu_slice_quota(self.BOX), '200%')  # 0.5 x 4 vCPU = 2 CPUs
        self.assertIsNone(alloc.cpu_slice_quota(LINUX))

    def test_the_load_probe_reports_the_15_minute_average(self):
        self.assertIn('load15_per_core', alloc.host_platform.load())


class FullCpuBudget(unittest.TestCase):
    BOX = dict(LINUX, cpu_budget=1.0, role='worker')
    HEALTHY = dict(IDLE_LINUX, load_per_core=1.2, load15_per_core=1.2, cpu_idle_percent=0,
                   psi_memory_some10=0, swap_io_mib_s=0, steal_percent=2.5)

    def test_tonight_four_vcpu_backlog_refuses_more_even_with_a_cool_average(self):
        load = dict(self.HEALTHY, load_per_core=15.8/4, load5_per_core=8.9/4,
                    load15_per_core=5.3/4, cpu_idle_percent=62, cpu_average_percent=38,
                    cpu_instant_percent=98.7, agents=1)
        result = alloc.place([self.BOX], {'box':load}, task())
        self.assertEqual(result['placements'],[])
        self.assertIn('load backlog',result['busy']['box'])
        self.assertIn("overloaded", alloc.cpu_backlog_reason(self.BOX, dict(load,load5_per_core=.5)))

    def test_full_budget_admits_load_that_the_old_partial_budget_refused(self):
        before = dict(self.BOX, cpu_budget=0.5)
        self.assertIn('provider CPU budget', alloc.budget_reason(before, self.HEALTHY))
        self.assertEqual(alloc.place([before], {'box': self.HEALTHY}, task())['placements'], [])
        after = alloc.place([self.BOX, MAC], {'box': self.HEALTHY, 'mac': BUSY_MAC}, task())
        self.assertEqual([p['name'] for p in after['placements']], ['box'])
        self.assertIsNone(alloc.busy_reason(self.BOX, self.HEALTHY))
        self.assertIsNone(alloc.worker_full_reason(self.BOX, self.HEALTHY))
        self.assertIsNone(alloc.overload_reason(self.BOX, self.HEALTHY))
        self.assertEqual(alloc.cpu_slice_quota(self.BOX), '400%')

    def test_steal_discounts_until_sustained_unusable_and_recovers(self):
        for steal in (10.01, 21.7, 60, 61):
            load = dict(self.HEALTHY, steal_percent=steal)
            self.assertTrue(alloc.place([self.BOX], {'box': load}, task())['placements'])
        load = dict(self.HEALTHY, steal_percent=61, cpu_average_window_s=300)
        self.assertIn('CPU steal', alloc.budget_reason(self.BOX, load))
        self.assertIsNone(alloc.budget_reason(self.BOX, dict(load, cpu_instant_steal_percent=20)))
        self.assertIsNone(alloc.budget_reason(self.BOX, dict(load, cpu_average_window_s=299)))
        self.assertIsNone(alloc.budget_reason(self.BOX, self.HEALTHY))

    def test_unknown_cpu_or_memory_samples_never_admit(self):
        for change in ({'steal_percent': None}, {'steal_percent': float('nan')}, {'steal_percent': -1},
                       {'mem_available_gib': None}, {'swap_io_mib_s': None}):
            with self.subTest(change=change):
                result = alloc.place([self.BOX], {'box': dict(self.HEALTHY, **change)}, task())
                self.assertEqual(result['placements'], [])
                self.assertIn('sample unavailable', result['busy']['box'])

    def test_memory_swap_setup_and_boundary_guards_still_apply(self):
        for change in ({'mem_available_gib': 3}, {'swap_io_mib_s': 20}, {'psi_memory_some10': 30},
                       {'swap_total_gib': 8, 'swap_free_gib': 0, 'mem_available_gib': 3}):
            with self.subTest(change=change):
                self.assertEqual(alloc.place([self.BOX], {'box': dict(self.HEALTHY, **change)}, task())['placements'], [])
        self.assertEqual(alloc.place([dict(self.BOX, state='setup')], {'box': self.HEALTHY}, task())['placements'], [])
        self.assertEqual(alloc.place([self.BOX], {'box': self.HEALTHY}, task(boundary='personal'))['placements'], [])
        self.assertEqual(alloc.slots(self.BOX['audit']['hardware'], self.BOX), alloc.slots(LINUX['audit']['hardware'], LINUX))

    def test_other_machines_keep_their_thresholds_and_native_mac_behavior(self):
        load = dict(self.HEALTHY, load_per_core=0.4, load15_per_core=0.4, cpu_idle_percent=40, steal_percent=12)
        self.assertIsNone(alloc.busy_reason(dict(LINUX, cpu_budget=0.5), load))
        self.assertFalse(alloc.full_cpu_budget(MAC))
        dedicated = dict(LINUX, dedicated=True)
        self.assertIsNone(alloc.busy_reason(dedicated, load))
        hot = dict(IDLE_MAC, load_per_core=1.5, cpu_idle_percent=0)
        self.assertEqual(alloc.place([MAC], {'mac': hot}, dict(task(kind='ios'), stage='native'))['placements'][0]['name'], 'mac')

    def test_health_hold_does_not_release_only_because_raw_load_fell(self):
        load = dict(self.HEALTHY, steal_percent=61, cpu_average_window_s=300)
        workers = [{'worker': 't1', 'machine': 'box', 'priority': 'high'},
                   {'worker': 't2', 'machine': 'box', 'priority': 'normal'}]
        hold = alloc.hold_plan([self.BOX], {'box': load}, workers, [], [], 1000)[0]['box']
        self.assertEqual(hold['release'], {'metric': 'health'})
        self.assertIn('held', alloc.hold_reason(hold, 'normal', 1010, (0, 0, 0), 4))
        self.assertIsNone(alloc.hold_plan([self.BOX], {'box': self.HEALTHY}, workers, [], [], 1010)[0]['box'])

    def test_a_hold_for_one_minutes_load_ends_with_that_load(self):
        """29 Dec 2026: a reading of 3.26 at 11:24 held a machine whose load was 0.6 at 11:33; only another machine could lift it."""
        workers = [{'worker': 't1', 'machine': 'box', 'priority': 'high'}]
        plan = lambda **load: alloc.hold_plan([self.BOX], {'box': dict(self.HEALTHY, **load)}, workers, [], [], 1000)[0]['box']  # noqa: E731
        held = lambda hold, one: bool(alloc.hold_reason(hold, 'normal', 1010, (one, 20.0, 5.7), 4))  # noqa: E731
        hold = plan(load_per_core=3.26)
        self.assertEqual([held(hold, one) for one in (13.0, 6.5, 5.0, 2.5)], [True, True, True, False], 'over 1.2 per core it stays')
        for name, more in (('steal', dict(steal_percent=61, cpu_average_window_s=300)), ('steal unread', dict(steal_percent=None)),
                           ('memory', dict(mem_available_gib=1)), ('swap unread', dict(swap_io_mib_s=None))):
            with self.subTest(name):
                self.assertTrue(held(plan(load_per_core=3.26, **more), 0.0), 'low load says nothing about this one')
        there, pushed = {}, {}
        for more, stays in (({}, False), (dict(mem_available_gib=1), True), ({}, False)):  # a new cause brings its own line to a hold that stands
            _, pushed = alloc.sync_holds([self.BOX], {'box': plan(load_per_core=3.26, **more)}, pushed, 1000, lambda m, p: there.update(p) or True)
            self.assertEqual(held(there, 2.5), stays)

    def test_the_machines_own_answer_lowers_its_rank_and_sends_new_work_elsewhere(self):
        idle = dict(self.HEALTHY, cpu_idle_percent=100, cpu_busy_percent=0, active_workers=0)
        full = alloc.expected_throughput(self.BOX, idle)
        low = dict(idle, room={'share': .5, 'no': 'full, try again about 19:10', 'text': '10% saved'})
        self.assertAlmostEqual(alloc.expected_throughput(self.BOX, low)['effective_capacity'], full['effective_capacity'] / 2)
        self.assertLess(alloc.expected_throughput(self.BOX, low)['free_cores'], full['free_cores'])
        roomy = dict(IDLE_MAC, cpu_idle_percent=80, swap_io_mib_s=0.0)
        yes = {'share': 1.0, 'no': None, 'text': '90% saved'}
        for room, taken in ((yes, True), (dict(yes, share=.5), True), (low['room'], False), ({'error': 'OSError'}, False), ({}, True), (None, True)):
            for priority in ('normal', 'high', 'low'):
                with self.subTest(room=room, priority=priority):
                    alone, got = (alloc.place(all_of, {'box': dict(idle, room=room), 'mac': roomy}, dict(task(), priority=priority)) for all_of in ([self.BOX], [self.BOX, MAC]))
                    self.assertEqual([p['name'] for p in alone['placements']], ['box'] if taken else [], 'with nowhere else to go it waits')
                    if not taken:
                        self.assertEqual([p['name'] for p in got['placements']], ['mac'])
                        self.assertIn((room or {}).get('no') or 'gave no answer', got['busy']['box'])
                    self.assertEqual(bool(alloc.worker_full_reason(self.BOX, dict(idle, room=room))), not taken)
        for unread in (None, {}, {'room': None}):
            self.assertIsNone(alloc.turns_away(unread), 'a machine without rules of its own is judged as before')

    def test_a_no_strands_nothing_that_is_there_already(self):
        no = dict(self.HEALTHY, load_per_core=.2, load5_per_core=.2, load15_per_core=.2, cpu_idle_percent=100, cpu_busy_percent=0, active_workers=0, room={'share': .3, 'no': 'full, try again about 19:10'})
        silent = dict(no, room={'error': 'OSError'})
        for load in (no, silent):
            follows = alloc.place([self.BOX], {'box': load}, dict(task(), succeeds_on='box'))
            self.assertEqual([p['name'] for p in follows['placements']], ['box'], 'a worker that takes over the place of another there')
        busy = dict(no, load5_per_core=1.2)
        self.assertFalse(alloc.saturated(self.BOX, busy), 'a no to new work moves nothing that runs')
        for load, state, resumed in ((silent, 'paused', True), (no, 'paused', False), (silent, 'queued', False)):
            row = dict(task(), label='one', state=state, priority='normal', agent='claude', boundary='work', machine='box', since=1)
            with self.subTest(room=load['room'], state=state):
                window = alloc.fill_decision([self.BOX], {'box': load}, [row], [], {}, 1000)[2]
                self.assertEqual(bool(alloc.fill_decision([self.BOX], {'box': load}, [row], [], window, 1200)[0]), resumed)

    def test_profile_cpu_update_preserves_setup_and_other_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = Path(tmp) / 'machines.json'
            original = {'machines': [dict(self.BOX, cpu_budget=0.5), dict(MAC), dict(LINUX, name='physical', dedicated=True)]}
            reg.write_text(json.dumps(original))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(reg))
            run = subprocess.run([sys.executable, str(SOURCE), 'profile', '--name', 'box', '--cpu-budget', '1'],
                                 capture_output=True, text=True, env=env)
            self.assertEqual(run.returncode, 0, run.stderr)
            updated = json.loads(reg.read_text())
            self.assertEqual(updated['machines'][0], dict(original['machines'][0], cpu_budget=1.0))
            self.assertEqual(updated['machines'][1:], original['machines'][1:])
            for value in ('0', '1.01', 'nan'):
                run = subprocess.run([sys.executable, str(SOURCE), 'profile', '--name', 'box', '--cpu-budget', value],
                                     capture_output=True, text=True, env=env)
                self.assertNotEqual(run.returncode, 0)
                self.assertEqual(json.loads(reg.read_text()), updated)


class Learning(unittest.TestCase):
    def sample(self, mode, seconds, load=0.2, os_name='linux'):
        return {'mode': mode, 'seconds': seconds, 'load_per_core': load, 'os': os_name, 'kind': 'general'}

    def test_seed_until_three_clean_samples_each(self):
        self.assertEqual(alloc.recommend([self.sample('split', 10)] * 2)['source'], 'seed')

    def test_measured_faster_mode_wins(self):
        samples = [self.sample('whole', 100)] * 3 + [self.sample('split', 60)] * 3
        self.assertEqual(alloc.recommend(samples)['mode'], 'split')

    def test_busy_samples_never_set_the_default(self):
        samples = [self.sample('whole', 100)] * 3 + [self.sample('split', 300, load=0.5)] * 3 \
            + [self.sample('whole', 900, load=3.0)] * 5
        result = alloc.recommend(samples)
        self.assertEqual((result['mode'], result['whole_n']), ('whole', 3))

    def test_high_steal_sample_never_counts(self):
        samples = [self.sample('whole', 100)] * 3 + [dict(self.sample('split', 10), steal_percent=40)] * 3
        self.assertEqual(alloc.recommend(samples)['source'], 'seed')

    def test_normalizes_by_load(self):
        self.assertEqual(alloc.normalized(self.sample('whole', 100, load=2.0)), 50)


class PreferPriorityMeasure(unittest.TestCase):
    """2026-12-09: "put on remote" was read as a cap; ~10 workers loaded a 4-core box to 38 while the 8-core Mac sat
    at load 4, priority asks waited behind a load gate, and a P0 timing ran on the overloaded box."""
    BOX = dict(IDLE_LINUX, load_per_core=9.5, cpu_idle_percent=0, psi_memory_some10=0.0)  # load 38 on 4 cores
    MAC_IDLE = dict(IDLE_MAC, load_per_core=0.5, cpu_idle_percent=70, swap_io_mib_s=0.0)  # load 4 on 8 cores

    def test_a_named_machine_is_a_preference_that_spills_when_saturated(self):
        result = alloc.place([MAC, LINUX], {'mac': self.MAC_IDLE, 'box': self.BOX}, dict(task(), prefer='box'))
        self.assertEqual(result['placements'][0]['name'], 'mac')
        self.assertEqual(result['spilled_from'], 'box')
        self.assertTrue(result['spill_reason'])

    def test_a_named_machine_wins_while_under_its_busy_line_then_spills(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=60, psi_memory_some10=0.0)
        named_mac = alloc.place([MAC, LINUX], {'mac': self.MAC_IDLE, 'box': dict(box)}, dict(task(), prefer='mac'))
        self.assertEqual(named_mac['placements'][0]['name'], 'mac')  # "on this machine" beats remote-first
        self.assertIsNone(named_mac['spilled_from'])
        result = alloc.place([MAC, LINUX], {'mac': self.MAC_IDLE, 'box': box}, dict(task(), prefer='box'), count=4)
        names = [p['name'] for p in result['placements']]
        self.assertEqual(names[0], 'box')
        self.assertIn('mac', names)  # the box hits its busy line; the rest spill instead of queueing
        self.assertEqual(result['spilled_from'], 'box')

    def test_high_priority_takes_the_least_loaded_machine_orchestrator_included(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=50, psi_memory_some10=0.0)
        mac = dict(self.MAC_IDLE, cpu_idle_percent=85)
        loads = lambda: {'mac': dict(mac), 'box': dict(box)}  # noqa: E731
        self.assertEqual(alloc.place([MAC, LINUX], loads(), task())['placements'][0]['name'], 'box')  # ordinary
        high = alloc.place([MAC, LINUX], loads(), dict(task(), priority='high'))
        self.assertEqual(high['placements'][0]['name'], 'box')
        self.assertFalse(high['spill'])

    def test_a_quiet_timing_run_never_places_on_a_saturated_machine(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=8, psi_memory_some10=0.0)  # a worker still filling, past its line
        result = alloc.place([MAC, LINUX], {'mac': self.MAC_IDLE, 'box': box}, dict(task(), measure=True, quiet=True))
        self.assertEqual(result['placements'][0]['name'], 'mac')
        self.assertIsNotNone(result['placements'][0]['load_per_core'])  # the load it ran at is recorded
        both = alloc.place([MAC, LINUX], {'mac': dict(self.MAC_IDLE, cpu_idle_percent=5), 'box': box},
                           dict(task(), measure=True, quiet=True))
        self.assertEqual(both['placements'], [])
        self.assertIn('timing run waits', both['busy']['box'])


class PriorityPlacement(unittest.TestCase):
    """2026-12-09: a low-priority SRE re-check of two green PRs went to the free Mac while a teammate's merge-tonight
    PR and a P0 ticket (both high) ran on the loaded server; Simon moved the SRE task to the server himself."""
    MAC_FREE = dict(IDLE_MAC, cpu_idle_percent=80, swap_io_mib_s=0.0)
    BOX_LOADED = dict(IDLE_LINUX, load_per_core=1.2, cpu_idle_percent=3, psi_memory_some10=0.0)  # full, not overloaded
    BOX_OVERLOADED = dict(IDLE_LINUX, load_per_core=2.0, cpu_idle_percent=1, psi_memory_some10=0.0)

    @staticmethod
    def held(name, level, label):
        return {'name': name, 'task': dict(task(), priority=level), 'label': label}

    def highs_on_box(self):
        return [self.held('box', 'high', 'merge tonight PR'), self.held('box', 'high', 'P0 ticket')]

    def loads(self, box):
        return {'mac': dict(self.MAC_FREE), 'box': dict(box)}

    def test_labels_classify_into_high_normal_and_low(self):
        for label, level in (('SRE checkout-guard PR recheck', 'low'), ('verify already green PRs', 'low'),
                             ('config learning', 'low'), ("teammate's PR: merge tonight", 'high'),
                             ('P0 ticket fix', 'high'), ('build the settings screen', 'normal'),
                             ('robotics notes', 'normal'), (None, 'normal')):
            with self.subTest(label=label):
                self.assertEqual(alloc.classify_priority(label)[0], level)

    def test_a_low_sre_task_goes_to_the_loaded_server_while_the_mac_is_free_and_highs_get_offered_the_mac(self):
        highs = self.highs_on_box()
        normal = alloc.place([MAC, LINUX], self.loads(self.BOX_LOADED), task(), held=highs)
        self.assertEqual(normal['placements'][0]['name'], 'mac')  # the old outcome: the full server spills to the Mac
        low = alloc.place([MAC, LINUX], self.loads(self.BOX_LOADED), dict(task(), priority='low'), held=highs)
        self.assertEqual(low['placements'][0]['name'], 'box')
        self.assertIn('high work on box waits', low['busy']['mac'])
        moves = alloc.priority_moves([MAC, LINUX], self.loads(self.BOX_LOADED), highs)
        self.assertEqual([(m['label'], m['from'], m['to']) for m in moves],
                         [('merge tonight PR', 'box', 'mac'), ('P0 ticket', 'box', 'mac')])

    def test_a_low_task_waits_rather_than_take_the_mac_while_high_work_waits_on_an_overloaded_server(self):
        low = alloc.place([MAC, LINUX], self.loads(self.BOX_OVERLOADED), dict(task(), priority='low'),
                          held=self.highs_on_box())
        self.assertEqual(low['placements'], [])  # exit 75: it queues; the highs take the Mac first
        self.assertIn('overloaded', low['busy']['box'])
        # with no high work anywhere, a low task may take the orchestrator last, under its busy line
        alone = alloc.place([MAC, LINUX], self.loads(self.BOX_OVERLOADED), dict(task(), priority='low'))
        self.assertEqual(alone['placements'][0]['name'], 'mac')
        self.assertEqual(alone['placements'][0]['tier'], 5)

    def test_a_low_task_never_takes_the_mac_while_the_mac_holds_high_work(self):
        held = [self.held('mac', 'high', 'P0 ticket')]
        low = alloc.place([MAC, LINUX], self.loads(self.BOX_OVERLOADED), dict(task(), priority='low'), held=held)
        self.assertEqual(low['placements'], [])
        self.assertIn('it holds high work', low['busy']['mac'])

    def test_a_low_task_needing_a_mac_only_login_stays_on_the_mac_whatever_its_priority(self):
        mac = dict(MAC, audit=dict(MAC['audit'], inventory={'connectors': [], 'logins': ['gh'], 'browser_profiles': None}))
        low = alloc.place([mac, LINUX], self.loads(self.BOX_LOADED), dict(task(), priority='low', needs=['login:gh']),
                          held=self.highs_on_box())
        self.assertEqual(low['placements'][0]['name'], 'mac')

    def test_high_work_does_not_wait_behind_low_work_on_the_mac(self):
        mac = dict(self.MAC_FREE, load_per_core=1.1, cpu_idle_percent=40)  # past the orchestrator core cap
        loads = lambda: {'mac': dict(mac), 'box': dict(self.BOX_OVERLOADED)}  # noqa: E731
        alone = alloc.place([MAC, LINUX], loads(), dict(task(), priority='high'), count=2)
        self.assertEqual([p['name'] for p in alone['placements']], ['mac'])  # no server can: the Mac, one at a time
        held = [self.held('mac', 'low', 'SRE recheck')]
        high = alloc.place([MAC, LINUX], loads(), dict(task(), priority='high'), held=held)
        self.assertEqual(high['placements'][0]['name'], 'mac')
        self.assertEqual(high['yield'], [{'label': 'SRE recheck', 'from': 'mac'}])

    def test_should_move_sends_low_work_off_the_mac_and_high_work_off_a_busy_server(self):
        box_room = dict(IDLE_LINUX, cpu_idle_percent=60, psi_memory_some10=0.0)
        loads = {'mac': dict(self.MAC_FREE), 'box': box_room}
        low = dict(task(), priority='low')
        moved = alloc.balance_decision([MAC, LINUX], loads, low, 'mac', 'running', remaining_s=300,
                                       checkpoint_clean=True)
        self.assertFalse(moved['move'])  # priority alone cannot migrate running work
        stays = alloc.balance_decision([MAC, LINUX], loads, low, 'mac', 'running', remaining_s=300)
        self.assertFalse(stays['move'])  # running with no clean checkpoint: let it finish
        self.assertFalse(alloc.balance_decision([MAC, LINUX], loads, task(), 'mac', 'queued', 300)['move'])
        high = alloc.balance_decision([MAC, LINUX], self.loads(self.BOX_LOADED), dict(task(), priority='high'),
                                      'box', 'queued', remaining_s=300)
        self.assertEqual((high['move'], high['to']), (True, 'mac'))
        self.assertIn('high priority leaves box', high['reason'])

    def test_place_classifies_from_the_label_holds_the_priority_and_release_ends_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'machines.json'
            registry.write_text(json.dumps({'machines': [MAC, LINUX]}))
            fixture = Path(tmp) / 'probe.json'
            fixture.write_text(json.dumps({'mac': {'load': dict(self.MAC_FREE, cores=8, ram_gib=24)},
                                           'box': {'load': dict(self.BOX_LOADED, cores=4, ram_gib=16)}}))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry), AGENT_ALLOCATOR_PROBE_FIXTURE=str(fixture))
            run = lambda *a: subprocess.run([sys.executable, str(SOURCE)] + list(a), capture_output=True,  # noqa: E731
                                            text=True, env=env)
            high = run('place', '--boundary', 'work', '--priority', 'high', '--prefer', 'box', '--label', 'P0 ticket')
            self.assertEqual(high.returncode, 0, high.stdout + high.stderr)
            self.assertIn('place on mac', high.stdout)  # "on remote" spills: the server is full, the Mac is free
            rows = json.loads((Path(tmp) / 'reservations.json').read_text())
            self.assertTrue(rows[0]['hold'] > rows[0]['expires'])
            low = run('place', '--boundary', 'work', '--label', 'SRE recheck of green PRs')
            self.assertIn('priority: low (label names "sre")', low.stdout)
            self.assertIn('place on box', low.stdout)
            self.assertIn('busy mac: low priority stays off the orchestrator: it holds high work', low.stdout)
            self.assertEqual(run('release', '--label', 'P0 ticket').returncode, 0)
            self.assertEqual(run('release', '--label', 'P0 ticket').returncode, 1)


class FillFreeCapacity(unittest.TestCase):
    def test_fill_recovers_pending_migration_without_starting_one_on_pressure(self):
        import subscription_switch
        from types import SimpleNamespace
        from contextlib import ExitStack
        load = dict(IDLE_MAC,swap_io_mib_s=13.3,agents=12,mem_available_gib=5.5,ram_gib=24)
        data = dict(machines=[MAC,LINUX])
        loads = dict(mac=load,box=dict(IDLE_LINUX))
        with tempfile.TemporaryDirectory() as raw,ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ,AGENT_HOME=raw,AGENT_MACHINE_REGISTRY=str(Path(raw)/'machines.json')))
            for key in ('AGENT_ALLOCATOR_PROBE_FIXTURE','AGENT_HOST_LOAD_FIXTURE'):
                stack.enter_context(mock.patch.dict(os.environ,{key:''}))
            for name,value in [('read_registry',data),('live_loads',(loads,[])),('read_parked',[]),
                               ('fill_decision',([],{},{})),('live_reroute',[]),('run_hold_sync',[]),
                               ('log_rows',None),('_write_rows',None),('apply_reservations',None)]:
                stack.enter_context(mock.patch.object(alloc,name,return_value=value))
            import session_rotate
            stack.enter_context(mock.patch.object(session_rotate,'start_due',return_value=None))
            start=stack.enter_context(mock.patch.object(subscription_switch,'start_rebalance',return_value=123))
            pending=stack.enter_context(mock.patch.object(subscription_switch,'pending_rebalance',return_value=False))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(alloc.cmd_fill(SimpleNamespace(dry_run=False,json=True)),1)
            start.assert_not_called()
            pending.return_value = True
            with contextlib.redirect_stdout(io.StringIO()):
                alloc.cmd_fill(SimpleNamespace(dry_run=False,json=True))
            start.assert_called_once()
            start.reset_mock()
            with mock.patch.dict(os.environ,AGENT_ALLOCATOR_PROBE_FIXTURE='replay-only'),contextlib.redirect_stdout(io.StringIO()):
                alloc.cmd_fill(SimpleNamespace(dry_run=False,json=True))
            start.assert_not_called()
            pending.return_value = False
            loads['mac']=dict(load,swap_io_mib_s=0)
            with contextlib.redirect_stdout(io.StringIO()):
                alloc.cmd_fill(SimpleNamespace(dry_run=False,json=True))
            start.assert_not_called()

    """2026-12-09: the 4-core box sat at 67% idle, 0.36 per core for hours while five paused heavy workers waited on a
    manual "resume heavy" the orchestrator forgot (Simon: "ensure the remote server is not wasting time if it's got
    free capacity ... don't overoptimise")."""
    FREE_BOX = dict(IDLE_LINUX, load_per_core=0.36, cpu_idle_percent=67, psi_memory_some10=0.0, swap_io_mib_s=0.0)
    HALF_BOX = dict(FREE_BOX, load_per_core=0.6, cpu_idle_percent=40)  # one slot free, none to spare
    MAC_FULL = dict(IDLE_MAC, load_per_core=1.2, cpu_idle_percent=10)

    @staticmethod
    def row(label, level, state='paused', machine='box', at=0):
        return {'label': label, 'agent': 'claude', 'boundary': 'work', 'priority': level, 'state': state, 'machine': machine, 'worker': 'w-' + label, 'at': at}

    def decide(self, box, parked, window, now_ts, held=()):
        return alloc.fill_decision([MAC, LINUX], {'mac': dict(self.MAC_FULL), 'box': dict(box)}, parked, list(held),
                                   window, now_ts)

    def test_a_free_box_resumes_one_paused_task_highest_priority_first_after_two_reads(self):
        parked = [self.row('t64', 'low', at=1), self.row('t62', 'normal', at=2), self.row('t67', 'normal', at=3)]
        picks, notes, window = self.decide(self.FREE_BOX, parked, {}, 1000)
        self.assertEqual(picks, [])  # first free read opens the window only
        self.assertIn('window opening', notes['box'])
        picks, notes, window = self.decide(self.FREE_BOX, parked, window, 1000 + 130)
        self.assertEqual([(p['label'], p['to']) for p in picks], [('t62', 'box')])  # normal before low, oldest first
        self.assertNotIn('box', window)  # the pick restarts the window: one start per sustained-free window

    def test_paused_worker_requires_its_own_machine_login_and_platform(self):
        row = self.row('pinned', 'live')
        for change in ({'agent': 'codex'}, {'kind': 'ios'}, {'needs': ['android-sdk']},
                       {'machine': None}, {'boundary': None}):
            with self.subTest(change=change):
                parked = [dict(row, **change)]
                _, _, window = self.decide(self.FREE_BOX, parked, {}, 1000)
                self.assertEqual(self.decide(self.FREE_BOX, parked, window, 1130)[0], [])

    def test_a_new_row_without_a_provider_is_filled_as_the_first_of_the_balance(self):
        row = self.row('fresh', 'high')
        del row['agent']
        row.update(state='queued', worker=None, machine=None)
        with mock.patch('worker_launch.agent_setup.worker_provider_order', return_value=['anthropic']):
            _, _, window = self.decide(self.FREE_BOX, [row], {}, 1000)
            picks, notes, _ = self.decide(self.FREE_BOX, [row], window, 1130)
        self.assertEqual([p['agent'] for p in picks], ['claude'], notes)

    def test_legacy_paused_worker_uses_recorded_provider_or_reports_hold(self):
        row = self.row('legacy', 'high')
        del row['agent']
        row.update(worker='box/t1', brief='Provider: Claude')
        _, _, window = self.decide(self.FREE_BOX, [row], {}, 1000)
        picks, _, _ = self.decide(self.FREE_BOX, [row], window, 1130)
        self.assertEqual([(p['to'],p['worker'],p['agent']) for p in picks], [('box','box/t1','claude')])
        row['brief'] = 'Resume the verification'
        picks, notes, _ = self.decide(self.FREE_BOX, [row], window, 1130)
        self.assertEqual(picks, [])
        self.assertIn('provider missing', notes['box'])

    def test_a_task_measured_smaller_than_a_slot_is_charged_what_it_grows_to_and_the_floor_stays(self):
        """29 Dec 2026: a repair agent of under 1 GiB waited all morning for 8 GiB on a Mac that had 6.4 free."""
        mac = dict(MAC, _quiet_order=None)
        why = lambda ram, **k: alloc.fill_reason(mac, dict(IDLE_MAC, mem_available_gib=ram), [mac], **k)  # noqa: E731
        self.assertIn('4.0 GiB committed plus 4 GiB floor', why(6.4))
        self.assertIsNone(why(6.4, ram_gib=2))
        self.assertIn('plus 4 GiB floor', why(5.5, ram_gib=2))

    def test_small_server_fill_charges_the_candidate_and_existing_reservations_once(self):
        import copy
        machine=copy.deepcopy(LINUX)
        machine.update(dedicated=True,role='worker')
        machine['audit']['hardware']['ram_gib']=7.1
        reading=dict(self.FREE_BOX, ram_gib=7.1,mem_available_gib=5.3,cpu_idle_percent=85,load_per_core=.05)
        self.assertIsNone(alloc.fill_reason(machine,reading,[machine]))
        row=self.row('ready','high')
        loads={'box':reading}
        _,_,window=alloc.fill_decision([machine],loads,[row],[],{},1000)
        picks,_,_=alloc.fill_decision([machine],loads,[row],[],window,1121)
        self.assertEqual([p['to'] for p in picks],['box'])
        self.assertEqual(reading['mem_available_gib'],5.3)
        alloc.charge(reading,machine['audit']['hardware'])
        self.assertIn('one start at a time',alloc.fill_reason(machine,reading,[machine]))
        both=dict(reading)
        alloc.charge(both,machine['audit']['hardware'])
        rejected=alloc.thrash_reason(both,machine)
        self.assertIn('5.3 GiB measured',rejected)
        self.assertIn('8.0 GiB committed',rejected)
        self.assertNotIn('-2.7',rejected)

    def test_failed_background_scan_leaves_existing_placement_available(self):
        import outcome_verification
        with mock.patch.dict(os.environ,{'AGENT_ALLOCATOR_PROBE_FIXTURE':'','AGENT_ALLOCATOR_HERDR_FIXTURE':''}), \
             mock.patch.object(outcome_verification,'scan',side_effect=AssertionError('foreground scan')), \
             mock.patch.object(alloc.subprocess,'Popen',side_effect=OSError('unavailable')) as spawn:
            alloc.schedule_outcome_scan()
            self.assertTrue(spawn.call_args.kwargs['close_fds'])
            self.assertIn('--defer',spawn.call_args.args[0])

    def test_stale_or_invalid_native_ram_never_makes_a_machine_free(self):
        for sample in (dict(mem_available_gib=-2.7),dict(mem_available_gib=float('nan')),
                       dict(mem_available_gib=5.3,ram_sampled_at=800),
                       dict(mem_available_gib=5.3,ram_sampled_at=1200)):
            with self.subTest(sample=sample),mock.patch.object(alloc.time,'time',return_value=1000):
                why=alloc.fill_reason(LINUX,dict(self.FREE_BOX,**sample),[LINUX])
                self.assertRegex(why,'stale|invalid')
        self.assertIsNotNone(alloc.fill_reason(LINUX,dict(self.FREE_BOX,mem_available_gib=0.8),[LINUX]))

    def test_reservation_arithmetic_keeps_exact_backlog_ceiling(self):
        for load, allowed in ((7, True), (7.001, False)):
            reading = {'load_per_core':load/6}
            for _ in range(2):
                alloc.charge(reading, {'cores':6})
            self.assertEqual(alloc.cpu_backlog_reason({}, reading) is None, allowed)
        self.assertIsNotNone(alloc.cpu_backlog_reason({}, {'load_per_core':6.01/4}))

    def test_a_dip_or_a_long_gap_never_starts_work(self):
        parked = [self.row('t62', 'normal')]
        _, _, window = self.decide(self.FREE_BOX, parked, {}, 1000)
        _, notes, window = self.decide(dict(self.FREE_BOX, cpu_idle_percent=5), parked, window, 1060)
        self.assertIn('no headroom', notes['box'])
        picks, _, window = self.decide(self.FREE_BOX, parked, window, 1200)
        self.assertEqual(picks, [])  # freed again: a new window
        picks, _, _ = self.decide(self.FREE_BOX, parked, {'box': {'free_since': 0, 'last': 10}}, 5000)
        self.assertEqual(picks, [])  # reads 4990 s apart prove nothing sustained

    def test_the_reserve_slot_keeps_a_running_priority_worker_unslowed(self):
        parked = [self.row('t62', 'normal')]
        _, _, window = self.decide(self.HALF_BOX, parked, {}, 1000)
        picks, notes, _ = self.decide(self.HALF_BOX, parked, window, 1200)
        self.assertEqual(picks, [])
        self.assertIn('no headroom with 1 reserve slot', notes['box'])

    def test_low_work_never_resumes_beside_held_high_work_but_normal_does(self):
        held = [{'name': 'box', 'task': dict(task(), priority='high'), 'label': '#1931'}]
        parked = [self.row('sre', 'low')]
        _, _, window = self.decide(self.FREE_BOX, parked, {}, 1000, held)
        picks, notes, _ = self.decide(self.FREE_BOX, parked, window, 1200, held)
        self.assertEqual(picks, [])
        self.assertIn('nothing parked for it', notes['box'])
        picks, _, _ = self.decide(self.FREE_BOX, parked + [self.row('t62', 'normal')], window, 1200, held)
        self.assertEqual([p['label'] for p in picks], ['t62'])

    def test_fill_skips_mac_only_running_and_waiting_rows_on_the_server(self):
        parked = [dict(self.row('#1923 walk', 'high', state='queued', machine=None), where='mac'),
                  dict(self.row('#2032', 'high', state='running', machine=None)),
                  dict(self.row('#2036', 'high', state='waiting-human', machine=None), on="Simon's look"),
                  self.row('pip', 'low', state='queued', machine=None)]
        _, _, window = self.decide(self.FREE_BOX, parked, {}, 1000)
        picks, _, _ = self.decide(self.FREE_BOX, parked, window, 1200)
        # the queue's other states belong to work_queue.py; the Mac's idle reading no longer keeps its own walk off it
        self.assertEqual([p['label'] for p in picks], ['#1923 walk', 'pip'])

    def test_fill_leaves_fresh_work_for_authoritative_queue_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queued = dict(label='queued fix', state='queued', priority='high', boundary='work', agent='codex')
            (root / 'parked.json').write_text(json.dumps([queued]))
            (root / 'fill-window.json').write_text(json.dumps(
                {'box': {'free_since': time.time() - 300, 'last': time.time() - 150}}))
            fixture = root / 'probe.json'
            fixture.write_text(json.dumps({'mac': {'load': dict(self.MAC_FULL, cores=8, ram_gib=24)},
                                           'box': {'load': dict(self.FREE_BOX, cores=4, ram_gib=16)}}))
            registry = root / 'machines.json'
            registry.write_text(json.dumps({'machines': [MAC, LINUX]}))
            with mock.patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry),
                                 AGENT_ALLOCATOR_PROBE_FIXTURE=str(fixture)), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(alloc.main(['fill']), 1)
                self.assertIn('queue: python3 ~/.agents/bin/work_queue.py next --machine mac', out.getvalue())
                self.assertEqual(json.loads((root / 'parked.json').read_text()), [queued])

    def test_cli_park_then_fill_twice_prints_the_resume_line_and_charges_the_box(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'machines.json'
            registry.write_text(json.dumps({'machines': [MAC, LINUX]}))
            fixture = Path(tmp) / 'probe.json'
            fixture.write_text(json.dumps({'mac': {'load': dict(self.MAC_FULL, cores=8, ram_gib=24)},
                                           'box': {'load': dict(self.FREE_BOX, cores=4, ram_gib=16)}}))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry), AGENT_ALLOCATOR_PROBE_FIXTURE=str(fixture))
            run = lambda *a: subprocess.run([sys.executable, str(SOURCE)] + list(a), capture_output=True,  # noqa: E731
                                            text=True, env=env)
            self.assertNotEqual(run('park', '--label', 't62', '--state', 'paused').returncode, 0)  # needs --machine
            self.assertEqual(run('park', '--label', 't62', '--state', 'paused', '--machine', 'box',
                                 '--worker', 'box/t62', '--boundary', 'work', '--cwd', tmp,
                                 '--agent', 'claude').returncode, 0)
            parked = json.loads((Path(tmp) / 'parked.json').read_text())[0]
            self.assertEqual((parked['boundary'], parked['agent'], parked['cwd']), ('work', 'claude', str(Path(tmp).resolve())))
            self.assertEqual(parked['agent_why'], 'it continues a session on that provider')
            env['CLAUDECODE'] = '1'   # a Claude lead parks new work: its own provider is not the row's
            for flags, label in (((), 'new'), (('--agent', 'claude'), 'wished')):
                said = run('park', '--label', label, '--state', 'queued', '--boundary', 'work', '--cwd', tmp,
                           '--brief', 'Provider: claude. Fix the copy.', *flags)
                self.assertEqual(said.returncode, 0, said.stderr)
                self.assertIn('not used', said.stderr)
                new = json.loads((Path(tmp) / 'parked.json').read_text())[-1]
                self.assertEqual((new.get('agent'), new.get('agent_why')), (None, None), label)
            run('unpark', '--label', 'new'), run('unpark', '--label', 'wished')
            # A parked paused worker keeps what its own launch record says, else nothing: never the parking lead's provider.
            receipts = Path(tmp) / '.agents' / 'state' / 'worker-launches'
            receipts.mkdir(parents=True)
            (receipts / (hashlib.sha256(b'box/t63').hexdigest() + '.json')).write_text(json.dumps({'address': 'box/t63', 'provider': 'openai'}))
            for worker, want in (('box/t63', 'codex'), ('box/t64', None)):   # none on file: refused, nothing waits for nothing
                said = subprocess.run([sys.executable, str(SOURCE), 'park', '--label', 'mine', '--state', 'paused', '--machine', 'box',
                                       '--worker', worker, '--boundary', 'work', '--cwd', tmp, '--brief', 'Resume it.'],
                                      capture_output=True, text=True, env=dict(env, HOME=tmp))
                self.assertEqual(said.returncode == 0, want is not None, said.stderr)
                self.assertEqual([r.get('agent') for r in json.loads((Path(tmp) / 'parked.json').read_text()) if r.get('worker') == worker],
                                 [want] if want else [], said.stderr)
                self.assertEqual('give --agent' in said.stderr, want is None, said.stderr)
            run('unpark', '--label', 'mine')
            first = run('fill')
            self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
            window = Path(tmp) / 'fill-window.json'
            window.write_text(json.dumps({'box': {'free_since': time.time() - 300, 'last': time.time() - 150}}))
            second = run('fill')
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertIn('resume: t62 on box (normal): hc send box/t62 "resume heavy"', second.stdout)
            self.assertEqual(json.loads((Path(tmp) / 'parked.json').read_text()), [])
            self.assertEqual(json.loads((Path(tmp) / 'reservations.json').read_text())[0]['label'], 't62')


class OnePriorityModel(unittest.TestCase):
    """2026-12-09 replays: one priority model (live > high > normal > low) decides placement, preemption and resume
    (Simon: "the load balancing needs constant refinement and refactors because it's still not very good at all in
    many many cases")."""
    MAC_TAPPED = dict(IDLE_MAC, load_per_core=1.5, cpu_idle_percent=0, swap_io_mib_s=0.0)  # ~20 agents, 0% idle
    BOX_IDLE = dict(IDLE_LINUX, load_per_core=0.2, cpu_idle_percent=80, psi_memory_some10=0.0)
    BOX_38 = dict(IDLE_LINUX, load_per_core=9.5, cpu_idle_percent=0, psi_memory_some10=0.0)  # load 38 on 4 cores

    def test_levels_rank_live_first_and_labels_classify_live(self):
        self.assertEqual(alloc.PRIORITIES, ('live', 'high', 'normal', 'low'))
        self.assertLess(alloc.LEVEL_ORDER['live'], alloc.LEVEL_ORDER['high'])
        self.assertEqual(alloc.classify_priority('live walk: chip overlap fix')[0], 'live')
        self.assertEqual(alloc.classify_priority('P0 ticket')[0], 'high')

    def test_live_takes_the_least_loaded_machine_like_high(self):
        mac = dict(IDLE_MAC, load_per_core=0.3, cpu_idle_percent=85, swap_io_mib_s=0.0)
        box = dict(IDLE_LINUX, cpu_idle_percent=50, psi_memory_some10=0.0)
        live = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, dict(task(), priority='live'))
        self.assertEqual(live['placements'][0]['name'], 'box')

    def test_case5_a_tapped_mac_sends_stacks_and_live_work_to_the_box(self):
        """The Mac ran ~20 agents at 1.5 per core and 0% idle while walk stacks and previews kept landing there."""
        docker_box = machine('box', 'linux', dict(LINUX_CAPS, docker=True), 4, 16, 'work', [WORK_CLAUDE])
        for level in ('normal', 'live'):
            with self.subTest(level=level):
                got = alloc.place([MAC, docker_box], {'mac': dict(self.MAC_TAPPED), 'box': dict(self.BOX_IDLE)},
                                  dict(task(), needs=['docker'], priority=level))
                self.assertEqual(got['placements'][0]['name'], 'box')

    def test_live_resumes_before_high_in_fill(self):
        free = dict(self.BOX_IDLE, load_per_core=0.36, cpu_idle_percent=67, swap_io_mib_s=0.0)
        parked = [{'label': 'p0', 'agent':'claude', 'agent_why':'his words', 'boundary':'work', 'priority': 'high', 'state': 'queued', 'machine': None, 'at': 1},
                  {'label': 'walk fix', 'agent':'claude', 'agent_why':'his words', 'boundary':'work', 'priority': 'live', 'state': 'queued', 'machine': None, 'at': 2}]
        loads = lambda: {'mac': dict(self.MAC_TAPPED), 'box': dict(free)}  # noqa: E731
        _, _, window = alloc.fill_decision([MAC, LINUX], loads(), parked, [], {}, 1000)
        picks, _, _ = alloc.fill_decision([MAC, LINUX], loads(), parked, [], window, 1130)
        self.assertEqual(picks[0]['label'], 'walk fix')

    def test_case7_a_free_box_with_nothing_parked_prints_a_pull_line(self):
        """A teammate's ship queue (12 PRs) waited overnight: no rule pulled the next queue in while priority work was light."""
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'machines.json'
            registry.write_text(json.dumps({'machines': [MAC, LINUX]}))
            fixture = Path(tmp) / 'probe.json'
            fixture.write_text(json.dumps({'mac': {'load': dict(self.MAC_TAPPED, cores=8, ram_gib=24)},
                                           'box': {'load': dict(self.BOX_IDLE, cores=4, ram_gib=16)}}))
            (Path(tmp) / 'fill-window.json').write_text(json.dumps(
                {'box': {'free_since': time.time() - 300, 'last': time.time() - 150}}))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry), AGENT_ALLOCATOR_PROBE_FIXTURE=str(fixture),
                       AGENT_ORCHESTRATOR_LOG=str(Path(tmp) / 'olog.jsonl'))
            out = subprocess.run([sys.executable, str(SOURCE), 'fill'], capture_output=True, text=True, env=env)
            self.assertIn('pull box: idle capacity', out.stdout)
            caps = [json.loads(line) for line in (Path(tmp) / 'olog.jsonl').read_text().splitlines()]
            self.assertTrue(any(r['t'] == 'cap' and r['machine'] == 'box' and r['free'] for r in caps))


class LiveRouting(unittest.TestCase):
    """2026-12-09 case 3: a priority one-line UI fix went to a remote worker mid 9-minute build loop; the message sat
    queued, `hc interrupt` could not break in, and it took 68 min."""
    BUILDING = {'address': 'box/t62', 'machine': 'box', 'status': 'working', 'step': 'long'}
    HOLDER = {'address': 'mac/t3', 'machine': 'mac', 'status': 'idle', 'holds': ['walk-stack']}

    def test_never_routes_to_an_agent_inside_a_long_step(self):
        got = alloc.route_live([self.BUILDING, self.HOLDER])
        self.assertEqual(got['to'], 'mac/t3')
        self.assertIn('long step', got['skipped']['box/t62'])

    def test_a_working_agent_counts_as_a_long_step_unless_marked_interactive(self):
        working = {'address': 'box/t70', 'machine': 'box', 'status': 'working'}
        self.assertEqual(alloc.route_live([working])['to'], 'orchestrator')
        self.assertEqual(alloc.route_live([dict(working, step='interactive')])['to'], 'box/t70')

    def test_an_idle_agent_on_an_overloaded_box_is_skipped_and_the_orchestrator_makes_it(self):
        idle_on_box = {'address': 'box/t9', 'machine': 'box', 'status': 'idle'}
        got = alloc.route_live([self.BUILDING, idle_on_box], [MAC, LINUX],
                               {'mac': dict(IDLE_MAC), 'box': dict(OnePriorityModel.BOX_38)})
        self.assertEqual(got['to'], 'orchestrator')
        self.assertIn('overloaded', got['skipped']['box/t9'])

    def test_an_idle_agent_on_a_machine_that_says_no_is_skipped(self):
        idle = {'address': 'box/t9', 'machine': 'box', 'status': 'idle'}
        got = alloc.route_live([idle], [MAC, LINUX], {'mac': dict(IDLE_MAC), 'box': dict(IDLE_LINUX, room={'no': 'full, try again about 19:10'})})
        self.assertEqual(got['to'], 'orchestrator')
        self.assertIn('try again about 19:10', got['skipped']['box/t9'])

    def test_no_ack_in_two_minutes_reroutes(self):
        rows = [{'label': 'fix', 'to': 'box/t62', 'sent_at': 1000}]
        self.assertEqual(alloc.live_overdue(rows, 1000 + alloc.LIVE_ACK_S - 1), [])
        self.assertEqual(len(alloc.live_overdue(rows, 1000 + alloc.LIVE_ACK_S)), 1)

    def test_cli_route_ack_and_reroute_log_the_queued_seconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'machines.json'
            registry.write_text(json.dumps({'machines': []}))
            workers = Path(tmp) / 'workers.json'
            workers.write_text(json.dumps([dict(self.HOLDER, machine='nowhere')]))
            log = Path(tmp) / 'olog.jsonl'
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry), AGENT_ORCHESTRATOR_LOG=str(log))
            run = lambda *a: subprocess.run([sys.executable, str(SOURCE)] + list(a), capture_output=True,  # noqa: E731
                                            text=True, env=env)
            out = run('route', '--label', 'a', '--workers', str(workers))
            self.assertIn('route: a -> mac/t3', out.stdout)
            self.assertEqual(run('ack', '--label', 'a').returncode, 0)
            run('route', '--label', 'b', '--workers', str(workers))
            live = Path(tmp) / 'live.json'
            rows = json.loads(live.read_text())
            rows[0]['sent_at'] -= 4080  # the 68-minute case
            live.write_text(json.dumps(rows))
            check = run('live-check')
            self.assertEqual(check.returncode, 1)
            self.assertIn('reroute: live item b sent to mac/t3', check.stdout)
            logged = [json.loads(line) for line in log.read_text().splitlines() if '"live"' in line]
            self.assertEqual([r['outcome'] for r in logged], ['acked', 'rerouted'])
            self.assertGreaterEqual(logged[1]['queued_s'], 4080)


class InterleavedTiming(unittest.TestCase):
    """2026-12-09 case 4: a 30-run old-vs-new timing for a no-slower merge condition waited hours for a quiet box."""

    def test_a_timing_run_places_on_a_loaded_box_and_says_interleave(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=8, psi_memory_some10=0.0)
        mac = dict(IDLE_MAC, cpu_idle_percent=5, swap_io_mib_s=0.0)
        got = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, dict(task(), measure=True))
        self.assertTrue(got['placements'])

    def test_ab_plan_balances_the_arms_in_abba_blocks(self):
        order = alloc.ab_plan(30, seed=3)
        self.assertEqual((order.count('A'), order.count('B')), (30, 30))
        for i in range(0, 60, 4):
            block = order[i:i + 4]
            self.assertIn(block, (['A', 'B', 'B', 'A'], ['B', 'A', 'A', 'B']))

    def test_paired_verdict_holds_under_drifting_load(self):
        drift = [1 + 0.1 * i for i in range(30)]  # the box gets busier through the run
        a = [10 * d for d in drift]
        same = [10 * d * 1.005 for d in drift]
        slower = [10 * d * 1.06 for d in drift]
        self.assertTrue(alloc.ab_verdict(a, same)['no_slower'])
        self.assertFalse(alloc.ab_verdict(a, slower)['no_slower'])
        self.assertIsNone(alloc.ab_verdict(a[:3], same[:3])['no_slower'])


class HerdrNames(unittest.TestCase):
    LISTING = [{'name': 'box-vps', 'host': 'box-ssh'}]

    def test_native_identity_controls_route_selection_even_when_labels_agree(self):
        machine=dict(LINUX,ssh='ssh-a',herdr='old-native')
        selected=('core-a',42)
        channels={None:selected,'old-native':('core-b',42),'new-native':selected}
        listing=[dict(name='old-native',host='ssh-a',via=True,target='ssh -p 2222 other@ssh-a'),
                 dict(name='new-native',host='unrelated',via=True,target='ssh -i private -o StrictHostKeyChecking=yes agent@a')]
        def run(argv,**kw):
            if argv[0]=='ssh':
                self.assertEqual(argv[:-1],alloc.ssh_argv(machine))
                self.assertIn('server',argv[-1])
                identity=channels[None]
            else:
                self.assertEqual(argv[:3],['hc','exec','--on'])
                self.assertEqual(argv[4:7],['--timeout','5','--'])
                self.assertEqual(argv[7:],alloc.ROUTE_PROBE)
                identity=channels[argv[3]]
            return subprocess.CompletedProcess(argv,0,json.dumps(identity),'')
        self.assertEqual(alloc.herdr_name(machine,listing,run)[0],'new-native')
        with mock.patch.dict(channels,{'old-native':None}):
            self.assertEqual(alloc.herdr_name(machine,listing,run)[0],'new-native')
        for alias,reply in [('new-native',('core-a',43)),('old-native',selected),
                            ('new-native',['',42]),(None,None)]:
            with self.subTest(alias=alias,reply=reply),mock.patch.dict(channels,{alias:reply}):
                self.assertIsNone(alloc.herdr_name(machine,listing,run)[0])
        self.assertIsNone(alloc.herdr_name(machine,[listing[0],listing[0]],run)[0])
        self.assertIsNone(alloc.herdr_name(machine,None,run)[0])
        self.assertEqual(alloc.herdr_name(MAC,listing,run),(None,None))

    def test_status_corrects_the_registry_and_an_unknown_name_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = Path(tmp) / 'machines.json'
            data = {'machines': [dict(LINUX, herdr='box-ssh', ssh='box-ssh'), dict(LINUX, name='ghost', herdr='ghost',
                                                                                   ssh='ghost')]}
            with mock.patch.dict(os.environ, {'AGENT_MACHINE_REGISTRY': str(reg)}):
                def identity(machine,native,run,deadline):
                    return ('core',42) if native is not None or machine['name']=='box' else None
                with mock.patch.object(alloc,'route_identity',side_effect=identity):
                    lines = alloc.sync_herdr_names(data, self.LISTING)
                self.assertEqual(json.loads(reg.read_text())['machines'][0]['herdr'], 'box-vps')
            self.assertTrue(any('registry corrected' in l for l in lines))
            self.assertTrue(any(l.startswith('ghost:') and 'hc machine ls' in l for l in lines))


class PriorityHeavyHolds(unittest.TestCase):
    """2026-12-10: the 3-slot server sat over its provider CPU budget (15-min load 6.30 per core, budget 0.50) with
    about 17 workers while Simon's priority PRs waited and the Mac idled; placement acts only at dispatch, so the
    orchestrator had to message every worker by hand to hold heavy steps and send priority stages to the Mac
    (Simon: "should you prioritise those first ... and maybe use this machine if remote is capped? also does the
    config need fixed to do that automatically?")."""
    BOX = dict(LINUX, cpu_budget=0.5)
    CAPPED = dict(IDLE_LINUX, load_per_core=1.6, load15_per_core=1.5, cpu_idle_percent=40, psi_memory_some10=0.0,
                  swap_io_mib_s=0.0)
    UNDER = dict(CAPPED, load_per_core=0.3, load15_per_core=0.4, cpu_idle_percent=70)
    FREE_MAC = dict(IDLE_MAC, load_per_core=0.2, cpu_idle_percent=80, swap_io_mib_s=0.0)
    PIP = {'worker': 'server:t5', 'machine': 'box', 'priority': 'high', 'cwd': '/w/pip', 'label': 'Pip #2101'}
    SRE = {'worker': 'server:t9', 'machine': 'box', 'priority': 'normal', 'cwd': '/w/sre', 'label': 'SRE'}

    def plan(self, box_load, workers=None):
        workers = [self.PIP, self.SRE] if workers is None else workers
        return alloc.hold_plan([MAC, self.BOX], {'mac': dict(self.FREE_MAC), 'box': dict(box_load)}, workers, [], [],
                               1000)

    def test_a_capped_box_holds_lower_priority_heavy_steps_and_offloads_the_priority_stage_to_the_free_mac(self):
        plans, offloads = self.plan(self.CAPPED)
        hold = plans['box']
        self.assertEqual(hold['floor'], 'high')
        self.assertIn('provider CPU budget', hold['reason'])
        self.assertIsNone(plans['mac'])
        self.assertEqual([(o['worker'], o['from'], o['to']) for o in offloads], [('server:t5', 'box', 'mac')])
        self.assertIn('place --prefer mac --priority high', alloc.offload_line(offloads[0]))
        loadavg = (6.4, 6.3, 6.0)  # 4 cores: 1.5 per core over 15 min, still over the 0.5 budget
        self.assertIsNone(alloc.hold_reason(hold, 'high', 1010, loadavg, 4))  # priority steps go
        self.assertIn('high work goes first', alloc.hold_reason(hold, 'normal', 1010, loadavg, 4))
        self.assertIn('held', alloc.hold_reason(hold, 'low', 1010, loadavg, 4))

    def test_the_hold_lifts_when_load_drops_or_the_orchestrator_stops_refreshing_it(self):
        plans, _ = self.plan(self.CAPPED)
        hold = plans['box']
        self.assertIsNone(alloc.hold_reason(hold, 'normal', 1010, (1.0, 1.2, 1.9), 4))  # 15-min 0.475/core < 0.5
        self.assertIsNone(alloc.hold_reason(hold, 'normal', 1000 + alloc.HOLD_TTL_S, (6, 6, 6), 4))  # lapsed
        plans, offloads = self.plan(self.UNDER)
        self.assertIsNone(plans['box'])  # hold-sync lifts it on the next turn boundary
        self.assertEqual(offloads, [])

    # --- the first item
    ITEMS = [dict(pr='501', branch='page-test', head='', why='the written order'), dict(pr='502', branch='', head='', why='x')]

    def first(self, tmp):
        env = mock.patch.dict(os.environ, AGENT_HEAVY_HOLD_FILE=str(Path(tmp) / 'heavy-hold.json'))
        env.start()
        self.addCleanup(env.stop)
        folder = Path(tmp) / 'work'
        folder.mkdir()
        for argv in (['init', '-q', '-b', 'page-test'], ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '--allow-empty', '-m', 'x']):
            subprocess.run(['git', '-C', str(folder), *argv], check=True, capture_output=True)
        return folder, alloc.with_first([MAC], {'mac': None}, self.ITEMS, time.time())['mac']

    def test_lower_steps_wait_only_while_the_first_item_uses_the_machine(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, hold = self.first(tmp)
            why = lambda level, at=None: alloc.hold_reason(hold, level, at or time.time(), (0, 0, 0), 4)
            self.assertIsNone(why('normal'), 'a machine the first item does not use stayed closed')
            with alloc.first_step(str(folder), hold) as place:
                self.assertEqual(place, 0)
                for level in ('high', 'normal', 'low'):
                    self.assertIn('#501 goes first', why(level))
                self.assertIsNone(why('live'), 'what he waits for now was held')
            self.assertIn('#501', why('normal'), 'its next step found the machine taken')
            self.assertIsNone(why('normal', time.time() + alloc.FIRST_GAP_S + 1))
            self.assertIsNone(why('normal', time.time() + alloc.FIRST_KEEP_S + 1))
            with alloc.first_step(str(Path(tmp) / 'app-502'), hold) as place:
                self.assertEqual(place, 1)
                alloc.first_step_file().write_text(json.dumps(dict(pr='501', pid=999999999, at=1)))
                self.assertIsNone(why('normal'), 'a step that died held the machine')
                alloc.first_step_file().write_text(json.dumps(dict(pr='777', pid=os.getpid(), at=1)))
                self.assertIsNone(why('normal'), 'the item before it still held the machine')

    def test_a_step_started_from_the_main_checkout_is_still_the_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, hold = self.first(tmp)
            tree, other = Path(tmp) / 'tree', Path(tmp) / 'other'
            for argv in (['checkout', '-q', '-b', 'main'], ['worktree', 'add', '-q', str(tree), 'page-test'],
                         ['worktree', 'add', '-q', '-b', 'second', str(other)]):
                subprocess.run(['git', '-C', str(folder), *argv], check=True, capture_output=True)
            for script in (tree / 'walk.py', folder / 'walk.py', Path(tmp) / 'walk.py'):
                script.write_text('')
            hold['first'] = [dict(self.ITEMS[0], workers=['box/t7', 'builder-a']),
                             dict(self.ITEMS[1], branch='second', workers=['box/t9'])]
            place = lambda command=(), who=(), cwd=folder: alloc.item_place(hold, str(cwd), command=command, who=who)[0]
            for command in (['python3', str(tree / 'walk.py')], ['bash', '-c', 'cd %s && python3 walk.py' % tree],
                            ['git', '-C', str(tree), 'status'], ['python3', '../tree/walk.py'], ['npm', '--prefix=%s' % tree, 'test']):
                self.assertEqual(place(command), 0, command)
            elsewhere = ['python3', str(Path(tmp) / 'walk.py')]
            self.assertEqual(place(elsewhere, ('t7', None)), 0, 'its own worker with a script elsewhere')
            self.assertEqual(place(elsewhere, (None, 'builder-a')), 0)
            for command in (elsewhere, ['python3', str(folder / 'walk.py')], ['sh', '-c', 'echo "--here the film of #501"'],
                            ['python3', str(tree / 'no-such.py')]):
                self.assertIsNone(place(command, ('t8', 'another')), command)
            self.assertEqual(place(['python3', str(tree / 'walk.py')], ('t7', None), cwd=other), 1, 'the folder it starts in no longer decides')
            self.assertEqual(alloc.step_priority('low', hold, str(folder), None, {}, ['python3', str(tree / 'walk.py')]),
                             ('live', 'first item #501'))
            # A worktree on another branch is other work, even for the item's worker or with a path into the item's checkout.
            unlisted, loose = Path(tmp) / 'unlisted', Path(tmp) / 'loose'
            for argv in (['worktree', 'add', '-q', '-b', 'third', str(unlisted)], ['worktree', 'add', '-q', '--detach', str(loose)]):
                subprocess.run(['git', '-C', str(folder), *argv], check=True, capture_output=True)
            (unlisted / 'sub').mkdir()
            for start in (unlisted, unlisted / 'sub'):
                self.assertIsNone(place(elsewhere, ('t7', 'builder-a'), cwd=start), 'its worker in an unlisted worktree took place 0')
                self.assertIsNone(place(['python3', str(tree / 'walk.py')], cwd=start), 'a path alone took place 0 from an unlisted worktree')
            self.assertEqual(place(elsewhere, ('t7', None), cwd=loose), 0, 'a detached checkout no longer falls through')
            with alloc.first_step(str(folder), hold, who=('t7', None)) as got:
                self.assertEqual(got, 0)
                self.assertIn('#501 goes first', alloc.hold_reason(hold, 'normal', time.time(), (0, 0, 0), 4))

    def test_the_hold_names_each_machines_workers_of_an_item(self):
        box = dict(LINUX, name='box')
        workers = [dict(worker='builder-a', machine='box', cwd='/w/x', label='merge #501')]
        rows = [dict(worker='box/t7', machine='box', label='finish #501'), dict(worker='t3', machine='mac', label='other'),
                dict(label='queued #501'),
                dict(worker='box/t2', label='finish #501', state='waiting-human'), dict(worker='box/t4', label='#501', state='done')]
        terms = [dict(state='live', address='box/t8', name='builder-a'),
                 dict(state='live', address='box/t9', name='x', labels={'queue.pr': '502'}),
                 dict(state='exited', address='box/t6', name='finish-501'),
                 dict(state='live', address='box/t5', name='xx-501-login')]
        plans = alloc.with_first([MAC, box], {'mac': None, 'box': None}, self.ITEMS, 1000, workers, rows, terms)
        self.assertEqual([x.get('workers') for x in plans['box']['first']], [['box/t7', 'box/t8', 'builder-a'], ['box/t9']])
        self.assertEqual([x.get('workers') for x in plans['mac']['first']], [None, None], "another machine's terminal number counted here")
        self.assertEqual(plans['box']['first_from'], 'mac')

    def test_the_first_items_step_is_known_alive_by_its_lock_not_by_its_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, hold = self.first(tmp)
            why = lambda later=0: alloc.hold_reason(hold, 'normal', time.time() + later, (0, 0, 0), 4)
            with alloc.first_step(str(folder), hold):
                mark = json.loads(alloc.first_step_file().read_text())
                alloc.first_step_file().write_text(json.dumps(dict(mark, pid=999999999)))  # a sandbox's pid, as the host reads it
                self.assertIn('#501 goes first', why())
                with alloc.first_step(str(folder), hold):
                    pass
                self.assertIn('#501 goes first', why(alloc.FIRST_GAP_S + 1), 'one step ended and the running one was forgotten')
            alloc.first_step_file().write_text(json.dumps(dict(pr='501', pid=os.getpid(), at=1)))
            self.assertIsNone(why(), 'a dead step whose number names a stranger here still held the machine')

    def test_the_first_item_is_known_by_its_branch_head_or_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, hold = self.first(tmp)
            head = subprocess.run(['git', '-C', str(folder), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
            self.assertEqual(alloc.item_place(hold, str(folder))[0], 0)
            subprocess.run(['git', '-C', str(folder), 'checkout', '-q', '--detach'], check=True)
            self.assertEqual(alloc.item_place(hold, str(folder))[0], None)
            self.assertEqual(alloc.item_place(dict(hold, first=[dict(self.ITEMS[0], head=head)]), str(folder))[0], 0)
            for path, place in (('/w/app-501', 0), ('/w/app-5012', None), ('/w/pr502-shots', 1), ('/w/other', None), (None, None)):
                self.assertEqual(alloc.item_place(hold, path)[0], place, path)
            self.assertEqual(alloc.step_priority('low', hold, '/w/app-501', None, {}), ('live', 'first item #501'))
            self.assertEqual(alloc.step_priority('low', hold, '/w/app-502', None, {})[0], 'low')

    def test_no_second_heavy_step_where_its_worker_computes(self):
        worker = lambda **k: dict(dict(worker='box/t1', machine='box', cwd='/w/other', label='x', priority='normal'), **k)
        for w, homes in ((worker(cwd='/w/app-501'), {'box'}), (worker(label='finish #501'), {'box'}), (worker(cwd='/w/page-test'), {'box'}),
                         (worker(cwd='/w/app-5012'), set()), (worker(cwd='/w/501/app'), set()), (worker(), set()),
                         (worker(label='pr-501-shots'), {'box'}), (worker(label='fix-501'), {'box'}), (worker(label='x', pr=501), {'box'}),
                         (worker(label='xx-501-login'), set()), (worker(label='wait 501 s'), set())):
            self.assertEqual(alloc.lives_on(self.ITEMS[0], [w]), homes, w)
        now, box = time.time(), dict(LINUX, name='box')
        plans = alloc.with_first([MAC, box], {'mac': None, 'box': None}, self.ITEMS, now, [worker(cwd='/w/app-501')])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, AGENT_HEAVY_HOLD_FILE=str(Path(tmp) / 'heavy-hold.json')):
            why = lambda name, level: alloc.hold_reason(plans[name], level, now, (0, 0, 0), 4)
            self.assertIsNone(why('box', 'normal'), 'a worker that computes nothing kept the whole machine empty')
            alloc.first_step_file().write_text(json.dumps(dict(pr='501', pid=1, at=1, ended=now - alloc.HOME_GAP_S + 60)))
            self.assertIn('its worker computes on this machine', why('box', 'normal'))
            self.assertIsNone(why('box', 'live'))
            alloc.first_step_file().write_text(json.dumps(dict(pr='501', pid=1, at=1, ended=now - alloc.HOME_GAP_S - 1)))
            self.assertIsNone(why('box', 'normal'), 'its last step is long over and the machine stayed closed')
            self.assertIsNone(why('mac', 'normal'), 'the other machine was closed too')
            told = []
            push = lambda m, plan: told.append(m['name']) or True
            _, pushed = alloc.sync_holds([MAC, box], plans, {}, now, push)
            told.clear()
            alloc.sync_holds([MAC, box], alloc.with_first([MAC, box], {'mac': None, 'box': None}, self.ITEMS, now), pushed, now, push)
            self.assertEqual(told, ['box'], 'its worker left and the machine stayed closed')

    def test_a_long_step_keeps_an_hour_away_from_the_first_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, hold = self.first(tmp)
            with alloc.first_step(str(folder), hold):
                pass
            at, slept = time.time() + alloc.FIRST_GAP_S + 1, []
            self.assertIsNone(alloc.hold_reason(hold, 'normal', at, (0, 0, 0), 4))
            self.assertIn('#501', alloc.hold_reason(hold, 'normal', at, (0, 0, 0), 4, 3600))
            got = alloc.hold_wait('normal', 'x', max_wait_s=30, read=lambda: hold, clock=lambda: at + len(slept) * 30, sleep=slept.append,
                                  loadavg=lambda: (0, 0, 0), cores=4, beacon=lambda *a: None, log=lambda line: None, gap=3600)
            self.assertEqual((got[0], len(slept)), (alloc.BUSY, 1))

    def test_a_held_step_tells_the_config_check_to_stand_back(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, AGENT_HEAVY_HOLD_FILE=str(Path(tmp) / 'heavy-hold.json')):
            now, seen = time.time(), []
            hold = dict(v=1, machine='box', floor='high', reason='load 11 on 4 cores', since=now, until=now + 900, release=dict(metric='health'))
            alloc.heavy_hold_file().write_text(json.dumps(hold))
            self.assertIsNone(alloc.held_here(now), 'nothing waits yet')
            wait = lambda level, **k: alloc.hold_wait(level, 'film', max_wait_s=30, sleep=lambda s: seen.append(alloc.held_here(time.time())),
                                                     clock=lambda: time.time() + 30 * len(seen), loadavg=lambda: (11, 11, 11), cores=4,
                                                     beacon=lambda *a: None, log=lambda line: None, **k)
            self.assertEqual(wait('high')[0], 0)
            self.assertIsNone(alloc.held_here(now), 'a step that went ahead left a mark')
            self.assertEqual(wait('normal', read=lambda: hold)[0], alloc.BUSY)
            self.assertEqual(seen, [None], "a test's own hold left a mark")
            seen.clear()
            self.assertEqual(wait('normal')[0], alloc.BUSY)
            self.assertIn('load 11 on 4 cores', seen[0])
            at = json.loads(alloc.held_step_file().read_text())['at']
            self.assertIsNone(alloc.held_here(at + 3 * alloc.HOLD_RECHECK_S + 1), 'a mark nobody renewed still counts')
            gone = subprocess.Popen(['true'])
            gone.wait()
            alloc.held_step_file().write_text(json.dumps(dict(pid=gone.pid, at=now, why='x')))
            self.assertIsNone(alloc.held_here(now), 'the mark of an ended step still counts')

    def test_every_awake_machine_hears_the_order_once(self):
        asleep = dict(LINUX, name='bed', _quiet_order=dict(quiet=True, until=None))
        gone, box = dict(LINUX, name='gone', runs=['none']), dict(LINUX, name='box')
        machines, told = [MAC, asleep, gone, box], []
        push = lambda m, plan: told.append((m['name'], plan and plan.get('first') and plan['first'][0]['pr'])) or True
        empty = {m['name']: None for m in machines}
        plans = alloc.with_first(machines, empty, self.ITEMS, 1000)
        lines, pushed = alloc.sync_holds(machines, plans, {}, 1000, push)
        self.assertEqual(told, [('mac', '501'), ('box', '501')])
        self.assertIn('first item on box: #501', '\n'.join(lines))
        told.clear()
        for at in (1060, 1000 + alloc.HOLD_TTL_S):
            _, pushed = alloc.sync_holds(machines, alloc.with_first(machines, empty, self.ITEMS, at), pushed, at, push)
        self.assertEqual(told, [], 'an unchanged order was sent again')
        _, pushed = alloc.sync_holds(machines, alloc.with_first(machines, empty, self.ITEMS[::-1], 1100), pushed, 1100, push)
        self.assertEqual(told, [('mac', '502'), ('box', '502')], 'a new first item did not reach the machines')
        _, pushed = alloc.sync_holds(machines, alloc.with_first(machines, empty, self.ITEMS, 1100), pushed, 1100, push)
        told.clear()
        late = 1000 + alloc.FIRST_KEEP_S * 0.6
        _, pushed = alloc.sync_holds(machines, alloc.with_first(machines, empty, self.ITEMS, late), pushed, late, push)
        self.assertEqual([n for n, _ in told], ['mac', 'box'], 'the order ended on the machines while it still stood')
        told.clear()
        alloc.sync_holds(machines, empty, pushed, late, push)
        self.assertEqual(told, [('mac', None), ('box', None)])

    def test_a_capped_machine_keeps_its_own_hold_beside_the_order(self):
        plans, _ = self.plan(self.CAPPED)
        both = alloc.with_first([MAC, self.BOX], plans, self.ITEMS, 1000)['box']
        self.assertEqual((both['floor'], both['first'][0]['pr']), ('high', '501'))
        self.assertIn('high work goes first', alloc.hold_reason(both, 'normal', 1010, (6.4, 6.3, 6.0), 4))

    def test_nothing_with_a_priority_in_flight_holds_nothing(self):
        plans, offloads = self.plan(self.CAPPED, workers=[])
        self.assertEqual(plans, {'mac': None, 'box': None})
        self.assertEqual(offloads, [])

    def test_a_step_finds_its_priority_from_flag_env_terminal_or_checkout(self):
        hold = self.plan(self.CAPPED)[0]['box']
        self.assertEqual(alloc.step_priority('low', hold, '/w/pip', 't5', {})[0], 'low')
        self.assertEqual(alloc.step_priority(None, hold, '/x', None, {'AGENT_TASK_PRIORITY': 'high'})[0], 'high')
        self.assertEqual(alloc.step_priority(None, hold, '/x', 't5', {})[0], 'high')  # remote terminal t5
        self.assertEqual(alloc.step_priority(None, hold, '/w/pip/site/web', None, {})[0], 'high')
        self.assertEqual(alloc.step_priority(None, hold, '/w/sre', None, {})[0], 'normal')
        self.assertEqual(alloc.step_priority(None, hold, '/w/other', None, {}), ('normal', 'default'))

    def test_a_held_step_waits_with_a_beacon_and_goes_when_the_hold_lifts_and_never_stops_anything(self):
        hold = self.plan(self.CAPPED)[0]['box']
        reads = iter([hold, hold, None])
        now = [1000.0]
        beats = []

        class Beacon:
            def __enter__(self):
                return self

            def beat(self, reason):
                beats.append(reason)

            def __exit__(self, *a):
                beats.append('cleared')

        code, reason = alloc.hold_wait('normal', 'e2e', read=lambda: next(reads), clock=lambda: now[0],
                                       sleep=lambda s: now.__setitem__(0, now[0] + s), loadavg=lambda: (6, 6, 6),
                                       cores=4, beacon=lambda what, until: Beacon(), log=lambda line: None)
        self.assertEqual((code, reason), (0, None))
        self.assertEqual(len([b for b in beats if 'held' in b]), 2)
        self.assertEqual(beats[-1], 'cleared')

    def test_a_hold_that_outlasts_the_max_wait_exits_busy_loudly(self):
        hold = dict(self.plan(self.CAPPED)[0]['box'], until=10 ** 10)
        now = [1000.0]
        code, reason = alloc.hold_wait('low', 'build', max_wait_s=60, read=lambda: hold, clock=lambda: now[0],
                                       sleep=lambda s: now.__setitem__(0, now[0] + s), loadavg=lambda: (6, 6, 6),
                                       cores=4, beacon=lambda what, until: None, log=lambda line: None)
        self.assertEqual(code, alloc.BUSY)
        self.assertIn('park this task', reason)

    def test_hold_sync_pushes_changes_once_and_the_release(self):
        pushes = []
        push = lambda m, plan: pushes.append((m['name'], plan and plan['floor'])) or True  # noqa: E731
        plans, _ = self.plan(self.CAPPED)
        lines, pushed = alloc.sync_holds([MAC, self.BOX], plans, {}, 1000, push)
        self.assertEqual(pushes, [('box', 'high')])
        self.assertIn('heavy-hold box', lines[0])
        lines, pushed = alloc.sync_holds([MAC, self.BOX], plans, pushed, 1060, push)
        self.assertEqual((lines, len(pushes)), ([], 1))  # unchanged and fresh: no ssh write
        lines, pushed = alloc.sync_holds([MAC, self.BOX], self.plan(self.UNDER)[0], pushed, 1120, push)
        self.assertEqual(pushes[-1], ('box', None))
        self.assertIn('heavy-release box', lines[0])

    def test_a_live_merge_order_makes_its_pr_high(self):
        self.assertEqual(alloc.classify_priority('Pip #2101 e2e', {'2101'}), ('high', 'live merge order on #2101'))
        self.assertEqual(alloc.classify_priority('Pip #21010 e2e', {'2101'})[0], 'normal')
        self.assertEqual(alloc.classify_priority('live walk #2101', {'2101'})[0], 'live')


class Cli(unittest.TestCase):
    def test_ready_transition_wakes_queue_once_after_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = Path(tmp) / 'verify.md'
            table.write_text('| Row | Verdict | Evidence |\n|---|---|---|\n| 1 | PASS | check |\n')
            data = {'machines': [dict(LINUX, state='setup')]}
            args = type('Args', (), dict(name='box', state='ready', pass_table=str(table)))()
            with mock.patch.object(alloc, 'read_registry', return_value=data), \
                    mock.patch.object(alloc, 'write_registry'), \
                    mock.patch('work_queue.ready_machine', return_value='QUEUE NEXT: portable') as wake, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                alloc.cmd_set_state(args)
                alloc.cmd_set_state(args)
            wake.assert_called_once_with('box')
            self.assertIn('QUEUE NEXT: portable', out.getvalue())

    def test_setup_machine_refuses_regular_place_and_set_state_needs_a_green_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'machines.json'
            registry.write_text(json.dumps({'machines': [dict(LINUX, state='setup')]}))
            fixture = Path(tmp) / 'probe.json'
            fixture.write_text(json.dumps({'box': {'load': dict(IDLE_LINUX, cores=4, ram_gib=16)}}))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry), AGENT_ALLOCATOR_PROBE_FIXTURE=str(fixture))
            run = lambda *a: subprocess.run([sys.executable, str(SOURCE)] + list(a),  # noqa: E731
                                            capture_output=True, text=True, env=env)
            refused = run('place', '--boundary', 'work', '--dry-run')
            self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
            self.assertIn('machine in setup', refused.stdout)
            self.assertEqual(run('place', '--boundary', 'work', '--dry-run', '--setup').returncode, 0)
            table = Path(tmp) / 'verify.md'
            table.write_text('| Row | Verdict | Evidence |\n|---|---|---|\n| 1 | PASS | a |\n| 4b | FAIL (5) | b |\n')
            self.assertNotEqual(run('set-state', '--name', 'box', '--state', 'ready', '--pass-table', str(table)).returncode, 0)
            self.assertNotEqual(run('set-state', '--name', 'box', '--state', 'ready').returncode, 0)
            table.write_text('| Row | Verdict | Evidence |\n|---|---|---|\n| 1 | PASS | a |\n| 4b | PASS | b |\n')
            self.assertEqual(run('set-state', '--name', 'box', '--state', 'ready', '--pass-table', str(table)).returncode, 0)
            self.assertEqual(run('place', '--boundary', 'work', '--dry-run').returncode, 0)
            box = json.loads(registry.read_text())['machines'][0]
            self.assertEqual(box['ready_evidence']['pass_table'], str(table.resolve()))
            self.assertEqual(len(box['ready_evidence']['sha256']), 64)
            # A pause is sleep-order: setup on a ready machine needs the setup change named (the asus hold, 2026-12-17).
            hold = run('set-state', '--name', 'box', '--state', 'setup')
            self.assertNotEqual(hold.returncode, 0)
            self.assertIn('sleep-order', hold.stderr)
            self.assertEqual(run('set-state', '--name', 'box', '--state', 'setup', '--reason', 'docker cap').returncode, 0)
            box = json.loads(registry.read_text())['machines'][0]
            self.assertEqual((box['state'], box['setup_reason'], box.get('ready_evidence')), ('setup', 'docker cap', None))
            self.assertTrue(box['setup_since'])

    def test_place_refuses_ios_on_linux_fleet_with_exit_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'machines.json'
            registry.write_text(json.dumps({'machines': [LINUX]}))
            fixture = Path(tmp) / 'probe.json'
            fixture.write_text(json.dumps({'box': {'load': dict(IDLE_LINUX, cores=4, ram_gib=16)}}))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry), AGENT_ALLOCATOR_PROBE_FIXTURE=str(fixture))
            out = subprocess.run([sys.executable, str(SOURCE), 'place', '--boundary', 'work', '--kind', 'ios'],
                                 capture_output=True, text=True, env=env)
            self.assertEqual(out.returncode, 3, out.stderr)
            self.assertIn('refused box', out.stdout)

    def test_reservation_stops_two_calls_claiming_the_last_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'machines.json'
            registry.write_text(json.dumps({'machines': [LINUX]}))
            fixture = Path(tmp) / 'probe.json'
            fixture.write_text(json.dumps({'box': {'load': dict(IDLE_LINUX, load_per_core=0.4, mem_available_gib=8.5, cores=4, ram_gib=16)}}))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry), AGENT_ALLOCATOR_PROBE_FIXTURE=str(fixture))
            cmd = [sys.executable, str(SOURCE), 'place', '--boundary', 'work']
            # 8.5 GiB available: each reserved session books 4 GiB, so the second fits and the third would thrash.
            dry = subprocess.run(cmd + ['--dry-run'], capture_output=True, text=True, env=env)
            codes = [subprocess.run(cmd, capture_output=True, text=True, env=env).returncode for _ in range(3)]
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertEqual(codes, [0, 0, 75])

    def test_reservations_charge_measured_idle_too(self):
        # with CPU idle measured, idle (not the lagging load average) decides: each reserved session books 2 cores
        load = dict(IDLE_LINUX, load_per_core=0.1, cpu_idle_percent=35)
        alloc.charge(load, {'cores': 4})
        self.assertEqual(load['cpu_idle_percent'], 10.0)
        self.assertIn('CPU idle 10%', alloc.busy_reason(LINUX, load))

    def test_a_waiting_placement_queues_on_a_loaded_mac_and_starts_when_headroom_returns(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'machines.json'
            registry.write_text(json.dumps({'machines': [MAC]}))
            fixture = Path(tmp) / 'probe.json'
            hot = dict(IDLE_MAC, cpu_idle_percent=5, memory_pressure_level=4, cores=8, ram_gib=24)
            fixture.write_text(json.dumps({'mac': {'load': hot}}))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry), AGENT_ALLOCATOR_PROBE_FIXTURE=str(fixture))
            cmd = [sys.executable, str(SOURCE), 'place', '--boundary', 'personal', '--dry-run']
            now = subprocess.run(cmd, capture_output=True, text=True, env=env)
            self.assertEqual(now.returncode, 75, now.stdout + now.stderr)  # queues: never starts on the hot Mac
            self.assertIn('busy mac: macOS memory pressure critical', now.stdout)
            waiter = subprocess.Popen(cmd + ['--wait-min', '1'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, env=dict(env, AGENT_ALLOCATOR_PLACE_RETRY_S='0.2'))
            readable, _, _ = select.select([waiter.stderr], [], [], 30)
            self.assertTrue(readable, 'placement did not enter its headroom wait')
            waiting = waiter.stderr.readline()
            fixture.write_text(json.dumps({'mac': {'load': dict(hot, memory_pressure_level=1)}}))
            out, err = waiter.communicate(timeout=30)
            self.assertEqual(waiter.returncode, 0, out + err)
            self.assertIn('waiting for headroom', waiting + err)
            self.assertRegex(waiting + err, r'\d+s elapsed')
            self.assertIn('place on mac', out)

    def test_record_flags_busy_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGENT_ALLOCATOR_TIMINGS=str(Path(tmp) / 't.jsonl'))
            out = subprocess.run([sys.executable, str(SOURCE), 'record', '--mode', 'split', '--seconds', '9',
                                  '--load-per-core', '3', '--os', 'macos'], capture_output=True, text=True, env=env)
            self.assertIn('busy: excluded', out.stdout)



class AgentCap(unittest.TestCase):
    """22 Dec 2026: 7 agents on a 2-core, 7.1 GiB box, load 22, 7 kernel OOM kills. Each was placed while it looked calm."""

    def setUp(self):
        self.weak = dict(machine('asus', 'linux', LINUX_CAPS, 4, 7.1, 'shared', [WORK_CLAUDE]), dedicated=True, role='worker')
        self.weak['audit']['hardware']['physical_cores'] = 2
        self.strong = dict(machine('vps', 'linux', LINUX_CAPS, 4, 15.6, 'work', [WORK_CLAUDE]), role='worker')
        self.mac = dict(MAC, role='orchestrator')
        self.fleet = [self.weak, self.strong, self.mac]
        self.calm = dict(IDLE_LINUX, cpu_idle_percent=95, mem_available_gib=6, ram_gib=7.1)

    def loads(self, weak=0, strong=0, mac=1, **extra):
        """A fleet whose agents each run a heavy job, so 2 fill the weak server and 4 the strong one."""
        return {'asus': dict(self.calm, active_workers=weak, mem_available_gib=round(6 - 2.2 * weak, 1), **extra),
                'vps': dict(IDLE_LINUX, cpu_idle_percent=95, active_workers=strong, mem_available_gib=round(13 - 2.2 * strong, 1)),
                'mac': dict(IDLE_MAC, cpu_idle_percent=90, active_workers=mac)}

    def names(self, result):
        return [p['name'] for p in result['placements']]

    def test_caps_come_from_cores_and_ram(self):
        self.assertEqual([alloc.agent_cap(m) for m in self.fleet], [2, 4, 6], 'the size, before anything is read')

    def one_more(self, machine=None, task_=None, **reading):
        machine = machine or self.weak
        load = dict(self.calm, ram_gib=machine['audit']['hardware']['ram_gib'], **reading)
        result = alloc.place([machine], {machine['name']: load}, dict(task(), **(task_ or {})))
        return None if result['placements'] else result['busy'][machine['name']]

    def test_a_calm_machine_with_memory_left_takes_one_more_whatever_the_count(self):
        """28 Dec 2026, 19:00 (+07): "agent cap: 2 of 2" and "4 of 4" at 1 and 7 percent CPU beside named work."""
        self.assertIsNone(self.one_more(idle_workers=2, mem_available_gib=6.2), 'finished chats at their prompt are no agents at work')
        self.assertIsNone(self.one_more(self.strong, active_workers=4, mem_available_gib=11.5))
        self.assertIsNone(self.one_more(self.strong, active_workers=3, idle_workers=6, mem_available_gib=11))

    def test_a_calm_machine_short_of_memory_takes_nothing_at_any_priority(self):
        for level in ('live', 'high', 'normal', 'low'):
            why = self.one_more(task_=dict(priority=level), active_workers=2, mem_available_gib=5.2)
            self.assertIn('agent cap: 0.0 GiB left for one more beside 2 at work and 0 at their prompt, a job needs 2.5', why, level)
        self.assertIn('memory was not read', self.one_more(mem_available_gib=None))
        self.assertIn('agents were not read', self.one_more(agents_unread=True), 'no list of agents is no empty server')
        self.assertIsNone(self.one_more(mem_available_gib=5.2), 'control: the same memory with nobody there')
        self.assertIsNotNone(self.one_more(idle_workers=6, mem_available_gib=3.4), 'idle ones cost the memory they hold')
        self.assertEqual(self.names(alloc.place([self.mac], {'mac': dict(IDLE_MAC, active_workers=6)}, task(), count=2)), ['mac'],
                         'past its fixed number the orchestrator machine goes one start at a time')

    def test_starts_come_one_at_a_time_and_stay_booked_until_they_are_measured(self):
        self.assertIn('one start at a time', self.one_more(self.strong, reserved_workers=1, mem_available_gib=14))
        self.assertEqual(len(alloc.place([self.strong], self.loads(), task(), count=5)['placements']), 1)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(alloc, 'reservations_path', return_value=Path(d) / 'r.json'), \
             mock.patch.object(alloc, 'record_admits'), mock.patch.object(alloc, 'schedule_outcome_scan'):
            alloc.reserve([{'name': 'asus'}], 1000, {'worker_name': 'new'}, 'new')

            def held(minutes, active=()):
                loads = {'asus': dict(self.calm, mem_available_gib=6.0, active_workers=len(active), active_worker_names=list(active))}
                alloc.apply_reservations({'machines': [self.weak]}, loads, 1000 + minutes * 60)
                got = loads['asus']
                return got.get('reserved_workers', 0), got.get('young_workers', 0), alloc.crowd_reason(self.weak, got)
            self.assertIn('one start at a time', held(2)[2])
            # Seen at work with little memory yet: its stack comes later, so what is free now is not free (22 Dec 2026).
            booked = held(5, ['new', 'old'])
            self.assertEqual(booked[:2], (0, 1))
            self.assertIn('0.6 GiB left', booked[2])
            self.assertEqual(held(14, ['new', 'old'])[1], 1, 'past the ten minutes of its load booking too')
            self.assertEqual(held(16, ['new']), (0, 0, None), 'measured by then: the reading speaks for it')
            # The same fifteen minutes when its name never shows or it stands at its prompt.
            self.assertEqual(held(11)[:2], (0, 1), 'never seen')
            self.assertEqual(held(16), (0, 0, None))
            loads = {'asus': dict(self.calm, idle_workers=1, idle_worker_names=['new'])}
            alloc.apply_reservations({'machines': [self.weak]}, loads, 1000 + 5 * 60)
            self.assertEqual((loads['asus'].get('reserved_workers', 0), loads['asus']['young_workers']), (0, 1), 'at its prompt')
        self.assertEqual(alloc.listed_as('t9', [dict(address='t9', name='fix-9'), dict(address='t8', name='other')]), 'fix-9', 'a resume books by the name the list shows')
        self.assertEqual((alloc.listed_as('t9', []), alloc.listed_as(None, [])), ('t9', None))

    def test_three_working_agents_never_meet_on_the_small_server(self):
        """The reader's case: starts at minutes 0, 1 and 16 were three at work, 6.6 GiB of growth against 4.4 GiB. 22 Dec 2026: 7."""
        with tempfile.TemporaryDirectory() as d, mock.patch.object(alloc, 'reservations_path', return_value=Path(d) / 'r.json'), \
             mock.patch.object(alloc, 'record_admits'), mock.patch.object(alloc, 'schedule_outcome_scan'):
            for idle in (0, 1, 3):
                alloc._write_rows(alloc.reservations_path(), [])
                starts = []
                for minute in range(90):
                    names = ['w%d' % n for n in range(len(starts))]
                    load = dict(self.calm, mem_available_gib=round(6.3 - .3 * len(starts), 1), active_workers=len(starts), idle_workers=idle,
                                active_worker_names=names, idle_worker_names=['i%d' % n for n in range(idle)])
                    alloc.apply_reservations({'machines': [self.weak]}, {'asus': load}, 1000 + minute * 60)
                    if alloc.fill_reason(self.weak, load, self.fleet) is None:
                        alloc.reserve([{'name': 'asus'}], 1000 + minute * 60, {'worker_name': 'w%d' % len(starts)}, 'w')
                        starts.append(minute)
                self.assertEqual(len(starts), 1 if idle else 2, (idle, starts))

    def test_a_calm_server_full_of_light_workers_stops_at_twice_its_size(self):
        """28 Dec 2026: from 14.5 GiB free the memory line alone let 16 light workers stand, with 35 GiB to grow against 8."""
        def why(at_work, **more):
            return self.one_more(self.strong, active_workers=at_work, mem_available_gib=round(14.5 - .3 * at_work, 1), **more)
        self.assertIn('8 at work, the ceiling here is 8', why(8))
        self.assertIsNone(why(7), 'the eighth starts')
        self.assertIsNone(why(7, idle_workers=6), 'chats at their prompt do not count')
        self.assertIn('8 at work, the ceiling', why(7, young_workers=1, young_idle=1), 'a young start at its prompt does')
        self.assertIn('8 at work, the ceiling', why(7, young_workers=1, young_unseen=1), 'and one that never showed')
        self.assertIsNone(why(8, task_=dict(succeeds_on='vps')), 'a successor takes the place of its own')
        self.assertEqual((alloc.agent_ceiling(self.weak), alloc.agent_ceiling(self.strong)), (4, 8))

    def test_an_unread_agent_list_sends_no_overflow_to_the_orchestrator_machine(self):
        loads = self.loads()
        for name in loads:
            loads[name] = dict(loads[name], agents_unread=True)
        held = alloc.place(self.fleet, loads, task(), count=2)
        self.assertEqual(self.names(held), ['mac'], 'no server is read, so the Mac takes one start and waits to see it')
        self.assertIn('not seen at work', held['busy']['mac'])
        for only_there in (dict(stage='native'), dict(platform='macos'), dict(succeeds_on='mac')):
            self.assertEqual(self.names(alloc.place([self.mac], loads, dict(task(), **only_there))), ['mac'])
        self.assertEqual(self.names(alloc.place([self.mac], self.loads(), task())), ['mac'], 'control: a list that was read')

    def test_an_idle_agent_that_starts_again_by_itself_has_its_room(self):
        # With nobody at work a chat costs what it holds: one start and one that wakes are the two this server carries.
        self.assertIsNone(self.one_more(idle_workers=2, mem_available_gib=5.6))
        self.assertIsNone(self.one_more(idle_workers=1, mem_available_gib=5.06), '28 Dec 2026 19:40 (+07)')
        # One at work and one at its prompt is refused on purpose: that one may wake, and three would grow by 6.6 of 7.1 GiB.
        self.assertIn('beside 1 at work and 1 at their prompt', self.one_more(active_workers=1, idle_workers=1, mem_available_gib=5.6))
        self.assertIsNone(self.one_more(active_workers=1, mem_available_gib=5.6), 'control: one at work alone')
        # It woke with a new start still young: no third one comes before both are measured.
        self.assertIn('agent cap', self.one_more(active_workers=2, young_workers=1, mem_available_gib=5.9))
        # Several awake at once: each stack or suite asks the heavy-step gate, which reads this memory line.
        self.assertIn('available RAM', alloc.thrash_reason(dict(self.calm, mem_available_gib=0.9), self.weak))

    def test_the_readings_of_the_bad_days_refuse_and_the_idle_evening_admits(self):
        """sysstat of the 2-core, 7.1 GiB server (+07): available GiB, 1-minute load on 4 threads, CPU idle percent."""
        def verdict(free, load, idle, agents=2):
            reading = dict(self.calm, mem_available_gib=free, load_per_core=load / 4, cpu_idle_percent=idle, active_workers=agents)
            return alloc.fill_reason(self.weak, reading, self.fleet) is None
        run_up = {'22 Dec 21:00': (5.41, 5.20, 18.9), '21:20': (5.36, 4.27, 27.2), '21:50': (3.73, 3.19, 41.2), '22:20': (1.05, 17.75, 16.4),
                  '22:30': (3.76, 8.52, 20), '22:50': (3.63, 22.43, 17.1), '23:10': (0.45, 78.91, 0.1), '23:20': (0.42, 63.0, 0),
                  '24 Dec 15:20': (5.45, 8.22, 56.8), '15:30': (5.25, 5.68, 14.2), '15:40': (2.12, 13.0, 20.3), '16:00': (1.19, 11.04, 10.4),
                  '22:50 ': (1.58, 9.26, 17.1), '23:00': (1.25, 8.37, 13.7)}
        self.assertEqual([at for at, seen in run_up.items() if verdict(*seen)], [])
        self.assertTrue(verdict(6.28, 0.0, 99.4, agents=1), '24 Dec 15:00, before the run-up')
        self.assertFalse(verdict(5.95, 1.11, 35.4), '28 Dec 19:30 with two at work')
        self.assertTrue(verdict(5.95, 1.11, 35.4, agents=0), 'the same with nobody at work')
        self.assertTrue(verdict(5.06, 1.47, 82.6, agents=1), '19:40')

    def test_a_worker_that_replaces_one_keeps_its_place(self):
        reading = dict(active_workers=2, mem_available_gib=3)
        self.assertIsNone(self.one_more(task_=dict(succeeds_on='asus'), **reading))
        self.assertIn('agent cap', self.one_more(task_=dict(succeeds_on='vps'), **reading))
        self.assertIsNotNone(self.one_more(task_=dict(succeeds_on='asus'), active_workers=2, mem_available_gib=0.8), 'never into thrash')

    def test_weakest_fills_last_and_takes_small_jobs_only(self):
        self.assertEqual(self.names(alloc.place(self.fleet, self.loads(), task())), ['vps'])
        self.assertEqual(self.names(alloc.place(self.fleet, self.loads(strong=4), task())), ['asus'])
        big = alloc.place(self.fleet, self.loads(strong=4), task(size='big'))
        self.assertEqual(self.names(big), ['mac'], 'a big job skips the weak box for the next strong machine with room')
        self.assertIn('small jobs only', big['busy']['asus'])
        self.assertEqual(self.names(alloc.place(self.fleet, self.loads(strong=4, mac=6), task(size='big'), count=2)), ['mac'],
                         'no server can, so the full Mac takes one and waits to see it')
        self.assertEqual(self.names(alloc.place(self.fleet, self.loads(weak=2, strong=4, mac=6),
                                                dict(task(), priority='high'), count=2)), ['mac'])

    def test_the_queue_reads_the_size_from_the_brief(self):
        row = {'boundary': 'work', 'agent': 'claude', 'priority': 'normal', 'brief': 'Walk the flow on a local stack.'}
        self.assertEqual(self.names(alloc.queued_placement(row, self.fleet, self.loads(strong=4))), ['mac'])
        row['brief'] = 'Answer the open question on PR 12.'
        self.assertEqual(self.names(alloc.queued_placement(row, self.fleet, self.loads(strong=4))), ['asus'])
        self.assertIn('agent cap', alloc.fill_reason(self.weak, self.loads(weak=2)['asus'], self.fleet))

    def test_free_cpu_without_a_free_account_takes_no_worker(self):
        loads = self.loads(weak=2, strong=4)
        loads['mac']['accounts'] = {'claude': {'seven_day': {'pct': 94, 'resets_at': 2}}}
        import subscription_balance
        def stop(provider, windows, role=None):
            return None if provider == 'openai' or role == 'orchestrator' else 'claude account here is 94% used'
        with mock.patch.object(subscription_balance, 'machine_stop', side_effect=stop):
            held = alloc.place(self.fleet, loads, dict(task(), priority='high'))
            self.assertEqual(self.names(held), [])
            self.assertIn('94% used', held['busy']['mac'])
            self.assertEqual(self.names(alloc.place(self.fleet, loads, dict(task(), role='orchestrator'))), ['mac'])
            mac = dict(self.mac, subscriptions=[WORK_CLAUDE, {'agent': 'codex', 'boundary': 'work'}])
            loads['mac']['accounts']['codex'] = {'primary': {'pct': 10, 'resets_at': 2}}
            self.assertEqual(self.names(alloc.place([mac], loads, task(agent='codex'))), ['mac'], 'the next provider may')
        with mock.patch.object(subscription_balance, 'machine_stop', side_effect=OSError):
            self.assertEqual(self.names(alloc.place(self.fleet, loads, task())), ['mac'], 'an unreadable meter refuses nothing')

    def test_job_size(self):
        for brief in ('run the Playwright e2e', '/sk:ship-finish-line-merge-or-close 12', 'record screenshots', 'npm run local'):
            self.assertEqual(alloc.job_size(brief), 'big', brief)
        for brief in ('', None, 'close the obligation', 'fix the copy\n<!-- connector-catalog -->\ndocker.compose: preview e2e'):
            self.assertEqual(alloc.job_size(brief), 'small', brief)

    def test_declared_job_size_survives_park_and_queue_placement(self):
        brief = 'Fix a script. Later the reviewer runs a browser walk on another machine.'
        self.assertEqual(alloc.job_size(brief), 'big', 'the original conservative fallback remains')
        row = dict(boundary='work', agent='claude', priority='normal', brief=brief, size='small')
        self.assertEqual(self.names(alloc.queued_placement(row, self.fleet, self.loads(strong=4, mac=6))), ['asus'])
        row['size'] = 'big'
        self.assertEqual(self.names(alloc.queued_placement(row, self.fleet, self.loads(strong=4, mac=6))), ['mac'],
                         'never the weak box: no server can, so the Mac')
        with tempfile.TemporaryDirectory() as temp:
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(Path(temp) / 'machines.json'))
            proc = subprocess.run([sys.executable, str(SOURCE), 'park', '--state', 'queued', '--label', 'declared',
                                   '--boundary', 'work', '--agent', 'claude', '--job', 'small', '--brief', brief],
                                  env=env, text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            with mock.patch.dict(os.environ, env):
                self.assertEqual(alloc.read_parked()[0]['size'], 'small')

    def test_park_stores_the_origin_of_a_folder_another_machine_holds(self):
        """29 Dec 2026: a parked server folder carried no origin, so only a same-named folder here could say whose it is."""
        import worker_launch
        box = dict(name='box', ssh='box-ssh', audit={'home': '/home/ann'})
        twin = dict(name='twin', ssh='twin-ssh', audit={'home': '/home/ann'})
        mine = dict(name='here', local=True, audit={'home': str(Path.home())})
        answers = {'box-ssh': 'https://user:t0ken@example.test/me/mine.git'}
        asked = []
        def on_machine(on, command, run):
            asked.append((on, command))
            return types.SimpleNamespace(stdout=answers[on] + '\n') if answers.get(on) else None
        with tempfile.TemporaryDirectory() as temp:
            registry = Path(temp) / 'machines.json'
            def park(cwd, machines, machine_name=None):
                registry.write_text(json.dumps({'machines': machines}))
                args = argparse.Namespace(label='far', state='queued', priority='normal', machine=machine_name, worker=None,
                                          boundary='work', kind=None, job=None, brief='build it', owner=None, where='any',
                                          agent=None, his_words='', cwd=cwd)
                with mock.patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry)), \
                        mock.patch.object(worker_launch, 'on_machine', on_machine), \
                        mock.patch.object(worker_launch, 'choose', return_value=(['anthropic'], '', '')), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as said:
                    alloc.cmd_park(args)
                    return alloc.read_parked()[0].get('project_origin'), said.getvalue()
            read = 'https://example.test/me/mine.git'
            self.assertEqual(park('/home/ann/dev/mine', [mine, box])[0], read, 'the one machine whose home holds it, no token kept')
            self.assertEqual(asked[-1], ('box-ssh', 'git -C /home/ann/dev/mine remote get-url origin'))
            self.assertEqual(park('/System/Volumes/Data/home/ann/dev/mine', [box])[0], read)
            self.assertEqual(asked[-1][1], 'git -C /home/ann/dev/mine remote get-url origin')
            got, said = park('/home/ann/dev/mine', [mine, box, twin])
            self.assertEqual(got, None, 'two machines could hold it and only one answered')
            self.assertIn('no git origin read', said)
            answers['twin-ssh'] = 'git@example.test:other/repo.git'
            self.assertEqual(park('/home/ann/dev/mine', [box, twin])[0], None, 'two machines, two repositories')
            self.assertEqual(park('/home/ann/dev/mine', [box, twin], 'box')[0], read, 'the named machine decides')
            before = len(asked)
            self.assertEqual(park(temp, [box]), (None, ''), 'a folder of this machine is read here by the sync')
            self.assertEqual(park('/home/ann/dev/mine', [mine], 'here')[0], None)
            self.assertEqual(park('/home/bob/dev/mine', [box])[0], None)
            self.assertEqual(len(asked), before)
            for greeting in ('Welcome to AcmeCorp box\n\n', 'Welcome to AcmeCorp box ', '\x1b]0;AcmeCorp box\x07'):
                answers['box-ssh'] = greeting + read
                self.assertEqual(park('/home/ann/dev/mine', [box])[0], read, 'what the login shell prints is no part of the origin')
            same_alias = dict(name='box-ssh', ssh='other-ssh', audit={'home': '/home/cy'})
            self.assertEqual(park('/home/ann/dev/mine', [box, same_alias], 'box-ssh')[0], None, 'a name that fits two machines still parks')
            with mock.patch.object(alloc, 'read_registry', side_effect=ValueError('broken')):
                self.assertEqual(park('/home/ann/dev/mine', [box])[0], None, 'a broken list of machines still parks')

    def test_park_waits_five_seconds_at_most_for_a_slow_machine(self):
        """29 Dec 2026: an outside reader's stand-in that answered slowly held one park for 30 seconds."""
        box = dict(name='box', ssh='box-ssh', audit={'home': '/home/ann'})
        waits = []
        def slow(command, **kw):
            waits.append(kw.get('timeout'))
            raise subprocess.TimeoutExpired(command, kw.get('timeout'))
        with mock.patch.object(alloc, 'read_registry', return_value={'machines': [box]}), \
                mock.patch.object(alloc.subprocess, 'run', slow):
            self.assertEqual(alloc.park_origin('/home/ann/dev/mine'), '')
        self.assertEqual(waits, [5])

    def test_a_wait_names_elapsed_time_without_relaxing_admission(self):
        result = alloc.place(self.fleet, self.loads(strong=4, mac=6), task(size='big'))
        before = copy.deepcopy(result)
        self.assertIn('901s elapsed', alloc.placement_wait(result, 901.9))
        self.assertIn('small jobs only', alloc.placement_wait(result, 901.9))
        self.assertEqual(result, before)

    def test_the_log_row_shows_agents_against_the_cap(self):
        row = alloc.capacity_rows([self.weak], {'asus': dict(self.calm, active_workers=3, idle_workers=1, mem_available_gib=3)}, [])[0]
        self.assertEqual((row['agents'], row['agent_cap'], row['idle_agents'], row['mem_available_gib'], row['free']), (3, 3, 1, 3, False))
        gone = alloc.capacity_rows([self.weak], {'asus': dict(self.calm, active_workers=7, mem_available_gib=0.4)}, [])[0]
        self.assertGreater(gone['agents'], gone['agent_cap'], 'a server out of memory reads as over its cap')


class DedicatedProfile(unittest.TestCase):
    """A dedicated box (asus: 4 cores, 7 GiB) runs flat out, admitted by memory; Simon's Mac keeps its CPU lines."""
    BOX = dict(machine('asus', 'linux', LINUX_CAPS, 4, 7.1, 'shared', [WORK_CLAUDE]), dedicated=True)
    PLAIN = machine('asus', 'linux', LINUX_CAPS, 4, 7.1, 'shared', [WORK_CLAUDE])
    # The 2026-12-11 reading on asus: CPU saturated, memory idle.
    SATURATED = {'load_per_core': 1.44, 'load5_per_core': 1.4, 'cpu_idle_percent': 0.7, 'psi_memory_some10': 0.0,
                 'mem_available_gib': 5.0, 'ram_gib': 7.1, 'steal_percent': 0.0, 'swap_io_mib_s': 0.0, 'agents': 1}

    def test_before_the_conservative_profile_refuses_a_saturated_box(self):
        self.assertEqual(alloc.slots(self.PLAIN['audit']['hardware'], self.PLAIN), 1)
        self.assertIn('CPU idle', alloc.busy_reason(self.PLAIN, dict(self.SATURATED)))
        self.assertIn('worker full', alloc.worker_full_reason(self.PLAIN, dict(self.SATURATED)))

    def test_dedicated_slots_are_capped_by_ram_per_heavy_job(self):
        # 2026-12-11: three heavy suites on asus (4 cores, 7.3 GB) OOM-killed npm ci; 2.5 GiB per heavy job
        self.assertEqual(alloc.slots(self.BOX['audit']['hardware'], self.BOX), 2)
        self.assertEqual(alloc.dedicated_slots(4, 7.3), 2)
        self.assertEqual(alloc.dedicated_slots(8, 32), 8)
        self.assertEqual(alloc.dedicated_slots(4, 2), 1)

    def test_job_memory_limits_leave_room_for_the_other_jobs(self):
        self.assertEqual(alloc.job_memory_limits(7.1, 2), {'MemoryMax': 3.6, 'MemoryHigh': 3.1, 'MemorySwapMax': 1.0})
        self.assertEqual(alloc.job_memory_limits(4, 3)['MemoryMax'], 2.5)  # never under one heavy job
        self.assertEqual(alloc.job_memory_limits(15.6, 3)['MemoryMax'], 9.0)

    def test_dedicated_is_not_busy_at_full_cpu(self):
        self.assertIsNone(alloc.busy_reason(self.BOX, dict(self.SATURATED)))
        self.assertIsNone(alloc.worker_full_reason(self.BOX, dict(self.SATURATED)))

    def test_dedicated_floor_is_memory(self):
        stalled = dict(self.SATURATED, psi_memory_some10=25.0)
        self.assertIn('memory stall', alloc.busy_reason(self.BOX, stalled))
        paging = dict(self.SATURATED, swap_io_mib_s=50.0)
        self.assertIn('swap paging', alloc.busy_reason(self.BOX, paging))
        low = dict(self.SATURATED, mem_available_gib=0.6)
        self.assertIn('available RAM 0.6 GiB under 1', alloc.busy_reason(self.BOX, low))
        self.assertIsNone(alloc.busy_reason(self.BOX, dict(self.SATURATED, mem_available_gib=1.2)))
        self.assertIn('under 4', alloc.thrash_reason(dict(self.SATURATED, mem_available_gib=1.2), self.PLAIN))

    def test_dedicated_still_queues_past_overload_and_honours_a_cpu_budget(self):
        over = dict(self.SATURATED, load_per_core=2.1, cpu_idle_percent=0.0)
        self.assertIn('overloaded', alloc.overload_reason(self.BOX, over))
        budgeted = dict(self.BOX, cpu_budget=0.5)
        self.assertIn('provider CPU budget', alloc.busy_reason(budgeted, dict(self.SATURATED, load15_per_core=0.9)))

    def test_the_daily_mac_keeps_the_conservative_profile(self):
        self.assertFalse(alloc.is_dedicated(MAC))
        self.assertIsNotNone(alloc.busy_reason(MAC, dict(BUSY_MAC, cpu_idle_percent=5.0)))

    def test_this_dedicated_reads_the_local_entry(self):
        self.assertTrue(alloc.this_dedicated({'machines': [dict(self.BOX, local=True)]}))
        self.assertFalse(alloc.this_dedicated({'machines': [dict(self.BOX, local=False), dict(MAC)]}))

    def test_profile_command_sets_and_clears_the_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = Path(tmp) / 'machines.json'
            reg.write_text(json.dumps({'machines': [dict(self.PLAIN)]}))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(reg))
            run = lambda v: subprocess.run([sys.executable, str(SOURCE), 'profile', '--name', 'asus', '--dedicated', v],  # noqa: E731
                                           capture_output=True, text=True, env=env)
            self.assertEqual(run('on').returncode, 0)
            self.assertTrue(json.loads(reg.read_text())['machines'][0]['dedicated'])
            self.assertEqual(run('off').returncode, 0)
            self.assertNotIn('dedicated', json.loads(reg.read_text())['machines'][0])


class FleetEventHooks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.sid = 'native-session-7'
        self.registry = self.root / 'machines.json'
        self.registry.write_text(json.dumps({'machines': [dict(MAC, role='orchestrator')]}))
        env = mock.patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(self.registry),
                              AGENT_DELEGATED_WORKER='0', AGENT_PROMPT_BACKGROUND='0',
                              AGENT_PROMPT_STATE=str(self.root / 'prompt'), CODEX_THREAD_ID=self.sid)
        env.start()
        self.addCleanup(env.stop)
        self.payload = {'hook_event_name': 'PostToolUse', 'session_id': self.sid, 'cwd': str(self.root),
                        'tool_name': 'Bash', 'tool_use_id': 'call-1', 'tool_input': {'command': 'private content'}}
        self.directory = alloc.event_session(self.root, self.sid)[1]

    def enable(self):
        return alloc.main(['event', '--enable', '--root', str(self.root), '--session', self.sid])

    def test_registration_and_native_event_privacy(self):
        import agent_runtime
        with mock.patch.object(alloc, 'start_event_drainer') as defer:
            self.assertEqual(self.enable(), 0)
            native = dict(self.payload, tool_name='exec_command', tool_input={'cmd': 'private content'})
            adapted = agent_runtime.adapted_payloads(native)[0]
            self.assertEqual(adapted['tool_name'], 'Bash')
            for event in alloc.FLEET_EVENTS:
                alloc.trigger_event(dict(adapted, hook_event_name=event))
            self.assertEqual(defer.call_count, 5)
            self.assertEqual(defer.call_args.args, (self.root, self.sid, self.directory))
            private_state = ''.join(p.read_text() for p in self.directory.iterdir() if p.is_file())
            self.assertNotIn('private content', private_state)

    def test_scope_and_malformed_payloads_never_spawn(self):
        with mock.patch.object(alloc, 'start_event_drainer') as defer:
            alloc.trigger_event(self.payload)
            self.assertFalse(defer.called)
            self.enable()
            defer.reset_mock()
            for invalid in (None, [], {}, dict(self.payload, session_id='other'), dict(self.payload, cwd='/'),
                            dict(self.payload, agent_type='helper'), dict(self.payload, agent_id='child'),
                            dict(self.payload, transcript_path='/tmp/subagents/x'), dict(self.payload, cwd=None),
                            dict(self.payload, hook_event_name='PreToolUse')):
                alloc.trigger_event(invalid)
            for marker in ('AGENT_DELEGATED_WORKER', 'AGENT_PROMPT_BACKGROUND'):
                with mock.patch.dict(os.environ, {marker: '1'}):
                    alloc.trigger_event(self.payload)
            self.registry.write_text(json.dumps({'machines': [dict(MAC, role='worker')]}))
            alloc.trigger_event(self.payload)
            self.assertFalse(defer.called)
        with mock.patch('sys.stdin', io.StringIO('{')):
            self.assertEqual(alloc.main(['event']), 0)

    def test_slow_or_broken_observation_cannot_hold_dispatch(self):
        with mock.patch.object(alloc,'start_event_drainer'):
            self.enable()
        key = 'a'*64
        completed = self.directory/'completed'
        children = []
        spawn = subprocess.Popen
        def slow_notification(argv, **kw):
            self.assertEqual(argv[2:],['fleet-notify',str(self.root),self.sid,key])
            # The observer waits for actual dispatch completion, then fails. Any synchronous wait deadlocks.
            program = ("import pathlib,sys,time\np=pathlib.Path(sys.argv[1])\n"
                       "for _ in range(200):\n if p.exists(): break\n time.sleep(.01)\n"
                       "if not p.exists(): sys.exit(42)\nraise RuntimeError('observation unavailable')")
            child = spawn([sys.executable,'-c',program,str(completed)],**kw)
            children.append(child)
            return child
        with mock.patch.dict(os.environ,HC_TERMINAL_ID='t1',AGENT_FLEET_CLOCK_EVENT='0'), \
             mock.patch.object(alloc,'run_reconcile',return_value=0) as run:
            with mock.patch.object(subprocess,'Popen',side_effect=slow_notification):
                self.assertEqual(alloc.deliver_event(self.root,self.sid,self.directory,key,2),0)
                self.assertEqual(completed.read_text(),key)
            self.assertEqual(children[0].wait(timeout=3),1)
            with mock.patch.object(subprocess,'Popen',side_effect=RuntimeError('launch failure')):
                second = 'b'*64
                self.assertEqual(alloc.deliver_event(self.root,self.sid,self.directory,second,2),0)
                self.assertEqual(completed.read_text(),second)
            self.assertEqual(run.call_count,2)

    def test_coalescing_dispatches_latest_event_once_and_records_failures(self):
        self.payload.update(tool_input={'command': 'work_queue.py report --status done'})
        with mock.patch.object(alloc, 'start_event_drainer'):
            self.enable()
            alloc.trigger_event(self.payload)
            alloc.trigger_event(dict(self.payload, tool_use_id='latest-tool-call'))
        key = (self.directory / 'pending').read_text()
        self.assertEqual(key, alloc.event_key(dict(self.payload, tool_use_id='latest-tool-call')))
        with mock.patch.object(alloc, 'run_reconcile', return_value=0) as run:
            self.drain()
            self.drain()
            self.assertEqual(run.call_count, 1)
            argv, root, timeout = run.call_args.args
            self.assertEqual(argv[2:], ['reconcile', '--root', str(self.root), '--session', self.sid,
                                        '--event-id', key, '--drain-capacity', '--json'])
            self.assertLess(timeout, 60)
        with mock.patch.object(alloc, 'start_event_drainer') as defer:
            alloc.trigger_event(dict(self.payload, tool_use_id='latest-tool-call'))
            defer.assert_not_called()
            alloc.trigger_event(self.payload)
        with mock.patch.object(alloc, 'run_reconcile', side_effect=subprocess.TimeoutExpired('fixture', 55)):
            self.drain(.05)
        self.assertEqual(json.loads((self.directory / 'last-result.json').read_text())['state'], 'failed')
        self.assertEqual(json.loads((self.directory / 'last-deadline.json').read_text())['state'], 'deadline-pending')

    def drain(self, budget=10):
        import prompt_hook
        fd = prompt_hook._locked(self.directory / 'drain.lock')
        self.assertIsNotNone(fd)
        try:
            return alloc.drain_events(self.root, self.sid, self.directory, fd, budget)
        finally:
            os.close(fd)

    def test_ordinary_tool_rate_and_session_end(self):
        with mock.patch.object(alloc, 'start_event_drainer') as defer:
            self.enable()
            defer.reset_mock()
            for n in range(5):
                alloc.trigger_event(dict(self.payload, tool_use_id=str(n)))
            self.assertEqual(defer.call_count, 1)
            alloc.trigger_event(dict(self.payload, tool_input={'cmd': 'work_queue.py reconcile --json'}))
            self.assertEqual(defer.call_count, 1)
            alloc.trigger_event(dict(self.payload, tool_input={'cmd': 'work_queue.py report --status done'}))
            self.assertEqual(defer.call_count, 2)
            alloc.trigger_event(dict(self.payload, hook_event_name='SessionEnd'))
            alloc.trigger_event(dict(self.payload, hook_event_name='UserPromptSubmit'))
            self.assertEqual(defer.call_count, 2)
            self.assertFalse((self.directory / 'subscription').exists())

    def test_a_chat_that_goes_on_in_the_same_terminal_keeps_its_subscription(self):
        """29 Dec 2026: the Orchestrator branched its chat; the new session id had no subscription and the watch stayed off."""
        def step(sid, event, terminal='t1', **more):
            with mock.patch.dict(os.environ, HC_TERMINAL_ID=terminal):
                alloc.trigger_event(dict(hook_event_name=event, session_id=sid, cwd=str(self.root), **more))
        def subscribed(sid):
            marker = alloc.event_session(self.root, sid)[1] / 'subscription'
            return marker.is_file() and marker.read_text() == str(self.root)
        with mock.patch.object(alloc, 'start_event_drainer') as defer:
            for source, after, kept in (('fork', 'branch', True), ('clear', 'cleared', True), ('resume', self.sid, True),
                                        ('resume', 'another-chat', False), ('startup', 'new-chat', False)):
                with self.subTest(source=source, after=after):
                    self.enable()
                    step(self.sid, 'SessionEnd')
                    self.assertFalse(subscribed(self.sid))
                    defer.reset_mock()
                    step(after, 'SessionStart', source=source)
                    self.assertEqual((subscribed(after), defer.called), (kept, kept))
                    step('later', 'SessionStart', source='fork')
                    self.assertFalse(subscribed('later'))  # handed on once
            for name, terminal, later in (('another terminal', 't2', 0), ('hours later', 't1', alloc.SUCCESSOR_S + 1)):
                with self.subTest(name):
                    self.enable()
                    step(self.sid, 'SessionEnd')
                    now = time.time() + later
                    with mock.patch.object(alloc.time, 'time', return_value=now):
                        step('stranger', 'SessionStart', terminal=terminal, source='fork')
                    self.assertFalse(subscribed('stranger'))

    def test_installed_shell_hooks_execute_allocator_directly_and_defer_the_real_cli_route(self):
        import shutil
        install = self.root / '.agents' / 'bin'
        install.mkdir(parents=True)
        shutil.copy2(SOURCE, install / SOURCE.name)
        self.assertTrue(os.access(install / SOURCE.name, os.X_OK))
        for module in SOURCE.parent.glob('*.py'):
            if module.name not in (SOURCE.name, 'work_queue.py'):
                (install / module.name).symlink_to(module.resolve())
        receipt, release, finished = (self.root / v for v in ('received', 'release', 'finished'))
        # Gated native fixture: if the hook waits for side work it will time out before release.
        (install / 'work_queue.py').write_text(
            'from pathlib import Path\nimport json,sys,time\n'
            + 'Path(' + repr(str(receipt)) + ').write_text(json.dumps(sys.argv[1:]))\n'
            + 'for _ in range(300):\n    if Path(' + repr(str(release)) + ').exists(): break\n    time.sleep(.05)\n'
            + 'Path(' + repr(str(finished)) + ').touch()\n')
        self.directory.mkdir(parents=True)
        (self.directory / 'subscription').write_text(str(self.root))
        cfg = SOURCE.parent.parent
        catalog = json.loads((cfg / 'contracts/prompt_hooks.json').read_text())['handlers']
        command, = [h['command'] for h in catalog if 'machine_allocator.py' in h['command']]
        import config_events
        settings = config_events.expand(json.loads((cfg / 'settings.json').read_text())['hooks'], cfg)
        for event in ('PostToolUse', 'SessionStart', 'Stop', 'SessionEnd'):
            commands = [h['command'] for group in settings[event] for h in group['hooks']]
            self.assertIn(command, commands)
        import prompt_hook
        advisory = Path(os.environ['AGENT_PROMPT_STATE'])
        advisory.mkdir(parents=True)
        slots = [prompt_hook._locked(advisory / ('slot-' + str(i))) for i in range(2)]
        try:
            tick = time.monotonic()
            proc = subprocess.run(['/bin/bash', '-c', command], input=json.dumps(self.payload), text=True,
                                  capture_output=True, cwd=self.root, env=dict(os.environ, HOME=str(self.root)),
                                  timeout=10)
            elapsed = time.monotonic() - tick
            self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, '', ''))
            deadline = time.monotonic() + 10
            while not receipt.exists() and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertEqual(json.loads(receipt.read_text()), ['reconcile', '--root', str(self.root), '--session',
                              self.sid, '--event-id', alloc.event_key(self.payload), '--drain-capacity', '--json'])
            self.assertFalse(finished.exists())
            print(f'Installed active event hook returned in {elapsed:.3f}s before fixture release; both advisory slots busy.')
        finally:
            release.touch()
            for fd in slots:
                os.close(fd)
        deadline = time.monotonic() + 10
        while not (self.directory / 'completed').exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(finished.exists())

    def test_transient_failure_retries_same_key_and_consumes_concurrent_event(self):
        with mock.patch.object(alloc, 'start_event_drainer'):
            self.enable()
        first = (self.directory / 'pending').read_text()
        second = 'b' * 64
        attempts = []
        def run(argv, root, timeout):
            key = argv[argv.index('--event-id') + 1]
            attempts.append(key)
            if len(attempts) == 1:
                self.assertFalse((self.directory / 'completed').exists())
                return 75
            if len(attempts) == 2:
                self.assertFalse((self.directory / 'completed').exists())
                alloc.atomic_file.write_text(self.directory / 'pending', second, mode=0o600)
            return 0
        with mock.patch.object(alloc, 'run_reconcile', side_effect=run):
            self.drain()
        self.assertEqual(attempts, [first, first, second])
        self.assertEqual((self.directory / 'completed').read_text(), second)

    def test_last_event_at_release_starts_successor_and_unsubscribe_stops_retry(self):
        with mock.patch.object(alloc, 'start_event_drainer'):
            self.enable()
        pending = self.directory / 'pending'
        (self.directory / 'completed').write_text(pending.read_text())
        real_flock = alloc.fcntl.flock
        def publish_while_locked(fd, op):
            if op == alloc.fcntl.LOCK_UN:
                pending.write_text('c' * 64)
            return real_flock(fd, op)
        with mock.patch.object(alloc.fcntl, 'flock', side_effect=publish_while_locked), \
                mock.patch.object(alloc, 'start_event_drainer') as kick:
            self.drain()
        kick.assert_called_once_with(self.root, self.sid, self.directory)
        def end(*args):
            alloc.trigger_event(dict(self.payload, hook_event_name='SessionEnd'))
            return 75
        with mock.patch.object(alloc, 'run_reconcile', side_effect=end) as run:
            self.drain()
        self.assertEqual(run.call_count, 1)
        self.assertFalse((self.directory / 'subscription').exists())



class AdmissionPacing(unittest.TestCase):
    """bin/admission_pacing.py wired into place: a paced machine is skipped by normal work, never by high work, and
    a multi-placement request stops at the window's step; reserve() records each admission."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {'AGENT_MACHINE_REGISTRY': str(Path(tmp.name) / 'machines.json'),
                                           'AGENT_ADMISSION_PACING': 'on', 'AGENT_HOME': tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_paced_machine_is_skipped_by_normal_work_and_named(self):
        paced = dict(IDLE_LINUX, pace_left=0, pace_reason='paced: 1 admitted in the last 120s')
        result = alloc.place([MAC, LINUX], {'mac': dict(IDLE_MAC), 'box': paced}, task())
        self.assertEqual([p['name'] for p in result['placements']], ['mac'])
        self.assertIn('paced', result['busy']['box'])

    def test_high_priority_bypasses_pacing(self):
        paced = dict(IDLE_LINUX, pace_left=0, pace_reason='paced: 1 admitted in the last 120s')
        result = alloc.place([LINUX], {'box': paced}, dict(task(), priority='high'))
        self.assertEqual([p['name'] for p in result['placements']], ['box'])

    def test_one_request_cannot_burst_past_the_step(self):
        result = alloc.place([LINUX], {'box': dict(IDLE_LINUX, pace_left=2, pace_reason=None)}, task(), count=5)
        self.assertEqual(len(result['placements']), 2)

    def test_reserve_records_admissions_and_live_reading_is_paced(self):
        alloc.record_admits(['box'], 1000.0)
        alloc.record_admits(['box'], 1001.0)
        loads = {'box': dict(IDLE_LINUX, cpu_idle_percent=30.0)}  # 70% used: inside the default band
        alloc.apply_pacing([LINUX], loads, 1002.0)
        self.assertEqual(loads['box']['pace_left'], 0)
        self.assertIn('band', loads['box']['pace_reason'])
        self.assertIn('box', alloc.read_pacing())

    def test_overload_then_hysteresis_then_release(self):
        loads = lambda lp: {'box': dict(IDLE_LINUX, load_per_core=lp, cpu_idle_percent=50.0)}  # noqa: E731
        first = loads(1.8)
        alloc.apply_pacing([LINUX], first, 0.0)
        self.assertIn('hysteresis', first['box']['pace_reason'])
        mid = loads(1.3)  # under the 1.5 line but over the 1.2 release: stays closed
        alloc.apply_pacing([LINUX], mid, 60.0)
        self.assertIn('hysteresis', mid['box']['pace_reason'])
        alloc.apply_pacing([LINUX], loads(1.0), 120.0)
        done = loads(1.0)
        alloc.apply_pacing([LINUX], done, 240.0)  # at or under release for a full window
        self.assertIsNone(done['box']['pace_reason'])

    def test_the_mac_has_no_band_and_no_closed_state(self):
        alloc.record_admits(['mac'], 1000.0)
        loads = {'mac': dict(IDLE_MAC, load_per_core=1.8, cpu_idle_percent=10.0)}
        alloc.apply_pacing([MAC], loads, 1002.0)
        self.assertIsNone(loads['mac']['pace_reason'])

    def test_pacing_thresholds_are_tunable(self):
        for key in ('target_util_low', 'target_util_high', 'pace_window_s', 'pace_step_max',
                    'backlog_release_load_per_core'):
            self.assertIn(key, alloc.THRESHOLDS)


class QuotaPlanPlacement(unittest.TestCase):
    def setUp(self):
        import subscription_balance as sb
        self.sb = sb
        self.at = 1900000000
        self.subs = [dict(provider='anthropic', account='you@acme.example', organization='org-a', plan='Max', floor_pct_left=5),
                     dict(provider='anthropic', account='you@acme.example', organization='org-b', plan='Team', floor_pct_left=5)]
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(sb, 'load_subs', return_value=self.subs))
        stack.enter_context(mock.patch.object(sb, 'subs_of', return_value=self.subs))
        stack.enter_context(mock.patch.object(sb, 'sub_folder', return_value=''))
        stack.enter_context(mock.patch.object(sb, 'sub_key', side_effect=lambda s: dict(account=s['account'],organization=s['organization'])))
        stack.enter_context(mock.patch.object(sb.quota_resume, 'now', return_value=self.at))
        self.fast = machine('fast', 'linux', LINUX_CAPS, 16, 32, 'work', [WORK_CLAUDE])
        self.spare = machine('spare', 'linux', LINUX_CAPS, 4, 16, 'work', [WORK_CLAUDE])
        self.fleet = [self.fast, self.spare]
        self.loads = {}
        for box, sub, used, hours in ((self.fast,self.subs[0],88,96),(self.spare,self.subs[1],10,24)):
            reading=dict(provider='anthropic', account=sub['account'], organization=sub['organization'], read_at=self.at,
                         source='live native claude reading', windows={'seven_day': dict(pct=used,resets_at=self.at+hours*3600)})
            self.loads[box['name']] = dict(IDLE_LINUX, load_per_core=0.01 if box==self.fast else 0.15,
                accounts={'claude':reading['windows']}, account_logins={'claude':sb.sub_key(sub)},
                quota_plans={sb.plan_id(sub):reading})

    def test_the_plan_with_spare_quota_gets_all_new_starts_before_the_faster_fuller_plan(self):
        for _ in range(3):
            pick=alloc.place(self.fleet,self.loads,task())['placements'][0]
            self.assertEqual(pick['name'],'spare')
            self.assertEqual(pick.get('account_login'),self.sb.sub_key(self.subs[1]),'native login recheck retains the identity whose floor was admitted')
            self.assertEqual((pick['balance_plan']['account'],pick['balance_plan']['organization'],pick['balance_plan']['used']),
                             ('you@acme.example','org-b',10))
        # The winning plan is a strict preference while it has room, not a quota share or a capacity bypass.
        self.loads['spare']['active_workers']=alloc.agent_cap(self.spare)
        pick=alloc.place(self.fleet,self.loads,task())['placements'][0]
        self.assertEqual(pick['name'],'fast')
        self.assertEqual(pick['balance_plan']['organization'],'org-a')

    def test_floors_short_limits_boundaries_and_explicit_placement_keep_their_guarantees(self):
        spare=self.loads['spare']
        spare['accounts']['claude']['five_hour']=dict(pct=96,resets_at=self.at+3600)
        result=alloc.place(self.fleet,self.loads,task())
        self.assertEqual(result['placements'][0]['name'],'fast')
        self.assertIn('spare',result['busy'])
        spare['accounts']['claude'].pop('five_hour')
        self.spare['boundary']='personal'
        self.spare['runs']=['personal']
        self.assertEqual(alloc.place(self.fleet,self.loads,task())['placements'][0]['name'],'fast')
        self.spare['boundary']='work'
        self.spare['runs']=None
        self.assertEqual(alloc.place(self.fleet,self.loads,dict(task(),prefer='fast'))['placements'][0]['name'],'fast')
        self.subs[1]['workers_floor_pct_left']=100
        self.assertEqual(alloc.place(self.fleet,self.loads,task())['placements'][0]['name'],'fast')

    def test_worker_launch_placement_preserves_the_winning_plan_in_its_reservation(self):
        import worker_launch
        request=argparse.Namespace(name='quota-plan-fixture',brief='Fix the parser.',needs='any',priority='normal',job='small',role='worker',label=None,on=None)
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(worker_launch,'machine_allocator',alloc), \
                mock.patch.object(worker_launch,'provider_choice',return_value=['anthropic']), \
                mock.patch.object(alloc,'read_registry',return_value={'machines':self.fleet}), \
                mock.patch.object(alloc,'reservations_path',return_value=Path(temp)/'reservations.json'), \
                mock.patch.object(alloc,'live_loads',return_value=(self.loads,[])), mock.patch.object(alloc,'apply_reservations'), \
                mock.patch.object(alloc,'read_parked',return_value=[]), mock.patch.object(alloc,'_held',return_value=[]), \
                mock.patch.object(alloc,'reserve') as reserve:
            code,pick,_=worker_launch.place_worker_once(request,'work')
        self.assertEqual((code,pick['name'],pick['balance_plan']['organization']),(0,'spare','org-b'))
        self.assertEqual(reserve.call_args.args[2]['balance_plan']['organization'],'org-b')

    def test_an_unknown_or_wrong_organization_never_claims_the_winning_plan(self):
        offered=next(iter(self.loads['spare']['quota_plans'].values()))
        offered['organization']='org-a'
        self.assertEqual(alloc.place(self.fleet,self.loads,task())['placements'][0]['name'],'fast')
        offered['organization']='org-b'
        offered['read_at']=self.at-self.sb.READING_AGE_S-1
        self.assertEqual(alloc.place(self.fleet,self.loads,task())['placements'][0]['name'],'fast')


if __name__ == '__main__':
    unittest.main()
