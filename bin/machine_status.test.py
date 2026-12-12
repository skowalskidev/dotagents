#!/usr/bin/env python3
"""Machine-status parsers and disclosure boundaries; no services or real processes touched."""
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import machine_status as m


class Status(unittest.TestCase):
    def test_status_uses_raw_readers_without_allocator_cache_writes(self):
        with patch.object(m.sys, 'platform', 'linux'), patch.object(m.host_platform, '_linux_cpu', return_value=(1, 60, 2)), \
                patch.object(m.host_platform, '_psi_some10', return_value=0), patch.object(m.host_platform, 'load') as load:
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
                   'history': [{'at': 0, 'cpu_percent': 100}], 'logs': {'events': [{'at': 1000000, 'kind': 'kernel-oom', 'unit': 'kernel'}]}}
            m.save({'local': row})
            self.assertEqual(len(m.load_history()), 1)
            self.assertEqual(Path(tmp, 'samples.jsonl').stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(Path(tmp, 'events.json').read_text())[0]['kind'], 'kernel-oom')
            m.save({'local': row})
            self.assertEqual(len(m.load_history()), 1)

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


if __name__ == '__main__':
    unittest.main()
