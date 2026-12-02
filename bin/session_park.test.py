#!/usr/bin/env python3
"""Tests for bin/session_park.py: who is parked, oldest idle first, the measured verdict and the tune."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import session_park as park  # noqa: E402

NOW = 10_000_000_000.0
MIN = 60_000


def term(address, status='done', agent='claude-code', where='Task / 1'):
    return {'address': address, 'agent': agent, 'status': status, 'where': where, 'cwd': '/w/' + address}


def detail(address, idle_min, pid, status='done'):
    return {'status': {'state': status}, 'status_ms': NOW - idle_min * MIN,
            'foreground': {'pid': pid, 'cwd': '/w/' + address}}


class Candidates(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(park, 'descendants', side_effect=lambda pid: [pid + 1])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_parks_done_and_idle_sessions_oldest_first_and_keeps_the_rest_with_a_reason(self):
        terms = [term('t1', where='Orchestrator / 1'), term('t2'), term('t3', status='idle', agent='codex'),
                 term('t4', status='working'), term('t5'), term('t6'), term('t7'), term('t8'),
                 term('box/t9'), term('t10', agent='zsh')]
        details = {'t1': detail('t1', 300, 10), 't2': detail('t2', 45, 20), 't3': detail('t3', 120, 30, 'idle'),
                   't4': detail('t4', 300, 40, 'working'), 't5': detail('t5', 10, 50), 't6': detail('t6', 90, 60),
                   't7': detail('t7', 90, 70), 't8': detail('t8', 90, 80)}
        holds = ({71}, {'/w/t8'})   # t7's claude child holds a heavy lease; t8's workspace holds a stack
        rows, kept = park.candidates(terms, details, holds, own_pids=[61], now_ms=NOW, idle_min=30)
        self.assertEqual([r['address'] for r in rows], ['t3', 't2'])
        self.assertIn('Orchestrator', kept['t1'])
        self.assertEqual(kept['t4'], 'status working')
        self.assertIn('under 30', kept['t5'])
        self.assertEqual(kept['t6'], 'this session')
        self.assertIn('holds', kept['t7'])
        self.assertIn('holds', kept['t8'])
        self.assertNotIn('box/t9', kept)  # remote: parked by its own machine
        self.assertNotIn('t10', kept)

    def test_unreadable_capacity_state_parks_nothing(self):
        with mock.patch.object(park, 'hc_json', return_value={'terminals': []}), \
             mock.patch.object(park, 'capacity_holds', side_effect=ValueError('bad')):
            with self.assertRaises(RuntimeError):
                park.gather()


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Path(self.tmp.name) / 'parked.jsonl'
        self.thresholds = Path(self.tmp.name) / 'thresholds.json'
        env = mock.patch.dict(os.environ, {'AGENT_PARK_LEDGER': str(self.ledger), 'AGENT_PARK_SETTLE_S': '0'})
        env.start()
        self.addCleanup(env.stop)

    def test_verdict_keeps_on_freed_memory_or_halved_paging_and_reverts_otherwise(self):
        before = {'free_gib': 7.5, 'swap_io_mib_s': 10.0}
        self.assertEqual(park.verdict(before, {'free_gib': 10.0, 'swap_io_mib_s': 9.0}, 12), ('keep', 2.5))
        self.assertEqual(park.verdict(before, {'free_gib': 7.5, 'swap_io_mib_s': 4.0}, 4)[0], 'keep')
        self.assertEqual(park.verdict(before, {'free_gib': 7.6, 'swap_io_mib_s': 9.0}, 4)[0], 'revert')

    def run_auto(self, before, after, rows):
        readings = iter([before, after])
        with mock.patch.object(park, 'memory_reading', side_effect=lambda: next(readings)), \
             mock.patch.object(park, 'gather', return_value=(rows, {})), \
             mock.patch.object(park, 'claude_session', return_value=('sid-1', '/w/t2')), \
             mock.patch.object(park.subprocess, 'run', return_value=mock.Mock(returncode=0)) as run, \
             mock.patch.object(park.orchestrator_log, 'THRESHOLDS', str(self.thresholds)), \
             mock.patch.object(park.machine_allocator, 'agents_home', return_value=Path(self.tmp.name)):
            park.set_threshold_path = str(self.thresholds)
            with mock.patch.object(park.orchestrator_log, 'set_threshold',
                                   side_effect=lambda k, v, e: park.orchestrator_log.__dict__['set_threshold'].__wrapped__(k, v, e, str(self.thresholds))
                                   if hasattr(park.orchestrator_log.set_threshold, '__wrapped__') else
                                   self.tune.append((k, v, e))):
                self.tune = []
                code = park.cmd_auto(None)
        return code, run

    def test_no_pressure_parks_nothing(self):
        code, run = self.run_auto({'swap_io_mib_s': 0.0, 'free_gib': 9}, None, [{'address': 't2'}])
        self.assertEqual(code, 0)
        run.assert_not_called()

    def test_pressure_parks_records_resume_and_keeps_when_memory_returns(self):
        row = {'address': 't2', 'where': 'Task / 1', 'cwd': '/w/t2', 'idle_s': 3600, 'agent': 'claude-code', 'tree': [5]}
        code, run = self.run_auto({'swap_io_mib_s': 10.0, 'free_gib': 7.5}, {'swap_io_mib_s': 1.0, 'free_gib': 8.5}, [row])
        self.assertEqual(run.call_args.args[0], ['hc', 'kill', 't2'])
        lines = [json.loads(l) for l in self.ledger.read_text().splitlines()]
        self.assertEqual(lines[0]['resume'], 'cd /w/t2 && claude --resume sid-1')
        self.assertEqual(lines[-1]['verdict'], 'keep')
        self.assertEqual(self.tune, [])
        with mock.patch.object(park, 'ledger_path', return_value=self.ledger):
            self.assertEqual(park.cmd_resume(mock.Mock(terminal='t2')), 0)
            self.assertEqual(park.parked_rows(), {})

    def test_a_park_that_frees_nothing_is_reverted_by_raising_the_idle_bar(self):
        row = {'address': 't2', 'where': 'Task / 1', 'cwd': '/w/t2', 'idle_s': 3600, 'agent': 'claude-code', 'tree': [5]}
        self.run_auto({'swap_io_mib_s': 10.0, 'free_gib': 7.5}, {'swap_io_mib_s': 9.5, 'free_gib': 7.5}, [row])
        self.assertEqual([(k, v) for k, v, _ in self.tune], [('park_idle_min', 60)])


if __name__ == '__main__':
    unittest.main()
