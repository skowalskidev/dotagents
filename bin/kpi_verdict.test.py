#!/usr/bin/env python3
"""Acceptance replay for bin/kpi_verdict.py: the four corroborated verdicts of 18-19 Dec 2026.

Each case holds the raw per-arm inputs the workers read from production (product and ticket names
removed): dealt, buyers, net revenue, the platform's ad spend and arrivals on the same days, the renewal
assumption, and the revenue-per-dealt p from per-user rows where the readout printed one. The engine must
reach the decision that was taken on every platform and re-derive the reported p-values and LTV:CAC
from those inputs. Where it says more than the original answer (per-platform split, a named provider
mismatch, an inconsistent reported ratio, the sample still needed) the test pins that too.
"""
import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kpi_verdict as k  # noqa: E402

RENEW = {'rate': 0.27}  # first-year LTV = net x (1 + 27% renewal), the readouts' admin model rate
NA = 'n/a: re-run on enrollment purchase columns, within 1-9 buyers per arm; per-arm numbers not kept'


def arm(dealt, buyers, net, second=NA):
    return {'dealt': dealt, 'buyers': buyers, 'revenue': net, 'second': second}


def plat(control, challenger, spend, arrivals, **extra):
    return dict({'control': control, 'challenger': challenger, 'spend': spend, 'arrivals': arrivals}, **extra)


# Case 1: a higher first-year gift price (challenger) against the usual price, 50/50, about one day.
# Renewal at the list price for both arms. The payments provider's 14 live invoices matched the ledger
# one to one, so each arm's buyers and revenue have a second source; iPhone carries each buyer's payment.
INV = 'payments provider invoices, matched one to one'
GIFT = {'test': 'gift-price', 'state': 'split', 'days': 1, 'horizon_days': 14,
        'sources': {'stripe.read': 'read', 'app-store.read': 'read', 'slack.read': 'no message names this test'},
        'renewal': {'rate': 0.27, 'price': 99.99},
        'second_total': {'buyers': 14, 'revenue': 719.86, 'source': 'payments provider live invoices'},
        'platforms': {
            'web': plat(arm(74, 9, 449.91, {'buyers': 9, 'revenue': 449.91, 'source': INV}),
                        arm(79, 0, 0.0, {'buyers': 0, 'revenue': 0.0, 'source': INV}), 3256, 1184),
            'iphone': plat(dict(arm(79, 2, 99.98, {'buyers': 2, 'revenue': 99.98, 'source': INV}), amounts=[49.99, 49.99]),
                           dict(arm(78, 3, 169.97, {'buyers': 3, 'revenue': 169.97, 'source': INV}),
                                amounts=[69.99, 49.99, 49.99]), 2382, 283)}}
for _arms in GIFT['platforms'].values():
    for _side in ('control', 'challenger'):
        _arms[_side]['seen'] = f'shots/{_side}.png'

# Case 3: asking for email on the express pay sheet, web only, ran 50/50 for 9 days, switch now 0.
# LTV per buyer as reported (net + 27% of the yearly share); CAC is the web spend over web viewers.
PAY_EMAIL = {'test': 'pay-sheet-email', 'state': '0', 'challenger_on': False, 'pay_feature': True,
             'platforms': {'web': {
                 'spend': 28889, 'arrivals': 3572, 'rev_p': 0.24,
                 'control': {'dealt': 1806, 'buyers': 136, 'revenue': 6.35 * 1806, 'ltv': 105 * 136,
                             'second': {'buyers': 127, 'source': 'payments provider first charges matched'}},
                 'challenger': {'dealt': 1670, 'buyers': 115, 'revenue': 5.35 * 1670, 'ltv': 99 * 115,
                                'second': {'buyers': 103, 'source': 'payments provider first charges matched'}}}}}

# Case 4: an offer-page layout test at 50/50 that dealt nobody; every page opened was a closed offer.
ZERO_DEALT = {'test': 'offer-pay-spot', 'state': 'split', 'eligible': 0,
              'eligible_note': '24 page opens, all after both offers closed',
              'platforms': {'all': {'control': {'dealt': 0, 'buyers': 0}, 'challenger': {'dealt': 0, 'buyers': 0}}}}


def review(test, days, horizon, platforms, **extra):
    return dict({'test': test, 'state': 'split', 'days': days, 'horizon_days': horizon, 'renewal': RENEW,
                 'platforms': platforms}, **extra)


STORY_CONTROL = {'iphone': arm(398, 35, 3375), 'web': arm(776, 65, 4724)}

