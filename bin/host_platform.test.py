#!/usr/bin/env python3
"""host_platform.py on Darwin and Linux fixtures: capabilities, `has` exit codes and reasons."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import atexit
import shutil
_own = tempfile.mkdtemp(prefix='test-state-')  # never this machine's own records
os.environ.update(AGENT_CPU_SAMPLES=_own + '/cpu.json')
atexit.register(shutil.rmtree, _own, True)

SOURCE = Path(__file__).with_name('host_platform.py')
DARWIN = {'os': 'macos', 'machine': 'arm64', 'capabilities': {
    'macos': True, 'ios-simulator': True, 'android-emulator': True, 'launchd': True, 'lockf': True,
    'homebrew': True, 'apt': False, 'zsh-login': True, 'taskpolicy': True}}
LINUX = {'os': 'linux', 'machine': 'x86_64', 'capabilities': {'apt': True}}


class CpuHardwareTests(unittest.TestCase):
    def test_linux_reads_physical_cores_and_clock_without_running_workload(self):
        import host_platform as hp
        from unittest.mock import Mock
        rows=[('Model name:','Intel(R) Core(TM) i7-7500U CPU @ 2.70GHz'),('CPU(s):','4'),
              ('Core(s) per socket:','2'),('Socket(s):','1'),('CPU max MHz:','3500')]
        run=Mock(return_value=subprocess.CompletedProcess([],0,json.dumps({'lscpu':[dict(field=k,data=v) for k,v in rows]}),''))
        with patch.object(hp.platform,'system',return_value='Linux'):
            row=hp.cpu_hardware(runner=run)
        self.assertEqual(row['physical_cores'],2);self.assertEqual(row['logical_cores'],4)
        self.assertEqual(row['max_mhz'],3500);run.assert_called_once()
        self.assertEqual(run.call_args.args[0],['lscpu','-J'])

    def test_vm_uses_allocated_topology_not_32_core_model_name(self):
        import host_platform as hp
        rows=[('Model name:','AMD EPYC 9355P 32-Core Processor'),('CPU(s):','4'),('Core(s) per socket:','4'),('Socket(s):','1')]
        with patch.object(hp.platform,'system',return_value='Linux'):
            row=hp.cpu_hardware(runner=lambda *a,**k:subprocess.CompletedProcess([],0,json.dumps({'lscpu':[dict(field=k,data=v) for k,v in rows]}),''))
        self.assertEqual(row['physical_cores'],4);self.assertIsNone(row['max_mhz'])

    def test_mac_reads_model_physical_and_logical_counts(self):
        import host_platform as hp
        values={'machdep.cpu.brand_string':'Apple M2','hw.physicalcpu':'8','hw.logicalcpu':'8','hw.cpufrequency_max':''}
        with patch.object(hp.platform,'system',return_value='Darwin'):
            row=hp.cpu_hardware(runner=lambda cmd,**kw:subprocess.CompletedProcess(cmd,0,values[cmd[-1]],''))
        self.assertEqual(row['cpu_model'],'Apple M2');self.assertEqual(row['physical_cores'],8)
        self.assertIsNone(row['max_mhz'])


    def test_the_turn_of_a_new_program_shrinks_with_what_fills_the_machine(self):
        import host_platform as hp
        clock = [0.0, 0.0]  # wall, processor

        def tick(share):
            clock[0] += .001
            clock[1] += .001 * share
        for share in (1.0, .25, .01):
            with patch.object(hp.time, 'monotonic', side_effect=lambda: tick(share) or clock[0]), \
                    patch.object(hp.time, 'thread_time', side_effect=lambda: clock[1]):
                began = clock[0]
                self.assertAlmostEqual(hp.cpu_turn(), share, delta=.05)
                self.assertLess(clock[0] - began, 1.1, 'a full machine holds the reading up for a second at most')

    def test_a_machine_measures_itself_and_a_second_reading_is_near(self):
        import host_platform as hp
        first, second = (hp.cpu_rate(turn=.05, together=.2) for _ in range(2))
        for rate in (first, second):
            self.assertGreater(rate['one'], 0)
            self.assertGreater(rate['all'], rate['one'] * .5)
        self.assertLess(max(first['one'], second['one']) / min(first['one'], second['one']), 3)


class HostPlatformTests(unittest.TestCase):
    def test_upkeep_waits_for_simons_share_in_its_own_program_and_no_longer_than_asked(self):
        import host_platform as hp, machine_allocator
        clock = [0.0]
        for short_for, seconds, waited, free in ((0, 60, 0, True), (50, 60, 60, True), (999, 60, 60, False), (999, 0, 0, False)):
            clock[0] = 0.0
            with patch.object(hp.platform, 'system', return_value='Darwin'), patch.dict(os.environ, AGENT_STEP_ASIDE=''), \
                    patch.object(machine_allocator, 'his_mac', return_value=True), patch.object(hp, 'upkeep_idle_percent', return_value=100), \
                    patch.object(machine_allocator, 'share_short', side_effect=lambda: 'short' if clock[0] < short_for else None), \
                    patch('time.monotonic', side_effect=lambda: clock[0]), patch('time.sleep', side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                    patch.object(hp.os, 'setpriority') as background, patch.object(hp.subprocess, 'run') as child, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual((hp.step_aside('clean-up', seconds), clock[0]), (free, waited))
            background.assert_called_once()
            child.assert_not_called()  # a child would go on waiting after its caller was ended

    def test_optional_upkeep_waits_for_real_cpu_even_when_memory_is_fine(self):
        import host_platform as hp, machine_allocator
        clock = [0.0]
        for busy_for, seconds, waited, free in ((50, 60, 60, True), (999, 60, 60, False), (999, 0, 0, False)):
            clock[0] = 0.0
            with patch.object(hp.platform, 'system', return_value='Darwin'), patch.dict(os.environ, AGENT_STEP_ASIDE=''), \
                    patch.object(machine_allocator, 'his_mac', return_value=True), patch.object(machine_allocator, 'share_short', return_value=None), \
                    patch.object(hp.os, 'cpu_count', return_value=8), \
                    patch.object(hp, 'upkeep_idle_percent', side_effect=lambda **kw: 40 if clock[0] < busy_for else 80) as cpu, \
                    patch.object(hp.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(hp.time, 'sleep', side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                    patch.object(hp, 'background') as background, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual((hp.step_aside('clean-up', seconds), clock[0]), (free, waited))
            self.assertEqual(cpu.call_count, 3 if seconds else 1, 'one sample per existing recheck, no new waiter')
            self.assertEqual([call.kwargs['sample'] for call in cpu.call_args_list], [True, True, False] if seconds else [False],
                             'the final recheck cannot launch a sample beyond the wait budget')
            background.assert_called_once_with(0)

    def test_optional_upkeep_cpu_probe_is_only_on_the_coordinating_mac(self):
        import host_platform as hp, machine_allocator
        for system, his, override in (('Linux', True, ''), ('Darwin', False, ''), ('Darwin', True, 'off')):
            with patch.object(hp.platform, 'system', return_value=system), patch.dict(os.environ, AGENT_STEP_ASIDE=override), \
                    patch.object(machine_allocator, 'his_mac', return_value=his), patch.object(machine_allocator, 'share_short', return_value=None), \
                    patch.object(hp, 'upkeep_idle_percent') as cpu, patch.object(hp, 'background'):
                self.assertTrue(hp.step_aside('learning', 0))
            cpu.assert_not_called()

    def test_unavailable_optional_upkeep_cpu_reading_adds_no_wait(self):
        import host_platform as hp, machine_allocator
        for failure in (OSError('unavailable'), ValueError('bad sample'), subprocess.TimeoutExpired('iostat', 5)):
            with patch.object(hp.platform, 'system', return_value='Darwin'), patch.dict(os.environ, AGENT_STEP_ASIDE=''), \
                    patch.object(machine_allocator, 'his_mac', return_value=True), patch.object(machine_allocator, 'share_short', return_value=None), \
                    patch.object(hp, 'upkeep_idle_percent', side_effect=failure), patch.object(hp.time, 'sleep') as sleep, patch.object(hp, 'background'):
                self.assertTrue(hp.step_aside('learning', 60))
            sleep.assert_not_called()

    def test_upkeep_reuses_recent_raw_cpu_and_zero_wait_never_samples(self):
        import host_platform as hp
        with tempfile.TemporaryDirectory() as folder, patch.object(hp.time, 'time', return_value=1000), \
                patch.object(hp, 'mac_idle_percent', return_value=70) as cpu:
            path = Path(folder) / 'cpu.json'
            with patch.object(hp, 'samples_path', return_value=path):
                path.write_text(json.dumps([[990, 5]]))
                self.assertEqual(hp.upkeep_idle_percent(), 5)
                cpu.assert_not_called()
                for rows in ([], [[969, 5]], [[1001, 5]], [[999, float('nan')]], [[999, 101]], [[True, 10]], ['bad']):
                    path.write_text(json.dumps(rows))
                    self.assertIsNone(hp.upkeep_idle_percent(sample=False))
                cpu.assert_not_called()
                path.write_text('invalid')
                self.assertEqual(hp.upkeep_idle_percent(), 70)
                self.assertEqual(hp.upkeep_idle_percent(), 70)
                cpu.assert_called_once_with()

    def test_quota_windows_and_identity_remain_paired_during_a_switch(self):
        import host_platform as hp
        import quota_resume as q
        import subscription_balance as sb
        a=dict(account='you@acme.example',organization='org-a')
        b=dict(account='you@acme.example',organization='org-b')
        current=[a]
        windows={'org-a':{'seven_day':dict(pct=10,resets_at=1900003600)},
                 'org-b':{'seven_day':dict(pct=60,resets_at=1900003600)}}
        def captured(_data,_address,key):
            current[0]=b  # the user switches after this read captured its identity
            return windows[key['organization']]
        def old_read(_folder):
            key=q.login_key('')
            return captured({},key['account'],key)
        with patch.object(q,'login_key',side_effect=lambda _:current[0]) as key_read, \
                patch.object(q,'claude_windows',side_effect=old_read), patch.object(q,'signed_in_windows',side_effect=captured), \
                patch.object(q,'read_json',return_value={}), patch.object(q,'codex_windows',return_value={}), \
                patch.object(sb,'placement_snapshot',return_value={}):
            packet=hp._account_probe() if hasattr(hp,'_account_probe') else {'accounts':hp._account_windows(),**hp._quota_placement()}
        identity=packet['account_logins']['claude']
        self.assertEqual(packet['accounts']['claude'],windows[identity['organization']], 'one plan windows must never acquire another plan name')
        self.assertEqual((identity['organization'],key_read.call_count),('org-a',1))
        self.assertEqual(current[0],b,'the fixture really switched the current login during the probe')

    def test_quota_placement_probe_keeps_the_native_key_without_requesting_a_meter(self):
        import host_platform as hp
        import subscription_balance as sb
        import quota_resume as q
        sample={'plan-b':dict(account='you@acme.example',organization='org-b')}
        with patch.object(sb,'placement_snapshot',return_value=sample), patch.object(q,'login_key',return_value=sample['plan-b']), \
                patch.object(q,'read_claude_meter') as claude, patch.object(q,'read_codex_meter') as codex:
            self.assertEqual(hp._quota_placement(),dict(quota_plans=sample,account_logins={'claude':sample['plan-b']}))
            claude.assert_not_called();codex.assert_not_called()

    def test_slow_cpu_probe_cannot_refresh_earlier_linux_memory_sample(self):
        import time
        import host_platform as hp
        from contextlib import ExitStack
        clock=[1000]
        def cpu():
            clock[0]+=61
            return 0,75,0
        with ExitStack() as stack:
            for obj,name,value in ((hp.Path,'exists',True),(hp,'_meminfo',{}),(hp,'memory_capacity',{}),
                    (hp,'linux_cpu_average',{'cpu_average_steal_percent':0}),(hp,'smoothed_idle',75),
                    (hp,'_psi_10',0),(hp,'_agent_count',0)):
                stack.enter_context(patch.object(obj,name,return_value=value))
            stack.enter_context(patch.object(hp,'_linux_cpu',side_effect=cpu))
            stack.enter_context(patch.object(time,'time',side_effect=lambda:clock[0]))
            sample=hp.load()
        self.assertEqual(sample['ram_sampled_at'],1000)
        self.assertEqual(clock[0]-sample['ram_sampled_at'],61)

    def test_the_processor_share_of_work_leaves_out_the_nice_checks_and_looks_back_a_minute(self):
        import host_platform as hp
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AGENT_CPU_SAMPLES=tmp + '/state/cpu-samples.json'):
            def look(now, user, nice, kernel, idle, first=None):
                with patch.object(hp, '_cpu_times', return_value=[user, nice, kernel, idle, 0, 0, 0, 0, 0, 0]):
                    return hp.cpu_taken_share(first, now)
            self.assertIsNone(look(1000, 100, 100, 100, 100))
            self.assertEqual(look(1001, 120, 180, 100, 100, [100, 100, 100, 100, 0, 0, 0, 0]), .2, 'no old reading yet: the last moment')
            # 90 s later: 100 of 400 taken by work, 200 by checks, 60 by the kernel for both, 40 idle.
            self.assertEqual(look(1090, 200, 300, 160, 140), .3)
            self.assertEqual(look(1155, 600, 300, 160, 140), 1.0, 'since the youngest reading that is a minute old')
            self.assertIsNone(look(1160, 1, 1, 1, 1), 'the machine started again')
        with patch.object(hp, '_cpu_times', side_effect=OSError):
            self.assertIsNone(hp.cpu_taken_share())

    def test_admission_preserves_fractional_backlog_on_linux_and_mac(self):
        import contextlib
        import host_platform as hp
        import machine_allocator as alloc
        for linux in (True, False):
            with contextlib.ExitStack() as stack:
                for obj, name, value in ((hp.Path, 'exists', linux), (hp.os, 'cpu_count', 4),
                        (hp.os, 'getloadavg', (6.01, 1, 1)), (hp, '_meminfo', {}), (hp, '_linux_cpu', (0, 75, 0)),
                        (hp, '_mac_cpu', (75, 0)), (hp, 'smoothed_idle', 75), (hp, 'memory_capacity', {}), (hp, 'room', {}),
                        (hp, '_agent_count', 0), (hp, '_psi_10', 0), (hp, 'linux_cpu_average',
                         dict(cpu_average_idle_percent=75, cpu_average_steal_percent=0))):
                    stack.enter_context(patch.object(obj, name, return_value=value))
                sample = hp.load()
                self.assertEqual(sample['load_per_core'], 6.01 / 4)
                if linux:
                    with patch.object(hp, 'linux_cpu_average', return_value=dict(cpu_average_idle_percent=0,
                              cpu_average_busy_percent=100, cpu_average_steal_percent=0)), patch.object(
                              hp.os, 'getloadavg', return_value=(2.2, 1, 1)):
                        sample = hp.load()
                    self.assertEqual((sample['cpu_idle_percent'], sample['cpu_busy_percent']), (75, 25))
                    self.assertEqual(sample['cpu_average_busy_percent'], 100)
                    hw = {'cores':4, 'ram_gib':15.6}
                    worker = dict(name='vps', role='worker', state='ready', boundary='work',
                                  subscriptions=[{'agent':'codex', 'boundary':'work'}],
                                  audit={'os':'linux', 'hardware':hw})
                    mac = dict(worker, name='mac', role='orchestrator', local=True,
                               audit={'os':'macos', 'hardware':{'cores':8,'ram_gib':24}})
                    sample.update(mem_available_gib=11, swap_used_percent=96)
                    fleet_load = {'vps':sample, 'mac':dict(sample, load_per_core=.1, cpu_idle_percent=95)}
                    for priority in alloc.PRIORITIES:
                        job = dict(priority=priority, boundary='work', agent='codex', kind='general', size='small')
                        self.assertEqual(alloc.place([mac,worker], fleet_load, job)['placements'][0]['name'], 'vps')



    def test_tonight_cpu_uses_latest_ten_minute_average_not_instant(self):
        import host_platform as hp
        history = [dict(at=600*(n+1), start_at=600*n, cpu_percent=v, steal_percent=2)
                   for n,v in enumerate((65,12,30,19,47,36,38))]
        with patch.object(hp, '_linux_cpu') as probe:
            row = hp.linux_cpu_average(history=history, now=4300)
        self.assertEqual(row['cpu_average_percent'], 38)
        self.assertEqual(row['cpu_average_idle_percent'], 62)
        self.assertEqual(row['cpu_average_window_s'], 600)
        self.assertEqual(row['cpu_average_source'], 'sysstat')
        probe.assert_not_called()
        with patch('time.sleep') as settle, patch.object(hp, '_linux_cpu', return_value=(1, 70, 0)) as probe:
            row = hp.linux_cpu_average(history=history, now=99999)
        settle.assert_called_once_with(1)
        probe.assert_called_once_with(interval=5.0, include_iowait=False)
        self.assertEqual(row['cpu_average_percent'], 30)
        self.assertEqual(row['cpu_average_source'], 'settled sample')

    def test_missing_current_cpu_retains_only_the_historical_fields(self):
        import host_platform as hp
        average = dict(cpu_average_percent=38, cpu_average_idle_percent=62,
                       cpu_average_steal_percent=2, cpu_average_busy_percent=35, cpu_history=[])
        with patch.object(hp.Path, 'exists', return_value=True), \
                patch.object(hp, '_meminfo', return_value={}), \
                patch.object(hp, '_linux_cpu', return_value=(None,None,0)), \
                patch.object(hp, 'linux_cpu_average', return_value=average), \
                patch.object(hp, 'smoothed_idle', side_effect=lambda x:x), \
                patch.object(hp, 'memory_capacity', return_value={}), \
                patch.object(hp, '_agent_count', return_value=4), \
                patch.object(hp, '_psi_10', return_value=0):
            row = hp.load()
        self.assertIsNone(row['cpu_idle_percent'])
        self.assertIsNone(row['cpu_busy_percent'])
        self.assertEqual(row['cpu_average_idle_percent'],62)
        self.assertEqual(row['steal_percent'],2)
        self.assertIsNone(row['cpu_instant_percent'])

    def test_herdr_is_known_by_its_file_and_no_program_is_started(self):
        import host_platform as hp
        with tempfile.TemporaryDirectory() as tmp:
            ours, other = Path(tmp) / 'ours', Path(tmp) / 'other'
            for folder, name in ((ours, 'herdr-core'), (other, 'hc')):
                folder.mkdir()
                (folder / name).write_text('#!/bin/sh\nexit 1\n')
                (folder / name).chmod(0o755)
            (ours / 'hc').symlink_to('herdr-core')
            with patch.object(hp.subprocess, 'run', side_effect=AssertionError('the probe started a program')):
                for folder, expected in ((ours, True), (other, False), (Path(tmp), False), (f'{other}{os.pathsep}{ours}', True)):
                    with patch.dict(os.environ, PATH=str(folder)):
                        self.assertIs(hp.tooling()['herdr'], expected, str(folder))

    def test_version_named_claude_workers_count_from_native_herdr_sessions(self):
        import host_platform as hp
        terms=[dict(address='t'+str(n),agent='claude-code',state='live') for n in range(4)]
        terms += [dict(address='remote/t9',agent='codex',state='live'),
                  dict(address='ta',agent='claude-code',state='closed'),dict(address='tb',agent='shell',state='live')]
        result=subprocess.CompletedProcess([],0,json.dumps({'terminals':terms}),'')
        with patch.object(hp.subprocess,'run',return_value=result),patch.object(hp,'_native_agent_count',return_value=1) as native:
            self.assertEqual(hp._agent_count(),4)
        native.assert_not_called()
        self.assertNotIn('2.1.346',hp.AGENT_NAMES)
        self.assertNotIn('MainThread',hp.AGENT_NAMES)

    def run_probe(self, fixture, *args):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            json.dump(fixture, handle)
        self.addCleanup(os.unlink, handle.name)
        env = dict(os.environ, AGENT_HOST_PLATFORM_FIXTURE=handle.name)
        return subprocess.run([sys.executable, str(SOURCE), *args], capture_output=True, text=True, env=env)

    def test_darwin_has_every_native_capability(self):
        for cap in ('macos', 'ios-simulator', 'lockf', 'launchd', 'zsh-login'):
            with self.subTest(cap=cap):
                self.assertEqual(self.run_probe(DARWIN, 'has', cap).returncode, 0)

    def test_linux_lacks_macos_capabilities_and_says_where_ios_goes(self):
        result = self.run_probe(LINUX, 'has', 'ios-simulator')
        self.assertEqual(result.returncode, 1)
        self.assertIn('not available on this host (linux)', result.stderr)
        self.assertIn('Mac host', result.stderr)
        for cap in ('macos', 'lockf', 'launchd', 'homebrew', 'android-emulator'):
            with self.subTest(cap=cap):
                self.assertEqual(self.run_probe(LINUX, 'has', cap).returncode, 1)
        self.assertEqual(self.run_probe(LINUX, 'has', 'apt').returncode, 0)

    def test_unknown_capability_is_a_usage_error(self):
        self.assertEqual(self.run_probe(LINUX, 'has', 'teleport').returncode, 2)

    def test_summary_and_json_name_the_os(self):
        self.assertIn('host: linux', self.run_probe(LINUX).stdout)
        self.assertEqual(json.loads(self.run_probe(DARWIN, '--json').stdout)['os'], 'macos')

    def test_live_probe_matches_this_host(self):
        env = {k: v for k, v in os.environ.items() if k != 'AGENT_HOST_PLATFORM_FIXTURE'}
        data = json.loads(subprocess.run([sys.executable, str(SOURCE), '--json'], capture_output=True,
                                         text=True, env=env, check=True).stdout)
        self.assertEqual(data['capabilities']['macos'], sys.platform == 'darwin')


class HardwareAndLoadTests(unittest.TestCase):
    def test_a_machine_asks_the_module_of_its_own_provider(self):
        import machine_allocator
        import host_platform as platform
        import provider_hostinger
        clean = {k: v for k, v in os.environ.items() if k != 'AGENT_MACHINE_REGISTRY'}
        rows = lambda name: {'machines': [{'provider': 'hostinger'}, {'local': True, 'provider': name}]}  # noqa: E731
        with patch.dict(os.environ, clean, clear=True), patch.object(provider_hostinger, 'room', return_value={'share': .5, 'no': 'full'}) as asked:
            for name, want in (('hostinger', {'share': .5, 'no': 'full'}), (None, {}), ('elsewhere', {}), ('../hostinger', {})):
                with self.subTest(name=name), patch.object(machine_allocator, 'read_registry', return_value=rows(name)):
                    self.assertEqual(platform.room([]), want)
            self.assertEqual(asked.call_count, 1)
            asked.side_effect = OSError
            with patch.object(machine_allocator, 'read_registry', return_value=rows('hostinger')):
                self.assertEqual(platform.room([]), {'error': 'OSError'}, 'a failed answer never costs the reading')
                asked.side_effect = None
                for asked.return_value in ({}, {'unset': 'FileNotFoundError'}):
                    self.assertTrue(machine_allocator.turns_away({'room': platform.room([])}), 'an unread hour is no answer, and no yes')
            asked.side_effect = AssertionError
            with patch.dict(os.environ, AGENT_MACHINE_REGISTRY='/x'):
                self.assertEqual(platform.room([]), {}, "a test never sets the real machine's limits")

    def test_anybody_on_the_machine_can_ask_for_room(self):
        import host_platform as platform
        for said, code, line in (({'share': 1.0, 'no': None, 'text': '90% saved'}, 0, 'yes, 90% saved'), ({'share': .5, 'no': 'full, try again about 19:10'}, 1, 'no, full, try again about 19:10'),
                                 ({'error': 'OSError'}, 1, 'no, gave no answer about its room: OSError')):
            with self.subTest(said=said), patch.object(platform, 'room', return_value=said), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual((platform.main(['room']), out.getvalue().strip()), (code, line))

    def test_audit_json_adds_hardware_and_keeps_probe_keys(self):
        out = subprocess.run([sys.executable, str(SOURCE), '--audit-json'], capture_output=True, text=True)
        data = json.loads(out.stdout)
        self.assertTrue({'os', 'machine', 'capabilities', 'hardware'} <= set(data))
        self.assertEqual(data['home'], str(Path.home()), 'the registry learns each machine\'s home from its audit')
        self.assertTrue({'cores', 'ram_gib', 'disk_free_gib', 'gpu'} <= set(data['hardware']))
        self.assertGreaterEqual(data['hardware']['cores'], 1)
        self.assertEqual((sorted(data['cpu_rate']), data['audit_version']), (['all', 'one'], __import__('host_platform').AUDIT_VERSION))

    def test_load_json_reports_live_load_with_null_for_unmeasured(self):
        out = subprocess.run([sys.executable, str(SOURCE), '--load-json'], capture_output=True, text=True)
        data = json.loads(out.stdout)
        self.assertTrue({'load_per_core', 'mem_available_gib', 'steal_percent', 'agents', 'cores', 'ram_gib',
                         'cpu_idle_percent', 'swap_io_mib_s', 'psi_cpu_some10', 'psi_memory_some10'} <= set(data))
        self.assertTrue(data['cpu_idle_percent'] is None or 0 <= data['cpu_idle_percent'] <= 100)
        if not Path('/proc/stat').exists():
            self.assertIsNone(data['steal_percent'])

    def test_swap_rate_is_the_paging_delta_in_mib_per_second(self):
        sys.path.insert(0, str(SOURCE.parent))
        import host_platform
        self.assertEqual(host_platform.swap_rate_mib_s((1000, 16384), (1640, 16384), 2.0), 5.0)
        self.assertIsNone(host_platform.swap_rate_mib_s(None, (1, 4096), 1.0))
        pages = host_platform.swap_pages()
        self.assertTrue(pages is None or (pages[0] >= 0 and pages[1] in (4096, 16384)))

    def test_mac_idle_reads_the_second_iostat_sample_and_rejects_bad_output(self):
        sys.path.insert(0, str(SOURCE.parent))
        import host_platform

        class Out:
            returncode = 0
            stdout = '      cpu\n us sy id\n  2  1 97\n 70 20 10\n'
        self.assertEqual(host_platform.mac_idle_percent(runner=lambda *a, **k: Out()), 10.0)
        Out.stdout = 'cpu\nus sy id\n2 1 97'
        with self.assertRaises(ValueError):
            host_platform.mac_idle_percent(runner=lambda *a, **k: Out())

    def test_smoothed_idle_needs_a_sustained_recovery(self):
        sys.path.insert(0, str(SOURCE.parent))
        import host_platform
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AGENT_CPU_SAMPLES=tmp + '/cpu.json'):
            self.assertEqual(host_platform.smoothed_idle(5, now=1000), 5)
            spike = host_platform.smoothed_idle(90, now=1010)   # one high sample 10 s later
            self.assertLess(spike, 35)                           # still under 35: no admission on a blip
            for at in range(1020, 1130, 10):                     # idle stays high for ~2 minutes
                steady = host_platform.smoothed_idle(90, now=at)
            self.assertGreater(steady, 80)
            self.assertEqual(host_platform.smoothed_idle(10, now=1130), 10)  # a fall counts at once
            self.assertEqual(host_platform.smoothed_idle(70, now=5000), 70)  # stale history expires

    def test_build_jobs_follow_idle_cores(self):
        sys.path.insert(0, str(SOURCE.parent))
        import host_platform
        self.assertEqual([host_platform.build_jobs(i, 8) for i in (95, 40, 20, 0)], [4, 2, 1, 1])
        self.assertEqual(host_platform.build_jobs(95, 4), 2)
        self.assertEqual(host_platform.build_jobs(0, 2, dedicated=True), 2)  # a dedicated box: its share of the cores per heavy job

    def test_linux_swap_capacity_is_precise_and_no_swap_is_not_full(self):
        import host_platform
        reading = host_platform.memory_capacity({"MemTotal": 16 * 1024 ** 3, "MemAvailable": 8 * 1024 ** 3,
                                               "SwapTotal": 8 * 1024 ** 3, "SwapFree": 33 * 1024 ** 2})
        self.assertEqual(reading["swap_free_gib"], 33 / 1024)
        self.assertEqual(reading["swap_total_gib"], 8)
        self.assertEqual(host_platform.memory_capacity({"SwapTotal": 0, "SwapFree": 0})["swap_total_gib"], 0)

    def test_load_fixture_replaces_the_probe(self):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            json.dump({'load_per_core': 9.9}, handle)
        self.addCleanup(os.unlink, handle.name)
        env = dict(os.environ, AGENT_HOST_LOAD_FIXTURE=handle.name)
        out = subprocess.run([sys.executable, str(SOURCE), '--load-json'], capture_output=True, text=True, env=env)
        self.assertEqual(json.loads(out.stdout)['load_per_core'], 9.9)


    def test_an_empty_credential_file_or_folder_is_no_login(self):
        # Codex judge 2026-12-03: an empty ~/.aws/sso/cache counted as an AWS login
        import importlib.util
        spec = importlib.util.spec_from_file_location('host_platform', SOURCE)
        host_platform = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(host_platform)
        with tempfile.TemporaryDirectory() as tmp:
            empty_dir, empty_file, full = Path(tmp) / 'cache', Path(tmp) / 'hosts.yml', Path(tmp) / 'creds'
            empty_dir.mkdir()
            empty_file.write_text('')
            full.write_text('x')
            self.assertFalse(host_platform._present(empty_dir))
            self.assertFalse(host_platform._present(empty_file))
            self.assertTrue(host_platform._present(full))
            (empty_dir / 'token.json').write_text('x')
            self.assertTrue(host_platform._present(empty_dir))

class NobodyWaitsTests(unittest.TestCase):
    PRI = "import os, subprocess\ndef pri(): return int(subprocess.check_output(['ps', '-o', 'pri=', '-p', str(os.getpid())]))\n" \
          "def child(): return int(subprocess.check_output(['/bin/sh', '-c', 'ps -o pri= -p $$']))\n"

    def read(self, argv_of, code):
        out = subprocess.run(argv_of([sys.executable, '-c', self.PRI + code]), capture_output=True, text=True, timeout=120, check=True)
        return [int(x) for x in out.stdout.split()]

    def test_elsewhere_the_program_starts_as_it_is(self):
        import host_platform as hp
        with patch.object(hp.sys, 'platform', 'linux'):
            self.assertEqual(hp.apart(['nice', 'x']), ['nice', 'x'])
            hp.lower()

    @unittest.skipUnless(sys.platform == 'darwin', 'the utility class is macOS')
    def test_a_program_apart_and_what_it_starts_give_way(self):
        import host_platform as hp
        mine, its_child = self.read(hp.apart, "print(pri(), child())")
        self.assertLessEqual(mine, 20)
        self.assertLessEqual(its_child, 20)

    @unittest.skipUnless(sys.platform == 'darwin', 'the utility class is macOS')
    def test_lowering_after_an_answer_leaves_what_it_starts(self):
        before, mine, its_child = self.read(list, "import sys; sys.path.insert(0, %r); import host_platform\n"
                                            "was = pri(); host_platform.lower(); print(was, pri(), child())" % str(SOURCE.parent))
        self.assertLessEqual(mine, 20)
        self.assertEqual(its_child, before, 'a reader of messages that it starts stays as quick as before')


if __name__ == '__main__':
    unittest.main()
