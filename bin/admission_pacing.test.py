#!/usr/bin/env python3
"""admission_pacing.py: damped signal, band zones, AIMD step, overload hysteresis, and fewer flips than the old rule."""
import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('admission_pacing', Path(__file__).with_name('admission_pacing.py'))
ap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ap)
T = dict(ap.DEFAULTS)


class Signal(unittest.TestCase):
    def test_one_spike_moves_the_ewma_only_part_way(self):
        s = ap.observe({}, 0.2, 0.2, 0, T)
        s = ap.observe(s, 1.0, 0.2, 10, T)
        self.assertLess(s['ewma'], 0.4)

    def test_used_share_prefers_measured_idle(self):
        self.assertAlmostEqual(ap.used_share({'cpu_idle_percent': 25, 'load_per_core': 3}), 0.75)
        self.assertAlmostEqual(ap.used_share({'load_per_core': 0.5}, 1.0), 0.5)
        self.assertIsNone(ap.used_share({}))


class Zones(unittest.TestCase):
    def state(self, util, admits=()):
        return dict(ap.observe({}, util, 0.3, 0, T), admits=list(admits))

    def test_low_zone_ramps_additively_to_the_cap(self):
        s = ap.observe({}, 0.1, 0.1, 0, T)
        steps = []
        for i in range(1, 6):
            s = ap.observe(s, 0.1, 0.1, i * T['pace_window_s'], T)
            steps.append(s['step'])
        self.assertEqual(steps, [2, 3, 3, 3, 3])

    def test_band_admits_one_per_window(self):
        s = self.state(0.7, admits=[0])
        left, why = ap.allowance(s, 10, T)
        self.assertEqual(left, 0)
        self.assertIn('in band', why)
        self.assertEqual(ap.allowance(s, T['pace_window_s'] + 1, T)[0], 1)

    def test_high_zone_still_creeps_one_per_three_windows(self):
        s = self.state(0.95, admits=[0])
        self.assertEqual(ap.allowance(s, 2 * T['pace_window_s'], T)[0], 0)
        self.assertEqual(ap.allowance(s, 3 * T['pace_window_s'] + 1, T)[0], 1)
        self.assertEqual(ap.allowance(self.state(0.95), 0, T)[0], 1)  # never a hard cap at the band's top

    def test_overload_halves_the_step_once_and_closes(self):
        s = dict(ap.observe({}, 0.1, 0.1, 0, T), step=3)
        s = ap.observe(s, 0.9, 1.7, 10, T)
        self.assertEqual(s['step'], 1)
        s = ap.observe(s, 0.9, 1.8, 20, T)
        self.assertEqual(s['step'], 1)
        self.assertIn('hysteresis', ap.allowance(s, 20, T)[1])

    def test_release_needs_a_full_window_under_the_release_line(self):
        s = ap.observe({}, 0.9, 1.7, 0, T)
        s = ap.observe(s, 0.5, 1.1, 10, T)
        s = ap.observe(s, 0.5, 1.3, 50, T)    # bounced over release: window restarts
        s = ap.observe(s, 0.5, 1.1, 60, T)
        s = ap.observe(s, 0.5, 1.1, 150, T)
        self.assertTrue(s['backlog'])
        s = ap.observe(s, 0.5, 1.1, 180, T)
        self.assertFalse(s['backlog'])


class Simulation(unittest.TestCase):
    def test_paced_never_overloads_where_the_threshold_rule_swings(self):
        _, old_overloads, old_peak = ap.simulate('threshold', 240)
        loads, new_overloads, new_peak = ap.simulate('paced', 240)
        self.assertGreaterEqual(old_overloads, 2)
        self.assertEqual(new_overloads, 0)
        self.assertLess(new_peak, old_peak)
        settled = loads[120:]  # second hour: the queue keeps the machine near the band, not idle
        self.assertGreater(sum(settled) / len(settled), 0.4)


if __name__ == '__main__':
    unittest.main()
