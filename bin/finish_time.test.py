#!/usr/bin/env python3
"""Tests for bin/finish_time.py: what it learns from the heavy steps of a machine and what it makes of it."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import finish_time as ft

NOW = 1_800_000_000


class Learned(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / 'telemetry.jsonl'

    def write(self, *rows):
        self.log.write_text(''.join(json.dumps(r) + '\n' for r in rows))

    def row(self, ago, wait=0, hold=100, **over):
        return dict(dict(time=NOW - ago, event='result', result=0, owner='a', wait_seconds=wait, hold_seconds=hold), **over)

    def test_the_wait_is_the_one_of_the_last_two_hours(self):
        self.write(*[self.row(80000, 500)] * 9, *[self.row(60 * i, 10) for i in range(1, 4)])
        self.assertEqual(ft.summary(self.log, NOW)['wait_s'], 10)
        self.write(*[self.row(80000, 500)] * 9, self.row(60, 10))
        self.assertEqual(ft.summary(self.log, NOW)['wait_s'], 500, 'two rows say too little, so the day counts')
        self.write(*[self.row(60, 5)] * 2, *[self.row(60, 900, event='deferred', result=75, hold_seconds=None)] * 3)
        self.assertEqual(ft.summary(self.log, NOW)['wait_s'], 900, 'a refused step waited too')

    def test_run_times_per_kind_come_from_steps_that_passed(self):
        self.write(*[self.row(60, hold=h, kind='unit-test') for h in (100, 110, 120, 130, 140)], self.row(60, hold=3, result=1, kind='unit-test'),
                   self.row(60, hold=900, kind='build', owner='b'), self.row(60 * 86400, hold=9999))
        got = ft.summary(self.log, NOW)
        self.assertEqual((got['kinds'], got['runs'], got['steps']), ({'unit-test': [5, 120], 'build': [1, 900]}, 6, 3))
        self.assertEqual(ft.expected_run(['npx', 'vitest', 'run'], self.log, NOW), 120)
        self.assertIsNone(ft.expected_run(['next', 'build'], self.log, NOW), 'one run is no past')

    def test_a_run_over_twice_its_expected_time_is_counted(self):
        self.write(self.row(60, hold=201, expected_seconds=100), self.row(60, hold=199, expected_seconds=100),
                   self.row(60, hold=50, expected_seconds=10), self.row(60, hold=500), self.row(90000, hold=900, expected_seconds=1))
        self.assertEqual(ft.summary(self.log, NOW)['slow'], [1, 3])

    def test_a_missing_or_broken_file_says_nothing(self):
        self.assertEqual(ft.summary(self.log, NOW), {})
        self.log.write_text('{"time": 1, "eve\nnull\n[]\n')
        self.assertEqual(ft.summary(self.log, NOW), {})

    def test_only_the_kind_of_a_command_is_named(self):
        for command, kind in ((['xcodebuild', '-scheme', 'App'], 'simulator'), (['bash', '-c', 'npx playwright test a.spec.ts'], 'browser-test'),
                              (['python3', 'bin/finish_time.test.py'], 'unit-test'), (['npm', 'run', 'build'], 'build'),
                              (['./deploy', '--token', 'abc'], 'other')):
            self.assertEqual(ft.kind_of(command), kind)


class Estimate(unittest.TestCase):
    def test_wait_speed_crowding_and_steal_all_count(self):
        heavy = dict(wait_s=10.0, run_s=100.0, runs=10, steps=2, kinds={})
        base = dict(heavy=heavy, single=2.0, cores=4, used_cores=0, steal=0)
        machines = dict(plain=base, slow=dict(base, single=1.0), queued=dict(base, heavy=dict(heavy, wait_s=500.0)),
                        crowded=dict(base, used_cores=7), stolen=dict(base, steal=.5))
        got = {k: v['finish_s'] for k, v in ft.estimate(machines).items()}
        self.assertEqual(got, dict(plain=220, slow=420, queued=1200, crowded=420, stolen=420))
        self.assertEqual(ft.estimate(machines, size='big')['plain']['finish_s'], 440)

    def test_nothing_measured_gives_equal_machines(self):
        got = ft.estimate({'a': dict(cores=4), 'b': dict(cores=8)})
        self.assertEqual(got['a'], got['b'])


if __name__ == '__main__':
    unittest.main()
