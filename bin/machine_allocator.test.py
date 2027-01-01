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
import threading
import uuid
import tempfile
import unittest
from unittest import mock
import contextlib
import io
import atexit
import shutil
_own = tempfile.mkdtemp(prefix='test-state-')  # never this machine's own records
os.environ.update(AGENT_DOOR_STATE=_own + '/agent_door_state', AGENT_CPU_SAMPLES=_own + '/cpu.json',
                  AGENT_MACHINE_REGISTRY=_own + '/machines.json')  # its last look, reservations and the rest stand beside it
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
SPARE = dict(MAC, role='worker')   # the same Mac where nobody works: only then does ordinary work go there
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
        alloc.write_registry(dict(self.fleet, kept_beside={'m': 1}))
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
        self.assertEqual((after['machines'][1:], after['kept_beside']), (before['machines'][1:], {'m': 1}))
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
        picks, _ = alloc.fill_decision(fleet, self.loads, [row], [], time.time())
        self.assertFalse(picks)
        cap = alloc.capacity_rows(fleet, self.loads, [row])[0]
        self.assertTrue(cap['quiet'])
        self.assertFalse(cap['free'])
        self.assertTrue(alloc.hold_reason(order, 101))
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
            filled = alloc.fill_decision(machines, loads, [row], [], 1200)[0]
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
            self.assertTrue(alloc.hold_reason(current,time.time()))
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
                self.assertEqual(readings['fleet']['values'],dict(all_machine_signals=False,room_beside_work=[],measured_machines=1,required_machines=2,queue_eligibility_complete=False))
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
            self.assertEqual((measured['assigned_tasks'], measured['full']), (1, ''))
            self.assertEqual(len(measured['eligible_ids']),150)
            self.assertEqual(checkout.call_count, 2)
            with mock.patch.object(alloc, 'full_reason', return_value='the processor is full'):
                self.assertEqual(sample()['balancer/box']['values']['full'], 'the processor is full')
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
            # A stalled follow-up remains visible, but an automatic pass never offers it.
            # Replacement identities and old display text cannot change that rule.
            for identity in ('fixture/old', 'fixture/replacement'):
                followup = dict(ready[0], label=identity, source_id=identity, stalled_followup=True,
                                owner='box/t77', left_out='its owner box/t77 goes on with it')
                parked.write_text(json.dumps([followup]))
                saved = parked.read_text()
                with mock.patch.object(work_queue, 'checkout_origins') as unused:
                    readings = sample()
                    self.assertEqual(readings['queue']['values']['queued'], 1)
                    values = readings['balancer/box']['values']
                    self.assertEqual((values['eligible'], values['eligible_ids'], values['eligible_here'], values['waiting']),
                                     (0, [], 0, 0))
                    self.assertEqual(readings['fleet']['values']['room_beside_work'], [])
                    unused.assert_not_called()
                self.assertEqual(parked.read_text(), saved, 'observation preserves the follow-up and its reason')
                ordinary = dict(ready[1], left_out=followup['left_out'])
                manual = dict(ready[2], auto_launch=True)
                parked.write_text(json.dumps([followup, ordinary, manual]))
                values = sample()['balancer/box']['values']
                self.assertEqual((values['eligible'], values['waiting']), (2, 2))
                self.assertEqual(set(values['eligible_ids']), {alloc.observed_task_key(r) for r in (ordinary, manual)})
            parked.write_text(json.dumps(ready[:3] + refused + [big]))
            self.assertEqual(waits(), (3, 'nothing: it has room and the queue has not started them'))
            with mock.patch.object(work_queue, 'paused', return_value='paused until later'), \
                 mock.patch.object(work_queue, 'pause_owner', return_value='pause by t9'):
                self.assertEqual(waits(), (3, 'pause by t9'), 'a pause hides no waiting work')
                with mock.patch.object(alloc, 'fill_reason', return_value='available memory 0.4 GiB'), \
                     mock.patch.object(work_queue, 'passes_pause', return_value=True):
                    self.assertEqual(waits(), (3, 'available memory 0.4 GiB'), 'a launch by name waits for the machine, not for the pause')
            with mock.patch.object(work_queue, 'quota_hold', return_value=True):
                self.assertIn('quota', waits()[1])
            with mock.patch.object(work_queue, 'provider_hold', return_value=True):
                self.assertEqual(waits(), (3, 'quota: the login it starts on is at its stop'))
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
            with mock.patch.object(alloc, 'fill_reason', return_value='available memory 0.4 GiB'):
                self.assertEqual(waits(), (1, 'available memory 0.4 GiB'), 'without room the same rows count as with it')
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
            # Git resolves every existing nested directory to its real checkout. A stalled
            # follow-up's manual root fallback is not automatic work for this observer.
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
            self.assertEqual(result['eligible'], 137)
            self.assertEqual(len(remote_batches), 1)
            self.assertEqual(len(remote_batches[0]), 138)
            self.assertEqual((target.call_count,home.call_count),(1,1))
            self.assertEqual(work_queue.checkout_paths(rows[-1], LINUX, {'box':LINUX}, str),
                             [(str(root/'absent'), False), (d, True)], 'manual checkout fallback remains available')

    def test_followup_is_not_observed_even_when_passed_as_counted(self):
        import work_queue
        followup = dict(label='fixture follow-up', cwd='/fixture', stalled_followup=True)
        with mock.patch.object(alloc, '_held', return_value=[]), \
             mock.patch.object(work_queue, 'select') as select, \
             mock.patch.object(work_queue, 'checkout_origins') as origins:
            result = alloc.observed_eligible('box', [followup], {'box':LINUX}, {}, 100, None,
                                             Path('/fixture'), time.monotonic()+35, [followup])
        self.assertEqual(result, dict(eligible=0, eligible_ids=[], eligible_here=0, placed=set()))
        select.assert_not_called()
        origins.assert_not_called()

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
        for m,model,one,together in zip(fleet,('Apple M2','AMD EPYC 9355P','Intel Core i7-7500U'),(12.0,19.9,8.0),(95.0,69.4,18.0)):
            m['audit']['hardware'].update(cpu_model=model)
            m['audit']['cpu_rate']=dict(one=one,all=together)   # the first two as they measured themselves on 31 Dec 2026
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
        self.assertGreater(alloc.dedicated_slots(4, 15.6), alloc.dedicated_slots(4, 7.1))

    def test_number_one_takes_the_full_fast_server_and_lower_work_starts_elsewhere(self):
        """31 Dec 2026: a long test run went to the slowest machine, nearly empty, while 57 browsers of lower work and another
        product's tests held the fast server at 10% idle. The readings are that night's."""
        fleet = self.fleet()
        fleet[1].update(role='worker', cpu_budget=1.0)
        fleet[0]['role'] = 'orchestrator'
        night = {'mac': dict(IDLE_MAC, load_per_core=73/8, cpu_idle_percent=20, swap_io_mib_s=0),
                 'box': dict(IDLE_LINUX, load_per_core=25/4, cpu_idle_percent=10, cpu_busy_percent=87, steal_percent=2.6,
                             cpu_instant_steal_percent=2.6, mem_available_gib=8, swap_io_mib_s=.4),
                 'slow-laptop': dict(IDLE_LINUX, load_per_core=.2, cpu_idle_percent=95, mem_available_gib=5, swap_io_mib_s=0)}
        night['box']['active_workers'] = 3
        held = [{'name': 'box', 'label': 'number 1', 'task': dict(task(), priority='high')}]
        picked = {level: alloc.place(fleet, night, dict(task(size='big'), priority=level), held=[] if alloc.urgent(level) else held)['placements'][0]['name']
                  for level in alloc.PRIORITIES}
        self.assertEqual(picked, {'live': 'box', 'high': 'box', 'normal': 'slow-laptop', 'low': 'slow-laptop'})
        self.assertEqual([[m['name'] for m in alloc.suite_order(fleet[1:], night, level)] for level in ('high', 'normal')],
                         [['box', 'slow-laptop'], ['slow-laptop', 'box']])
        self.assertEqual(alloc.priority_moves(fleet, night, held), [], 'number 1 was sent off the fastest machine')
        self.assertIsNone(alloc.priority_decision(fleet, night, dict(task(), priority='high'), 'box', 'queued'))
        for no in (dict(room={'no': 'full, try again about 19:10'}), dict(mem_available_gib=.5), dict(steal_percent=80, cpu_instant_steal_percent=80, cpu_average_window_s=300)):
            loads = dict(night, box=dict(night['box'], **no))  # only the provider, the kernel's edge or taken processor time sends it on
            self.assertEqual(alloc.place(fleet, loads, dict(task(size='big'), priority='high'))['placements'][0]['name'], 'slow-laptop', no)
            self.assertEqual(alloc.suite_order(fleet[1:], loads, 'high')[0]['name'], 'slow-laptop', no)

    def test_background_and_normal_use_expected_throughput(self):
        self.assertEqual(alloc.place(self.fleet(),self.loads(),dict(task(),priority='low'))['placements'][0]['name'],'box')
        self.assertEqual(alloc.place(self.fleet(),self.loads(),task())['placements'][0]['name'],'box')
        slow=self.fleet()[2]
        self.assertEqual(alloc.cpu_speed(slow)['cores'],18/8)  # what its four threads really do, not four cores

    def test_hard_guards_and_urgent_cpu_room_still_bind(self):
        for profile in ({'dedicated':True},{'cpu_budget':1,'role':'worker'}):
            fleet=self.fleet()[:2];fleet[0]['role']='orchestrator';fleet[1].update(profile)
            loads=self.loads();loads['box'].update(cpu_idle_percent=0,load_per_core=1,load5_per_core=1)
            self.assertEqual(alloc.place(fleet,loads,dict(task(),priority='high'))['placements'][0]['name'],'box')
        loads=self.loads();loads['mac'].update(swap_io_mib_s=20,memory_pressure_level=2);loads['box']['mem_available_gib']=.2
        self.assertEqual(alloc.place(self.fleet(),loads,dict(task(),priority='high'))['placements'][0]['name'],'slow-laptop')
        self.assertEqual(alloc.place(self.fleet(),self.loads(),dict(task(kind='ios'),priority='high'))['placements'][0]['name'],'mac')
        fleet=self.fleet();fleet[0]['runs']=['personal'];fleet[1]['runs']=['personal']
        self.assertEqual(alloc.place(fleet,self.loads(),dict(task(),priority='high'))['placements'][0]['name'],'slow-laptop')

    def test_high_big_task_keeps_strong_rule_before_single_core_speed(self):
        fleet=self.fleet();fleet[2]['audit']['cpu_rate']['one']=20.5
        self.assertEqual(alloc.place(fleet,self.loads(),dict(task(size='big'),priority='high'))['placements'][0]['name'],'box')

    def test_a_machine_nobody_measured_says_so_and_counts_as_the_slowest(self):
        """31 Dec 2026: the newest machine, the fastest of all, had no entry in a table of chips. It got a middle value and no word."""
        new=machine('mini','macos',MAC_CAPS,10,16,'work',[WORK_CLAUDE])
        fleet=self.fleet()[1:]+[new];loads=dict(self.loads(),mini=dict(IDLE_MAC,mem_available_gib=9,cpu_idle_percent=60,swap_io_mib_s=0))
        self.assertIsNone(alloc.cpu_speed(new))
        result=alloc.place(fleet,loads,dict(task(),priority='high'))
        self.assertEqual((result['placements'][0]['name'],list(result['unrated'])),('box',['mini']))
        self.assertIn('audit --name mini',result['unrated']['mini'])
        self.assertGreaterEqual(result['finish']['mini']['finish_s'],result['finish']['slow-laptop']['finish_s']-1)
        new['audit']['cpu_rate']=dict(one=24.1,all=201.2)   # what its own first audit measured
        result=alloc.place(fleet,loads,dict(task(),priority='high'))
        self.assertEqual((result['placements'][0]['name'],result['unrated']),('mini',{}))
        self.assertAlmostEqual(alloc.cpu_speed(new)['cores'],8.35,2)   # four fast cores and six small ones

    def test_the_strongest_machine_takes_work_until_the_chats_there_fill_its_processor(self):
        """31 Dec 2026: "worker full: CPU 100%" sent the work to a server where it took over twice as long. The readings are those of 07:38."""
        mini=machine('mini','macos',MAC_CAPS,10,16,'work',[WORK_CLAUDE]);mini['audit']['cpu_rate']=dict(one=24.1,all=201.2)
        box=self.fleet()[1]
        for m in (mini,box): m.update(role='worker')
        loads={'mini':dict(IDLE_MAC,load_per_core=3.5,cpu_idle_percent=0,mem_available_gib=6.8,swap_io_mib_s=0),
               'box':dict(IDLE_LINUX,load_per_core=10,cpu_idle_percent=29.6,mem_available_gib=10.9,swap_io_mib_s=0)}
        for kind,level in (('general','high'),('general','normal'),('ios','high'),('general','low')):
            loads['box'].update(cpu_taken_share=.95)
            self.assertEqual(alloc.place([mini,box],loads,dict(task(kind=kind),priority=level))['placements'][0]['name'],'mini',(kind,level))
        loads['box'].update(cpu_taken_share=.95,active_workers=3)
        calm=dict(loads,box=dict(IDLE_LINUX,load_per_core=.1,cpu_idle_percent=95,swap_io_mib_s=0))
        self.assertEqual([alloc.place([mini,box],calm,dict(task(),priority=level))['placements'][0]['name'] for level in ('normal','high')],['box','mini'])

    def test_simulator_work_goes_to_the_worker_that_is_a_mac(self):
        mini=machine('mini','macos',MAC_CAPS,10,16,'work',[WORK_CLAUDE]);mini.update(role='worker');mini['audit']['cpu_rate']=dict(one=24.1,all=201.2)
        fleet=self.fleet()+[mini];fleet[0]['role']='orchestrator'
        loads=dict(self.loads(),mini=dict(IDLE_MAC,load_per_core=12,cpu_idle_percent=0,cpu_turn=.95,mem_available_gib=3,swap_io_mib_s=0))
        for level in alloc.PRIORITIES:
            result=alloc.place(fleet,loads,dict(task(kind='ios'),priority=level))
            self.assertEqual(([p['name'] for p in result['placements']],result['busy']['mac']),(['mini'],alloc.KEPT_FOR_HIM),level)

    def test_a_taken_simulator_sends_only_urgent_work_on_and_only_where_one_is_free(self):
        """31 Dec 2026: "make room for it ... or move the tasks around to different machines". No lower step is stopped, so a long one counts."""
        mini=machine('mini','macos',MAC_CAPS,10,16,'work',[WORK_CLAUDE]);mini.update(role='worker');mini['audit']['cpu_rate']=dict(one=24.1,all=201.2)
        fleet=self.fleet()+[mini];fleet[0]['role']='orchestrator'
        def picked(level,mini_s,mac_s=0):
            loads=dict(self.loads(),mini=dict(IDLE_MAC,mem_available_gib=6,swap_io_mib_s=0,heavy=dict(sim_s=mini_s)))
            loads['mac']['heavy']=dict(sim_s=mac_s)
            return alloc.place(fleet,loads,dict(task(kind='ios'),priority=level))['placements'][0]['name']
        self.assertEqual([picked('high',s) for s in (0,60,1200)],['mini','mini','mac'])
        self.assertEqual((picked('high',1200,1200),picked('normal',1200)),('mini','mini'),'his Mac is no better, or the work can wait')

    def test_the_strongest_machine_full_of_work_nobody_queued_or_out_of_memory_gets_nothing_another_can_take(self):
        """The readings of 31 Dec 2026, 08:51: five jobs started past the queue held the fastest machine, and two tests got next to nothing there."""
        mini=machine('mini','macos',MAC_CAPS,10,16,'work',[WORK_CLAUDE]);mini.update(role='worker');mini['audit']['cpu_rate']=dict(one=24.1,all=201.2)
        fleet=self.fleet()[:2]+[mini];fleet[0]['role']='orchestrator';fleet[1]['role']='worker';fleet[1]['audit']['capabilities']=dict(fleet[1]['audit']['capabilities'],**{'headless-browser':True})
        full=dict(IDLE_MAC,load_per_core=13,cpu_idle_percent=0,mem_available_gib=3.1,swap_io_mib_s=4.9,memory_pressure_level=1,cpu_turn=.3)
        chokes=dict(full,load_per_core=33,mem_available_gib=2.3,swap_io_mib_s=130,memory_pressure_level=2,cpu_turn=.9)
        loads={'mac':dict(IDLE_MAC,load_per_core=1.7,cpu_idle_percent=36,mem_available_gib=6.2,swap_io_mib_s=0,memory_pressure_level=1),
               'box':dict(IDLE_LINUX,load_per_core=1.5,cpu_idle_percent=38,mem_available_gib=11.1,swap_io_mib_s=0)}
        def picked(kind,level,load,**his):
            return [p['name'] for p in alloc.place(fleet,dict(loads,mini=load,mac=dict(loads['mac'],**his)),dict(task(kind=kind),priority=level))['placements']]
        for load in (full,chokes):
            for kind in ('general','web-e2e'):
                for level in alloc.PRIORITIES:
                    self.assertEqual(picked(kind,level,load),['box'],(kind,level,load))
        self.assertEqual([picked('ios',level,full) for level in ('high','normal')],[['mini'],['mini']],'only a Mac can run it, so it runs there')
        self.assertEqual([picked('ios','high',chokes,cpu_idle_percent=idle) for idle in (41,39)],[['mac'],['mini']],'where memory is short only while his Mac is over its line')
        self.assertEqual(picked('ios','normal',chokes),[],'it stays in the queue until the memory is free')
        behind=dict(full,cpu_turn=.95,mem_available_gib=6)
        self.assertEqual((picked('general','high',behind),picked('general','normal',behind)),(['mini'],['mini']),'what fills it gives way: a start gets its turn')
        self.assertEqual(picked('general','normal',dict(behind,mem_available_gib=.8,swap_used_percent=99)),['mini'],'free memory and used swap say nothing')

    def test_an_audit_keeps_the_best_speed_of_the_same_processor(self):
        import copy
        m=self.fleet()[1]
        def audited(one,together,suspect=False,**hardware):
            read=copy.deepcopy(self.fleet()[1]['audit']);read['cpu_rate']=dict(one=one,all=together);read['hardware'].update(hardware)
            with mock.patch.object(alloc,'probe_audit',return_value=read) as probe:
                self.assertTrue(alloc.audit(m,suspect=suspect));probe.assert_called_once_with(m)
            return alloc.cpu_speed(m)['single'],alloc.cpu_speed(m)['capacity']
        self.assertEqual(audited(15,71),(19.9,71),'a full machine measures itself slower')
        self.assertEqual(audited(15,60,suspect=True),(15,60),'it did get slower')
        self.assertEqual(audited(9,30,cores=2),(9,30),'another processor starts anew')
        self.assertEqual(audited(12,31,cores=2),(12,31))

    def test_unpinned_queue_prioritizes_fastest_window_then_slow_background(self):
        fleet=self.fleet();loads=self.loads()
        for load in loads.values(): load.update(cpu_idle_percent=95,load_per_core=.02,mem_available_gib=13)
        rows=[dict(agent='claude',agent_why='his words',boundary='work',label='bulk',state='queued',priority='low',at=1,machine=None),dict(agent='claude',agent_why='his words',boundary='work',label='P1',state='queued',priority='high',at=2,machine=None)]
        picks,_=alloc.fill_decision(fleet,loads,rows,[],1130)
        self.assertEqual([(p['label'],p['to']) for p in picks],[('P1','box'),('bulk','slow-laptop')])

    def test_status_shows_the_speed_and_names_who_has_none(self):
        from types import SimpleNamespace
        fleet=self.fleet();fleet[2]['audit'].pop('cpu_rate')
        with mock.patch.object(alloc,'read_registry',return_value={'machines':fleet}),mock.patch.object(alloc,'sync_herdr_names',return_value=[]), \
                mock.patch.object(alloc,'live_loads',return_value=(self.loads(),[])),mock.patch.object(alloc,'log_rows'),mock.patch.object(alloc,'read_parked',return_value=[]):
            said=[]
            for as_json in (True,False):
                output=io.StringIO()
                with contextlib.redirect_stdout(output): alloc.cmd_status(SimpleNamespace(json=as_json))
                said.append(output.getvalue())
        self.assertEqual([(r['cpu_speed'] or {}).get('single') for r in json.loads(said[0])],[12.0,19.9,None])
        self.assertIn('packs 19.9 MB/s on one core, 69 on all',said[1])
        self.assertIn('audit --name slow-laptop',said[1])

    def test_busy_fleet_uses_expected_throughput(self):
        fleet=self.fleet()
        fleet[2].pop('dedicated')
        loads=self.loads()
        for name,idle in (('mac',3),('box',4),('slow-laptop',1)):
            loads[name].update(cpu_idle_percent=idle,load_per_core=.5)
        for level in ('high','low'):
            self.assertEqual(alloc.place(fleet,loads,dict(task(),priority=level))['placements'][0]['name'], 'box')


