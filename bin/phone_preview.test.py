#!/usr/bin/env python3
"""Phone preview: one orchestrator call, scoped routes, Next-only restart and recovery. Offline."""
import argparse
import contextlib
import importlib.util
import io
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



FAKE = """#!/usr/bin/env python3
# Stands in for one phone tool: writes down its call, answers from answers.json, touches no phone.
import json, os, pathlib, sys
home = pathlib.Path(os.environ['FAKE_PHONE'])
name, call = os.path.basename(sys.argv[0]), sys.argv[1:]
with (home / 'calls').open('a') as log:
    log.write(json.dumps([name] + call) + '\\n')
if '--destination' in call:
    pathlib.Path(call[-1]).write_bytes(b'picture')
answers = json.loads((home / 'answers.json').read_text())
line = ' '.join([name] + call)
for part, (code, out) in answers.items():
    if part in line:
        sys.stdout.write(out)
        sys.exit(code)
"""
SERVER = 'https://unit.example.ts.net:10001'
FRONT = 'mKeyguardShowing=false\n topResumedActivity=ActivityRecord{1 u0 %s/.Main t1}\n'
HOME_APP = 'priority=0\ncom.example.launcher/.Home\n'


class OpenOnThePhone(unittest.TestCase):
    """The agent opens the scenario on the phone and Simon only looks. No real phone: the tools are fakes."""
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / 'bin').mkdir()
        for tool in ('xcrun', 'adb', 'osascript'):
            (self.root / 'bin' / tool).write_text(FAKE)
            (self.root / 'bin' / tool).chmod(0o755)
        self.answers = {'lockState': (0, json.dumps({'result': {'passcodeRequired': False}})),
                        'osascript': (0, 'Your plan\nPrice after  the TRIAL\n'), 'resolve-activity': (0, HOME_APP),
                        'dumpsys': (0, FRONT % 'com.android.chrome')}
        self.row = {'briefing': dict(new='a free offer', today='no offer', then='an offer on the page', look='https://example.com/both.png', judge='whether the price is clear'),
                    'phone': {'server': SERVER}, 'steps': {'s1': {'route': '/plan?arm=new'}}}
        old = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)
        environment = patch.dict(os.environ, FAKE_PHONE=str(self.root), AGENT_ORCHESTRATOR_LOG=str(self.root / 'log.jsonl'),
                                 PATH=f"{self.root / 'bin'}:{os.environ['PATH']}")
        environment.start()
        self.addCleanup(environment.stop)
        for target, name, value in ((pp, 'SHOW_SECONDS', 0), (tempfile, 'tempdir', str(self.root))):
            patched = patch.object(target, name, value)
            patched.start()
            self.addCleanup(patched.stop)

    def walk(self):
        (self.root / 'table.json').write_text(json.dumps({'new-plan': self.row}))
        pp.scenario_preconditions.begin_walk(self.root, 'session-1', self.root / 'table.json', 'new-plan')

    def open(self, *more, platform='ios', begin=True, session='session-1'):
        if begin:
            self.walk()
        (self.root / 'answers.json').write_text(json.dumps(self.answers))
        (self.root / 'calls').unlink(missing_ok=True)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pp.open_main(['--session-id', session, '--platform', platform, '--device', 'PHONE-ID', '--step', 's1',
                                 '--expect', 'price after the trial', '--look', 'the price under the button', *more])
        log = self.root / 'calls'
        self.calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        self.assertNotIn('PHONE-ID', out.getvalue() + err.getvalue())
        return code, out.getvalue() + err.getvalue()

    def refused_untouched(self, *more, **how):
        code, text = self.open(*more, **how)
        self.assertEqual((code, self.calls), (pp.REFUSED, []), text)
        return text

    def test_iphone_opens_the_page_checks_the_part_and_says_one_line(self):
        code, text = self.open()
        self.assertEqual(code, 0, text)
        self.assertIn(['xcrun', 'devicectl', 'device', 'process', 'launch', '--device', 'PHONE-ID', '--payload-url',
                       SERVER + '/plan?arm=new', 'com.apple.mobilesafari'], self.calls)
        said = [line for line in text.splitlines() if line.startswith('Say:')]
        self.assertEqual(said, ['Say: On your phone now: the price under the button '
                                '(I opened it and took a picture of the screen.)'])
        picture = Path(text.split('SHOWN: ')[1].splitlines()[0])
        self.assertEqual((picture.stat().st_mode & 0o777, picture.parent.stat().st_mode & 0o777), (0o600, 0o700))

    def test_android_opens_in_the_app_under_test_only_and_quotes_the_address(self):
        code, text = self.open('--url', SERVER + '/plan?arm=new&v=2', platform='android')
        self.assertEqual(code, 0, text)
        self.assertIn(['adb', '-s', 'PHONE-ID', 'shell', "am start -W -a android.intent.action.VIEW -d "
                       f"'{SERVER}/plan?arm=new&v=2' com.android.chrome"], self.calls)

    def test_a_native_app_opens_at_its_link_or_its_start(self):
        self.row = {**self.row, 'phone': {'server': SERVER, 'app': 'com.example.app'}, 'steps': {'s1': {'route': 'exampleapp://plan'}}}
        self.assertEqual(self.open()[0], 0)
        self.assertEqual(self.calls[1][-3:], ['--payload-url', 'exampleapp://plan', 'com.example.app'])
        self.row['steps']['s1']['route'] = 'Plan'
        self.assertEqual(self.open()[0], 0)
        self.assertEqual(self.calls[1][-3:], ['--device', 'PHONE-ID', 'com.example.app'])

    def test_another_app_than_the_one_under_test_is_refused(self):
        self.assertIn('another app', self.refused_untouched('--app', 'com.example.other'))
        for own in ('com.apple.Preferences', 'com.apple.MobileSMS', 'com.android.settings', 'com.android.vending'):
            self.row['phone']['app'] = own
            self.assertIn("phone's own apps", self.refused_untouched())
        self.row['phone']['app'] = 'com.example.app; reboot'
        self.refused_untouched(platform='android')

    def test_a_production_address_is_refused_wherever_it_stands(self):
        for server in ('https://example.com', 'https://unit.example.ts.net@example.com', 'https://93.184.216.34', 'ftp://unit.example.ts.net'):
            self.row['phone']['server'] = server
            self.assertIn('may be production', self.refused_untouched())
        self.row['phone']['server'] = SERVER
        self.assertIn('may be production', self.refused_untouched('--url', SERVER + '/go?next=https%3A%2F%2Fexample.com%2Fpay'))
        self.assertIn('not on the server under test', self.refused_untouched('--url', 'https://other.example.ts.net/plan'))
        self.row = {**self.row, 'phone': {'server': SERVER, 'app': 'com.example.app'}, 'steps': {'s1': {'route': 'https://example.com/plan'}}}
        self.assertIn('may be production', self.refused_untouched())
        for host in ('100.101.102.103', '192.168.1.4', 'my-machine', 'my-machine.local'):
            self.assertTrue(pp.test_address(host), host)

    def test_no_running_test_opens_nothing(self):
        self.assertIn('no test is running', self.refused_untouched(begin=False))
        self.walk()
        self.assertIn('no test is running', self.refused_untouched(begin=False, session='session-2'))
        record = pp.scenario_preconditions.walk_context_path(self.root, 'session-1')
        old = time.time() - (pp.WALK_LIVE_MIN + 1) * 60
        os.utime(record, (old, old))
        self.assertIn('no step of this test', self.refused_untouched(begin=False))
        pp.scenario_preconditions.end_walk(self.root, 'session-1')
        self.assertIn('no test is running', self.refused_untouched(begin=False))

    def test_a_copied_record_of_another_session_is_no_running_test(self):
        self.walk()
        path = pp.scenario_preconditions.walk_context_path
        path(self.root, 'session-1').rename(path(self.root, 'session-2'))
        self.assertIn('no test is running', self.refused_untouched(begin=False, session='session-2'))

    def test_a_tool_failure_never_prints_the_device_id(self):
        self.answers['launch'] = (1, 'ERROR: PHONE-ID has no such app')
        code, text = self.open()
        self.assertEqual(code, pp.UNPROVEN)
        self.assertIn('<phone> has no such app', text)

    def test_each_try_is_counted_without_its_content_and_a_failed_count_stops_nothing(self):
        self.assertEqual(self.open()[0], 0)
        row = json.loads((self.root / 'log.jsonl').read_text().splitlines()[-1])
        self.assertEqual({k: v for k, v in row.items() if k != 'at'}, {'t': 'phone-open', 'platform': 'ios', 'shown': True, 'code': 0})
        import orchestrator_log
        with patch.object(orchestrator_log, '_append', side_effect=OSError('disk full')):
            self.assertEqual(self.open()[0], 0)

    def only_asks(self, words, **how):
        code, text = self.open(**how)
        self.assertEqual(code, pp.ASK, text)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertTrue(text.startswith('Ask: ') and words in text, text)
        self.assertFalse([c for c in self.calls if 'screenshot' in c or 'screencap' in c])

    def test_a_locked_phone_is_asked_for_in_one_line(self):
        self.answers['lockState'] = (0, json.dumps({'result': {'passcodeRequired': True}}))
        self.only_asks('locked')
        self.assertFalse([c for c in self.calls if 'launch' in c])
        self.answers['lockState'] = (0, 'another format')  # then the launch itself tells
        self.answers['launch'] = (1, 'The request was denied by service delegate for reason: Locked')
        self.only_asks('locked')
        self.answers['dumpsys'] = (0, 'KeyguardShowing=true\n' + FRONT % 'com.android.chrome')
        self.only_asks('locked', platform='android')
        self.assertFalse([c for c in self.calls if 'am start' in c[-1]])

    def test_a_phone_in_use_or_unreadable_is_asked_for_in_one_line(self):
        self.answers['dumpsys'] = (0, FRONT % 'com.example.chat')
        self.only_asks('another app', platform='android')
        self.answers['dumpsys'] = (0, 'nothing known')
        self.only_asks('unlocked and free', platform='android')
        self.answers = {'adb': (1, 'error: device offline')}
        self.only_asks('cannot reach', platform='android')
        self.answers = {'resolve-activity': (0, HOME_APP), 'dumpsys': (0, FRONT % 'com.example.launcher')}
        self.assertNotEqual(self.open(platform='android')[0], pp.ASK)  # the home screen is free

    def test_what_is_not_on_screen_is_never_handed_over(self):
        self.answers['osascript'] = (0, 'Something went wrong')
        code, text = self.open()
        self.assertEqual(code, pp.UNPROVEN)
        self.assertNotIn('Say:', text)
        self.answers['osascript'] = (1, '')  # a machine that cannot read a picture
        code, text = self.open()
        self.assertEqual(code, pp.UNPROVEN)
        self.assertNotIn('Say:', text)
        self.assertIn('view it', text)
        self.answers['osascript'] = (0, 'price after the trial')
        self.answers['am start'] = (0, 'Error: Activity not started')
        self.assertEqual(self.open(platform='android')[0], pp.UNPROVEN)

    def test_another_app_that_came_in_front_is_not_handed_over_and_its_picture_goes(self):
        fronts = iter(['com.android.chrome', 'com.example.chat'])
        with patch.object(pp.Phone, 'android_front', lambda phone: next(fronts)):
            code, text = self.open(platform='android')
        self.assertEqual(code, pp.UNPROVEN, text)
        self.assertEqual(list(self.root.glob('phone-walk-*/screen.png')), [])

    def test_it_never_taps_types_unlocks_buys_or_changes_a_setting(self):
        for platform in ('ios', 'android'):
            self.assertEqual(self.open(platform=platform)[0], 0)
            for call in self.calls:
                if call[0] == 'osascript':
                    continue
                self.assertRegex(' '.join(call), r'info lockState|process launch|capture screenshot|dumpsys activity activities'
                                                 r'|resolve-activity --brief|am start -W|screencap -p')
                self.assertNotRegex(' '.join(call), r'\\binput\\b|settings|keyevent|reboot|install|svc ')


if __name__ == '__main__': unittest.main()