# Case 2: the eleven-test review, one case per test (window = switch on to 18 Dec 17:00 UTC).
REVIEW = {
    'allowance-copy': (review('allowance-copy', 22, 21, {
        'iphone': plat(arm(1828, 213, 19280), arm(1704, 217, 20072), 42599, 4618),
        'web': plat(arm(3539, 385, 28257), arm(3556, 389, 29030), 72965, 24723)},
        inconclusive_default='control'), {'iphone': 'lock in control', 'web': 'lock in control'}),
    'quiz-look': (review('quiz-look', 4, 14, {
        'iphone': plat(arm(516, 42, 3775), arm(541, 45, 4385), 9549, 1109, rev_p=0.65),
        'web': plat(arm(2107, 66, 4889), arm(2081, 62, 4689), 13747, 5121)}),
        {'iphone': 'keep (too small)', 'web': 'keep (too small)'}),
    'story-paywall': (review('story-paywall', 3, 14, {
        'iphone': plat(STORY_CONTROL['iphone'], arm(320, 31, 3065), 7090, 836),
        'web': plat(STORY_CONTROL['web'], arm(596, 53, 4084), 10667, 3983, rev_p=0.54)}, comparisons=2),
        {'iphone': 'keep (too small)', 'web': 'keep (too small)'}),
    'story-start': (review('story-start', 3, 14, {
        'iphone': plat(STORY_CONTROL['iphone'], arm(83, 11, 855), 7090, 836, rev_p=0.62),
        'web': plat(STORY_CONTROL['web'], arm(183, 10, 805), 10667, 3983, rev_p=0.31)}, comparisons=2),
        {'iphone': 'keep (too small)', 'web': 'keep (too small)'}),
    'upgrade-dismiss': (review('upgrade-dismiss', 7, 14, {
        'iphone': plat(arm(570, 27, 2348), arm(625, 40, 3470), 16383, 1802),
        'web': plat(arm(1016, 39, 3164), arm(971, 34, 3879), 22383, 8071, rev_p=0.38)}),
        {'iphone': 'keep (too small)', 'web': 'keep (too small)'}),
    'upgrade-bar-holdout': (review('upgrade-bar-holdout', 7, 28, {
        'all': {'control': arm(2702, 94, 2.93 * 2702), 'challenger': arm(292, 10, 2.35 * 292), 'rev_p': 0.54}}),
        {'all': 'keep (too small)'}),
    'plus-reason': (review('plus-reason', 1, 14, {
        'all': {'control': arm(25, 4, 0.0), 'challenger': arm(26, 8, 0.0)}}), {'all': 'keep (too small)'}),
    'price-test': ({'test': 'price-test', 'state': '100', 'platforms': {'all': {}}}, {'all': 'lock in as running'}),
    'second-chance-split': ({'test': 'second-chance-split', 'registry': 'stopped', 'platforms': {'all': {}}},
                            {'all': 'delete'}),
    'one-paywall': ({'test': 'one-paywall', 'registry': 'paused', 'platforms': {'all': {}}}, {'all': 'delete'}),
    'offer-pay-spot-at-review': ({'test': 'offer-pay-spot', 'state': 'split', 'platforms': {
        'all': {'control': {'dealt': 0, 'buyers': 0}, 'challenger': {'dealt': 0, 'buyers': 0}}}},
        {'all': 'investigate'}),
    'gift-price': (GIFT, {'web': 'revert', 'iphone': 'keep (too small)'}),
}

# Fisher p on buyers/dealt as scipy.stats.fisher_exact 1.18 computes it (cross-checked 2026-12-19),
# and the reported 2-decimal values the engine must land within rounding of.
SCIPY_P = {('gift-price', 'web'): 0.0011, ('pay-sheet-email', 'web'): 0.4714, ('allowance-copy', 'iphone'): 0.3284}
REPORTED_P = {('gift-price', 'iphone'): 0.68, ('quiz-look', 'web'): 0.79, ('quiz-look', 'iphone'): 1.0,
              ('upgrade-dismiss', 'iphone'): 0.26, ('upgrade-dismiss', 'web'): 0.72, ('plus-reason', 'all'): 0.32,
              ('upgrade-bar-holdout', 'all'): 1.0, ('allowance-copy', 'web'): 0.94,
              ('story-start', 'iphone'): 0.22, ('story-start', 'web'): 0.22}
# LTV:CAC as the raw readout printed it, re-derived here from net revenue, renewal, spend and arrivals.
REPORTED_LTV_CAC = {('allowance-copy', 'iphone'): (1.45, 1.62), ('allowance-copy', 'web'): (3.44, 3.51),
                    ('quiz-look', 'iphone'): (1.08, 1.20), ('quiz-look', 'web'): (1.10, 1.07),
                    ('story-paywall', 'iphone'): (1.27, 1.43), ('story-paywall', 'web'): (2.89, 3.25),
                    ('upgrade-dismiss', 'iphone'): (0.58, 0.78), ('upgrade-dismiss', 'web'): (1.43, 1.83),
                    ('gift-price', 'iphone'): (0.23, 0.38), ('gift-price', 'web'): (3.40, 0.0)}


def verdicts(case):
    return {p: r['verdict'] for p, r in k.judge(case)['platforms'].items()}