class StrongestFirst(unittest.TestCase):
    """Simon, 31 Dec 2026: "we should use the machines in order of strongest to weakest. With the exception of the commanding top level orchestrator ... the
    last one to get work ... Unless all of the other remotes are capped out". "The primary metric you should be going by is probably the CPU"."""

    def setUp(self):
        names = (('first', 'macos', MAC_CAPS, 10, 16, 196.0), ('second', 'linux', LINUX_CAPS, 4, 16, 76.0), ('third', 'linux', LINUX_CAPS, 4, 7, 32.0), ('his', 'macos', MAC_CAPS, 8, 24, 104.0))
        self.fleet = [dict(machine(name, system, caps, cores, ram, 'work', [WORK_CLAUDE], local=name == 'his'), role='orchestrator' if name == 'his' else 'worker')
                      for name, system, caps, cores, ram, _ in names]
        for m, (*_, together) in zip(self.fleet, names):
            m['audit']['cpu_rate'] = dict(one=together / 8, all=together)
        self.room = {'first': dict(IDLE_MAC, cpu_idle_percent=38, active_workers=13, mem_available_gib=3.5, memory_pressure_level=1, swap_io_mib_s=2, cpu_turn=.97),   # the readings of 31 Dec, 15:52
                     'second': dict(IDLE_LINUX, cpu_idle_percent=38, cpu_taken_share=.3, active_workers=3, room={'share': .5}),
                     'third': dict(IDLE_LINUX, cpu_idle_percent=60, cpu_taken_share=.4, active_workers=1, mem_available_gib=1.5),
                     'his': dict(IDLE_MAC, cpu_idle_percent=70, active_workers=4, memory_pressure_level=1, swap_io_mib_s=0, cpu_turn=.97)}
        self.full = {'first': dict(self.room['first'], cpu_idle_percent=5, cpu_turn=.4), 'second': dict(self.room['second'], cpu_taken_share=.46),
                     'third': dict(self.room['third'], cpu_taken_share=.93), 'his': dict(self.room['his'], cpu_idle_percent=39)}

    def takes(self, *full, queue=True, level='normal', **readings):
        loads = {name: (self.full if name in full else self.room)[name] for name in self.room}
        loads.update(readings)
        job = dict(task(), priority=level, label='job')
        got = alloc.queued_placement(job, self.fleet, loads) if queue else alloc.place(self.fleet, loads, job)
        return got['placements'][0]['name'] if got['placements'] else None

    def test_each_machine_is_filled_before_the_next_one_gets_work(self):
        for queue in (True, False):
            self.assertEqual([self.takes(*full, queue=queue) for full in ((), ('first',), ('first', 'second'), ('first', 'second', 'third'))], ['first', 'second', 'third', 'his'])

    def test_every_kind_of_full_sends_it_on(self):
        for name, system in (('first', 'mac'), ('second', 'linux')):
            kinds = [None, dict(self.room[name], room={'no': 'try again about 19:10'}), self.full[name], dict(self.room[name], fresh_workers=9), dict(self.room[name], reserved_workers=9, cpu_idle_percent=0)]
            kinds += [dict(self.room[name], memory_pressure_level=2, swap_io_mib_s=9), dict(self.room[name], memory_pressure_level=4)] if system == 'mac' else [
                dict(self.room[name], psi_memory_full10=25), dict(self.room[name], mem_available_gib=.8), dict(self.room[name], steal_percent=70, cpu_average_window_s=300)]
            for load in kinds:
                self.assertEqual(self.takes(*(('first',) if name == 'second' else ()), **{name: load}), 'second' if name == 'first' else 'third', (name, load))
        self.assertEqual(self.takes(first=dict(self.room['first'], mem_available_gib=.1, swap_used_percent=99, swap_io_mib_s=30)), 'first', 'free GB and swap say nothing')

    def test_all_full_the_queue_waits_and_a_direct_start_spares_his_machine(self):
        everything = ('first', 'second', 'third', 'his')
        self.assertIsNone(self.takes(*everything))
        self.assertEqual(self.takes(*everything, queue=False), 'first')
        self.assertEqual(self.takes(*everything, queue=False, first=dict(self.full['first'], memory_pressure_level=2, swap_io_mib_s=9)), 'second', 'the strongest that refuses nothing')

    def test_high_work_takes_the_strongest_although_its_processor_is_full(self):
        busy = dict(self.room['first'], cpu_idle_percent=0, fresh_workers=3)
        self.assertEqual([self.takes('second', level=level, first=busy) for level in ('high', 'normal')], ['first', 'third'])
        self.assertEqual(self.takes('first', level='high'), 'second', 'on a Mac a start that gets 40% of a core has no way past the rest')

    def test_his_machine_gets_no_start_while_another_has_room(self):
        import itertools
        for full in itertools.product((True, False), repeat=4):
            names = [name for name, is_full in zip(self.room, full) if is_full]
            for level in alloc.PRIORITIES:
                got = self.takes(*names, level=level)
                self.assertTrue(got != 'his' or {'first', 'second', 'third'} <= set(names) and 'his' not in names, (names, level, got))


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
            'reply_watch.py': {'_there'},   # config_home.others() names the resting machines, and run_hc refuses them
            'session_rotate.py': {'ack_text', 'clear_ack', 'process_table', 'file_exists'},   # its hc() itself refuses a left machine
            'subscription_switch.py': {'target_receipt', 'retry_absent_start', 'write_target_stamp', 'ack_file', 'owner_receipt',
                                       'file_exists', 'cancel_released_orders'},
            'work_queue.py': {'target_inventory'},
            'worker_launch.py': {'checkout_origin', 'login_problem', 'capture_cleanup_receipt', 'registered_checkout', 'provider_available',
                                 'where_workers_start'}}   # asked through run_hc, which refuses a resting machine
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
        through = {'agent_roles.py': 10, 'claude_login.py': 6, 'obligations.py': 2, 'machine_status.py': 1}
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

    def test_the_keys_of_a_machine_that_rests_are_read_without_asking_it(self):
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / 'key'
            key.write_text('no real key')
            key.chmod(0o600)
            box = dict(LINUX, ssh='u@box.invalid', ssh_options={'IdentityFile': str(key)}, _quiet_order=dict(quiet=True, until=None, machine='box', ordered_at=1))
            with self.assertRaises(alloc.RuledOut):
                alloc.ssh_argv(box)
            usual = 'identityfile %s\nidentityfile ~/.ssh/id_b\n' % key
            said = {'u@box.invalid': 'user u\nidentityfile %s\nidentityfile /no/such\n' % key, 'none.invalid': usual}
            def ran(argv, **_):
                self.assertEqual(argv[:2], ['ssh', '-G'])
                return subprocess.CompletedProcess(argv, 0, said[argv[-1]], '')
            with mock.patch.object(alloc.subprocess, 'run', side_effect=ran):
                self.assertEqual(alloc.ssh_keys(box), [key])
                said['u@box.invalid'] = 'user u\n' + usual   # no key is named, so each of them may belong to something else
                self.assertEqual(alloc.ssh_keys(box), [])

    def test_registering_again_keeps_the_way_a_machine_is_reached(self):
        """31 Dec 2026: a second `register` dropped a Mac's pinned host key, and only a hand edit of the file could set one."""
        kept = {'machines': [dict(name='mini', ssh='u@mini', state='ready')]}
        def register(*more):
            with mock.patch.object(alloc, 'read_registry', side_effect=lambda: json.loads(json.dumps(kept))), mock.patch.object(alloc, 'audit'), \
                    mock.patch.object(alloc, 'write_registry', side_effect=lambda data: kept.update(data)), \
                    mock.patch.object(alloc, 'herdr_machines', return_value=[]), mock.patch.object(alloc, 'herdr_name', return_value=('mini', None)), \
                    contextlib.redirect_stdout(io.StringIO()):
                alloc.main(['register', '--name', 'mini', '--ssh', 'u@mini', '--boundary', 'work', *more])
            return kept['machines'][0].get('ssh_options')
        self.assertEqual(register('--ssh-option', 'HostKeyAlias=mini', '--ssh-option', 'Port=2222'), {'HostKeyAlias': 'mini', 'Port': '2222'})
        self.assertEqual(register('--ssh-option', 'Port=22'), {'HostKeyAlias': 'mini', 'Port': '22'})
        for bad in ('ProxyCommand=sh', 'Port', 'UserKnownHostsFile=/no/such'):
            with self.assertRaisesRegex(SystemExit, 'ssh-option'):
                register('--ssh-option', bad)
        self.assertEqual(register(), {'HostKeyAlias': 'mini', 'Port': '22'})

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

    def test_what_counts_as_short_memory(self):
        # 2026-12-15: the same Mac at load 240-350 with kernel pressure warn, 17.7/18 GiB swap.
        thrash = dict(IDLE_MAC, cpu_idle_percent=60, load_per_core=300 / 8, ram_gib=24, mem_available_gib=1.5,
                      memory_pressure_level=2, swap_io_mib_s=0.5, swap_total_gib=18.0, swap_free_gib=0.3)
        self.assertIsNone(alloc.thrash_reason(thrash, MAC))  # it states its level: warn and little RAM refuse nothing
        critical = dict(thrash, memory_pressure_level=4)
        self.assertIn('critical', alloc.thrash_reason(critical, MAC))
        self.assertEqual(len(alloc.place([MAC], {'mac': critical}, task(boundary='personal'))['placements']), 1, 'the only machine takes it')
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
        for data, mac, his in ((one, True, True), (one, False, False), (none, True, False),
                               ({'machines': [dict(MAC, role='worker', local=True)]}, True, False), ({'machines': []}, True, False)):
            with mock.patch.object(alloc, 'read_registry', return_value=data):
                self.assertEqual(alloc.his_mac(mac), his, 'a worker Mac that is not registered on itself kept his share free')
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


