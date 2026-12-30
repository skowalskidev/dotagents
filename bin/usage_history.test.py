#!/usr/bin/env python3
"""usage_history.py: ten-minute bins, percentiles, idle/band/saturated/starved shares, histogram, counts."""
import datetime as dt
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location('usage_history', HERE / 'usage_history.py')
uh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(uh)

DAY0 = dt.datetime(2026, 12, 17, tzinfo=dt.timezone.utc).timestamp()


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class Summary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = mock.patch.dict(os.environ, {'AGENT_HOME': tmp.name, 'AGENT_MACHINE_REGISTRY': str(self.dir / 'm.json'),
                                           'AGENT_MACHINE_HEALTH_STATE': str(self.dir / 'mh'),
                                           'AGENT_ORCHESTRATOR_LOG': str(self.dir / 'log.jsonl')})
        env.start()
        self.addCleanup(env.stop)
        (self.dir / 'mh').mkdir()
        (self.dir / 'm.json').write_text(json.dumps({'machines': [{'name': 'vps', 'herdr': 'vps-herdr'}]}))
        samples = []
        for i in range(144):  # one day of ten-minute sysstat rows under the Herdr name
            cpu = 5.0 if i < 72 else 95.0 if i < 86 else 65.0
            samples.append({'at': DAY0 + i * 600, 'machine': 'vps-herdr', 'cpu_percent': cpu, 'source': 'sysstat'})
            samples.append({'at': DAY0 + i * 600, 'machine': 'vps-herdr', 'ram_percent': 40.0 + i % 10})
        (self.dir / 'mh' / 'samples.jsonl').write_text(''.join(json.dumps(s) + '\n' for s in samples))
        log = [{'t': 'placement', 'epoch': DAY0 + 100, 'machine': 'vps'},
               {'t': 'placement', 'epoch': DAY0 + 200, 'machine': 'vps'},
               {'t': 'rebalance-decision', 'at': iso(DAY0 + 650), 'state': 'queued', 'to': None},
               {'t': 'dispatch', 'at': iso(DAY0 + 700), 'machine': 'vps', 'queued_s': 840.0},
               {'t': 'cap', 'at': iso(DAY0 + 30), 'machine': 'vps', 'load_per_core': 2.0}]
        (self.dir / 'log.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in log))

    def summary(self):
        readings, counts = uh.read_events(DAY0 - 1)
        return uh.summarize(readings, counts)['vps']['2026-12-17']

    def test_aliases_fold_herdr_names_into_one_machine(self):
        readings, _ = uh.read_events(DAY0 - 1)
        self.assertEqual({m for _, m, _, _ in readings}, {'vps'})

    def test_percentiles_shares_and_histogram(self):
        d = self.summary()
        self.assertEqual(d['bins'], 144)
        self.assertEqual(d['cpu_p50'], 5.0)
        self.assertEqual(d['cpu_p90'], 65.0)
        self.assertEqual(d['cpu_p99'], 95.0)
        self.assertEqual(d['idle_pct'], 50.0)
        self.assertEqual(sum(d['cpu_hist']), 144)
        self.assertEqual(d['cpu_hist'][0], 72)
        self.assertGreater(d['saturated_pct'], 9.0)
        self.assertGreater(d['band_pct'], 30.0)

    def test_counts_and_queue_wait(self):
        d = self.summary()
        self.assertEqual(d['admitted'], 2)
        self.assertEqual(d['queued_decisions'], 1)
        self.assertEqual(d['wait_p90_s'], 840.0)
        self.assertGreater(d['starved_pct'], 0)  # idle bins while a queue pick found no machine

    def test_render_names_each_machine_day(self):
        readings, counts = uh.read_events(DAY0 - 1)
        text = uh.render(uh.summarize(readings, counts))
        self.assertIn('vps 2026-12-17 bins=144', text)
        self.assertIn('wait p50/p90', text)


if __name__ == '__main__':
    unittest.main()