class Replay(unittest.TestCase):
    def test_case1_gift_price_reverts_web_and_keeps_iphone(self):
        out = k.judge(GIFT)
        self.assertEqual(verdicts(GIFT), {'web': 'revert', 'iphone': 'keep (too small)'})
        self.assertIn('0/79 vs 9/74', out['platforms']['web']['deciding'])
        self.assertEqual(out['platforms']['iphone']['p_basis'], 'LTV per dealt')
        self.assertGreater(out['platforms']['iphone']['p'], 0.3)
        # beat: the first answer reverted both platforms; the engine splits them on a per-user LTV test
        self.assertIsNone(out['platforms']['iphone']['n_per_arm_needed'])
        self.assertTrue(out['corroborated'], out['gaps'] + out['mismatches'])

    def test_case2_eleven_test_review_matches_every_row(self):
        for name, (case, expected) in REVIEW.items():
            self.assertEqual(verdicts(case), expected, name)

    def test_case2_review_without_kept_second_derivations_is_held(self):
        out = k.judge(REVIEW['allowance-copy'][0])
        self.assertFalse(out['corroborated'])
        self.assertIn('hold', out)

    def test_case3_pay_sheet_email_stays_off_and_names_what_did_not_reconcile(self):
        out = k.judge(PAY_EMAIL)
        web = out['platforms']['web']
        self.assertEqual(web['verdict'], 'keep off')
        self.assertIn('not significant', web['deciding'])
        self.assertAlmostEqual(web['ci_pts'][0], -2.36, delta=0.1)
        self.assertAlmostEqual(web['ci_pts'][1], 1.08, delta=0.1)
        # beat: the reported 0.77 vs 0.94 does not follow from its own LTV per buyer and CAC inputs
        self.assertEqual((web['challenger']['ltv_cac'], web['control']['ltv_cac']), (0.84, 0.98))
        # and the provider match left buyers unmatched on both arms: named, and the verdict is held
        self.assertEqual(len(out['mismatches']), 2)
        self.assertFalse(out['corroborated'])

    def test_case4_zero_dealt_with_closed_offers_is_expected(self):
        self.assertEqual(verdicts(ZERO_DEALT), {'all': 'expected'})
        self.assertEqual(verdicts(dict(ZERO_DEALT, eligible=24)), {'all': 'investigate'})

    def test_p_values_and_ltv_to_cac_rederive_from_raw_inputs(self):
        cases = {c['test']: c for c, _ in REVIEW.values()}
        cases['pay-sheet-email'] = PAY_EMAIL
        for (test, platform), p in SCIPY_P.items():
            self.assertAlmostEqual(k.judge(cases[test])['platforms'][platform]['paid_p'], p, delta=0.0001, msg=test)
        for (test, platform), p in REPORTED_P.items():
            self.assertAlmostEqual(k.judge(cases[test])['platforms'][platform]['paid_p'], p, delta=0.006, msg=test)
        for (test, platform), (ctl, chg) in REPORTED_LTV_CAC.items():
            res = k.judge(cases[test])['platforms'][platform]
            self.assertAlmostEqual(res['control']['ltv_cac'], ctl, delta=0.011, msg=f'{test} {platform}')
            self.assertAlmostEqual(res['challenger']['ltv_cac'], chg, delta=0.011, msg=f'{test} {platform}')