class PhoneWorkNeedsXcode(unittest.TestCase):
    """31 Dec 2026: a second Mac without Xcode matched iPhone work and landings of this config by its system alone."""
    BARE = machine('mini', 'macos', dict(MAC_CAPS, **{'ios-simulator': False}), 10, 16, 'work', [WORK_CLAUDE])
    FULL = machine('mini', 'macos', MAC_CAPS, 10, 16, 'work', [WORK_CLAUDE])
    PHONE = ({'platform': 'macos'}, {'where': 'mac'}, {'platform': 'macos', 'where': 'mac', 'boundary': 'work', 'brief': 'Walk it on the simulator.'})
    WEB = {'platform': 'any', 'where': 'any', 'boundary': 'work', 'brief': 'Run the web tests.'}

    def test_phone_work_goes_only_where_the_audit_shows_the_simulator(self):
        for row in self.PHONE:
            self.assertIn('simulator', alloc.queue_fits(row, self.BARE), row)
            self.assertIsNone(alloc.queue_fits(row, self.FULL), row)
            self.assertIsNotNone(alloc.queue_fits(row, LINUX), row)
        unread = dict(self.FULL, audit={'os': 'macos'})
        self.assertIsNotNone(alloc.queue_fits(self.PHONE[0], unread), 'no reading is no Xcode')
        for mac in (self.BARE, self.FULL):
            self.assertIsNone(alloc.queue_fits(self.WEB, mac))

    def test_a_setup_job_reaches_a_mac_without_xcode(self):
        self.assertIsNone(alloc.platform_refusal(self.BARE, 'macos', 'Verify this machine.', setup=True))
        self.assertEqual(alloc.platform_refusal(LINUX, 'macos', setup=True), 'requires macos')

    def test_a_landing_of_this_config_goes_to_its_home_machine(self):
        import config_home
        landing = {'platform': 'macos', 'brief': 'Land the reviewed branch with /sk:agent-config-sync.'}
        with mock.patch.object(config_home, 'identity', return_value={'configHomeHost': 'mac'}), \
                mock.patch.object(config_home, 'short_host', return_value='box'):
            self.assertEqual(alloc.queue_fits(landing, self.FULL), config_home.REFUSAL)
            self.assertIsNone(alloc.queue_fits(landing, dict(MAC, local=False)))
        with mock.patch.object(config_home, 'identity', return_value={}), mock.patch.object(config_home.sys, 'platform', 'darwin'):
            self.assertIsNone(alloc.queue_fits(landing, MAC))
            self.assertEqual(alloc.queue_fits(landing, self.FULL), config_home.REFUSAL)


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

    def test_a_check_without_a_row_is_missing_like_a_failed_one(self):
        page = '## 6 x\n1. **Not here.**\n## 7 · Verify\n1. **CI gate list** (lint)\n4b. **Suite:** ends\n10. **Last one**\n## Notes\n2. **Nor here**\n'
        self.assertEqual(alloc.missing_rows('| Row | Verdict |\n|---|---|\n| 1 CI | PASS |\n| 10 last | PASS |\n', page), ['4b. Suite'])
        self.assertEqual(alloc.missing_rows(full_table()), [])
        self.assertTrue({'1', '4b', '7e', '7f'} <= set(alloc.verify_rows()), 'the page is read')

    def test_only_a_check_that_the_page_calls_optional_may_stay_open(self):
        """31 Dec 2026: test payments need a person's keys; a machine without them is ready, one without its database is not."""
        rows = '| Row | Verdict | Evidence |\n|---|---|---|\n| 7e database | NOT DONE | |\n| 7h test payments | NOT DONE | no keys |\n'
        self.assertEqual([r[:13] for r in alloc.failing_rows(rows)], ['| 7e database'])
        self.assertEqual(len(alloc.failing_rows(rows.replace('7h test payments | NOT DONE', '7h test payments | FAIL'))), 2)

    def test_all_pass_table_has_no_failing_rows(self):
        table = '| Row | Verdict | Evidence |\n|---|---|---|\n| 1 | PASS | a |\n| 2 | PASS | b |\n'
        self.assertEqual(alloc.failing_rows(table), [])


def full_table(but=''):
    return '| Row | Verdict | Evidence |\n|---|---|---|\n' + ''.join('| %s %s | PASS | a |\n' % row for row in alloc.verify_rows().items() if row[0] != but)


