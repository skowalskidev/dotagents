#!/usr/bin/env python3
"""Replay wrong-tier, reused-account, split-reset and missing-mirror handoffs offline."""
import copy
import datetime as dt
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import scenario_preconditions as sp
from scenario_preconditions import assert_preconditions

NOW = dt.datetime(2026, 12, 3, 12, tzinfo=dt.timezone.utc)
START = (NOW - dt.timedelta(seconds=10)).isoformat()


class ScenarioPreconditions(unittest.TestCase):
    def setUp(self):
        self.table = {
            'returning-paid': dict(tier='paid', account_kind='existing', switches={'PAYWALL': True}, stripe_active=True),
            'signed-in-free': dict(tier='free', account_kind='existing', switches={'PAYWALL': True}, stripe_active=False),
            'guest': dict(tier='free', account_kind='fresh', switches={'PAYWALL': True}, stripe_active=False),
        }
        for row in self.table.values():
            row.update(state={'profile_ready': True}, entry='/scenario-link', signed_in=True, onboarding_complete=True)
            row['steps'] = {'step-2': {'route': '/scenario-link'}}
        self.table['guest'].update(state={'profile_ready': False}, signed_in=False, onboarding_complete=False)
        source = dict(account='fixture-a', environment='test', revision='r2', complete=True, observed_at=NOW.isoformat())
        self.observed = dict(account='fixture-a', step='step-2', revision='r2', environment='test', route='/scenario-link',
                             account_kind='existing', mirror='ok', switches={'PAYWALL': True}, sources={
                                 'runtime': dict(source, signed_in=True, onboarding_complete=True),
                                 'backend': dict(source, state={'profile_ready': True}),
                                 'entitlement': dict(source, tier='free'),
                                 'stripe': dict(source, active=False, test_mode=True),
                             })

    def check_state(self, scenario='signed-in-free'):
        return assert_preconditions(self.table, scenario, self.observed, account='fixture-a', step='step-2',
                                    revision='r2', started_at=START, now=NOW, require_observe=False)

    def test_brand_new_account_is_not_returning_paid(self):
        self.observed['account_kind'] = 'fresh'
        errors = self.check_state('returning-paid')
        self.assertIn('entitlement tier mismatch', errors)
        self.assertIn('stripe subscription mismatch', errors)
        self.assertIn('observation mismatch: account_kind', errors)

    def test_earlier_test_purchase_invalidates_free_walk(self):
        self.observed['sources']['entitlement']['tier'] = 'paid'
        self.observed['sources']['stripe']['active'] = True
        self.assertIn('entitlement tier mismatch', self.check_state())

    def test_new_signup_is_not_an_onboarded_signed_in_free_link_scenario(self):
        self.observed['account_kind'] = 'fresh'
        self.observed['route'] = '/signup'
        self.observed['sources']['runtime']['signed_in'] = False
        self.observed['sources']['runtime']['onboarding_complete'] = False
        self.observed['sources']['backend']['state']['profile_ready'] = False
        errors = self.check_state()
        self.assertIn('observation mismatch: account_kind', errors)
        self.assertIn('runtime is not at the expected step route', errors)
        self.assertIn('runtime signed-in state mismatch', errors)
        self.assertIn('runtime onboarding state mismatch', errors)
        self.assertIn('backend scenario state mismatch: profile_ready', errors)

    def test_entitlement_only_reset_leaves_provider_subscription(self):
        self.observed['sources']['stripe']['active'] = True
        self.assertEqual(self.check_state(), ['stripe subscription mismatch'])

    def test_next_step_can_navigate_away_from_the_initial_entry(self):
        self.table['signed-in-free']['steps']['step-3'] = {
            'route': '/member-results', 'state': {'search_saved': True}}
        self.observed.update(step='step-3', route='/member-results')
        self.observed['sources']['backend']['state']['search_saved'] = True
        errors = assert_preconditions(self.table, 'signed-in-free', self.observed,
                 account='fixture-a', step='step-3', revision='r2', started_at=START, now=NOW, require_observe=False)
        self.assertEqual(errors, [])
        self.observed['route'] = '/signup'
        self.assertIn('runtime is not at the expected step route', assert_preconditions(
            self.table, 'signed-in-free', self.observed, account='fixture-a', step='step-3',
            revision='r2', started_at=START, now=NOW))

    def test_first_step_cannot_replace_scenario_link_with_setup(self):
        self.table['signed-in-free']['steps']['step-2']['route'] = '/signup'
        self.observed['route'] = '/signup'
        self.assertIn('first step must start at the scenario entry', self.check_state())

    def test_no_entitlement_model_does_not_imply_completed_onboarding(self):
        self.table['signed-in-free'].update(tier=None, onboarding_complete=None)
        self.observed['sources']['entitlement'].update(not_applicable=True, absence_evidence='source: no tier model')
        self.observed['sources']['runtime'].pop('onboarding_complete')
        self.assertIn('onboarding completion or explicit absence is unproved', self.check_state())
        self.observed['sources']['runtime'].update(onboarding_not_applicable=True,
                            onboarding_absence_evidence='source/router: this app has no onboarding flow')
        self.assertEqual(self.check_state(), [])

    def test_physical_phone_entry_auth_keeps_prepared_existing_account(self):
        self.table['signed-in-free'].update(entry_auth=True, signed_in=False, onboarding_complete=None)
        self.observed['sources']['runtime'].update(signed_in=False, auth_gate=True, onboarding_complete=None)
        self.assertEqual(self.check_state(), [])
        self.observed['account_kind'] = 'fresh'
        self.assertIn('observation mismatch: account_kind', self.check_state())
        self.observed['account_kind'] = 'existing'
        self.observed['sources']['runtime']['auth_gate'] = False
        self.assertIn('runtime is not at the scenario entry authentication gate', self.check_state())

    def test_skipped_mirror_and_unset_switch_stop_guest_checkout(self):
        self.observed.update(account_kind='fresh', mirror='skipped', switches={})
        self.observed['sources']['runtime']['signed_in'] = False
        self.observed['sources']['runtime']['onboarding_complete'] = False
        self.observed['sources']['backend']['state']['profile_ready'] = False
        errors = self.check_state('guest')
        self.assertIn('production switch mirror failed or skipped', errors)
        self.assertIn('required switch missing or wrong: PAYWALL', errors)

    def test_matching_free_paid_and_guest_controls_pass(self):
        self.assertEqual(self.check_state(), [])
        self.observed['account_kind'] = 'fresh'
        self.observed['sources']['runtime']['signed_in'] = False
        self.observed['sources']['runtime']['onboarding_complete'] = False
        self.observed['sources']['backend']['state']['profile_ready'] = False
        self.assertEqual(self.check_state('guest'), [])
        self.observed['account_kind'] = 'existing'
        self.observed['sources']['runtime']['signed_in'] = True
        self.observed['sources']['runtime']['onboarding_complete'] = True
        self.observed['sources']['backend']['state']['profile_ready'] = True
        self.observed['sources']['entitlement']['tier'] = 'paid'
        self.observed['sources']['stripe']['active'] = True
        self.assertEqual(self.check_state('returning-paid'), [])

    def test_reused_observation_before_mutation_or_new_step_fails(self):
        for name in self.observed['sources']:
            with self.subTest(source=name):
                saved = copy.deepcopy(self.observed['sources'][name])
                self.observed['sources'][name]['revision'] = 'r1'
                self.assertIn(name + ' missing or mismatched revision', self.check_state())
                self.observed['sources'][name] = copy.deepcopy(saved)
                self.observed['sources'][name]['observed_at'] = (NOW - dt.timedelta(minutes=1)).isoformat()
                self.assertIn(name + ' was not re-read for this step', self.check_state())
                self.observed['sources'][name] = saved
        self.assertEqual(self.check_state(), [])
        self.observed['step'] = 'step-1'
        self.assertIn('observation mismatch: step', self.check_state())

    def test_missing_wrong_account_incomplete_and_live_provider_fail(self):
        for field, wrong in [('account', 'another-fixture'), ('environment', 'production'),
                             ('complete', False), ('test_mode', False), ('active', 'false')]:
            with self.subTest(field=field):
                saved = copy.deepcopy(self.observed['sources']['stripe'])
                self.observed['sources']['stripe'][field] = wrong
                self.assertTrue(self.check_state())
                self.observed['sources']['stripe'] = saved
        del self.observed['sources']['stripe']
        self.assertTrue(self.check_state())

    def test_revenuecat_is_required_when_scenario_names_it(self):
        self.table['signed-in-free']['revenuecat_active'] = False
        self.assertTrue(self.check_state())
        self.observed['sources']['revenuecat'] = copy.deepcopy(self.observed['sources']['stripe'])
        self.assertEqual(self.check_state(), [])
        self.observed['sources']['revenuecat']['active'] = True
        self.assertIn('revenuecat subscription mismatch', self.check_state())

    def test_required_switch_cannot_be_missing_unset_or_wrong_type(self):
        self.observed['switches']['PAYWALL'] = 1
        self.assertIn('required switch missing or wrong: PAYWALL', self.check_state())
        self.table['signed-in-free']['switches']['PAYWALL'] = None
        self.observed['switches'] = {}
        self.assertIn('table required switch cannot be unset: PAYWALL', self.check_state())

    def test_no_switch_scenario_needs_no_production_mirror(self):
        self.table['signed-in-free']['switches'] = {}
        self.observed['mirror'] = 'not-applicable'
        self.assertTrue(self.check_state())
        self.observed['sources']['runtime']['mirror_absence_evidence'] = 'source/settings: no scenario switches'
        self.assertEqual(self.check_state(), [])
        for mirror in ('skipped', 'failed', None):
            self.observed['mirror'] = mirror
            self.assertIn('production switch mirror failed or skipped', self.check_state())

    def test_no_billing_project_requires_explicit_provider_absence_evidence(self):
        self.table['signed-in-free'].update(tier=None, stripe_active=None)
        self.assertTrue(self.check_state())
        for name in ('entitlement', 'stripe'):
            self.observed['sources'][name].update(not_applicable=True,
                        absence_evidence='source/package: no billing or entitlement integration')
        self.assertEqual(self.check_state(), [])
        # A billing scenario cannot borrow the no-billing project's N/A evidence.
        self.table['signed-in-free']['stripe_active'] = False
        self.observed['sources']['stripe'].pop('active')
        self.assertIn('stripe subscription mismatch', self.check_state())

    def test_unknown_table_and_stale_future_preflights_fail(self):
        self.assertTrue(self.check_state('unknown'))
        for start in (NOW - dt.timedelta(minutes=6), NOW + dt.timedelta(seconds=1)):
            self.assertTrue(assert_preconditions(self.table, 'signed-in-free', self.observed,
                            account='fixture-a', step='step-2', revision='r2', started_at=start.isoformat(), now=NOW))

    def test_cli_returns_stop_with_no_account_value_for_bad_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'bad.json'
            path.write_text(json.dumps([]))
            run = subprocess.run([sys.executable, str(Path(__file__).with_name('scenario_preconditions.py')),
                                  '--table', str(path), '--scenario', 'guest', '--observation', str(path),
                                  '--account', 'private-fixture', '--step', '1', '--revision', 'r2',
                                  '--started-at', START], capture_output=True, text=True)
        self.assertEqual(run.returncode, 1)
        self.assertIn('STOP:', run.stderr)
        self.assertNotIn('private-fixture', run.stderr)