class Rules(unittest.TestCase):
    """The judges' counter-examples, 19 Dec 2026: each one once returned the wrong call."""

    def two(self, ctl, chg, extra=None, **case):
        base = {'test': 't', 'days': 22, 'horizon_days': 21}
        base.update(case)
        p = {side: {'dealt': a[0], 'buyers': a[1], 'revenue': a[2], 'second': {'buyers': a[1], 'source': 'x'}}
             for side, a in (('control', ctl), ('challenger', chg))}
        p.update(extra or {})
        base['platforms'] = {'web': p}
        return k.judge(base)['platforms']['web']

    def test_a_losing_arm_at_100_percent_is_reverted(self):
        self.assertEqual(self.two((1000, 100, 5000), (1000, 50, 2500), state='100')['verdict'], 'revert')

    def test_a_price_raise_with_equal_conversion_needs_the_revenue_test(self):
        res = self.two((1000, 100, 5000), (1000, 100, 10000))
        self.assertNotIn('lock in control', res['verdict'])
        out = k.judge({'test': 't', 'days': 22, 'horizon_days': 21, 'second_total': {'buyers': 200},
                       'platforms': {'web': {'control': {'dealt': 1000, 'buyers': 100, 'revenue': 5000},
                                             'challenger': {'dealt': 1000, 'buyers': 100, 'revenue': 10000},
                                             'rev_p': 0.001}}})
        self.assertEqual(out['platforms']['web']['verdict'], 'lock in challenger')
        self.assertTrue(any('rev_p' in g for g in k.judge(dict(out, platforms={'web': {
            'control': {'dealt': 1000, 'buyers': 100, 'revenue': 5000},
            'challenger': {'dealt': 1000, 'buyers': 100, 'revenue': 10000}}}))['gaps']))

    def test_a_revenue_p_never_decides_an_ltv_direction(self):
        res = self.two((1000, 100, 1000), (1000, 90, 1800), extra={'rev_p': 0.00009},
                       renewal={'rate': 1, 'price': 100})
        self.assertEqual(res['verdict'], 'keep (conflict)')

    def test_arm_cac_counts_in_a_pay_feature_rollout(self):
        res = self.two((1000, 100, 10000), (1000, 101, 10100), pay_feature=True, challenger_on=False,
                       extra={'control': {'dealt': 1000, 'buyers': 100, 'revenue': 10000, 'cac_per_dealt': 2,
                                          'second': {'buyers': 100}},
                              'challenger': {'dealt': 1000, 'buyers': 101, 'revenue': 10100, 'cac_per_dealt': 4,
                                             'second': {'buyers': 101}}})
        self.assertTrue(res['verdict'].startswith('hold'), res['verdict'])  # never 'turn on' on worse LTV:CAC

    def test_per_arm_cac_reversing_the_tested_direction_is_a_conflict(self):
        res = self.two((1000, 100, 10000), (1000, 105, 20000),
                       extra={'ltv_p': 0.001,
                              'control': {'dealt': 1000, 'buyers': 100, 'revenue': 10000, 'cac_per_dealt': 2,
                                          'second': {'buyers': 100}},
                              'challenger': {'dealt': 1000, 'buyers': 105, 'revenue': 20000, 'cac_per_dealt': 5,
                                             'second': {'buyers': 105}}})
        self.assertTrue(res['verdict'].startswith('hold'), res['verdict'])  # an LTV p never decides LTV:CAC

    def test_a_running_switch_or_stopped_test_with_one_arm_dealing_keeps_its_rule(self):
        self.assertEqual(self.two((0, 0, 0), (1000, 100, 5000), state='100')['verdict'], 'lock in as running')
        self.assertEqual(self.two((1000, 100, 5000), (0, 0, 0), state='0')['verdict'], 'lock in as running')
        self.assertEqual(self.two((1000, 100, 5000), (0, 0, 0), registry='stopped')['verdict'], 'delete')

    def test_sparse_purchases_use_the_exact_test_at_any_volume(self):
        self.assertAlmostEqual(k.fisher_two_sided(4, 11000, 0, 11000), 0.125, delta=0.001)
        self.assertEqual(self.two((11000, 0, 0), (11000, 4, 400), days=1, horizon_days=14)['verdict'], 'keep (too small)')

    def test_conversion_significance_never_decides_ltv_to_cac_across_arm_cac(self):
        res = self.two((1000, 100, 10000), (1000, 150, 15000),
                       extra={'control': {'dealt': 1000, 'buyers': 100, 'revenue': 10000, 'cac_per_dealt': 2,
                                          'second': {'buyers': 100, 'revenue': 10000}},
                              'challenger': {'dealt': 1000, 'buyers': 150, 'revenue': 15000, 'cac_per_dealt': 2.99,
                                             'second': {'buyers': 150, 'revenue': 15000}}})
        self.assertTrue(res['verdict'].startswith('hold'), res['verdict'])

    def test_the_permutation_test_decides_and_never_tests_receipts_against_supplied_ltv(self):
        def amounts_case(ctl_amount, chg_amount, **extra):
            arms = {side: dict({'dealt': 1000, 'buyers': 100, 'revenue': 100 * amt, 'amounts': [amt] * 100,
                                'second': {'buyers': 100, 'revenue': 100 * amt}}, **extra.get(side, {}))
                    for side, amt in (('control', ctl_amount), ('challenger', chg_amount))}
            return k.judge({'test': 't', 'days': 22, 'horizon_days': 21, 'platforms': {'web': arms}})['platforms']['web']
        res = amounts_case(50, 100)
        self.assertEqual(res['p_basis'], 'LTV per dealt')
        self.assertLess(res['p'], 0.001)
        self.assertEqual(res['verdict'], 'lock in challenger')
        same = amounts_case(100, 100)
        self.assertGreater(same['p'], 0.9)
        supplied = amounts_case(50, 100, control={'ltv': 11000}, challenger={'ltv': 10900})
        self.assertTrue(supplied['verdict'].startswith('hold'), supplied['verdict'])

    def test_a_revenue_verdict_needs_a_revenue_second_source(self):
        out = k.judge({'test': 't', 'days': 22, 'horizon_days': 21, 'platforms': {'web': {
            'rev_p': 0.001,
            'control': {'dealt': 1000, 'buyers': 100, 'revenue': 5000, 'second': {'buyers': 100}},
            'challenger': {'dealt': 1000, 'buyers': 100, 'revenue': 10000, 'second': {'buyers': 100}}}}})
        self.assertFalse(out['corroborated'])
        self.assertIsNone(out['platforms']['web']['n_per_arm_needed'])

    def test_amounts_must_cover_every_buyer(self):
        with self.assertRaises(ValueError):
            k.permutation_p({'dealt': 10, 'buyers': 2, 'amounts': [5.0]},
                            {'dealt': 10, 'buyers': 1, 'amounts': [5.0]}, None)

    def test_a_paused_split_with_one_arm_dealing_is_investigated(self):
        res = self.two((1000, 100, 5000), (0, 0, 0), registry='paused', eligible=1000)
        self.assertEqual(res['verdict'], 'investigate')

    def test_the_conflict_check_uses_the_exact_paid_p(self):
        res = self.two((32, 13, 130), (32, 5, 10000), extra={'rev_p': 0.03})
        self.assertEqual(res['verdict'], 'keep (conflict)')

    def test_a_supplied_revenue_test_is_used_even_when_payers_pay_alike(self):
        res = self.two((1000, 50, 5000), (1000, 75, 7500), extra={'rev_p': 0.445})
        self.assertNotEqual(res['verdict'], 'lock in challenger')

    def test_the_cutoff_uses_the_exact_p_not_the_rounded_one(self):
        self.assertLess(k.fisher_two_sided(5, 32, 13, 32), 0.05)
        self.assertNotEqual(self.two((32, 13, 13 * 50), (32, 5, 5 * 50), state='split')['verdict'], 'lock in control')

    def test_ci_matches_statsmodels_newcomb(self):
        # statsmodels confint_proportions_2indep(method='newcomb', compare='diff'), 0.14, 2026-12-19
        self.assertEqual(k.diff_ci(115, 1670, 136, 1806), (-2.37, 1.09))
        self.assertEqual(k.diff_ci(0, 79, 9, 74), (-21.53, -4.87))
        self.assertEqual(k.diff_ci(0, 20, 0, 20), (-16.11, 16.11))

    def test_zero_buyers_in_both_arms_is_not_certainty(self):
        lo, hi = k.diff_ci(0, 20, 0, 20)
        self.assertLess(lo, -10)
        self.assertGreater(hi, 10)

    def test_sample_needed_uses_the_adjusted_alpha(self):
        self.assertGreater(k.n_needed(0.10, 0.12, alpha=0.025), k.n_needed(0.10, 0.12))

    def test_a_paused_registry_does_not_delete_a_test_that_still_deals(self):
        res = self.two((1000, 100, 5000), (1000, 50, 2500), registry='paused')
        self.assertEqual(res['verdict'], 'revert')
        self.assertIn('refresh the registry', res['deciding'])

    def test_missing_or_empty_second_derivation_blocks_corroboration(self):
        for second in (None, {}, {'source': 'db'}, 'n/a: x'):
            arm_ = {'dealt': 10, 'buyers': 1, 'second': second}
            out = k.judge({'test': 't', 'days': 1, 'horizon_days': 14,
                           'platforms': {'web': {'control': arm_, 'challenger': dict(arm_, buyers=2)}}})
            self.assertFalse(out['corroborated'], second)
            self.assertEqual(sum('no second derivation' in g for g in out['gaps']), 2, second)

    def test_a_whole_test_total_never_replaces_per_arm_checks(self):
        case = dict(PAY_EMAIL, second_total={'buyers': 251})
        self.assertEqual(len(k.judge(case)['mismatches']), 2)

    def test_large_samples_answer_fast(self):
        import time
        start = time.monotonic()
        p = k.fisher_two_sided(10500, 100000, 10000, 100000)
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertLess(p, 0.001)

    def test_a_conversion_win_with_an_opposite_ltv_lean_is_a_conflict(self):
        res = Rules.two(self, (100000, 10000, 1000000), (100000, 10500, 1000000 * 1.0499 * 0.951))
        self.assertEqual(res['verdict'], 'keep (conflict)')

    def test_fisher_matches_scipy_reference_values(self):
        # scipy.stats.fisher_exact([[3, 1], [1, 3]]) -> 0.4857; [[8, 2], [1, 5]] -> 0.0350
        self.assertAlmostEqual(k.fisher_two_sided(3, 4, 1, 4), 0.4857, places=4)
        self.assertAlmostEqual(k.fisher_two_sided(8, 10, 1, 6), 0.0350, places=4)