class LoadAndCapacity(unittest.TestCase):
    def test_overloaded_machine_takes_no_task(self):
        result = alloc.place([SPARE, LINUX], {'mac': dict(BUSY_MAC, cpu_idle_percent=3), 'box': IDLE_LINUX}, task())
        self.assertEqual(result['placements'][0]['name'], 'box')

    def test_a_machine_over_its_line_is_free_until_the_kernels_edge(self):
        rows = alloc.capacity_rows([MAC, LINUX], {'mac': dict(BUSY_MAC, swap_io_mib_s=10.0), 'box': dict(IDLE_LINUX, mem_available_gib=.5)}, [])
        self.assertEqual({r['machine']: (r['over'], r['free']) for r in rows}, {'mac': (True, True), 'box': (True, False)})

    def test_all_full_a_direct_start_still_goes_to_the_strongest(self):
        # Simon 2026-12-02: "it would be fine for both the computers to be maxed out" - queue only on thrash
        mac = dict(IDLE_MAC, cpu_idle_percent=5, swap_io_mib_s=0.0)
        box = dict(IDLE_LINUX, cpu_idle_percent=3, psi_memory_some10=0.0)
        result = alloc.place([SPARE, LINUX], {'mac': mac, 'box': box}, task())
        self.assertEqual(([p['name'] for p in result['placements']], sorted(result['busy']), result['saturated']), (['mac'], ['box', 'mac'], True))  # both full: the strongest
        thrash = alloc.place([SPARE, LINUX], {'mac': dict(mac, swap_io_mib_s=10.0), 'box': dict(box, mem_available_gib=1)}, task())
        self.assertEqual(len(thrash['placements']), 1)  # both short of memory: one still takes it

    def test_a_saturated_mac_and_an_idle_server_send_the_next_three_to_the_server(self):
        mac = dict(IDLE_MAC, cpu_idle_percent=5, swap_io_mib_s=0.0, load_per_core=3.0)
        box = dict(IDLE_LINUX, cpu_idle_percent=92, mem_available_gib=12)
        result = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, task(), count=3)
        self.assertEqual([p['name'] for p in result['placements']], ['box', 'box', 'box'])

    def test_remote_first_a_linux_task_goes_to_a_busy_server_while_the_mac_is_idle(self):
        # 2026-12-02: the Mac orchestrator hit load 586 while the server sat near 1 per core; a web e2e ran on the Mac
        box = dict(IDLE_LINUX, cpu_idle_percent=15, psi_memory_some10=0.0)  # 85% CPU: still filling
        mac = dict(IDLE_MAC, cpu_idle_percent=95, swap_io_mib_s=0.0)
        result = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, task())
        self.assertEqual(result['placements'][0]['name'], 'box')
        self.assertFalse(result['placements'][0]['orchestrator'])

    def test_remote_first_an_ios_native_task_stays_on_the_mac(self):
        result = alloc.place([MAC, LINUX], {'mac': dict(IDLE_MAC, cpu_idle_percent=95), 'box': IDLE_LINUX},
                             dict(task(kind='ios'), stage='native'))
        self.assertEqual(result['placements'][0]['name'], 'mac')

    def test_the_mac_he_works_at_gets_work_only_when_all_others_are_full(self):
        """31 Dec 2026: "the last one to get work ... Unless all of the other remotes are capped out". An unread one is full."""
        mac = dict(IDLE_MAC, cpu_idle_percent=80, swap_io_mib_s=0.0)
        for box, why in ((dict(IDLE_LINUX, cpu_idle_percent=60, psi_memory_some10=41), 'box'),
                         (dict(IDLE_LINUX, load_per_core=4, cpu_idle_percent=2), None), (dict(IDLE_LINUX, psi_memory_full10=41), None),
                         (dict(IDLE_LINUX, mem_available_gib=.5), None), (dict(IDLE_LINUX, room={'no': 'full'}), None), (dict(IDLE_LINUX, room={'share': .3}, cpu_taken_share=.28, active_workers=2), None), (None, None)):
            with self.subTest(box=box):
                result = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, task())
                self.assertEqual([p['name'] for p in result['placements']], [why or 'mac'])
                self.assertEqual(result['busy'].get('mac'), why and alloc.KEPT_FOR_HIM)
                for his in (dict(cpu_idle_percent=39), dict(memory_pressure_level=2, swap_io_mib_s=9)):  # over 60 % busy, or it chokes
                    got = alloc.place([MAC, LINUX], {'mac': dict(mac, **his), 'box': box}, task())
                    self.assertNotIn('mac', [p['name'] for p in got['placements']], his)
                    self.assertIn(alloc.KEPT_FOR_HIM if why else 'the others are full, and here', got['busy']['mac'])
                for named in (dict(prefer='mac'), dict(succeeds_on='mac'), dict(stage='native', kind='ios')):
                    self.assertEqual(alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, dict(task(), **named))['placements'][0]['name'], 'mac', named)
        used = {'label': 'x', 'boundary': 'work', 'agent': 'claude', '_not_now': {'box': 'takes no further task in this call'}}
        self.assertEqual(alloc.queued_placement(used, [MAC, LINUX], {'mac': mac, 'box': dict(IDLE_LINUX)})['placements'], [], 'a second row took the Mac')
    def test_number_one_takes_the_mac_when_the_only_server_has_no_quota_left(self):
        loads = {'mac': dict(IDLE_MAC, cpu_idle_percent=80, swap_io_mib_s=0.0), 'box': dict(IDLE_LINUX)}
        with mock.patch.object(alloc, 'account_reason', side_effect=lambda load, job, machine=None: 'spent' if machine and machine['name'] == 'box' else None):
            for level, where in (('high', ['mac']), ('normal', ['mac'])):
                got = alloc.place([MAC, LINUX], loads, dict(task(), priority=level))
                self.assertEqual([p['name'] for p in got['placements']], where, (level, got['busy'], got['refused']))

    def test_a_batch_fills_the_server_then_the_mac_to_his_line(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=60, mem_available_gib=60)
        mac = dict(IDLE_MAC, cpu_idle_percent=90, swap_io_mib_s=0.0, mem_available_gib=None)
        result = alloc.place([MAC, LINUX], {'mac': mac, 'box': box}, task(), count=12)
        self.assertEqual([p['name'] for p in result['placements']], ['box'] * 2 + ['mac'] * 4 + ['box'] * 6, 'the server to its line, then the Mac to his, and what must start now on the server')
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
        full = dict(loads, box=dict(IDLE_LINUX, load_per_core=4, cpu_idle_percent=2))
        self.assertEqual(alloc.balance_audit([MAC, LINUX], full, procs, queued)[1], [])  # server full: Mac is right

    def test_a_stale_audit_version_reaudits_on_the_next_read(self):
        old = dict(LINUX, audited_at='2026-12-02T00:00:00Z')
        ts = alloc.datetime.datetime(2026, 12, 2, 2, tzinfo=alloc.datetime.timezone.utc).timestamp()
        self.assertTrue(alloc.audit_stale(old, ts))  # no audit_version: older than this config, over an hour
        fresh = dict(old, audit=dict(LINUX['audit'], audit_version=alloc.host_platform.AUDIT_VERSION))
        self.assertFalse(alloc.audit_stale(fresh, ts))
        self.assertTrue(alloc.audit_stale(fresh, ts + 2 * 86400))

    def test_a_big_task_lands_on_a_weak_worker_only_when_the_strong_one_is_full(self):
        # 22 Dec 2026: stacks and browser runs on the weakest box ended in 7 kernel OOM kills.
        mac = dict(machine('mac', 'macos', MAC_CAPS, 16, 64, 'personal', [WORK_CLAUDE, PERSONAL_CLAUDE], local=True), role='worker')
        result = alloc.place([mac, LINUX], {'mac': dict(IDLE_MAC, cpu_idle_percent=90),
                                            'box': dict(IDLE_LINUX, cpu_idle_percent=99)}, task(size='big'))
        self.assertEqual(result['placements'][0]['name'], 'mac')

    def test_past_every_line_the_machine_with_cpu_left_wins_and_an_offline_mac_brokers_nothing(self):
        # Codex judge 2026-12-03: worker at 100%, Mac at 96% -> the Mac's remaining CPU takes the next task
        result = alloc.place([SPARE, LINUX], {'mac': dict(IDLE_MAC, cpu_idle_percent=4, swap_io_mib_s=0.0),
                                            'box': dict(IDLE_LINUX, cpu_idle_percent=0)}, task())
        self.assertEqual(result['placements'][0]['name'], 'mac')
        mac = dict(MAC, audit=dict(MAC['audit'], inventory={'connectors': [], 'logins': ['gh'], 'browser_profiles': 1}))
        offline = alloc.place([mac, LINUX], {'mac': None, 'box': IDLE_LINUX}, dict(task(), needs=['login:gh:read']))
        self.assertEqual(offline['placements'], [])
        self.assertIn('login:gh:read', offline['refused']['box'])

    def test_moderate_steal_discounts_and_free_ram_says_nothing(self):
        self.assertIsNone(alloc.busy_reason(LINUX, dict(IDLE_LINUX, steal_percent=20)))
        self.assertTrue(alloc.place([LINUX], {'box': dict(IDLE_LINUX, steal_percent=20)}, task())['placements'])
        for free, where in ((2, 'box'), (.9, 'mac')):  # only the kernel's edge counts
            low = alloc.place([LINUX, SPARE], {'box': dict(IDLE_LINUX, mem_available_gib=free, swap_used_percent=99), 'mac': dict(BUSY_MAC, cpu_idle_percent=2)}, task())
            self.assertEqual(low['placements'][0]['name'], where)

    def test_swap_paging_marks_a_thrashing_machine_busy_and_swap_in_use_does_not(self):
        # 2026-12-03: the Mac paged 7-17 MiB/s at 94% swap while new work kept landing on it
        thrash = dict(IDLE_MAC, swap_io_mib_s=10.0, swap_used_percent=94)
        result = alloc.place([MAC], {'mac': thrash}, task())
        self.assertIsNone(result['placements'][0]['full'], 'swap that moves is no full machine as long as the system names no pressure')
        self.assertIn('memory thrash', alloc.busy_reason(MAC, thrash))
        self.assertIn('chokes', alloc.full_reason(MAC, dict(thrash, memory_pressure_level=2)))
        # after the squeeze: swap files still 94% used, paging 0 -> takes work again
        after = dict(IDLE_MAC, swap_io_mib_s=0.0, swap_used_percent=94)
        self.assertEqual(alloc.place([MAC], {'mac': after}, task())['placements'][0]['name'], 'mac')

    def test_measured_idle_overrides_an_inflated_macos_load_average(self):
        # macOS counts I/O-blocked threads: load 2.5/core at 60% idle is not busy; load 0.2/core at 5% idle is
        self.assertIsNone(alloc.busy_reason(MAC, dict(IDLE_MAC, load_per_core=2.5, cpu_idle_percent=60)))
        self.assertIn('CPU idle 5%', alloc.busy_reason(MAC, dict(IDLE_MAC, cpu_idle_percent=5)))

    def test_an_ios_code_stage_places_off_the_mac_and_the_native_stage_stays(self):
        loads = {'mac': BUSY_MAC, 'box': IDLE_LINUX}
        self.assertEqual(alloc.place([MAC, LINUX], loads, dict(task(kind='ios'), stage='code'))['placements'][0]['name'], 'box')
        native = alloc.place([MAC, LINUX], loads, dict(task(kind='ios'), stage='native'))
        self.assertIn('box', native['refused'])  # the simulator step never goes to Linux
        self.assertEqual([p['name'] for p in native['placements']], ['mac'])  # load alone keeps nothing off the Mac
        thrash = alloc.place([MAC, LINUX], {'mac': dict(BUSY_MAC, swap_io_mib_s=10.0), 'box': IDLE_LINUX},
                             dict(task(kind='ios'), stage='native'))
        self.assertEqual([p['name'] for p in thrash['placements']], ['mac'])  # a paging Mac still takes what only it can do

    def test_headroom_ranks_a_loaded_mac_below_an_idle_server(self):
        # live readings, 2026-12-03: the Mac thrashing (Activity Monitor: idle 0-5%, swap 13 GB) and the server idle;
        # then the same server under 8x `yes` and under a 9.5 GiB memory hog (ground truth loads)
        mac_now = dict(IDLE_MAC, load_per_core=100.0, cpu_idle_percent=20, swap_io_mib_s=10.0)
        box_idle = dict(IDLE_LINUX, load_per_core=0.22, cpu_idle_percent=92, psi_cpu_some10=6.6,
                        psi_memory_some10=0.0, mem_available_gib=8.3, swap_io_mib_s=0.0)
        box_cpu = dict(box_idle, load_per_core=1.45 * 0.6, cpu_idle_percent=0, psi_cpu_some10=83)
        box_mem = dict(box_idle, cpu_idle_percent=10, psi_memory_some10=41, mem_available_gib=1.7)
        result = alloc.place([SPARE, LINUX], {'mac': mac_now, 'box': box_idle}, task())
        self.assertEqual(result['placements'][0]['name'], 'mac', 'the strongest, 20% idle')
        self.assertEqual(alloc.place([SPARE, LINUX], {'mac': dict(mac_now, cpu_idle_percent=5), 'box': box_idle}, task())['placements'][0]['name'], 'box')
        for load, why in ((box_cpu, 'CPU idle 0%'), (box_mem, 'CPU idle 10%')):
            self.assertIn(why, alloc.busy_reason(LINUX, load))
        self.assertIn('memory stall', alloc.busy_reason(LINUX, dict(box_mem, cpu_idle_percent=50)))
        self.assertIsNone(alloc.busy_reason(LINUX, box_idle))

    def test_the_strongest_fills_first(self):
        big = machine('big', 'linux', LINUX_CAPS, 16, 64, 'work', [WORK_CLAUDE])
        small = machine('small', 'linux', LINUX_CAPS, 4, 16, 'work', [WORK_CLAUDE])
        result = alloc.place([big, small], {'big': dict(IDLE_LINUX, mem_available_gib=60),
                                            'small': dict(IDLE_LINUX)}, task(), count=5)
        self.assertEqual([p['name'] for p in result['placements']], ['big'] * 5, 'the weakest fills last')

    def test_big_task_takes_a_strong_machine_and_falls_back_only_without_one(self):
        big = machine('big', 'linux', LINUX_CAPS, 16, 64, 'work', [WORK_CLAUDE])
        weak = machine('weak', 'linux', LINUX_CAPS, 2, 4, 'work', [WORK_CLAUDE])
        idle_weak = dict(IDLE_LINUX, load_per_core=0.0, mem_available_gib=4)
        ok = alloc.place([big, weak], {'big': dict(IDLE_LINUX, load_per_core=0.6, mem_available_gib=50),
                                       'weak': idle_weak}, task(size='big'))
        self.assertEqual(ok['placements'][0]['name'], 'big')
        alone = alloc.place([big, weak], {'big': None, 'weak': idle_weak}, task(size='big'))
        self.assertEqual(alone['placements'][0]['name'], 'weak')

    def test_of_two_equal_machines_the_idler_one_takes_it_whatever_memory_is_free(self):
        a = machine('a', 'linux', LINUX_CAPS, 8, 32, 'work', [WORK_CLAUDE])
        b = machine('b', 'linux', LINUX_CAPS, 8, 32, 'work', [WORK_CLAUDE])
        result = alloc.place([a, b], {'a': dict(IDLE_LINUX, cpu_idle_percent=50, mem_available_gib=28),
                                      'b': dict(IDLE_LINUX, cpu_idle_percent=60, mem_available_gib=6)}, task())
        self.assertEqual(result['placements'][0]['name'], 'b')

    def test_exactly_at_the_busy_line_is_busy(self):
        self.assertIn('load 1.00 per core', alloc.busy_reason(LINUX, dict(IDLE_LINUX, load_per_core=1.0)))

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
             mock.patch.object(alloc, '_reserved', return_value=rows), \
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


class MacRefusesNoStartOnLoad(unittest.TestCase):
    """A processor line of ours refuses nothing (Simon, 30 Dec 2026)."""
    # the builder refused that night: 2.7 load per core, busy, level normal, no server able to take it
    HOT = dict(IDLE_MAC, load_per_core=2.7, cpu_idle_percent=5, memory_pressure_level=1, mem_available_gib=9)

    def test_the_refused_builder_starts_where_only_the_mac_can_take_it(self):
        alone = alloc.place([MAC], {'mac': dict(self.HOT)}, task())
        self.assertEqual([p['name'] for p in alone['placements']], ['mac'], alone['busy'])
        self.assertIsNone(alloc.fill_reason(MAC, dict(self.HOT)))
    def test_a_free_server_still_goes_first(self):
        calm_cpu = dict(self.HOT, cpu_idle_percent=60)  # over its cores, the processor measured idle: ranked as open
        for mac in (dict(self.HOT), calm_cpu):
            free = alloc.place([MAC, LINUX], {'mac': mac, 'box': dict(IDLE_LINUX)}, task())
            self.assertEqual(free['placements'][0]['name'], 'box', free['busy'])

    def test_no_line_of_ours_keeps_number_one_or_mac_work_off_the_mac(self):
        short = {'box': dict(IDLE_LINUX, mem_available_gib=0.5)}  # a server that is there but has no memory for it
        low = dict(task(), priority='low')
        self.assertEqual(self.names(alloc.place([MAC], {'mac': dict(self.HOT, load_per_core=0.5)}, low)), ['mac'])
        for loads in (short, {'box': None}):
            critical = dict(loads, mac=dict(self.HOT, memory_pressure_level=4, swap_io_mib_s=60.0))
            self.assertEqual(self.names(alloc.place([MAC, LINUX], critical, dict(task(), priority='high'))), ['mac'])
            self.assertEqual(self.names(alloc.place([MAC, LINUX], critical, low)), [])
            self.assertEqual(self.names(alloc.place([MAC, LINUX], dict(loads, mac=dict(IDLE_MAC, cpu_idle_percent=70)), low)), ['mac'])

    def test_the_processor_is_full_at_its_line(self):
        for given, full in (((10, 8.9), False), ((10, 9.0), True), ((10, 7.5, 1.5), True), ((10, 7.5, 1.4), False), ((4, 1.8, 0, .5), True), ((4, 1.7, 0, .5), False),
                            ((8, 4.8, 0, 1, True), True), ((8, 4.7, 0, 1, True), False)):
            self.assertEqual(bool(alloc.processor_full(*given)), full, given)
        self.assertEqual(alloc.processor_full(10, 7.5, 1.5), 'the processor is full: 7.5 of 10.0 cores are in use and 1.5 are promised, the line is 9.0')

    def test_only_the_kernel_level_refuses_memory_on_the_mac(self):
        for reading in (dict(self.HOT, memory_pressure_level=2, mem_available_gib=1.5),
                        dict(self.HOT, mem_available_gib=1.5),
                        dict(self.HOT, memory_pressure_level=2, mem_available_gib=None)):
            with self.subTest(reading=reading):
                self.assertIsNone(alloc.thrash_reason(reading, MAC))
                self.assertEqual(self.names(alloc.place([MAC], {'mac': dict(reading)}, task())), ['mac'])
        for level, where in (('normal', []), ('high', ['mac'])):  # a choked machine takes number 1 only
            choked = {'mac': dict(self.HOT, memory_pressure_level=2, swap_io_mib_s=9.0)}
            self.assertEqual(self.names(alloc.place([MAC], choked, dict(task(), priority=level))), where)
        self.assertIn('critical', alloc.thrash_reason(dict(self.HOT, memory_pressure_level=4), MAC))
        self.assertIn('available RAM 1.5', alloc.thrash_reason(dict(IDLE_LINUX, mem_available_gib=1.5), LINUX))

    def names(self, result):
        return [p['name'] for p in result['placements']]



class RemoteFirstRefusals(unittest.TestCase):
    def test_setup_or_unreachable_workers_do_not_remove_the_mac_budget(self):
        hot = dict(IDLE_MAC, load_per_core=2.4, cpu_idle_percent=50)
        for remote, load in ((dict(LINUX, state='setup'), IDLE_LINUX),
                             (dict(LINUX, subscriptions=[]), IDLE_LINUX)):
            with self.subTest(remote=remote, load=load):
                result = alloc.place([MAC, remote], {'mac': dict(hot), 'box': load}, task(), count=2)
                self.assertEqual([p['name'] for p in result['placements']], ['mac', 'mac'])
                for idle in (50, 5):  # a busy processor keeps no native work off the Mac either
                    native = alloc.place([MAC, remote], {'mac': dict(hot, cpu_idle_percent=idle), 'box': load},
                                         dict(task(kind='ios'), stage='native'))
                    self.assertEqual([p['name'] for p in native['placements']], ['mac'])

    def test_setup_and_budget_refusals_wait_until_a_remote_is_ready(self):
        laptop = dict(LINUX, name='laptop', state='setup')
        vps = dict(LINUX, name='vps', cpu_budget=0.5)
        loads = lambda: {'mac': dict(IDLE_MAC, load_per_core=2.4, cpu_idle_percent=50),  # noqa: E731
                         'laptop': dict(IDLE_LINUX), 'vps': dict(IDLE_LINUX, mem_available_gib=0.5)}
        alone = alloc.place([MAC, laptop, vps], loads(), task())
        self.assertEqual([p['name'] for p in alone['placements']], ['mac'])
        self.assertEqual(alloc.place([MAC, laptop, vps], loads(), dict(task(), priority='high'))['placements'][0]['name'], 'mac')
        self.assertIn('machine in setup', alone['refused']['laptop'])
        self.assertEqual(alloc.place([MAC, laptop, vps], dict(loads(), mac=dict(IDLE_MAC, cpu_idle_percent=30)), task())['placements'], [])
        self.assertIn('available memory', alone['busy']['vps'])
        ready = alloc.place([MAC, dict(laptop, state='ready'), vps], loads(), task())
        self.assertEqual(ready['placements'][0]['name'], 'laptop')


