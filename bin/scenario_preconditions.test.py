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
                                    revision='r2', started_at=START, now=NOW)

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
                 account='fixture-a', step='step-3', revision='r2', started_at=START, now=NOW)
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


if __name__ == '__main__':
    unittest.main()
