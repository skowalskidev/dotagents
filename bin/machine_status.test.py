#!/usr/bin/env python3
"""Machine-status parsers and disclosure boundaries; no services or real processes touched."""
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import machine_status as m


class Status(unittest.TestCase):
    def test_headline_and_raw_instant_remain_distinct(self):
        average = dict(cpu_average_percent=38, cpu_average_idle_percent=62, cpu_average_source='sysstat',
                       cpu_average_window_s=600, cpu_average_at=1000, cpu_history=[])
        with patch.object(m.sys, 'platform', 'linux'), patch.object(m.host_platform, '_linux_cpu', return_value=(4.3,1.3,0)), \
                patch.object(m.host_platform, 'linux_cpu_average', return_value=average), \
                patch.object(m.host_platform, '_psi_10', return_value=0):
            row = m.raw_load()
        self.assertEqual(row['cpu_average_percent'],38)
        self.assertEqual(row['cpu_idle_raw_percent'],1.3)
        self.assertEqual(row['cpu_idle_percent'],62)
        self.assertEqual(row['cpu_average_window_s'],600)

    def test_render_shows_average_instant_and_vcpu_count(self):
        row = dict(at=1000, cpu_percent=38, cpu_instant_percent=98.7, cpu_average_source='sysstat',
                   cpu_average_window_s=600,cpu_average_at=900,cores=4,load=[15.8,8.9,5.3],
                   ram_used_gib=4.5,ram_total_gib=15.6,swap_used_gib=0,swap_total_gib=2,
                   disk_used_gib=10,disk_total_gib=80,disk_percent=12.5,
                   process_rss_mib=dict(agents=1024,builds=0,containers=0),agent_processes=1,
                   stale_candidates=0,uptime_s=3600,logs={})
        text = m.render({'box':row})
        self.assertNotIn('started simulators', text)
        self.assertIn('started simulators=1', m.render({'box':dict(row, simulators=1)}))
        self.assertIn('CPU % avg/instant',text)
        self.assertIn('38.0/98.7',text)
        self.assertIn('15.8/8.9/5.3 (4)',text)
        self.assertIn('sysstat 600s',text)
        self.assertIn('UTC',text)

    def test_render_uses_session_count_and_keeps_raw_names_separate(self):
        row=dict(at=1000,cpu_percent=50,load=[1,1,1],ram_used_gib=4,ram_total_gib=16,
                 swap_used_gib=0,swap_total_gib=1,disk_used_gib=10,disk_total_gib=80,disk_percent=12.5,
                 process_rss_mib=dict(agents=0,builds=0,containers=0),agent_processes=1,
                 agent_sessions=4,agent_count_source='Herdr native sessions',stale_candidates=0,uptime_s=60,logs={})
        text=m.render({'box':row})
        self.assertIn('4/0',text)
        self.assertIn('raw executable-name lower bound=1',text)
        row['agent_sessions']=None
        self.assertIn('?/0',m.render({'box':row}))

    def test_version_named_native_foreground_is_agent_but_build_child_is_not(self):
        procs=[dict(pid=1,name='2.1.346',kind=m.proc_kind('2.1.346')),
               dict(pid=2,name='MainThread',kind=m.proc_kind('MainThread')),
               dict(pid=3,name='codex',kind=m.proc_kind('codex'))]
        raw=m.mark_agent_foregrounds({'t2':dict(foreground=dict(pid=1))},procs)
        self.assertEqual(raw,1)
        self.assertEqual(procs[0]['kind'],'agents')
        self.assertNotEqual(procs[1]['kind'],'agents')

    def test_empty_grep_is_known_only_after_readable_scope_probe(self):
        def probe(argv, *args, **kwargs):
            if '--grep' in argv:
                return 1, ''
            return 0, ''
        with patch.object(m, 'run', side_effect=probe):
            row = m.linux_logs(5)
        self.assertEqual(row['unknown'], [])
        with patch.object(m, 'run', return_value=(1, '')):
            row = m.linux_logs(5)
        self.assertEqual(row['unknown'], ['system-journal', 'user-journal'])

    def test_mac_query_honors_start_without_last_overriding_it(self):
        with patch.object(m.Path, 'glob', return_value=[]), patch.object(m, 'run', return_value=(0, '[]')) as run:
            m.mac_logs(100)
        argv = run.call_args.args[0]
        self.assertIn('--start', argv)
        self.assertIn('--end', argv)
        self.assertNotIn('--last', argv)

    def test_native_log_failure_classification_never_discloses_stderr(self):
        result = type('Result', (), {'returncode': 64, 'stdout': '', 'stderr': 'log: Cannot run while sandboxed SECRET'})()
        diagnostic = {}
        with patch.object(m.subprocess, 'run', return_value=result):
            self.assertEqual(m.run(['log'], diagnostics=diagnostic), (64, ''))
        self.assertEqual(diagnostic, {'failure': 'sandbox-denied'})
        self.assertNotIn('SECRET', json.dumps(diagnostic))

    def test_jetsam_scope_and_victims_exclude_other_report_data(self):
        text = json.dumps({'secret': 'private-header'}) + '\n' + json.dumps({'processes': [
            {'name': 'daemon', 'pid': 42, 'reason': 'per-process-limit', 'secret': 'private'},
            {'name': 'busy-app', 'pid': 43, 'rpages': 9000}]})
        row = m.jetsam_summary(text)
        self.assertEqual(row, {'scope': 'per-process-limit', 'victims': [{'name': 'daemon', 'pid': 42, 'reason': 'per-process-limit'}]})
        self.assertNotIn('private', json.dumps(row))
        self.assertEqual(m.jetsam_summary('{broken')['scope'], 'unknown')
        self.assertEqual(m.jetsam_summary(json.dumps({'processes': [{'name': 'app', 'reason': 'vm-pageshortage'}]}))['scope'], 'system-pressure')

    def test_journal_cause_metadata_does_not_hide_errors_or_physical_failures(self):
        def event(unit, message):
            return json.dumps({'__REALTIME_TIMESTAMP': '10000000', 'PRIORITY': '3', '_SYSTEMD_UNIT': unit, 'MESSAGE': message})
        row = m.journal_summary('\n'.join([
            event('networkd-dispatcher.service', 'Failed to get interface "veth123": No such device'),
            event('networkd-dispatcher.service', 'Failed to get interface "eth0": No such device'),
            event('getty@tty1.service', 'invalid character in login name'),
        ]), 5)
        self.assertEqual(row['journal_errors'], 3)
        self.assertEqual([e.get('cause') for e in row['events']], ['virtual-interface-vanished', None, 'rejected-console-login'])

    def test_cpu_history_separates_actual_busy_from_steal_and_iowait(self):
        text = "00:00:00 CPU %user %nice %system %iowait %steal %idle\n00:10:00 all 40 0 10 5 15 30\n00:20:00 all 20 0 10 0 2 68"
        rows = m.sar_rows(text, dt.date(2026, 12, 14), 16)
        self.assertEqual(rows[0]['cpu_percent'], 70)
        self.assertEqual(rows[0]['cpu_busy_percent'], 50)
        self.assertEqual(rows[0]['steal_percent'], 15)
        self.assertEqual(rows[0]['at'] - rows[0]['start_at'], 600)
        self.assertEqual(rows[1]['start_at'], rows[0]['at'])
        unknown = m.sar_rows("00:00:00 CPU %idle\n00:10:00 all 20", dt.date(2026, 12, 14), 16)
        self.assertNotIn('cpu_busy_percent', unknown[0])

    def test_real_sysstat_midnight_sample_keeps_coverage_across_day_files(self):
        yesterday = "23:40:05 CPU %user %nice %system %iowait %steal %idle\n23:50:05 all .22 .15 .66 .01 1.38 97.59\n00:00:01 all .62 .14 .77 .01 1.13 97.33"
        today = "00:00:01 CPU %user %nice %system %iowait %steal %idle\n00:10:00 all .59 .15 .78 .02 1.14 97.32"
        before = m.sar_rows(yesterday, dt.date(2026, 12, 13), 16)
        after = m.sar_rows(today, dt.date(2026, 12, 14), 16)
        self.assertEqual(before[-1]['at'], after[0]['start_at'])
        self.assertEqual(before[-1]['start_at'], before[-2]['at'])
        self.assertEqual(dt.datetime.fromtimestamp(before[-1]['at']).date(), dt.date(2026, 12, 14))
        self.assertEqual(before[-1]['at'] - before[-1]['start_at'], 596)

    def test_status_uses_raw_readers_without_allocator_cache_writes(self):
        with patch.object(m.sys, 'platform', 'linux'), patch.object(m.host_platform, '_linux_cpu', return_value=(1, 60, 2)), \
                patch.object(m.host_platform, 'linux_cpu_average', return_value={'cpu_average_percent':40, 'cpu_average_idle_percent':60}), \
                patch.object(m.host_platform, '_psi_10', return_value=0), patch.object(m.host_platform, 'load') as load:
            row = m.raw_load()
        load.assert_not_called()
        self.assertEqual(row['cpu_idle_raw_percent'], 60)
        self.assertEqual(row['swap_io_mib_s'], 2)

    def test_process_metadata_has_no_arguments_and_correct_kinds(self):
        rows = m.process_rows('12 1 90000 2048 S /usr/bin/claude\n13 12 80000 1024 Z /usr/bin/docker\n14 1 100 4096 S deno')
        self.assertEqual([r['kind'] for r in rows], ['agents', 'containers', 'builds'])
        self.assertEqual(rows[0]['rss_mib'], 2)
        self.assertTrue(rows[1]['zombie'])
        self.assertNotIn('argv', json.dumps(rows))

    def test_review_identities_are_stable_and_never_include_process_arguments(self):
        procs = m.process_rows('42 1 9000 2048 S codex\n51 42 8000 0 Z codex')
        with patch.object(m, 'process_birth', side_effect=lambda pid: 'boot:' + str(pid)):
            rows = m.zombie_identities(procs)
        self.assertEqual(rows, [{'pid': 51, 'ppid': 42, 'name': 'codex',
                                 'birth': 'boot:51', 'parent_birth': 'boot:42', 'parent_live': True}])
        with patch.object(m, 'process_birth', return_value='boot:42'):
            terms = m.terminal_rows([{'address': 't2', 'agent': 'codex', 'status': 'done'}],
                                   {'t2': {'status_ms': 1000, 'foreground': {'pid': 42, 'args': 'SECRET'}}}, procs, 10000)
        self.assertEqual(terms[0]['status_ms'], 1000)
        self.assertNotIn('SECRET', json.dumps(terms))
        with patch.object(m.sys, 'platform', 'linux'), patch.object(m.Path, 'read_text',
                side_effect=['51 (safe name) Z ' + ' '.join(['1'] * 18 + ['1234']), 'boot-id']):
            self.assertEqual(m.process_birth(51), 'boot-id:1234')

    def test_agent_memory_includes_owned_mcp_children_without_double_counting_builds(self):
        rows = m.process_rows('12 1 90000 2048 S claude\n13 12 80000 1024 S docker-mcp\n14 12 100 4096 S deno')
        for p in rows:
            p['terminal'] = 't2'
        totals = m.memory_kinds(rows)
        self.assertEqual(totals['agents'], 3)
        self.assertEqual(totals['builds'], 4)
        self.assertEqual(totals['containers'], 0)

    def test_terminal_ownership_uses_ancestry_and_stale_does_not_mean_reapable(self):
        procs = m.process_rows('12 1 90000 2048 S claude\n13 12 80000 1024 S node')
        terms = [{'address': 't2', 'status': 'done', 'agent': 'claude-code'}]
        rows = m.terminal_rows(terms, {'t2': {'foreground': {'pid': 12}, 'status_ms': 1000}}, procs, 10000)
        self.assertTrue(rows[0]['stale_candidate'])
        self.assertEqual(procs[1]['terminal'], 't2')
        self.assertNotIn('reapable', rows[0])

    def test_logs_keep_safe_metadata_deduplicate_and_keep_time_window(self):
        event = {'__REALTIME_TIMESTAMP': '10000000', '__CURSOR': 'one', 'MESSAGE': 'Killed process 42 secret=test',
                 'PRIORITY': '3', '_SYSTEMD_UNIT': 'kernel'}
        old = dict(event, __CURSOR='old', __REALTIME_TIMESTAMP='1000000')
        row = m.journal_summary('\n'.join(map(json.dumps, [old, event, event])), 5)
        self.assertEqual(row['new_oom_events'], 1)
        self.assertEqual(row['last_oom'], 10)
        self.assertEqual(row['journal_errors'], 1)
        self.assertNotIn('secret', json.dumps(row))
        self.assertNotIn('MESSAGE', json.dumps(row))

    def test_sar_raw_cpu_and_memory_use_same_available_definition(self):
        day = dt.date(2026, 12, 12)
        text = '00:00:00 CPU %user %nice %system %iowait %steal %idle\n01:00:00 all 20 0 10 5 0 65\n'
        rows = m.sar_rows(text, day, 16)
        self.assertEqual(rows[0]['cpu_percent'], 35)
        memory = '00:00:00 kbmemfree kbavail kbmemused %memused\n01:00:00 100 8388608 999 99\n'
        self.assertEqual(m.sar_rows(memory, day, 16)[0]['ram_percent'], 50)
        self.assertEqual(m.sar_rows('00:00:00 kbmemused %memused\n01:00:00 999 99', day, 16), [])

    def test_a_machine_silent_through_herdr_says_whether_ssh_answers(self):
        """31 Dec 2026: one machine gave no command an answer for ten minutes and read as busy or stuck; ssh answered all the while."""
        import machine_allocator
        with patch.object(machine_allocator, "ssh_argv", return_value=["ssh", "box"]):
            said = lambda code: m.why_silent("box", "probe failed", lambda argv, **kw: subprocess.CompletedProcess(argv, code))  # noqa: E731
            self.assertIn("it answers ssh", said(0))
            self.assertEqual(said(255), "probe failed")
        with patch.object(machine_allocator, "ssh_argv", side_effect=machine_allocator.RuledOut("asleep")):
            self.assertEqual(said(0), "probe failed", "a sleeping machine was asked")

    def test_sparse_history_shows_missing_hours_not_zero(self):
        now = 100000
        result = m.sparkline([{'at': now, 'cpu_percent': 100}, {'at': now-90000, 'cpu_percent': 50}], 'cpu_percent', now)
        self.assertEqual(result, '·' * 23 + '█')
        self.assertEqual(m.sparkline([{'at': now, 'cpu_percent': 0}], 'cpu_percent', now)[-1], '▁')

    def test_network_counter_reset_is_unknown(self):
        self.assertIsNone(m.network_rate([10, 10], [1, 20], 1)['rx_mib_s'])
        self.assertEqual(m.network_rate([0, 0], [1048576, 2097152], 1)['tx_mib_s'], 2)

    def test_render_has_every_machine_and_four_histories_with_unknowns(self):
        rows = {'local': {'unknown': 'offline'}, 'box': {'unknown': 'denied'}, 'small': {'unknown': 'timeout'}}
        table = m.render(rows)
        for name in rows:
            self.assertIn(name, table)
        self.assertIn('unmeasured', table)
        self.assertNotIn('0/0', table)

    def test_history_is_private_bounded_and_retains_safe_event_metadata(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AGENT_MACHINE_HEALTH_STATE=tmp), patch.object(m.time, 'time', return_value=1000000):
            row = {'machine': 'local', 'at': 1000000, 'cpu_percent': 30,
                   'history': [{'at': 0, 'cpu_percent': 100}], 'logs': {'events': [
                       {'at': 1000000, 'kind': 'kernel-oom', 'unit': 'kernel'}, {'at': 1000000, 'kind': 'jetsam-report',
                       'scope': 'per-process-limit', 'victims': [{'name': 'daemon', 'pid': 42, 'reason': 'per-process-limit'}]}]}}
            m.save({'local': row})
            self.assertEqual(len(m.load_history()), 1)
            self.assertEqual(Path(tmp, 'samples.jsonl').stat().st_mode & 0o777, 0o600)
            events = json.loads(Path(tmp, 'events.json').read_text())
            self.assertEqual(events[0]['kind'], 'kernel-oom')
            self.assertEqual(events[1]['victims'][0]['pid'], 42)
            m.save({'local': row})
            self.assertEqual(len(m.load_history()), 1)
            self.assertEqual(len(json.loads(Path(tmp, 'events.json').read_text())), 2)

    def test_remote_failure_is_unknown_and_never_discloses_stderr(self):
        class Failed:
            returncode = 1
            stdout = ''
            stderr = 'secret-value'
        with patch.object(m, 'run', return_value=(0, json.dumps({'machines': [{'name': 'box'}]}))), \
                patch.object(m, 'snapshot', return_value={}), patch.object(m.subprocess, 'run', return_value=Failed()):
            rows = m.fleet()
        self.assertIn('unknown', rows['box'])
        self.assertNotIn('secret-value', json.dumps(rows))

    def test_docker_firewall_state_reads_the_tick_record_only_on_a_docker_box(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, AGENT_SESSION_REAPER_STATE=d):
            rec = Path(d) / 'docker-firewall.json'
            with patch.object(m.shutil, 'which', return_value=None), patch.object(m.Path, 'exists', return_value=False):
                self.assertEqual(m.docker_firewall_state(1000), (None, None))
            with patch.object(m.shutil, 'which', return_value='/usr/bin/docker'):
                self.assertEqual(m.docker_firewall_state(1000), ('unknown', None))
                rec.write_text(json.dumps({'at': 1000, 'rule': 'applied', 'public_binds': ['db:5432']}))
                self.assertEqual(m.docker_firewall_state(1100), ('active', 1))
                rec.write_text(json.dumps({'at': 1000, 'rule': 'no-passwordless-sudo', 'public_binds': []}))
                self.assertEqual(m.docker_firewall_state(1100), ('no-passwordless-sudo', 0))
                self.assertEqual(m.docker_firewall_state(1000 + 3 * 3600), ('unknown', 0))


if __name__ == '__main__':
    unittest.main()