# Case 5: why one day lost money, 2-15 Dec 2026 baseline against 18 Dec (Pacific days). Per day:
# payments-provider new sales, renewals, app-store revenue, disputes, ad spend; first-flow viewers,
# buyers and revenue per platform. The reviewer had split this swing by hand; "first day down" was false.
RAW = {'12-02': [4574.44, 503.96, 49.77, 34.99, 5792.22], '12-03': [4644.44, 1341.74, 0.0, 0.0, 5607.66],
       '12-04': [6371.52, 792.89, 0.0, 114.97, 4322.38], '12-05': [6329.26, 1403.99, 0.0, 99.99, 5379.74],
       '12-06': [5254.36, 1205.97, 0.0, 179.98, 6140.4], '12-07': [4404.41, 1002.41, 24.99, 0.0, 4681.18],
       '12-08': [5403.41, 3453.94, 0.0, 0.0, 4952.63], '12-09': [3874.53, 732.48, 0.0, 34.99, 5526.5],
       '12-10': [4379.48, 606.95, 199.98, 99.99, 5973.74], '12-11': [4551.44, 976.93, 34.99, 0.0, 5105.52],
       '12-12': [4287.51, 1337.01, 0.0, 318.96, 4628.56], '12-13': [4923.39, 1229.98, 0.0, 199.98, 5735.11],
       '12-14': [5769.35, 3008.08, 0.0, 318.99, 5540.18], '12-15': [5609.32, 1180.95, 107.73, 99.99, 5625.87],
       '12-16': [5484.33, 4021.44, 0.0, 0.0, 6491.76], '12-17': [5594.3, 2698.38, 0.0, 540.63, 5640.89],
       '12-18': [4114.48, 1455.68, 49.99, 49.99, 6593.25]}
LOSS_DAY = {
    'days': {d: dict(zip(k.MONEY, v)) for d, v in RAW.items()},
    'baseline': [f'12-{i:02d}' for i in range(2, 16)], 'target': '12-18',
    'platforms': {
        'iphone': {'baseline': {'viewers': 2361, 'buyers': 297, 'revenue': 26982, 'days': 14},
                   'target': {'viewers': 213, 'buyers': 16, 'revenue': 1585}},
        'web': {'baseline': {'viewers': 4314, 'buyers': 487, 'revenue': 36646, 'days': 14},
                'target': {'viewers': 318, 'buyers': 33, 'revenue': 2365}}},
    'named': [{'name': 'second-chance offer step halved after a merge', 'dollars': -320,
               'within': 'iphone conversion'}]}

# Case 6: a merge regression judged before/after: people shown a second-chance offer, 5 days before the
# merge (control) against 3 days after (challenger); a second source counts the same sales by payment date.
REGRESSION = {'test': 'offer-step-after-merge', 'state': '100', 'days': 3, 'horizon_days': 14,
              'renewal': {'rate': 0.27, 'price': 99.99},
              # one platform CAC over both windows: iPhone ad spend over its arrivals, same days
              'platforms': {'iphone': {'spend': 1800.0, 'arrivals': 904,
                  'control': {'dealt': 561, 'buyers': 41, 'revenue': 2049.59, 'amounts': [49.99] * 41,
                              'second': {'buyers': 50, 'revenue': 2499.50, 'source': 'ledger by payment date',
                                         'explained': 'payment-date window includes later buys'}},
                  'challenger': {'dealt': 343, 'buyers': 10, 'revenue': 519.90,
                                 'amounts': [49.99] * 9 + [69.99],
                                 'second': {'buyers': 18, 'revenue': 939.82, 'source': 'ledger by payment date',
                                            'explained': 'payment-date window includes later buys'}}}}}


