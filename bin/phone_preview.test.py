#!/usr/bin/env python3
"""Phone preview: one orchestrator call, scoped routes, Next-only restart and recovery. Offline."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('phone_preview', Path(__file__).with_name('phone_preview.py'))
pp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pp)


class Process:
    pid = 99
    def poll(self): return None
    def terminate(self): pass
    def wait(self, timeout=None): return 0


class Fake(pp.Preview):
    def __init__(self, root):
        super().__init__(argparse.Namespace(web_cwd=root, web_port=3000, api_port=4000, next_pid=11,
                         api_env='NEXT_PUBLIC_API_URL', api_health='/health', api_prefix='',
                         restore_api_url='http://127.0.0.1:4000', state=root/'state.json', log=root/'next.log'))
        self.commands, self.starts, self.restarts = [], [], []
        self.table = {pid: dict(row) for pid,row in TABLE.items()}
        self.cfg = {'TCP': {'10000': {'HTTPS': True}}, 'Web': {}}
        self.fail_after_restart = False

    def config(self): return self.cfg
    def listeners(self, port): return {12} if port == 3000 else {22}
    def cwd(self, pid): return self.args.web_cwd.resolve()
    def birth(self, pid): return 'birth'
    def next_binary(self): return self.args.web_cwd/'node_modules/.bin/next'
    def run(self, cmd, *, check=True):
        self.commands.append(cmd)
        out, code = '', 0
        if cmd[1:] == ['whoami']: out = 'session: fixture\n'
        elif cmd[1:] == ['list', '--tsv']:
            out = ''.join(f'{p}\tfixture\t{self.args.web_cwd}\tstack\tnow\t{pid}\n' for p, pid in ((3000,12),(4000,22)))
        elif cmd[0] == 'ps': out = str(os.getuid())
        elif cmd[:3] == ['tailscale', 'status', '--json']:
            out = json.dumps({'BackendState': 'Running', 'Self': {'DNSName': 'unit.example.ts.net.'}})
        elif cmd[:2] == ['tailscale', 'serve']:
            port = int(next(x.split('=')[1] for x in cmd if x.startswith('--https=')))
            key = f'unit.example.ts.net:{port}'
            if cmd[-1] == 'off':
                self.cfg['TCP'].pop(str(port), None); self.cfg['Web'].pop(key, None)
            else:
                self.cfg['TCP'][str(port)] = {'HTTPS': True}
                self.cfg['Web'][key] = {'Handlers': {'/': {'Proxy': cmd[-1]}}}
                out = f'Available within your tailnet:\nhttps://{key}/\n'
        elif cmd[0] == 'curl' and cmd[-1].startswith('https:'):
            port = int(cmd[-1].split(':')[2].split('/')[0])
            if str(port) not in self.cfg['TCP']: code = 7
            elif self.fail_after_restart and self.process:
                self.deadline = time.monotonic() + .1
                code = 22
        if code and check: raise RuntimeError('fake network failure')
        return subprocess.CompletedProcess(cmd, code, out, '')
    def start_next(self, api_url):
        self.starts.append(api_url); self.process = Process()
        self.table.pop(11, None)
        self.table[99] = {'pid':99,'ppid':1,'name':'next-dev'}
        self.table[12]['ppid'] = 99
    def restart(self, pid, stamp, api_url):
        self.restarts.append((pid, stamp, api_url)); self.old_stopped = True; self.start_next(api_url)


TABLE = {11: {'pid':11,'ppid':1,'name':'next-dev'}, 12: {'pid':12,'ppid':11,'name':'next-server'},
         22: {'pid':22,'ppid':1,'name':'api'}}


class PhonePreview(unittest.TestCase):
    def test_stop_restores_local_api_and_changed_route_refuses_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Fake(Path(tmp))
            with patch.object(pp.supervisor, 'ps_table', return_value=p.table):
                state = p.prepare()
                p.stop(state)
            self.assertEqual(p.restarts[-1], (99, 'birth', 'http://127.0.0.1:4000'))
            self.assertFalse(p.args.state.exists())
            self.assertEqual(p.table[22]['name'], 'api')
        with tempfile.TemporaryDirectory() as tmp:
            p = Fake(Path(tmp))
            with patch.object(pp.supervisor, 'ps_table', return_value=p.table):
                state = p.prepare()
                port = state['ports'][0]
                p.cfg['Web'][f'unit.example.ts.net:{port}']['Handlers']['/']['Proxy'] = 'http://127.0.0.1:9999'
                with self.assertRaisesRegex(RuntimeError, 'route changed'):
                    p.prepare()
            self.assertEqual(len(p.restarts), 1)

    def test_one_call_serves_both_routes_restarts_only_next_and_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Fake(Path(tmp))
            with patch.object(pp.supervisor, 'ps_table', return_value=p.table):
                result = p.prepare()
            self.assertEqual(p.claimed, [10001,10002])
            self.assertEqual(p.restarts, [(11,'birth','https://unit.example.ts.net:10002')])
            self.assertTrue(result['url'].startswith('https://unit.example.ts.net:10001/?v='))
            self.assertEqual(result['phone_login'], 'not yet verified')
            self.assertLess(result['elapsed_s'], 120)
            self.assertIn('--stop', result['teardown'])
            self.assertEqual(p.args.state.stat().st_mode & 0o777, 0o600)
            self.assertFalse(any('funnel' in cmd or 'reset' in cmd or cmd[0] == 'hc' for cmd in p.commands))
            prior = len(p.restarts)
            with patch.object(pp.supervisor, 'ps_table', return_value=p.table):
                self.assertTrue(p.prepare()['reused'])
            self.assertEqual(len(p.restarts), prior)

    def test_api_is_never_in_the_signalled_next_family(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Fake(Path(tmp))
            with patch.object(pp.supervisor, 'ps_table', return_value={**TABLE,22:{'pid':22,'ppid':11,'name':'api'}}):
                with self.assertRaisesRegex(RuntimeError, 'excluding the API'):
                    p.owned_next({12},{22})
            p.birth = lambda pid: 'changed'
            with patch.object(pp.os, 'kill') as kill:
                with self.assertRaisesRegex(RuntimeError, 'PID changed'):
                    pp.Preview.restart(p,11,'birth','https://unit.example.ts.net:10002')
                kill.assert_not_called()
            stamps = iter(['birth', 'gone'])
            p.birth = lambda pid: next(stamps)
            with patch.object(pp.os, 'kill') as kill:
                pp.Preview.restart(p,11,'birth','https://unit.example.ts.net:10002')
                kill.assert_called_once_with(11, pp.signal.SIGTERM)

    def test_normal_node_parent_uses_the_next_development_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Fake(Path(tmp))
            table = {**TABLE,11:{'pid':11,'ppid':1,'name':'node'}}
            with patch.object(pp.supervisor, 'ps_table', return_value=table):
                with self.assertRaisesRegex(RuntimeError, 'Next dev parent'):
                    p.owned_next({12},{22})
                lock = Path(tmp)/'.next/dev/lock'; lock.parent.mkdir(parents=True)
                lock.write_text('{"pid":12}')
                self.assertEqual(p.owned_next({12},{22}), (11,'birth'))

    def test_verification_failure_removes_own_routes_and_restores_local_next(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(pp.supervisor, 'ps_table', return_value=TABLE):
            p = Fake(Path(tmp)); p.fail_after_restart = True
            with self.assertRaisesRegex(RuntimeError, 'fake network'):
                p.prepare()
            self.assertEqual(p.cfg['TCP'], {'10000': {'HTTPS': True}})
            self.assertEqual(p.starts[-1], 'http://127.0.0.1:4000')
            self.assertEqual(json.loads(p.args.state.read_text())['phase'], 'failed')
            self.assertEqual(len([c for c in p.commands if c[1:2] == ['release']]), 2)

    def test_changed_route_is_preserved_and_setup_has_a_bounded_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Fake(Path(tmp)); p.host = 'unit.example.ts.net'; p.served = p.claimed = [10001]
            p.targets = {10001:'http://127.0.0.1:3000'}
            p.cfg['TCP']['10001'] = {'HTTPS':True}
            p.cfg['Web']['unit.example.ts.net:10001'] = {'Handlers':{'/':{'Proxy':'http://127.0.0.1:9999'}}}
            with self.assertRaisesRegex(RuntimeError, 'changed before setup'):
                p.serve(10001, 3000, p.host)
            with self.assertRaisesRegex(RuntimeError, 'changed ownership'): p.cleanup_shares()
            self.assertFalse(any(c[-1] == 'off' or c[1:2] == ['release'] for c in p.commands))
            with patch.object(pp.time, 'monotonic', return_value=p.deadline+1), patch.object(pp.subprocess, 'run') as run:
                with self.assertRaisesRegex(RuntimeError, '110-second'): pp.Preview.run(p,['curl','x'])
                run.assert_not_called()


if __name__ == '__main__': unittest.main()
