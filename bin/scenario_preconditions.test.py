#!/usr/bin/env python3
"""Replay wrong-tier, reused-account, split-reset and missing-mirror handoffs offline."""
import contextlib
import copy
import datetime as dt
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from unittest.mock import patch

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


class WalkBriefing(unittest.TestCase):
    """28 Dec 2026: a walk opened without a word on what was new, and step 8 asked for the test card he had typed in step 5."""
    LINES = '**New:** the shed can be painted.\n**Today → new:** a grey wall → a colour of his choice ([picture](https://example.com/shed.png))\n**You judge:** whether the colours are clear.\n\n'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = Path(self.tmp.name)
        self.table = self.cwd / 'table.json'
        self.briefing = dict(new='the shed can be painted', today='a grey wall', then='a colour of his choice', look='https://example.com/shed.png', judge='whether the colours are clear')
        environment = patch.dict(os.environ, AGENT_ROLE='', AGENT_ORCHESTRATOR_LOG=str(self.cwd / 'log.jsonl'))
        environment.start()
        self.addCleanup(environment.stop)

    def begin(self, scenario='shed'):
        self.table.write_text(json.dumps({'shed': dict(briefing=self.briefing), 'fence': dict(briefing=self.briefing)}))
        sp.begin_walk(self.cwd, 'chat', self.table, scenario)

    def step(self, number, does, sees, lead=''):
        return f'{lead}**Step {number} of 9 · the shed**\n- **Do:** {does}\n- **Expect:** {sees}\n\nReply `done`.'

    def stop(self, message, session='chat'):
        payload=dict(last_assistant_message=message, session_id=session, cwd=str(self.cwd))
        active=sp.walk_context_path(self.cwd,session).exists() or (sp.step_of(message)[0] and os.environ.get('AGENT_ROLE')=='reviewer')
        try:
            packet=json.loads(sp.handoff_packet_path(self.cwd,session).read_text())
            again=packet.get('again','') if packet.get('message_sha256')==sp.message_digest(message) else ''
        except (OSError,ValueError):
            again=''
        reason=sp.walk_reason(self.cwd,session,message,again=again) if active else ''
        self.assertIsNone(sp.record_step(payload))
        return reason

    def test_a_walk_is_registered_only_with_its_whole_briefing(self):
        for name in self.briefing:
            with self.subTest(name), patch.dict(self.briefing, {name: ' '}), self.assertRaisesRegex(ValueError, name):
                self.begin()
        with patch.dict(self.briefing, look='/no/such/picture.png'), self.assertRaises(ValueError):
            self.begin()
        self.table.write_text(json.dumps({'shed': dict(briefing=self.briefing)}))
        out = io.StringIO()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.cwd)
        with contextlib.redirect_stdout(out):
            self.assertEqual(sp.main(['begin-walk', '--session-id', 'chat', '--table', str(self.table), '--scenario', 'shed']), 0)
        lines = out.getvalue().split('step 1:\n')[1]
        self.assertEqual(self.stop(self.step(1, 'paint the wall', 'a red wall', lines + '\n')), '', 'the printed lines are the briefing')

    def test_the_first_step_without_its_briefing_is_held_and_later_steps_need_none(self):
        self.begin()
        first = self.step(1, 'tap "No thanks" under the invitation', 'the invitation closes')
        for lacking, label in ((first, '**New:**'), (self.LINES.replace('([picture](https://example.com/shed.png))', '') + first, '**Today → new:**'),
                               (self.LINES.replace('You judge', 'So') + first, '**You judge:**')):
            self.assertIn(label, self.stop(lacking))
        self.assertEqual(self.stop(self.LINES + first), '')
        self.assertEqual(self.stop(self.step(2, 'open the paint drawer', 'six colours')), '')
        self.assertIn('**New:**', self.stop(first), 'the next walk begins with its own')

    def test_the_same_action_with_the_same_result_is_never_asked_twice(self):
        self.begin()
        card = 'tap "Update card", then Wallet, "Add payment method", Card. Type `4242 4242 4242 4242`, date `12/34`, code `123`.'
        self.stop(self.step(1, 'tap "Upgrade"', 'in red, "Your bank declined this card."', self.LINES))
        self.assertEqual(self.stop(self.step(2, card, 'a check mark, then Visa 4242 in the list. Close that tab.')), '')
        self.assertEqual(self.stop(self.step(2, card, 'a check mark, then Visa 4242 in the list. Close that tab.')), '', 'sent again after a failure')
        self.assertEqual(self.stop(self.step(3, 'tap "Upgrade" once more', '"You have the plan", and the price paid today')), '', 'another result')
        self.assertEqual(self.stop(self.step(4, 'tap "Accept invitation"', 'in red, "Your bank declined this card."')), '', 'another action')
        self.begin('fence')
        self.assertIn('already did this in step 2', self.stop(self.step(5, card.replace('then Wallet', 'and Wallet'), 'Visa 4242 in the list. Close that tab.')), 'also for the next scenario of the walk')
        for number, same in enumerate((card.replace(', code `123`', ''), card.replace('4242 4242 4242 4242', '4242424242424242'), 'for the 2nd offer: ' + card), 6):
            self.assertIn('already did this in step 2', self.stop(self.step(number, same, 'Visa 4242 in the list. Close that tab.')), same)
        self.assertEqual(self.stop(self.step(9, card.replace('4242 4242 4242 4242', '4000 0000 0000 0002'), 'Visa 4242 in the list. Close that tab.')), '', 'another card')
        sp.end_walk(self.cwd, 'chat')
        self.begin()
        self.assertEqual(self.stop(self.step(5, card, 'Visa 4242 in the list.')).count('already'), 0)

    def test_a_second_scenario_that_counts_from_one_again_still_remembers(self):
        self.begin()
        self.stop(self.step(1, 'open the shop', 'the shelf', self.LINES))
        self.stop(self.step(2, 'type the test card 4242', 'Visa 4242 in the list'))
        self.begin('fence')
        self.assertEqual(self.stop(self.step(1, 'open the garden', 'the fence', self.LINES)), '')
        self.assertIn('already did this in step 2', self.stop(self.step(2, 'type the test card 4242', 'Visa 4242 in the list')))
        bare = '- **Do:** paint the north wall\n- **Expect:** a red wall'
        self.assertEqual([self.stop(bare), self.stop(bare)], ['', ''], 'no number: the same one again at once is the failed step')
        self.stop(self.step(3, 'open the drawer', 'six colours'))
        self.assertIn('an earlier step', self.stop(bare))

    def test_other_values_or_another_result_make_another_step(self):
        for one, two in ((('sign in as free-a', 'the home page'), ('sign in as free-b', 'the home page')),
                         (('sign in as a@home.test', 'the home page'), ('sign in as b@home.test', 'the home page')),
                         (('type 10 in the amount field and tap Pay', 'the receipt'), ('type 0 in the amount field and tap Pay', 'the receipt')),
                         (('choose 5 seats and tap Pay', 'the receipt'), ('choose 7 seats and tap Pay', 'the receipt')),
                         (('tap Continue', 'the page with the address'), ('tap Continue', 'the page with the date')),
                         (('change the name to Bob and tap Save', 'saved'), ('change the mail and tap Save', 'saved'))):
            with self.subTest(two):
                sp.end_walk(self.cwd, 'chat')
                self.begin()
                self.stop(self.step(1, 'open the shop', 'the shelf', self.LINES))
                self.stop(self.step(2, *one))
                self.assertEqual(self.stop(self.step(3, *two)), '')
                self.assertIn('already did', self.stop(self.step(4, *one)))

    def test_a_step_he_must_do_again_passes_with_its_reason(self):
        self.begin()
        self.stop(self.step(1, 'open the shop', 'the shelf', self.LINES))
        self.stop(self.step(2, 'buy the red paint', 'the receipt'))
        again = self.step(4, 'buy the red paint', 'the receipt')
        self.assertIn('--again', sp.walk_reason(self.cwd, 'chat', again))
        self.assertEqual(sp.walk_reason(self.cwd, 'chat', again, again='the receipt was repaired'), '')
        packet = sp.handoff_packet_path(self.cwd, 'chat')
        packet.parent.mkdir(parents=True, exist_ok=True)
        packet.write_text(json.dumps(dict(again='the receipt was repaired', message_sha256=sp.message_digest(again))))
        self.assertEqual(self.stop(again), '', 'the end of the reply knows the reason of exactly this message')
        self.assertIn('already did', self.stop(self.step(6, 'buy the red paint', 'the receipt')))

    def test_the_check_before_sending_refuses_the_same_two(self):
        self.begin()
        self.assertIn('**New:**', sp.walk_reason(self.cwd, 'chat', self.step(1, 'paint the wall', 'a red wall')))
        self.assertFalse(sp.steps_path(self.cwd, 'chat').exists(), 'a draft is no step he did')

    def test_a_setup_outside_a_walk_and_another_chat_are_left_alone(self):
        first = self.step(1, 'authorize the connector', 'Connected')
        self.assertEqual(self.stop(first), '')
        self.begin()
        self.assertEqual(self.stop(first, session='other'), '')
        with patch.dict(os.environ, AGENT_ROLE='reviewer'):
            self.assertIn('**New:**', self.stop(first, session='other'), 'a Reviewer that forgot to register')
            self.assertEqual(self.stop('- **Do:** authorize the connector\n- **Expect:** Connected', session='third'), '', 'a setup it hands over')
        self.assertEqual(self.stop('The walk is over.'), '')

    def test_stop_records_the_step_without_any_feedback(self):
        import obligations
        self.begin()
        payload=dict(hook_event_name='Stop',session_id='chat',cwd=str(self.cwd),last_assistant_message=self.step(1,'paint the wall','a red wall'))
        with patch.dict(os.environ,AGENT_ROLE='reviewer',AGENT_DELEGATED_WORKER='0'), patch.object(obligations,'_root',return_value=self.cwd):
            self.assertEqual(obligations.hook(payload),'')
            self.assertEqual(obligations.hook(dict(payload,stop_hook_active=True)),'')
        self.assertEqual([json.loads(r)['fault'] for r in (self.cwd/'log.jsonl').read_text().splitlines() if '"walk-step"' in r],[1,1])





if __name__ == '__main__':
    unittest.main()