class Decompose(unittest.TestCase):
    def test_loss_day_parts_sum_to_the_swing(self):
        out = k.decompose(LOSS_DAY)
        self.assertEqual(out['sum_check'], 'OK')
        self.assertAlmostEqual(out['swing'], -1955.74, places=1)
        self.assertAlmostEqual(out['target_net'], -1023.09, places=1)
        c = out['components']
        self.assertAlmostEqual(c['spend'], -1235.27, places=1)
        self.assertAlmostEqual(c['new sales: first flow'] + c['new sales: outside the first flow'], -912.44, places=1)
        self.assertAlmostEqual(c['new sales: outside the first flow'], -317.58, places=0)
        self.assertLess(out['platforms']['iphone']['conversion'], -900)
        self.assertGreater(out['platforms']['iphone']['traffic'], 400)
        self.assertEqual(out['named'][0]['dollars'], -320)

    def test_first_day_down_premise_is_tested(self):
        out = k.decompose(LOSS_DAY)
        self.assertEqual(out['losing_days'], ['12-02', '12-09', '12-10', '12-18'])
        self.assertFalse(out['target_is_first_loss'])

    def test_without_platforms_new_sales_stay_whole(self):
        out = k.decompose(dict(LOSS_DAY, platforms=None))
        self.assertAlmostEqual(out['components']['new sales'], -912.44, places=1)
        self.assertEqual(out['sum_check'], 'OK')

    def test_missing_day_is_refused(self):
        with self.assertRaises(ValueError):
            k.decompose(dict(LOSS_DAY, target='12-19'))

    def test_merge_regression_reverts_on_per_user_ltv(self):
        out = k.judge(REGRESSION)
        res = out['platforms']['iphone']
        self.assertTrue(out['corroborated'], out)
        self.assertEqual(res['verdict'], 'revert')
        self.assertEqual(res['p_basis'], 'LTV per dealt')
        self.assertLess(res['p'], 0.01)
        self.assertEqual(res['lead']['ltv_cac'], {'control': 2.83, 'challenger': 1.16})


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, AGENT_VERDICT_STATE=str(Path(self.tmp.name) / 'v.jsonl'))
        env.start()
        self.addCleanup(env.stop)

    def test_a_verdict_names_every_connector_and_shows_every_arm(self):
        self.assertTrue(k.checked(GIFT)['corroborated'])
        for sources in ({}, {'stripe.read': 'read'}, {'stripe.read': 'read', 'app-store.read': ''}):
            out = k.checked(dict(GIFT, sources=sources))
            self.assertFalse(out['corroborated'])
            self.assertTrue(any(g.startswith('sources') for g in out['gaps']), out['gaps'])
        unseen = json.loads(json.dumps(GIFT))
        del unseen['platforms']['web']['challenger']['seen']
        out = k.checked(unseen)
        self.assertEqual([g[:14] for g in out['gaps']], ['web challenger'])
        self.assertIn('hold', out)
        self.assertEqual(k.checked(ZERO_DEALT)['gaps'], k.judge(ZERO_DEALT)['gaps'], 'nobody was dealt: no arm to look at')

    def test_other_definitions_are_never_compared(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'AGENT_VERDICT_STATE': str(Path(folder) / 'v.jsonl')}):
            k.record(dict(GIFT, definitions='net per viewer'), today=dt.date(2026, 12, 18))
            for other in ('gross per viewer', None):
                out = k.compare(dict(GIFT, definitions=other))
                self.assertIn('NO', out['apples_to_apples'])
                self.assertEqual({v[:4] for v in out['platforms'].values()}, {'held'}, out)

    def test_record_prior_compare_outcome_and_score(self):
        day, defs = dt.date(2026, 12, 18), 'rev/dealt, LTV=net+27% x list renewal, CAC=spend/arrivals'
        row = k.record(dict(GIFT, definitions=defs, observe_days=7), today=day)
        self.assertEqual(k.prior('gift-price')['id'], row['id'])
        self.assertEqual(k.due(today=day), [])
        self.assertEqual([r['id'] for r in k.due(today=day + dt.timedelta(days=7))], [row['id']])
        # the same evidence after the losing price was switched off still confirms: winners are compared
        again = k.compare(dict(GIFT, definitions=defs, challenger_on=False))
        self.assertTrue(again['platforms']['web'].startswith('confirms'))
        self.assertTrue(again['platforms']['iphone'].startswith('too small'))
        self.assertIn('NO', k.compare(dict(GIFT, definitions='rev/viewer'))['apples_to_apples'])
        held = k.compare(dict(GIFT, definitions=defs, second_total={'buyers': 100}))
        self.assertTrue(held['platforms']['web'].startswith('held'))
        k.record(dict(GIFT, test='held-prior', definitions=defs, second_total={'buyers': 100}), today=day)
        after = k.compare(dict(GIFT, test='held-prior', definitions=defs))
        self.assertTrue(after['platforms']['web'].startswith('prior was held'), after)
        k.outcome(row['id'], 'confirmed', 'web sold at the usual price the next week')
        self.assertEqual(k.score(), {'scored': 1, 'confirmed': 1, 'accuracy': 1.0, 'contradicted': []})
        self.assertNotIn(row['id'], [r['id'] for r in k.due(today=day + dt.timedelta(days=30))])

    def test_ledger_failure_is_isolated_from_the_verdict(self):
        with patch.dict(os.environ, AGENT_VERDICT_STATE='/dev/null/verdicts.jsonl'):
            row = k.record(GIFT, today=dt.date(2026, 12, 18))
        self.assertEqual(row['result']['platforms']['web']['verdict'], 'revert')
        self.assertTrue(row['ledger'].startswith('unwritten'))