class SoonestFinish(unittest.TestCase):
    """The estimate is told with each placement. Since 31 Dec 2026 it is not the order."""

    def heavy(self, wait, run=120.0, **kinds):
        return dict(wait_s=wait, run_s=run, runs=50, steps=2, kinds=kinds, slow=[0, 0])

    def pick(self, box, mac, **over):
        web = dict(playwright=True, **{'headless-browser': True})
        fleet = [dict(m, audit=dict(m['audit'], capabilities=dict(m['audit']['capabilities'], **web))) for m in (SPARE, LINUX)]
        result = alloc.place(fleet, {'mac': dict(IDLE_MAC, **mac), 'box': dict(IDLE_LINUX, **box)}, dict(task(), **over))
        return result['placements'][0]['name'], result

    def test_the_strongest_wins_and_both_times_are_told(self):
        for box, mac in ((300, 5), (5, 300)):
            name, result = self.pick(dict(heavy=self.heavy(box)), dict(heavy=self.heavy(mac)))
            put = result['placements'][0]
            self.assertEqual((name, put['soonest_s']), ('mac', min(row['finish_s'] for row in result['finish'].values())))
            self.assertEqual(put['finish_s'] == put['soonest_s'], mac < box)

    def test_a_crowded_machine_counts_as_slower(self):
        busy = dict(heavy=self.heavy(5), load_per_core=0.95, cpu_idle_percent=20)
        self.assertEqual(self.pick(busy, dict(heavy=self.heavy(5)))[0], 'mac')

    def test_the_kind_measured_on_a_machine_beats_the_model(self):
        slow, fast = {'browser-test': [40, 900.0]}, {'browser-test': [40, 200.0]}
        for box, mac in ((slow, fast), (fast, slow)):
            finish = self.pick(dict(heavy=self.heavy(5, **box)), dict(heavy=self.heavy(5, **mac)), kind='web-e2e')[1]['finish']
            self.assertEqual(finish['mac']['finish_s'] < finish['box']['finish_s'], mac is fast)

    def test_no_measurement_at_all_still_places(self):
        self.assertTrue(self.pick({}, {})[0])