class ObservedRows(unittest.TestCase):
    """Only rows stamped by `observe` count; the agent cannot write its own proof."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        def reader(name, body):
            path = self.dir / (name + '.json')
            path.write_text(json.dumps(body))
            return {'argv': ['curl', '-s', 'file://' + str(path)]}
        base = dict(environment='test', complete=True)
        self.table = {'s': dict(
            tier='free', account_kind='existing', switches={}, stripe_active=None, state={'ready': True},
            entry='/e', signed_in=True, onboarding_complete=True, steps={'one': {'route': '/e'}},
            reads={
                'runtime': reader('runtime', dict(base, signed_in=True, onboarding_complete=True, route='/e',
                          mirror='not-applicable', mirror_absence_evidence='no switches', switches={},
                          account_kind='existing')),
                'backend': reader('backend', dict(base, state={'ready': True})),
                'entitlement': reader('entitlement', dict(base, tier='free')),
                'stripe': {'not_applicable': True, 'absence_evidence': 'src: no billing'},
            })}
        self.tpath = self.dir / 'table.json'
        self.tpath.write_text(json.dumps(self.table))

    def observe(self):
        return sp.observe(self.table, 's', account='a', step='one', revision='r1')

    def check(self, observed, table=None):
        return assert_preconditions(table or self.table, 's', observed, account='a', step='one', revision='r1',
                                    started_at=(dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30)).isoformat())

    def test_observed_rows_pass_and_agent_written_rows_fail(self):
        observed = self.observe()
        self.assertEqual(self.check(observed), [])
        forged = copy.deepcopy(observed)
        for source in forged['sources'].values():
            source.pop('observe')
        errors = self.check(forged)
        self.assertTrue(any(e.startswith('runtime was not stamped by observe') for e in errors), errors)
        self.assertTrue(any(e.startswith('entitlement was not stamped by observe') for e in errors), errors)

    def test_edited_or_restamped_values_fail_the_output_hash(self):
        observed = self.observe()
        observed['sources']['entitlement']['tier'] = 'paid'
        self.table['s']['tier'] = 'paid'
        self.assertIn('entitlement read hash does not match its stamped output', self.check(observed))
        observed = self.observe()
        observed['sources']['backend']['observed_at'] = '2099-01-01T00:00:00+00:00'
        self.assertTrue(self.check(observed))

    def test_swapped_read_command_fails_against_the_table_declaration(self):
        observed = self.observe()
        self.table['s']['reads']['entitlement']['argv'][1] = '-sS'
        self.assertIn('entitlement read is not the one the table declares', self.check(observed))

    def test_top_level_route_must_match_the_stamped_runtime_read(self):
        observed = self.observe()
        observed['route'] = '/elsewhere'
        self.table['s']['entry'] = '/elsewhere'
        self.table['s']['steps']['one']['route'] = '/elsewhere'
        self.assertIn('observation route differs from the stamped runtime read', self.check(observed))

    def test_not_applicable_comes_only_from_the_table(self):
        observed = self.observe()
        self.assertTrue(observed['sources']['stripe']['not_applicable'])
        self.table['s']['stripe_active'] = False
        self.assertTrue(self.check(observed))
        # An agent-added N/A flag on a read source, or a table row with no declaration, stops.
        observed = self.observe()
        observed['sources']['entitlement'].update(not_applicable=True, absence_evidence='x')
        self.assertTrue(self.check(observed))
        del self.table['s']['reads']['stripe']
        with self.assertRaises(ValueError):
            self.observe()

    def test_reads_that_could_write_are_refused_and_never_run(self):
        marker = self.dir / 'ran'
        for argv in (['sh', '-c', 'touch ' + str(marker)], ['touch', str(marker)], ['stripe', 'customers', 'delete', 'x'],
                     ['curl', '-X', 'POST', 'http://x'], ['curl', '-d', 'a=b', 'http://x'], ['cat', 'get', 'x'], [], 'curl x',
                     ['gh', 'api', '-X', 'DELETE', '/x'], ['env', 'list', 'x'], ['python3', 'get', 'x']):
            self.table['s']['reads']['backend'] = {'argv': argv}
            with self.assertRaises(ValueError, msg=str(argv)):
                self.observe()
        self.assertFalse(marker.exists())

    def test_read_output_must_be_a_json_object(self):
        (self.dir / 'backend.json').write_text('not json')
        with self.assertRaises(ValueError):
            self.observe()

    def test_cli_observe_writes_a_passing_observation_and_never_prints_output(self):
        out = self.dir / 'obs.json'
        script = str(Path(__file__).with_name('scenario_preconditions.py'))
        run = subprocess.run([sys.executable, script, 'observe', '--table', str(self.tpath), '--scenario', 's',
                              '--account', 'a', '--step', 'one', '--revision', 'r1', '--out', str(out)],
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn('free', run.stdout + run.stderr)
        run = subprocess.run([sys.executable, script, '--table', str(self.tpath), '--scenario', 's',
                              '--observation', str(out), '--account', 'a', '--step', 'one', '--revision', 'r1',
                              '--started-at', (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30)).isoformat()],
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        forged = json.loads(out.read_text())
        forged['sources']['runtime'].pop('observe')
        out.write_text(json.dumps(forged))
        run = subprocess.run([sys.executable, script, '--table', str(self.tpath), '--scenario', 's',
                              '--observation', str(out), '--account', 'a', '--step', 'one', '--revision', 'r1',
                              '--started-at', (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30)).isoformat()],
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 1)


if __name__ == '__main__':
    unittest.main()