# Replays of the 19 Dec per-ad method errors (ledger-rerun). NYC-London: the first read counted 3 of 24
# tagged enrollment rows and cut the window at 16 Dec; the payment ledger holds 7 buyers and 2 upgrades,
# $897.95, on $776.03 since its 14 Dec launch (provider invoices matched to the cent).
NYC = {'renewal': {'rate': 0.27}, 'ads': {'anim_nyc_london': {
    'platform': 'web', 'launched': '2026-12-14', 'recent_from': '2026-12-16', 'buyer_source': 'payment_ledger',
    'spend': {'life': 776.03, 'recent': 621.0}, 'platform_value': {'life': 690.0, 'recent': 391.0},
    'last_touch': {'life': {'buyers': 7, 'upgrades': 2, 'net': 897.95},
                   'recent': {'buyers': 4, 'upgrades': 1, 'net': 499.0}},
    'first_touch': {'life': {'buyers': 5, 'upgrades': 2, 'net': 697.97},
                    'recent': {'buyers': 3, 'upgrades': 0, 'net': 398.98}}}}}

# Paris: "+57% in one day" read delivered spend; the budget-edit log shows +20% steps.
PARIS = {'edits': [{'at': '2026-12-16T17:12Z', 'old': 250, 'new': 300}, {'at': '2026-12-17T21:28Z', 'old': 300, 'new': 360},
                   {'at': '2026-12-18T18:12Z', 'old': 360, 'new': 432}, {'at': '2026-12-19T17:17Z', 'old': 432, 'new': 518.4}],
         'spend_by_day': {'2026-12-17': 299.0, '2026-12-18': 470.30},
         # iPhone pace on 19 Dec: $1,100 by 08:43 PT extrapolated to ~$3k; active budgets summed to $2,659
         'pace': {'spent': 1100.0, 'hours': 8.72, 'budgets': [2299.0, 360.0]}}


class MethodReplays(unittest.TestCase):
    def test_nyc_london_reads_the_ledger_since_launch(self):
        out = k.per_ad(NYC)['ads']['anim_nyc_london']
        life, recent = out['life'], out['recent']
        self.assertEqual((life['last_touch']['buyers'], life['last_touch']['upgrades']), (7, 2))
        self.assertAlmostEqual(life['last_touch']['net'], 897.95)
        self.assertAlmostEqual(life['last_touch']['cash_per_spend'], 1.16)
        self.assertAlmostEqual(recent['last_touch']['cash_per_spend'], 0.80)
        self.assertAlmostEqual(life['first_touch']['cash_per_spend'], 0.90)
        self.assertIn('read both', out['window_note'])

    def test_enrollment_only_buyer_count_is_refused(self):
        bad = {'ads': {'anim_nyc_london': dict(NYC['ads']['anim_nyc_london'], buyer_source='first_flow_enrollment')}}
        with self.assertRaisesRegex(ValueError, 'payment ledger'):
            k.per_ad(bad)

    def test_missing_launch_window_is_refused(self):
        bad = {'ads': {'x': dict(NYC['ads']['anim_nyc_london'], launched=None)}}
        with self.assertRaises(ValueError):
            k.per_ad(bad)

    def test_paris_budget_steps_come_from_edits_not_spend(self):
        out = k.budget_steps(PARIS)
        self.assertEqual([s['change'] for s in out['steps']], [0.2, 0.2, 0.2, 0.2])
        self.assertEqual(out['over_limit'], [])
        self.assertAlmostEqual(out['delivered_spend']['day_change']['2026-12-18'], 0.573)
        self.assertIn('not a budget edit', out['delivered_spend']['note'])

    def test_a_real_jump_over_twenty_percent_is_named(self):
        out = k.budget_steps({'edits': [{'at': 'd1', 'old': 250, 'new': 360}]})
        self.assertEqual(out['over_limit'], ['d1'])

    def test_spend_projection_is_capped_by_the_budget_sum(self):
        pace = k.budget_steps(PARIS)['pace']
        self.assertGreater(pace['straight_line'], 3000)
        self.assertEqual(pace['budget_sum'], 2659.0)
        self.assertEqual(pace['projected'], 2659.0)
        self.assertTrue(pace['capped'])
        self.assertAlmostEqual(pace['ceiling'], 4653.25)

    def test_step_claim_is_split_by_step_for_the_same_hours(self):
        case = {'claim_step': 'gift', 'partial_day': True, 'same_hours': '00:00-09:00 PT',
                'steps': [{'name': 'first-price checkout start', 'before': [71, 409], 'after': [7, 93]},
                          {'name': 'gift', 'before': [16, 232], 'after': [3, 53]}]}
        out = k.steps(case)
        self.assertEqual(out['first_moved'], 'first-price checkout start')
        self.assertFalse(out['claim_matches'])
        self.assertGreater(out['steps'][1]['p'], 0.5)
        self.assertIn('hold', k.steps(dict(case, same_hours=None)))

    def test_platform_ratio_prints_seven_days_beside_the_recent_days(self):
        days = {f'12-{d}': {'cash': c, 'spend': 1000.0} for d, c in
                zip(range(12, 19), (1350, 1350, 1350, 1350, 1100, 1100, 780))}
        out = k.ratio_windows({'iphone': days}, ['12-16', '12-17', '12-18'])['iphone']
        self.assertAlmostEqual(out['last_7_days'], 1.2)
        self.assertAlmostEqual(out['target_days'], 0.99)
        self.assertEqual(out['by_day']['12-18'], 0.78)
        self.assertIn('cash_per_spend', k.decompose(LOSS_DAY))