class ProviderCpuBudget(unittest.TestCase):
    """A burstable VPS (cpu_budget) stops taking work once its 15-minute load per core reaches the budget, so the
    sustained CPU stays under the provider's credit baseline (2026-12-07: ~85% for 5 h on a 4-vCPU Hostinger box,
    then a throttle to 30% from 22:30 to 03:30)."""
    BOX = dict(LINUX, cpu_budget=0.5)
    MAC_ROOM = dict(IDLE_MAC, cpu_idle_percent=80, swap_io_mib_s=0.0)

    def test_under_the_budget_the_box_still_fills_first(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=40, psi_memory_some10=0.0, load15_per_core=0.49)
        result = alloc.place([MAC, self.BOX], {'mac': self.MAC_ROOM, 'box': box}, task())
        self.assertEqual(result['placements'][0]['name'], 'box')

    def test_a_throttled_box_comes_last_even_when_every_machine_is_past_its_line(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=10, psi_memory_some10=0.0, load15_per_core=0.3, steal_percent=61, cpu_average_window_s=300)
        mac = dict(self.MAC_ROOM, cpu_idle_percent=2)
        result = alloc.place([SPARE, self.BOX], {'mac': mac, 'box': box}, task())
        self.assertEqual(result['placements'][0]['name'], 'mac')
        self.assertIn('CPU steal', result['busy']['box'])

    def test_no_budget_keeps_the_max_out_default(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=40, psi_memory_some10=0.0, load15_per_core=0.9)
        result = alloc.place([MAC, LINUX], {'mac': self.MAC_ROOM, 'box': box}, task())
        self.assertEqual(result['placements'][0]['name'], 'box')
        self.assertIsNone(alloc.budget_reason(LINUX, box))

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

    def test_steal_discounts_until_sustained_unusable_and_recovers(self):
        for steal in (10.01, 21.7, 60, 61):
            load = dict(self.HEALTHY, steal_percent=steal)
            self.assertTrue(alloc.place([self.BOX], {'box': load}, task())['placements'])
        load = dict(self.HEALTHY, steal_percent=61, cpu_average_window_s=300)
        self.assertIn('CPU steal', alloc.budget_reason(self.BOX, load))
        self.assertIsNone(alloc.budget_reason(self.BOX, dict(load, cpu_instant_steal_percent=20)))
        self.assertIsNone(alloc.budget_reason(self.BOX, dict(load, cpu_average_window_s=299)))
        self.assertIsNone(alloc.budget_reason(self.BOX, self.HEALTHY))

    def test_unknown_cpu_or_memory_samples_come_last(self):
        for change in ({'steal_percent': None}, {'steal_percent': float('nan')}, {'steal_percent': -1},
                       {'mem_available_gib': None}, {'swap_io_mib_s': None}):
            with self.subTest(change=change):
                result = alloc.place([self.BOX], {'box': dict(self.HEALTHY, **change)}, task())
                self.assertIn('sample unavailable', result['placements'][0]['full'])

    def test_memory_swap_setup_and_boundary_guards_still_apply(self):
        calm = dict(self.HEALTHY, cpu_idle_percent=60)
        for change, brake in (({'mem_available_gib': 3}, False), ({'swap_io_mib_s': 20}, False), ({'swap_total_gib': 8, 'swap_free_gib': 0, 'mem_available_gib': 3}, False),
                              ({'psi_memory_full10': 30}, True), ({'mem_available_gib': .9}, True)):
            with self.subTest(change=change):
                self.assertEqual(bool(alloc.full_reason(self.BOX, dict(calm, **change))), brake, 'free GB and swap say nothing, a stall and the kernel edge do')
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
                    self.assertEqual(bool(alloc.full_reason(self.BOX, dict(idle, room=room))), not taken)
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
                self.assertEqual(bool(alloc.fill_decision([self.BOX], {'box': load}, [row], [], 1200)[0]), resumed)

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
            for value, kept in (('800', {'copy_kb_s': 800}), ('0', {})):
                subprocess.run([sys.executable, str(SOURCE), 'profile', '--name', 'box', '--copy-kb', value], check=True, capture_output=True, env=env)
                self.assertEqual(json.loads(reg.read_text())['machines'], [dict(updated['machines'][0], **kept), *updated['machines'][1:]])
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
        result = alloc.place([SPARE, LINUX], {'mac': self.MAC_IDLE, 'box': self.BOX}, dict(task(), prefer='box'))
        self.assertEqual(result['placements'][0]['name'], 'mac')
        self.assertEqual(result['spilled_from'], 'box')
        self.assertTrue(result['spill_reason'])

    def test_a_named_machine_wins_while_under_its_busy_line_then_spills(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=60, psi_memory_some10=0.0)
        named_mac = alloc.place([MAC, LINUX], {'mac': self.MAC_IDLE, 'box': dict(box)}, dict(task(), prefer='mac'))
        self.assertEqual(named_mac['placements'][0]['name'], 'mac')  # "on this machine" beats remote-first
        self.assertIsNone(named_mac['spilled_from'])
        result = alloc.place([SPARE, LINUX], {'mac': self.MAC_IDLE, 'box': box}, dict(task(), prefer='box'), count=4)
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

    def test_a_quiet_timing_run_never_places_on_a_saturated_machine(self):
        box = dict(IDLE_LINUX, cpu_idle_percent=8, psi_memory_some10=0.0)  # a worker still filling, past its line
        result = alloc.place([SPARE, LINUX], {'mac': self.MAC_IDLE, 'box': box}, dict(task(), measure=True, quiet=True))
        self.assertEqual(result['placements'][0]['name'], 'mac')
        self.assertIsNotNone(result['placements'][0]['load_per_core'])  # the load it ran at is recorded
        both = alloc.place([SPARE, LINUX], {'mac': dict(self.MAC_IDLE, cpu_idle_percent=5), 'box': box},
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

    def test_high_work_stays_on_the_full_server_and_lower_work_goes_on(self):
        highs = self.highs_on_box()
        for level, where in (('high', 'box'), ('normal', 'mac'), ('low', 'mac')):
            got = alloc.place([MAC, LINUX], self.loads(self.BOX_LOADED), dict(task(), priority=level), held=highs)
            self.assertEqual(got['placements'][0]['name'], where)
        moves = alloc.priority_moves([MAC, LINUX], self.loads(self.BOX_LOADED), highs)
        self.assertEqual(moves, [])

    def test_a_priority_job_on_a_full_machine_is_not_moved_and_breaks_no_placement(self):
        job = {'name': 'box', 'label': 'a long run', 'hold': 1.0, 'job': True, 'task': {'priority': 'high'}}  # as cmd_priority_job writes it
        self.assertEqual(alloc.priority_moves([MAC, LINUX], self.loads(self.BOX_OVERLOADED), [job]), [])

    def test_a_low_task_needing_a_mac_only_login_stays_on_the_mac_whatever_its_priority(self):
        mac = dict(MAC, audit=dict(MAC['audit'], inventory={'connectors': [], 'logins': ['gh'], 'browser_profiles': None}))
        low = alloc.place([mac, LINUX], self.loads(self.BOX_LOADED), dict(task(), priority='low', needs=['login:gh']),
                          held=self.highs_on_box())
        self.assertEqual(low['placements'][0]['name'], 'mac')

    def test_high_work_takes_the_overloaded_server_at_once(self):
        loads = {'mac': dict(self.MAC_FREE), 'box': dict(self.BOX_OVERLOADED)}
        high = alloc.place([MAC, LINUX], loads, dict(task(), priority='high'), held=[self.held('box', 'low', 'SRE recheck')])
        self.assertEqual(high['placements'][0]['name'], 'box')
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
        high = alloc.balance_decision([SPARE, LINUX], self.loads(self.BOX_LOADED), dict(task(), priority='high'),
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
            self.assertIn('place on box', high.stdout)
            rows = json.loads((Path(tmp) / 'reservations.json').read_text())
            self.assertTrue(rows[0]['hold'] > rows[0]['expires'])
            low = run('place', '--boundary', 'work', '--label', 'SRE recheck of green PRs')
            self.assertIn('priority: low (label names "sre")', low.stdout)
            self.assertIn('place on mac', low.stdout, 'the server is full and the Mac 80% idle')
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
                               ('fill_decision',([],{})),('live_reroute',[]),('run_hold_sync',[]),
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

    def decide(self, box, parked, held=()):
        return alloc.fill_decision([MAC, LINUX], {'mac': dict(self.MAC_FULL), 'box': dict(box)}, parked, list(held), 1000)

    def test_a_free_box_resumes_one_paused_task_at_once_highest_priority_first(self):
        parked = [self.row('t64', 'low', at=1), self.row('t62', 'normal', at=2), self.row('t67', 'normal', at=3)]
        picks, _ = self.decide(self.FREE_BOX, parked)
        self.assertEqual([(p['label'], p['to']) for p in picks], [('t62', 'box')])  # normal before low, oldest first

    def test_paused_worker_requires_its_own_machine_login_and_platform(self):
        row = self.row('pinned', 'live')
        for change in ({'agent': 'codex'}, {'kind': 'ios'}, {'needs': ['android-sdk']},
                       {'machine': None}, {'boundary': None}):
            with self.subTest(change=change):
                parked = [dict(row, **change)]
                self.assertEqual(self.decide(self.FREE_BOX, parked)[0], [])

    def test_a_new_row_without_a_provider_is_filled_as_the_first_of_the_balance(self):
        row = self.row('fresh', 'high')
        del row['agent']
        row.update(state='queued', worker=None, machine=None)
        with mock.patch('worker_launch.agent_setup.worker_provider_order', return_value=['anthropic']):
            picks, notes = self.decide(self.FREE_BOX, [row])
        self.assertEqual([p['agent'] for p in picks], ['claude'], notes)

    def test_legacy_paused_worker_uses_recorded_provider_or_reports_hold(self):
        row = self.row('legacy', 'high')
        del row['agent']
        row.update(worker='box/t1', brief='Provider: Claude')
        picks, _ = self.decide(self.FREE_BOX, [row])
        self.assertEqual([(p['to'],p['worker'],p['agent']) for p in picks], [('box','box/t1','claude')])
        row['brief'] = 'Resume the verification'
        picks, notes = self.decide(self.FREE_BOX, [row])
        self.assertEqual(picks, [])
        self.assertIn('provider missing', notes['box'])

    def test_small_server_fill_charges_the_candidate_and_existing_reservations_once(self):
        import copy
        machine=copy.deepcopy(LINUX)
        machine.update(dedicated=True,role='worker')
        machine['audit']['hardware']['ram_gib']=7.1
        reading=dict(self.FREE_BOX, ram_gib=7.1,mem_available_gib=5.3,cpu_idle_percent=85,load_per_core=.05)
        self.assertIsNone(alloc.fill_reason(machine,reading))
        row=self.row('ready','high')
        loads={'box':reading}
        picks,_=alloc.fill_decision([machine],loads,[row],[],1121)
        self.assertEqual([p['to'] for p in picks],['box'])
        self.assertEqual(reading['mem_available_gib'],5.3)
        alloc.charge(reading,machine['audit']['hardware'])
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

    def test_low_work_resumes_beside_held_high_work(self):
        held = [{'name': 'box', 'task': dict(task(), priority='high'), 'label': '#1931'}]
        self.assertEqual([p['label'] for p in self.decide(self.FREE_BOX, [self.row('sre', 'low')], held)[0]], ['sre'])

    def test_fill_skips_mac_only_running_and_waiting_rows_on_the_server(self):
        parked = [dict(self.row('#1923 walk', 'high', state='queued', machine=None), where='mac'),
                  dict(self.row('#2032', 'high', state='running', machine=None)),
                  dict(self.row('#2036', 'high', state='waiting-human', machine=None), on="Simon's look"),
                  self.row('pip', 'low', state='queued', machine=None)]
        picks, _ = self.decide(self.FREE_BOX, parked)
        # the queue's other states belong to work_queue.py; the Mac's idle reading no longer keeps its own walk off it
        self.assertEqual([p['label'] for p in picks], ['#1923 walk', 'pip'])

    def test_fill_leaves_fresh_work_for_authoritative_queue_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queued = dict(label='queued fix', state='queued', priority='high', boundary='work', agent='codex')
            (root / 'parked.json').write_text(json.dumps([queued]))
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

    def test_cli_park_then_fill_prints_the_resume_line_and_charges_the_box(self):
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
        picks, _ = alloc.fill_decision([MAC, LINUX], loads(), parked, [], 1130)
        self.assertEqual(picks[0]['label'], 'walk fix')

    def test_case7_a_free_box_with_nothing_parked_prints_a_pull_line(self):
        """A teammate's ship queue (12 PRs) waited overnight: no rule pulled the next queue in while priority work was light."""
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'machines.json'
            registry.write_text(json.dumps({'machines': [MAC, LINUX]}))
            fixture = Path(tmp) / 'probe.json'
            fixture.write_text(json.dumps({'mac': {'load': dict(self.MAC_TAPPED, cores=8, ram_gib=24)},
                                           'box': {'load': dict(self.BOX_IDLE, cores=4, ram_gib=16)}}))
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
                self.assertEqual(int(argv[5])>6,argv[3]=='old-native','only the machine it asks for gets time under load')
                self.assertEqual((argv[4],argv[6]),('--timeout','--'))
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


class NoMachineLimits(unittest.TestCase):
    """Simon, 30 Dec 2026: "even when it's full, it will automatically prioritize and make room for what you start". Three
    times that evening work he waited for stood behind a line of ours while the machine had room."""
    HOT = dict(IDLE_LINUX, load_per_core=6.9, load5_per_core=6.9, load15_per_core=6.9, cpu_idle_percent=0, cpu_instant_percent=100,
               swap_io_mib_s=0.0, active_workers=20, reserved_workers=1, psi_memory_some10=90.0, steal_percent=95)
    PROFILES = [dict(LINUX), dict(LINUX, role='worker'), dict(LINUX, dedicated=True), dict(LINUX, cpu_budget=1.0, role='worker'),
                dict(LINUX, cpu_budget=0.5, role='worker'), dict(LINUX, role='orchestrator')]

    def test_load_and_a_count_of_agents_refuse_no_start(self):
        for box in self.PROFILES:
            for level in alloc.PRIORITIES:
                for size in ('small', 'big'):
                    got = alloc.place([box], {'box': dict(self.HOT)}, dict(task(size=size), priority=level))
                    self.assertEqual([p['name'] for p in got['placements']], ['box'], (box.get('role'), level, got['busy']))
            self.assertIsNone(alloc.fill_reason(box, dict(self.HOT, mem_available_gib=12)))
        hot = dict(IDLE_MAC, load_per_core=40, cpu_idle_percent=0, active_workers=30, reserved_workers=3, memory_pressure_level=4, mem_available_gib=.2)
        self.assertEqual(len(alloc.place([MAC], {'mac': hot}, task(), count=3)['placements']), 3)

    def test_only_the_kernels_edge_refuses_and_only_on_linux(self):
        box, edge = dict(LINUX), lambda **k: alloc.start_refusal(LINUX, dict(IDLE_LINUX, swap_io_mib_s=99.0, **k))  # noqa: E731
        self.assertIsNone(edge(mem_available_gib=1.0))
        self.assertIn('available memory 0.9 GiB, under 1', edge(mem_available_gib=0.9))
        self.assertIsNone(edge(mem_available_gib=-5, measured_mem_available_gib=6), 'memory only booked refuses nothing')
        for unread in (None, float('nan'), -2.7):
            self.assertIsNone(edge(mem_available_gib=unread), unread)
        self.assertIsNone(alloc.start_refusal(MAC, dict(IDLE_MAC, mem_available_gib=0.1, memory_pressure_level=None)))
        got = alloc.place([box], {'box': dict(IDLE_LINUX, mem_available_gib=6)}, task(), count=9)
        self.assertEqual(len(got['placements']), 9, 'a request for nine workers stopped at the memory booked for the first')

    def test_they_only_rank(self):
        calm = dict(MAC, name='calm')
        got = alloc.place([MAC, calm], {'mac': dict(IDLE_MAC, load_per_core=40, cpu_idle_percent=0), 'calm': dict(IDLE_MAC)}, task())
        self.assertEqual(got['placements'][0]['name'], 'calm')
        low = alloc.place([MAC, LINUX], {'mac': dict(IDLE_MAC), 'box': dict(self.HOT)}, dict(task(), priority='low'))
        self.assertEqual(low['placements'][0]['name'], 'mac', 'the server is full')

    def test_a_big_job_takes_the_weak_machine_only_when_no_strong_one_can(self):
        big = machine('big', 'linux', LINUX_CAPS, 16, 64, 'work', [WORK_CLAUDE])
        weak = machine('weak', 'linux', LINUX_CAPS, 2, 8, 'work', [WORK_CLAUDE])
        pick = lambda free: alloc.place([big, weak], {'big': dict(IDLE_LINUX, mem_available_gib=free),  # noqa: E731
                                                      'weak': dict(IDLE_LINUX, mem_available_gib=7)}, task(size='big'))['placements'][0]['name']
        self.assertEqual((pick(50), pick(.5)), ('big', 'weak'))

    def test_the_first_item_stops_no_other_step(self):
        hold = alloc.hold_plan([MAC, LINUX], [dict(pr='501', branch='x', head='', why='his order')], time.time())['box']
        self.assertIsNone(alloc.hold_reason(hold, time.time()))
        older = dict(v=1, machine='box', floor='high', reason='load 11 on 4 cores', until=time.time() + 900, release={})
        self.assertIsNone(alloc.hold_reason(older, time.time()), 'a hold an older hub wrote still stopped a step')


class PriorityHeavyHolds(unittest.TestCase):
    """The hold file: his sleep order, which steps wait for, and the first items, which stop nobody. Its start, 2026-12-10
    (Simon: "should you prioritise those first ... and maybe use this machine if remote is capped? also does the
    config need fixed to do that automatically?")."""
    PIP = {'worker': 'server:t5', 'machine': 'box', 'priority': 'high', 'cwd': '/w/pip', 'label': 'Pip #2101'}
    SRE = {'worker': 'server:t9', 'machine': 'box', 'priority': 'normal', 'cwd': '/w/sre', 'label': 'SRE'}
    ASLEEP = dict(quiet=True, until=None)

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
        return folder, alloc.hold_plan([MAC], self.ITEMS, time.time())['mac']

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
        plans = alloc.hold_plan([MAC, box], self.ITEMS, 1000, workers, rows, terms)
        self.assertEqual([x.get('workers') for x in plans['box']['first']], [['box/t7', 'box/t8', 'builder-a'], ['box/t9']])
        self.assertEqual([x.get('workers') for x in plans['mac']['first']], [None, None], "another machine's terminal number counted here")
        self.assertEqual(plans['box']['first_from'], 'mac')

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

    def test_every_awake_machine_hears_the_order_once(self):
        asleep = dict(LINUX, name='bed', _quiet_order=dict(quiet=True, until=None))
        gone, box = dict(LINUX, name='gone', runs=['none']), dict(LINUX, name='box')
        machines, told = [MAC, asleep, gone, box], []
        push = lambda m, plan: told.append((m['name'], plan and plan.get('first') and plan['first'][0]['pr'])) or True
        plans = alloc.hold_plan(machines, self.ITEMS, 1000)
        lines, pushed = alloc.sync_holds(machines, plans, {}, 1000, push)
        self.assertEqual(told, [('mac', '501'), ('box', '501')])
        self.assertIn('first item on box: #501', '\n'.join(lines))
        told.clear()
        for at in (1060, 1900):
            _, pushed = alloc.sync_holds(machines, alloc.hold_plan(machines, self.ITEMS, at), pushed, at, push)
        self.assertEqual(told, [], 'an unchanged order was sent again')
        _, pushed = alloc.sync_holds(machines, alloc.hold_plan(machines, self.ITEMS[::-1], 1100), pushed, 1100, push)
        self.assertEqual(told, [('mac', '502'), ('box', '502')], 'a new first item did not reach the machines')
        _, pushed = alloc.sync_holds(machines, alloc.hold_plan(machines, self.ITEMS, 1100), pushed, 1100, push)
        told.clear()
        late = 1000 + alloc.FIRST_KEEP_S * 0.6
        _, pushed = alloc.sync_holds(machines, alloc.hold_plan(machines, self.ITEMS, late), pushed, late, push)
        self.assertEqual([n for n, _ in told], ['mac', 'box'], 'the order ended on the machines while it still stood')
        told.clear()
        alloc.sync_holds(machines, alloc.hold_plan(machines, [], late), pushed, late, push)
        self.assertEqual(told, [('mac', None), ('box', None)])

    def test_a_step_finds_its_priority_from_flag_env_terminal_or_checkout(self):
        hold = alloc.hold_plan([MAC, LINUX], self.ITEMS, time.time(), [self.PIP, self.SRE])['box']
        self.assertEqual(alloc.step_priority('low', hold, '/w/pip', 't5', {})[0], 'low')
        self.assertEqual(alloc.step_priority(None, hold, '/x', None, {'AGENT_TASK_PRIORITY': 'high'})[0], 'high')
        self.assertEqual(alloc.step_priority(None, hold, '/x', 't5', {})[0], 'high')  # remote terminal t5
        self.assertEqual(alloc.step_priority(None, hold, '/w/pip/site/web', None, {})[0], 'high')
        self.assertEqual(alloc.step_priority(None, hold, '/w/sre', None, {})[0], 'normal')
        self.assertEqual(alloc.step_priority(None, hold, '/w/other', None, {}), ('normal', 'default'))

    def test_a_held_step_waits_with_a_beacon_and_goes_when_the_hold_lifts_and_never_stops_anything(self):
        hold = self.ASLEEP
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

        code, reason = alloc.hold_wait('e2e', read=lambda: next(reads), clock=lambda: now[0],
                                       sleep=lambda s: now.__setitem__(0, now[0] + s),
                                       beacon=lambda what, until: Beacon(), log=lambda line: None)
        self.assertEqual((code, reason), (0, None))
        self.assertEqual(len([b for b in beats if 'sleep order' in b]), 2)
        self.assertEqual(beats[-1], 'cleared')

    def test_a_hold_that_outlasts_the_max_wait_exits_busy_loudly(self):
        hold = self.ASLEEP
        now = [1000.0]
        code, reason = alloc.hold_wait('build', max_wait_s=60, read=lambda: hold, clock=lambda: now[0],
                                       sleep=lambda s: now.__setitem__(0, now[0] + s),
                                       beacon=lambda what, until: None, log=lambda line: None)
        self.assertEqual(code, alloc.BUSY)
        self.assertIn('park this task', reason)

    def test_a_live_merge_order_makes_its_pr_high(self):
        self.assertEqual(alloc.classify_priority('Pip #2101 e2e', {'2101'}), ('high', 'live merge order on #2101'))
        self.assertEqual(alloc.classify_priority('Pip #21010 e2e', {'2101'})[0], 'normal')
        self.assertEqual(alloc.classify_priority('live walk #2101', {'2101'})[0], 'live')


class Cli(unittest.TestCase):
    def test_ready_transition_wakes_queue_once_after_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = Path(tmp) / 'verify.md'
            table.write_text(full_table())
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
            table.write_text(full_table(but='7e'))
            lacks = run('set-state', '--name', 'box', '--state', 'ready', '--pass-table', str(table))
            self.assertNotEqual(lacks.returncode, 0)
            self.assertRegex(lacks.stderr, r'no row for:\n  7e\. The shared work database\n?$')
            table.write_text(full_table())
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

    def test_booked_memory_stops_no_further_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'machines.json'
            registry.write_text(json.dumps({'machines': [LINUX]}))
            fixture = Path(tmp) / 'probe.json'
            fixture.write_text(json.dumps({'box': {'load': dict(IDLE_LINUX, load_per_core=0.4, mem_available_gib=8.5, cores=4, ram_gib=16)}}))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry), AGENT_ALLOCATOR_PROBE_FIXTURE=str(fixture))
            cmd = [sys.executable, str(SOURCE), 'place', '--boundary', 'work']
            dry = subprocess.run(cmd + ['--dry-run'], capture_output=True, text=True, env=env)
            codes = [subprocess.run(cmd, capture_output=True, text=True, env=env).returncode for _ in range(3)]
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertEqual(codes, [0, 0, 0])

    def test_reservations_charge_measured_idle_too(self):
        # with CPU idle measured, idle (not the lagging load average) decides: each reserved session books 2 cores
        load = dict(IDLE_LINUX, load_per_core=0.1, cpu_idle_percent=35)
        alloc.charge(load, {'cores': 4})
        self.assertEqual(load['cpu_idle_percent'], 10.0)
        self.assertIn('CPU idle 10%', alloc.busy_reason(LINUX, load))

    def test_place_answers_from_the_last_look_and_never_says_busy_from_it(self):
        """31 Dec 2026: no answer in 25 s on a full Mac. Three machines were asked one after the other, and the names of all of them too."""
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(Path(tmp) / 'machines.json')):
            fleet = [copy.deepcopy(LINUX), dict(copy.deepcopy(LINUX), name='second', ssh='second', herdr='second')]
            for m in fleet:
                m['audit'].update(audit_version=alloc.host_platform.AUDIT_VERSION)
                m['audited_at'] = alloc.now()
            alloc.write_registry({'machines': fleet})
            load, asked, together = dict(IDLE_LINUX, cores=4, ram_gib=16), [], threading.Barrier(2, timeout=20)

            def probe(machine):
                asked.append(machine['name'])
                together.wait()  # each waits for the other: asked one after the other, it breaks
                return dict(load, ram_sampled_at=time.time())
            args = SimpleNamespace(boundary='work', kind='general', size='small', agent='claude', count=1, dry_run=False, json=False, priority='normal', label='one')

            def placed(**more):
                asked.clear()
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    code = alloc.cmd_place(SimpleNamespace(**dict(vars(args), **more)))
                return code, sorted(asked), out.getvalue()
            with mock.patch.object(alloc, 'probe_load', side_effect=probe), mock.patch.object(alloc, 'worker_census', return_value=None), \
                    mock.patch.object(alloc, 'merge_order_prs', return_value=[]), mock.patch.object(alloc, 'sync_herdr_names', return_value=[]) as names:
                self.assertEqual(placed()[:2], (0, ['box', 'second']))
                code, looked, said = placed(label='two')
                self.assertEqual((code, looked), (0, []), 'a look a moment ago was not used')
                self.assertEqual([len(call.kwargs['only']) for call in names.call_args_list], [1, 1], 'every machine was asked for its name')
                self.assertEqual(len(json.loads(alloc.reservations_path().read_text())), 2, 'what was placed since then is booked on top')
                self.assertEqual(placed(quiet=True, measure=True)[1], ['box', 'second'], 'a timing run goes by a fresh look')
                last = json.loads(alloc.last_look_path().read_text())
                for name in last['loads']:
                    last['loads'][name]['mem_available_gib'] = .3
                alloc.last_look_path().write_text(json.dumps(last))
                self.assertEqual(placed(label='three')[:2], (0, ['box', 'second']), 'an older look said no')
                last['at'] -= alloc.LOOK_FRESH_S + 1
                alloc.last_look_path().write_text(json.dumps(last))
                self.assertEqual(placed(label='four')[1], ['box', 'second'])

    def test_a_waiting_placement_queues_on_a_full_server_and_starts_when_headroom_returns(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / 'machines.json'
            registry.write_text(json.dumps({'machines': [LINUX]}))
            fixture = Path(tmp) / 'probe.json'
            hot = dict(IDLE_LINUX, mem_available_gib=.4, cores=4, ram_gib=16)
            fixture.write_text(json.dumps({'box': {'load': hot}}))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(registry), AGENT_ALLOCATOR_PROBE_FIXTURE=str(fixture))
            cmd = [sys.executable, str(SOURCE), 'place', '--boundary', 'work', '--dry-run']
            now = subprocess.run(cmd, capture_output=True, text=True, env=env)
            self.assertEqual(now.returncode, 75, now.stdout + now.stderr)
            self.assertIn('busy box: available memory 0.4 GiB', now.stdout)
            waiter = subprocess.Popen(cmd + ['--wait-min', '1'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, env=dict(env, AGENT_ALLOCATOR_PLACE_RETRY_S='0.2'))
            readable, _, _ = select.select([waiter.stderr], [], [], 30)
            self.assertTrue(readable, 'placement did not enter its headroom wait')
            waiting = ''
            while 'waiting for headroom' not in waiting:
                line = waiter.stderr.readline()
                self.assertTrue(line, 'the wait ended by itself: ' + waiting)
                waiting += line
            fixture.write_text(json.dumps({'box': {'load': dict(hot, mem_available_gib=9)}}))
            out, err = waiter.communicate(timeout=30)
            self.assertEqual(waiter.returncode, 0, out + err)
            self.assertIn('waiting for headroom', waiting + err)
            self.assertRegex(waiting + err, r'\d+s elapsed')
            self.assertIn('place on box', out)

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
        self.weak['audit']['cpu_rate'] = {'one': 8.0, 'all': 18.0}
        self.strong = dict(machine('vps', 'linux', LINUX_CAPS, 4, 15.6, 'work', [WORK_CLAUDE]), role='worker')
        self.strong['audit']['cpu_rate'] = {'one': 19.9, 'all': 69.4}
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

    def test_free_cpu_without_a_free_account_takes_no_worker(self):
        loads = self.loads()
        for name in ('vps', 'asus'):
            loads[name]['mem_available_gib'] = .5
        loads['mac']['accounts'] = {'claude': {'seven_day': {'pct': 94, 'resets_at': 2}}}
        import subscription_balance
        def stop(provider, windows, identity=None):
            return None if provider == 'openai' else 'claude account here is 94% used'
        with mock.patch.object(subscription_balance, 'machine_stop', side_effect=stop):
            held = alloc.place(self.fleet, loads, dict(task(), priority='high'))
            self.assertEqual(self.names(held), [])
            self.assertIn('94% used', held['busy']['mac'])
            mac = dict(self.mac, subscriptions=[WORK_CLAUDE, {'agent': 'codex', 'boundary': 'work'}])
            loads['mac']['accounts']['codex'] = {'primary': {'pct': 10, 'resets_at': 2}}
            self.assertEqual(self.names(alloc.place([mac], loads, task(agent='codex'))), ['mac'], 'the next provider may')
        with mock.patch.object(subscription_balance, 'machine_stop', side_effect=OSError):
            self.assertEqual(self.names(alloc.place(self.fleet, loads, dict(task(), priority='high'))), ['mac'], 'an unreadable meter refuses nothing')

    def test_a_plan_is_ahead_when_less_is_left_than_its_days_ask_for(self):
        """31 Dec 2026: a shared plan was on its way to its stop days before its reset; a free machine would have emptied it sooner."""
        now, day = 1_800_000_000, 86400
        def says(pct, left, agent='claude', **window):
            name, more = ('seven_day', {}) if agent == 'claude' else ('primary', dict(window_minutes=10080))
            return alloc.plan_ahead({'accounts': {agent: {name: dict(dict(pct=pct, resets_at=now + left, **more), **window)}}}, agent, now)
        self.assertIn('60% used after 21% of its week', says(60, 5.5 * day))
        self.assertEqual([bool(says(pct, left, agent=agent)) for pct, left, agent in ((92, 1.3 * day, 'claude'), (70, 5.7 * day, 'codex'), (40, 4 * day, 'claude'), (6, 7 * day, 'claude'))], [True, True, False, False])
        self.assertEqual([says(99, -5), says(None, day), says(99, 3600, agent='codex', window_minutes=300), alloc.plan_ahead({}, 'claude', now)], [None] * 4, 'an old, unread or short window says nothing')

    def test_job_size(self):
        for brief in ('run the Playwright e2e', '/sk:ship-finish-line-merge-or-close 12', 'record screenshots', 'npm run local'):
            self.assertEqual(alloc.job_size(brief), 'big', brief)
        for brief in ('', None, 'close the obligation', 'fix the copy\n<!-- connector-catalog -->\ndocker.compose: preview e2e'):
            self.assertEqual(alloc.job_size(brief), 'small', brief)

    def test_declared_job_size_survives_park_and_queue_placement(self):
        brief = 'Fix a script. Later the reviewer runs a browser walk on another machine.'
        self.assertEqual(alloc.job_size(brief), 'big', 'the original conservative fallback remains')
        row = dict(boundary='work', agent='claude', priority='normal', brief=brief, size='small')
        def at(taken):
            loads = self.loads(strong=3)
            loads['vps']['cpu_taken_share'] = taken
            return self.names(alloc.queued_placement(row, self.fleet, loads))
        for row['size'] in ('small', 'big'):
            self.assertEqual((at(.89), at(.9)), (['vps'], ['asus']), 'the weak box takes it when the strong one is full')
        with tempfile.TemporaryDirectory() as temp:
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(Path(temp) / 'machines.json'))
            proc = subprocess.run([sys.executable, str(SOURCE), 'park', '--state', 'queued', '--label', 'declared',
                                   '--boundary', 'work', '--agent', 'claude', '--job', 'small', '--brief', brief],
                                  env=env, text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            with mock.patch.dict(os.environ, env):
                self.assertEqual(alloc.read_parked()[0]['size'], 'small')

    def test_a_parked_row_takes_the_words_of_the_ask_it_does(self):
        import obligations
        import worker_launch
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(Path(temp) / 'machines.json')), \
                mock.patch.object(obligations, 'typed_words', side_effect=lambda ident, judged=False: 'blue menu' if ident == 'w-1' or judged and ident == 'w-3' else None), \
                mock.patch.object(worker_launch, 'choose', return_value=(['anthropic'], '', '')), contextlib.redirect_stdout(io.StringIO()):
            park = lambda ident, *more: alloc.main(['park', '--state', 'queued', '--label', 'menu', '--boundary', 'work', '--cwd', temp, '--typed', ident, *more])
            park('w-1')
            self.assertEqual([(r['typed'], r['brief']) for r in alloc.read_parked()], [('w-1', 'Do this, asked by Simon: "blue menu" (w-1)')])
            park('w-1', '--brief', 'mine')
            self.assertEqual([r['brief'] for r in alloc.read_parked()], ['mine'])
            for ident, more, why in (('w-2', (), 'read as plain work'), ('w-3', (), 'read as plain work'), ('w-2', ('--brief', 'mine'), 'needs his word'), ('w-1', ('--label', 'other'), 'queued already, as "menu"')):
                with self.assertRaisesRegex(SystemExit, why):
                    park(ident, *more)
            self.assertEqual(len(alloc.read_parked()), 1)
            park('w-3', '--label', 'judged', '--brief', 'mine')
            self.assertEqual([r['typed'] for r in alloc.read_parked()], ['w-1', 'w-3'], 'somebody read it and wrote the brief')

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
        loads = {n: dict(r, mem_available_gib=.5) for n, r in self.loads().items()}
        result = alloc.place(self.fleet, loads, task(size='big'))
        before = copy.deepcopy(result)
        self.assertIn('901s elapsed', alloc.placement_wait(result, 901.9))
        self.assertIn('available memory', alloc.placement_wait(result, 901.9))
        self.assertEqual(result, before)

    def test_the_log_row_shows_the_agents_and_whether_a_start_is_free(self):
        row = lambda **k: alloc.capacity_rows([self.weak], {'asus': dict(self.calm, **k)}, [])[0]  # noqa: E731
        busy = row(active_workers=30, idle_workers=1, mem_available_gib=3)
        self.assertEqual((busy['agents'], busy['idle_agents'], busy['mem_available_gib'], busy['free']), (30, 1, 3, True))
        self.assertFalse(row(mem_available_gib=0.4)['free'])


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

    def test_dedicated_slots_are_capped_by_ram_per_heavy_job(self):
        # 2026-12-11: three heavy suites on asus (4 cores, 7.3 GB) OOM-killed npm ci; 2.5 GiB per heavy job
        self.assertEqual(alloc.slots(self.BOX['audit']['hardware'], self.BOX), 2)
        self.assertEqual(alloc.dedicated_slots(4, 7.3), 2)
        self.assertEqual(alloc.dedicated_slots(8, 32), 8)
        self.assertEqual(alloc.dedicated_slots(4, 2), 1)

    def test_job_memory_limits_leave_the_reserve(self):
        self.assertEqual(alloc.job_memory_limits(7.1), {'MemoryMax': 6.1, 'MemoryHigh': 5.2, 'MemorySwapMax': 1.0})
        self.assertEqual(alloc.job_memory_limits(3)['MemoryMax'], 2.5)  # never under one heavy job


    def test_dedicated_is_not_busy_at_full_cpu(self):
        self.assertIsNone(alloc.busy_reason(self.BOX, dict(self.SATURATED)))
        self.assertIn('the processor is full', alloc.full_reason(self.BOX, dict(self.SATURATED)), 'the next machine gets the next work')

    def test_dedicated_floor_is_memory(self):
        stalled = dict(self.SATURATED, psi_memory_some10=25.0)
        self.assertIn('memory stall', alloc.busy_reason(self.BOX, stalled))
        paging = dict(self.SATURATED, swap_io_mib_s=50.0)
        self.assertIn('swap paging', alloc.busy_reason(self.BOX, paging))
        low = dict(self.SATURATED, mem_available_gib=0.6)
        self.assertIn('available RAM 0.6 GiB under 1', alloc.busy_reason(self.BOX, low))
        self.assertIsNone(alloc.busy_reason(self.BOX, dict(self.SATURATED, mem_available_gib=1.2)))
        self.assertIn('under 4', alloc.thrash_reason(dict(self.SATURATED, mem_available_gib=1.2), self.PLAIN))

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
        import work_queue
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
            self.assertGreater(timeout, work_queue.GO_ON_S + work_queue.PASS_S + work_queue.START_S, 'the pass ends by its own clock, so no start is killed under way')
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

    def test_one_round_answers_every_small_event_and_the_last_one_always_gets_it(self):
        """31 Dec 2026: every small event got its own round, one after the other; 44 of 45 in an hour found nothing new."""
        import threading
        rounds = []
        def a_round(argv, root, timeout):
            rounds.append((time.monotonic(), argv[argv.index('--event-id') + 1]))
            return 0
        with mock.patch.object(alloc, 'start_event_drainer'), mock.patch.object(alloc, 'run_reconcile', side_effect=a_round), \
             mock.patch.object(alloc, 'ROUND_GAP_S', .6):
            self.enable()
            began = time.monotonic()  # the gap counts from the first round's mark, and on a slow machine that round itself starts later
            self.drain()
            for n in range(5):
                alloc.trigger_event(dict(self.payload, tool_use_id=str(n)))
            self.drain()
            self.assertEqual(len(rounds), 2, 'five small events, one round')
            self.assertEqual(rounds[1][1], alloc.event_key(dict(self.payload, tool_use_id='4')), 'the last one is not lost')
            self.assertGreaterEqual(rounds[1][0] - began, .55)
        with mock.patch.object(alloc, 'start_event_drainer'), mock.patch.object(alloc, 'run_reconcile', side_effect=a_round):
            alloc.trigger_event(dict(self.payload, tool_use_id='small'))  # the gap is three minutes here
            waiting = threading.Thread(target=self.drain)
            waiting.start()
            time.sleep(.2)
            self.assertEqual(len(rounds), 2, 'it waits for company')
            asked = time.monotonic()
            alloc.trigger_event(dict(hook_event_name='UserPromptSubmit', session_id=self.sid, cwd=str(self.root), prompt='what runs now?'))
            waiting.join(10)
            self.assertEqual(len(rounds), 3)
            self.assertLess(rounds[2][0] - asked, 3, 'his question ends the wait')

    def test_a_round_that_failed_is_tried_again_at_its_own_pace(self):
        with mock.patch.object(alloc, 'start_event_drainer'), mock.patch.object(alloc, 'run_reconcile', side_effect=[75, 0]) as run:
            self.enable()
            began = time.monotonic()
            self.drain()
            self.assertEqual(run.call_count, 2)
            self.assertLess(time.monotonic() - began, 10, 'a queue that was busy is no reason to wait three minutes')

    def test_what_cannot_wait_for_the_next_round(self):
        def urgent(event, **more):
            (self.directory / 'last-round').touch()
            alloc.trigger_event({**self.payload, 'hook_event_name': event, 'tool_use_id': os.urandom(4).hex(), **more})
            return not (self.directory / 'last-round').exists()
        with mock.patch.object(alloc, 'start_event_drainer'):
            self.enable()
            for prompt, now in (('start the next one', True), ('<hc from="t9">[from t9] merge #1234</hc>', True),
                                ('<hc from="t9">[from t9] done, preserved: the branch is pushed</hc>', True),
                                ('<task-notification>a helper ended</task-notification>', True),
                                ('<hc from="t9">[from t9] thanks, noted</hc>', False)):
                self.assertEqual(urgent('UserPromptSubmit', prompt=prompt), now, prompt)
            self.assertFalse(urgent('Stop'))
            self.assertFalse(urgent('PostToolUse'))
            for command in ('work_queue.py report --status done', 'machine_allocator.py park x'):
                self.assertTrue(urgent('PostToolUse', tool_input={'cmd': command}), command)

    def test_its_own_round_and_an_ended_chat_are_no_event(self):
        with mock.patch.object(alloc, 'start_event_drainer') as defer:
            self.enable()
            defer.reset_mock()
            alloc.trigger_event(dict(self.payload, tool_input={'cmd': 'work_queue.py reconcile --json'}))
            alloc.trigger_event(dict(self.payload, hook_event_name='SessionEnd'))
            alloc.trigger_event(dict(self.payload, hook_event_name='UserPromptSubmit'))
            defer.assert_not_called()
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
            with self.subTest('its own chat, back after a restart of the machine'):  # 31 Dec 2026: 13 minutes, and no watch until somebody saw it
                self.enable()
                step(self.sid, 'SessionEnd')
                with mock.patch.object(alloc.time, 'time', return_value=time.time() + alloc.SUCCESSOR_S + 1):
                    step(self.sid, 'SessionStart', source='resume')
                self.assertTrue(subscribed(self.sid))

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
        with mock.patch.object(alloc, 'run_reconcile', side_effect=run), mock.patch.object(alloc, 'ROUND_GAP_S', 0):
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