class LeadsWithLtvToCac(unittest.TestCase):
    """Every verdict leads with LTV:CAC and revenue per user; conversion and p-values only support it."""

    CONVERSION_ONLY = {'test': 'paywall-revert', 'state': '100', 'days': 7, 'horizon_days': 14,
                       'platforms': {'iphone': {
                           'control': {'dealt': 2000, 'buyers': 120, 'second': {'buyers': 120, 'source': 'ledger'}},
                           'challenger': {'dealt': 2000, 'buyers': 80, 'second': {'buyers': 80, 'source': 'ledger'}}}}}

    def test_conversion_only_verdict_is_refused(self):
        out = k.judge(self.CONVERSION_ONLY)
        self.assertFalse(out['corroborated'])
        self.assertIn('hold', out)
        self.assertTrue(any('no revenue' in g for g in out['gaps']), out['gaps'])
        self.assertTrue(any('no LTV:CAC' in g for g in out['gaps']), out['gaps'])

    def test_revenue_without_real_spend_is_refused(self):
        case = json_copy(self.CONVERSION_ONLY)
        for side, rev in (('control', 6000.0), ('challenger', 4000.0)):
            case['platforms']['iphone'][side]['revenue'] = rev
        out = k.judge(case)
        self.assertIn('hold', out)
        self.assertEqual([g for g in out['gaps'] if 'no revenue' in g], [])
        self.assertEqual(len([g for g in out['gaps'] if 'no LTV:CAC' in g]), 2)

    def test_full_case_leads_with_ltv_cac_and_revenue_per_user(self):
        case = json_copy(self.CONVERSION_ONLY)
        plat = case['platforms']['iphone']
        plat.update(spend=8000.0, arrivals=4000)
        for side, rev in (('control', 6000.0), ('challenger', 4000.0)):
            plat[side]['revenue'] = rev
            plat[side]['second']['revenue'] = rev
        out = k.judge(case)
        self.assertNotIn('hold', out, out['gaps'])
        res = out['platforms']['iphone']
        self.assertEqual(list(res['lead']), ['ltv_cac', 'rev_per_dealt', 'rev_per_payer'])
        self.assertEqual(res['lead']['ltv_cac'], {'control': 1.5, 'challenger': 1.0})
        self.assertEqual(res['lead']['rev_per_payer'], {'control': 50.0, 'challenger': 50.0})
        self.assertIn('LTV:CAC 1.0 vs 1.5', res['deciding'])


class Replies(unittest.TestCase):
    """KPIS.md 7 over the replies he got: the model says which hold a business pick, the code counts."""

    def run_it(self, texts, answer):
        import ask_audit
        asked = []
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AGENT_VERDICT_STATE=str(Path(tmp) / 'v.jsonl')), \
                patch.object(ask_audit, 'read_chats', return_value=([], [{'t': 1e9 + i, 'sid': 'c1', 'text': t} for i, t in enumerate(texts)])):
            out = k.replies('/shop', now=2e9, ask=lambda text: (asked.append(text), (answer, {}))[1])
            self.assertEqual([r['kind'] for r in k._rows()], ['replies'])
            self.assertEqual((k.due(), k.score()['scored']), ([], 0), 'the verdict ledger beside it is untouched')
        return out, asked

    def test_an_agent_verdict_keeps_the_complete_business_pick(self):
        full = 'the complete choice and evidence\n' + 'required context ' * 100
        out, _ = self.run_it(['I recommend keeping the yearly price.'],
                            {'replies': [{'n': 1, 'business': True, 'shown': 'missing', 'pick': full}]})
        self.assertEqual(out['missing'][0]['pick'], full)

    def test_only_picks_reach_the_model_and_a_pick_without_the_numbers_is_named(self):
        out, asked = self.run_it(
            ['Reply `price A` (recommended) to keep the yearly price.', 'The build is green.',
             'I recommend ending the gift arm: LTV:CAC 1.2 vs 1.6, revenue per user $0.40 vs $0.56.', 'Your part: tap the offer, then reply "done".'],
            {'replies': [{'n': 1, 'business': True, 'shown': 'missing', 'pick': 'keep the yearly price'}, {'n': 2, 'business': True, 'shown': 'both', 'pick': 'end the gift arm'},
                         {'n': 3, 'business': False, 'shown': 'missing', 'pick': ''}]})
        self.assertEqual(len(asked), 1)
        self.assertNotIn('The build is green', asked[0])
        self.assertEqual((out['read'], out['unread'], out['decisions'], out['shown'], out['share']), (3, 0, 2, 1, 0.5))
        self.assertEqual([m['pick'] for m in out['missing']], ['keep the yearly price'])

    def test_a_reply_nobody_judged_is_unread_and_never_fine(self):
        texts = ['Reply `price A` (recommended).', 'Should we end the trial?']
        for answer in (None, {'replies': 'none'}, {'replies': [{'n': 7, 'business': False, 'shown': 'both'}, {'n': 1, 'business': 'no', 'shown': 'both'}]}):
            out, _ = self.run_it(texts, answer)
            self.assertEqual((out['read'], out['unread'], out['share']), (0, 2, None), answer)

    def test_a_day_without_such_replies_costs_no_model_call(self):
        out, asked = self.run_it(['The build is green.'], None)
        self.assertEqual((asked, out['unread'], out['decisions']), ([], 0, 0))


def json_copy(obj):
    import json
    return json.loads(json.dumps(obj))


if __name__ == '__main__':
    unittest.main()