class ProfileQuotaAdmission(unittest.TestCase):
    """A separate local login never borrows the default login's headroom or stop."""

    def setUp(self):
        import boundaries
        import subscription_balance as sb
        self.sb = sb
        self.at = 1900000000
        self.key = dict(account='you@acme.example', organization='org-private')
        self.sub = dict(provider='anthropic', profile='side', **self.key)
        self.windows = {'seven_day': dict(pct=100, resets_at=self.at + 86400)}
        self.row = dict(read_at=self.at, source='fixture', windows=self.windows)
        self.native = []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(boundaries, 'profiles', return_value={
            'side': {'class': 'personal'},
            'other': {'class': 'personal'}}))
        stack.enter_context(mock.patch.object(boundaries, 'own_login_classes', return_value=['personal']))
        stack.enter_context(mock.patch.object(boundaries, 'own_login_here', side_effect=lambda name:name == 'side'))
        stack.enter_context(mock.patch.object(boundaries, 'login_home', side_effect=lambda name, agent:'/fixture/' + name))
        stack.enter_context(mock.patch.object(sb.quota_resume, 'login_key', side_effect=lambda folder:dict(self.key)))
        stack.enter_context(mock.patch.object(sb.quota_resume, 'now', return_value=self.at))
        stack.enter_context(mock.patch.object(sb.quota_resume, 'threshold', side_effect=lambda runtime, plan:95 if plan.get('organization') == 'org-private' else 50))
        stack.enter_context(mock.patch.object(sb.quota_resume, 'read_json', return_value={}))
        stack.enter_context(mock.patch.object(sb.quota_resume, 'matching_rows', side_effect=lambda data, key:self.native))
        stack.enter_context(mock.patch.object(sb, 'load_subs', return_value=[self.sub]))
        stack.enter_context(mock.patch.object(sb, 'sub_folder', side_effect=lambda sub:'/fixture/' + sub['profile']))
        stack.enter_context(mock.patch.object(sb, 'sub_key', side_effect=lambda sub:{k:sub[k] for k in ('account', 'organization')}))
        stack.enter_context(mock.patch.object(sb, 'plan_readings', side_effect=lambda:{sb.plan_id(self.sub):dict(reading=self.row)}))
        stack.enter_context(mock.patch.object(sb, 'cached_reading', return_value={}))
        self.box = dict(SPARE, subscriptions=[PERSONAL_CLAUDE, dict(agent='codex', boundary='personal')])
        self.task = dict(task('personal'), profile='side')
        self.load = dict(IDLE_MAC, accounts={'claude': {'seven_day':dict(pct=0, resets_at=self.at+86400)}})

    def reason(self):
        return alloc.account_reason(self.load, self.task, self.box)

    def test_stopped_private_plan_is_refused_before_launch_and_next_provider_can_place(self):
        self.assertIn('95%', self.reason())
        result = alloc.place([self.box], {self.box['name']:self.load}, self.task)
        self.assertFalse(result['placements'])
        self.assertIn('side', result['busy'][self.box['name']])
        result = alloc.place([self.box], {self.box['name']:self.load}, dict(self.task, agent='codex'))
        self.assertEqual(len(result['placements']), 1)

    def test_healthy_private_plan_uses_its_own_identity_and_stop_despite_default_stop(self):
        self.windows['seven_day']['pct'] = 70
        self.load['accounts']['claude']['seven_day']['pct'] = 100
        self.assertIsNone(self.reason())
        pick = alloc.place([self.box], {self.box['name']:self.load}, self.task)['placements'][0]
        self.assertEqual(pick['account_login'], self.key)
        self.assertEqual(pick['balance_plan'], {}, 'default plan numbers never describe this login')

    def test_new_short_event_keeps_a_known_week_and_can_itself_stop_an_unknown_week(self):
        self.row['read_at'] = self.at - 1
        self.native[:] = [dict(read_at=self.at, windows={'five_hour':dict(pct=1,resets_at=self.at+3600)})]
        self.assertIsNotNone(self.reason(), 'a short-only update cannot erase a full week')
        self.row = {}
        self.native[0]['windows']['five_hour']['pct'] = 100
        self.assertIsNotNone(self.reason(), 'a full short limit stops even without a weekly number')

    def test_stale_missing_reset_and_other_organization_never_borrow_default_usage(self):
        self.row['read_at'] = self.at - self.sb.READING_AGE_S - 1
        self.assertIsNone(self.reason())
        self.row['read_at'] = self.at
        self.windows['seven_day']['resets_at'] = self.at
        self.assertIsNone(self.reason())
        self.windows['seven_day']['resets_at'] = self.at + 86400
        self.sub['organization'] = 'org-other'
        self.assertIsNone(self.reason(), 'same address on another organization supplies no limits')
        self.task.pop('profile')
        self.assertIsNone(self.reason(), 'a boundary with two profiles cannot select a login by class')

    def test_a_default_profile_in_the_same_class_still_uses_the_default_windows(self):
        self.task['profile'] = 'other'
        self.load['accounts']['claude']['seven_day']['pct'] = 100
        self.assertIn('50%', self.reason())
        self.assertEqual(alloc.account_login(self.load, self.task, self.box), {})

    def test_an_unrelated_model_limit_does_not_stop_the_profile(self):
        self.windows['seven_day']['pct'] = 70
        self.windows['week:other-model'] = dict(pct=100, resets_at=self.at+86400)
        self.assertIsNone(self.reason())


class QuotaPlanPlacement(unittest.TestCase):
    def setUp(self):
        import subscription_balance as sb
        self.sb = sb
        self.at = 1900000000
        self.subs = [dict(provider='anthropic', account='you@acme.example', organization='org-a', plan='Max'),
                     dict(provider='anthropic', account='you@acme.example', organization='org-b', plan='Team')]
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(sb, 'load_subs', return_value=self.subs))
        stack.enter_context(mock.patch.object(sb, 'subs_of', return_value=self.subs))
        stack.enter_context(mock.patch.object(sb, 'sub_folder', return_value=''))
        stack.enter_context(mock.patch.object(sb, 'sub_key', side_effect=lambda s: dict(account=s['account'],organization=s['organization'])))
        stack.enter_context(mock.patch.object(sb.quota_resume, 'now', return_value=self.at))
        self.fast = machine('fast', 'linux', LINUX_CAPS, 16, 32, 'work', [WORK_CLAUDE])
        self.spare = machine('spare', 'linux', LINUX_CAPS, 4, 16, 'work', [WORK_CLAUDE])
        for box, together in ((self.fast, 80.0), (self.spare, 76.0)):   # equally strong: only then does the plan decide
            box['audit']['cpu_rate'] = dict(one=20.0, all=together)
        self.fleet = [self.fast, self.spare]
        self.loads = {}
        for box, sub, used, hours in ((self.fast,self.subs[0],88,96),(self.spare,self.subs[1],10,24)):
            reading=dict(provider='anthropic', account=sub['account'], organization=sub['organization'], read_at=self.at,
                         source='live native claude reading', windows={'seven_day': dict(pct=used,resets_at=self.at+hours*3600)})
            self.loads[box['name']] = dict(IDLE_LINUX, load_per_core=0.01 if box==self.fast else 0.15,
                accounts={'claude':reading['windows']}, account_logins={'claude':sb.sub_key(sub)},
                quota_plans={sb.plan_id(sub):reading})

    def test_the_plan_with_spare_quota_decides_among_equally_strong_machines(self):
        for _ in range(3):
            pick=alloc.place(self.fleet,self.loads,task())['placements'][0]
            self.assertEqual(pick['name'],'spare')
            self.assertEqual(pick.get('account_login'),self.sb.sub_key(self.subs[1]),'native login recheck retains the identity whose stop was read')
            self.assertEqual((pick['balance_plan']['account'],pick['balance_plan']['organization'],pick['balance_plan']['used']),
                             ('you@acme.example','org-b',10))
        # The winning plan is a strict preference while it has room, not a quota share or a capacity bypass.
        self.loads['spare']['mem_available_gib']=.5
        pick=alloc.place(self.fleet,self.loads,task())['placements'][0]
        self.assertEqual(pick['name'],'fast')
        self.assertEqual(pick['balance_plan']['organization'],'org-a')
        self.loads['spare']['mem_available_gib']=13
        self.fast['audit']['cpu_rate']['all']=120.0
        self.assertEqual(alloc.place(self.fleet,self.loads,task())['placements'][0]['name'],'fast','it does not break the order')

    def test_stops_short_limits_boundaries_and_explicit_placement_keep_their_guarantees(self):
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
        for windows in (self.loads['spare']['accounts']['claude'], self.loads['spare']['quota_plans'][self.sb.plan_id(self.subs[1])]['windows']):
            windows['seven_day']['pct'] = 95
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

    def test_a_plan_with_more_left_waits_for_no_full_machine(self):
        """31 Dec 2026, 09:51, the machine readings of that minute: the one with the emptier plan had 11.7 programs a core."""
        full=dict(self.loads['spare'], cpu_idle_percent=0, load_per_core=11.7, load5_per_core=12.0)
        self.assertEqual(alloc.place(self.fleet,dict(self.loads,spare=full),task())['placements'][0]['name'],'fast')
        # Both full: the plan decides again.
        both={name:dict(load,cpu_idle_percent=0,load_per_core=2.0,load5_per_core=2.0) for name,load in self.loads.items()}
        self.assertEqual(alloc.place(self.fleet,both,task())['placements'][0]['name'],'spare')

    def test_the_provider_is_judged_by_the_plan_of_the_machine_that_has_room(self):
        """The same minute: Claude led by its emptier plan on the full machine, so the start took the other Claude plan, close to its stop, and Codex
        with more left stood unused. The plan numbers here are made up."""
        import worker_launch
        both=[WORK_CLAUDE,dict(agent='codex',boundary='work')]
        for box in self.fleet:
            box['subscriptions']=both
        codex=dict(provider='openai',plan='Pro',account='',organization='')
        self.subs.append(codex)
        for load in self.loads.values():
            load['quota_plans'][self.sb.plan_id(codex)]=dict(provider='openai',account='',organization='',read_at=self.at,source='live',
                windows={'primary':dict(pct=70,resets_at=self.at+96*3600,window_minutes=10080)})
        self.loads['fast']['quota_plans'][self.sb.plan_id(self.subs[0])]['windows']['seven_day'].update(pct=92,resets_at=self.at+40*3600)
        def start(why='first in the balance: most left', on=None, reason=None, prefer=None):
            request=argparse.Namespace(name='pair',brief='Fix the parser.',needs='any',priority='normal',job='small',role='worker',label=None,on=on,
                                       reason=reason,provider_why=why)
            with tempfile.TemporaryDirectory() as temp, mock.patch.object(worker_launch,'machine_allocator',alloc), \
                    mock.patch.object(worker_launch,'provider_choice',return_value=['anthropic','openai']), \
                    mock.patch.object(worker_launch,'record',return_value=True), mock.patch.object(self.sb,'preferred',return_value=prefer or {}), \
                    mock.patch.object(alloc,'read_registry',return_value={'machines':self.fleet}), \
                    mock.patch.object(alloc,'reservations_path',return_value=Path(temp)/'reservations.json'), \
                    mock.patch.object(alloc,'live_loads',return_value=(self.loads,[])), mock.patch.object(alloc,'apply_reservations'), \
                    mock.patch.object(alloc,'read_parked',return_value=[]), mock.patch.object(alloc,'_held',return_value=[]), \
                    mock.patch.object(alloc,'reserve'):
                pick=worker_launch.place_worker_once(request,'work')[1]
            return pick['name'],request.placed_provider
        self.assertEqual(start(),('spare','anthropic'),'room there: the plan with most left, on its machine')
        self.loads['spare'].update(cpu_idle_percent=0,load_per_core=11.7,load5_per_core=12.0)
        self.assertEqual(start(),('fast','openai'))
        self.assertEqual(start(prefer=dict(provider='anthropic')),('fast','anthropic'),'his word for a provider stays first')
        self.assertEqual(start(why='his words'),('fast','anthropic'),'an order that is no answer of the balance stays')
        self.assertEqual(start(on='spare',reason='capacity: its plan has more left'),('spare','anthropic'),'a named machine is judged by its own plan')

    def test_an_unknown_or_wrong_organization_never_claims_the_winning_plan(self):
        offered=next(iter(self.loads['spare']['quota_plans'].values()))
        offered['organization']='org-a'
        self.assertEqual(alloc.place(self.fleet,self.loads,task())['placements'][0]['name'],'fast')
        offered['organization']='org-b'
        offered['read_at']=self.at-self.sb.READING_AGE_S-1
        self.assertEqual(alloc.place(self.fleet,self.loads,task())['placements'][0]['name'],'fast')


if __name__ == '__main__':
    unittest.main()
