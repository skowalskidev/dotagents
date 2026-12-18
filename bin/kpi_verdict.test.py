#!/usr/bin/env python3
"""Acceptance replay for bin/kpi_verdict.py: the four corroborated verdicts of 18-19 Dec 2026.

Each case holds the per-arm counts the workers read from production (product and ticket names removed);
the engine must reach the same verdict on every platform, and the p-values, CIs and LTV:CAC it derives
must agree with the reported ones. Where the engine says more than the original answer (per-platform
split, sample needed, named mismatch), the test pins that too: that is the "match or beat" bar.
"""
import datetime as dt
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kpi_verdict as k  # noqa: E402

SAME = {'source': 'payments provider, same window'}


def arm(dealt, buyers, revenue, ltv_buyer, cac_buyer, second=None):
    """One arm from a readout row: LTV and CAC per buyer, as the reports print them."""
    row = {'dealt': dealt, 'buyers': buyers, 'revenue': revenue, 'ltv': ltv_buyer * buyers,
           'cac_per_dealt': cac_buyer * max(buyers, 1) / dealt}
    row['second'] = second if second is not None else dict(SAME, buyers=buyers, revenue=revenue)
    return row


# Case 1: a higher first-year gift price (challenger) against the usual price, 50/50, about one day.
GIFT = {'test': 'gift-price', 'state': 'split', 'pay_feature': True, 'days': 1, 'horizon_days': 14,
        'platforms': {
            'web': {'control': arm(74, 9, 449.91, 77, 23), 'challenger': arm(79, 0, 0.0, 0, 0)},
            'iphone': {'control': arm(79, 2, 99.98, 77, 333), 'challenger': arm(78, 3, 169.97, 84, 219)}}}

# Case 3: asking for email on the express pay sheet, web only, ran 50/50 for 9 days, switch now 0.
PAY_EMAIL = {'test': 'pay-sheet-email', 'state': '0', 'challenger_on': False, 'pay_feature': True,
             'platforms': {'web': {
                 'cac_per_dealt': 8.09,
                 'control': {'dealt': 1806, 'buyers': 136, 'revenue': 6.35 * 1806, 'ltv': 0.94 * 8.09 * 1806,
                             'second': {'buyers': 127, 'source': 'payments provider first charges matched'}},
                 'challenger': {'dealt': 1670, 'buyers': 115, 'revenue': 5.35 * 1670, 'ltv': 0.77 * 8.09 * 1670,
                                'second': {'buyers': 103, 'source': 'payments provider first charges matched'}}}}}

# Case 4: an offer-page layout test at 50/50 that dealt nobody; every page opened was a closed offer.
ZERO_DEALT = {'test': 'offer-pay-spot', 'state': 'split', 'eligible': 0,
              'eligible_note': '24 page opens, all after both offers closed',
              'platforms': {'all': {'control': {'dealt': 0, 'buyers': 0}, 'challenger': {'dealt': 0, 'buyers': 0}}}}

NA = 'n/a: second derivation re-run on enrollment purchase columns, within 1-9 buyers per arm, same direction'

# Case 2: the eleven-test review, one case per test (window = switch on to 18 Dec 17:00 UTC).
REVIEW = {
    'allowance-copy': ({'test': 'allowance-copy', 'state': 'split', 'days': 22, 'horizon_days': 21,
                        'inconclusive_default': 'control', 'platforms': {
                            'iphone': {'control': arm(1828, 213, 19280, 115, 79, NA), 'challenger': arm(1704, 217, 20072, 117, 72, NA)},
                            'web': {'control': arm(3539, 385, 28257, 93, 27, NA), 'challenger': arm(3556, 389, 29030, 95, 27, NA)}}},
                       {'iphone': 'lock in control', 'web': 'lock in control'}),
    'quiz-look': ({'test': 'quiz-look', 'state': 'split', 'days': 4, 'horizon_days': 14, 'platforms': {
                       'iphone': {'control': arm(516, 42, 3775, 114, 106, NA), 'challenger': arm(541, 45, 4385, 124, 104, NA)},
                       'web': {'control': arm(2107, 66, 4889, 94, 86, NA), 'challenger': arm(2081, 62, 4689, 96, 90, NA)}}},
                  {'iphone': 'keep (too small)', 'web': 'keep (too small)'}),
    'story-paywall': ({'test': 'story-paywall', 'state': 'split', 'days': 3, 'horizon_days': 14, 'comparisons': 2,
                       'platforms': {
                           'iphone': {'control': arm(398, 35, 3375, 122, 96, NA), 'challenger': arm(320, 31, 3065, 126, 88, NA)},
                           'web': {'control': arm(776, 65, 4724, 92, 32, NA), 'challenger': arm(596, 53, 4084, 98, 30, NA)}}},
                      {'iphone': 'keep (too small)', 'web': 'keep (too small)'}),
    'story-start': ({'test': 'story-start', 'state': 'split', 'days': 3, 'horizon_days': 14, 'comparisons': 2,
                     'platforms': {
                         'iphone': {'control': arm(398, 35, 3375, 122, 96, NA), 'challenger': arm(83, 11, 855, 99, 64, NA)},
                         'web': {'control': arm(776, 65, 4724, 92, 32, NA), 'challenger': arm(183, 10, 805, 102, 49, NA)}}},
                    {'iphone': 'keep (too small)', 'web': 'keep (too small)'}),
    'upgrade-dismiss': ({'test': 'upgrade-dismiss', 'state': 'split', 'days': 7, 'horizon_days': 14, 'platforms': {
                             'iphone': {'control': arm(570, 27, 2348, 110, 192, NA), 'challenger': arm(625, 40, 3470, 110, 142, NA)},
                             'web': {'control': arm(1016, 39, 3164, 103, 72, NA), 'challenger': arm(971, 34, 3879, 145, 79, NA)}}},
                        {'iphone': 'keep (too small)', 'web': 'keep (too small)'}),
    'upgrade-bar-holdout': ({'test': 'upgrade-bar-holdout', 'state': 'split', 'days': 7, 'horizon_days': 28, 'platforms': {
                                 'all': {'control': {'dealt': 2702, 'buyers': 94, 'revenue': 2.93 * 2702, 'second': NA},
                                         'challenger': {'dealt': 292, 'buyers': 10, 'revenue': 2.35 * 292, 'second': NA}}}},
                            {'all': 'keep (too small)'}),
    'plus-reason': ({'test': 'plus-reason', 'state': 'split', 'days': 1, 'horizon_days': 14, 'platforms': {
                         'all': {'control': {'dealt': 25, 'buyers': 4, 'second': NA},
                                 'challenger': {'dealt': 26, 'buyers': 8, 'second': NA}}}},
                    {'all': 'keep (too small)'}),
    'price-test': ({'test': 'price-test', 'state': '100', 'platforms': {'all': {}}}, {'all': 'lock in as running'}),
    'second-chance-split': ({'test': 'second-chance-split', 'registry': 'stopped', 'platforms': {'all': {}}},
                            {'all': 'delete'}),
    'one-paywall': ({'test': 'one-paywall', 'registry': 'paused', 'platforms': {'all': {}}}, {'all': 'delete'}),
    'offer-pay-spot-at-review': ({'test': 'offer-pay-spot', 'state': 'split', 'platforms': {
                                     'all': {'control': {'dealt': 0, 'buyers': 0}, 'challenger': {'dealt': 0, 'buyers': 0}}}},
                                 {'all': 'investigate'}),
    'gift-price': (GIFT, {'web': 'revert', 'iphone': 'keep (too small)'}),
}

# Figures as the workers reported them, which the engine must re-derive.
REPORTED_P = {('gift-price', 'web'): 0.001, ('gift-price', 'iphone'): 0.68, ('pay-sheet-email', 'web'): 0.46,
              ('quiz-look', 'web'): 0.79, ('quiz-look', 'iphone'): 1.0, ('upgrade-dismiss', 'iphone'): 0.26,
              ('upgrade-dismiss', 'web'): 0.72, ('plus-reason', 'all'): 0.32, ('upgrade-bar-holdout', 'all'): 1.0,
              ('allowance-copy', 'iphone'): 0.33, ('allowance-copy', 'web'): 0.94,
              ('story-start', 'iphone'): 0.22, ('story-start', 'web'): 0.22}
REPORTED_LTV_CAC = {('allowance-copy', 'web', 'control'): 3.44, ('allowance-copy', 'web', 'challenger'): 3.51,
                    ('allowance-copy', 'iphone', 'control'): 1.45, ('allowance-copy', 'iphone', 'challenger'): 1.62,
                    ('pay-sheet-email', 'web', 'control'): 0.94, ('pay-sheet-email', 'web', 'challenger'): 0.77,
                    ('upgrade-dismiss', 'iphone', 'challenger'): 0.78, ('upgrade-dismiss', 'web', 'challenger'): 1.83}


class Replay(unittest.TestCase):
    def test_case1_gift_price_reverts_web_and_keeps_iphone(self):
        out = k.judge(GIFT)
        self.assertEqual(out['platforms']['web']['verdict'], 'revert')
        self.assertEqual(out['platforms']['iphone']['verdict'], 'keep (too small)')
        self.assertIn('0/79 vs 9/74', out['platforms']['web']['deciding'])
        # beat: the first answer reverted both platforms; the engine names the iPhone sample it still needs
        self.assertGreater(out['platforms']['iphone']['n_per_arm_needed'], 1000)
        self.assertTrue(out['corroborated'])
        self.assertEqual(out['mismatches'], [])

    def test_case2_eleven_test_review_matches_every_row(self):
        for name, (case, expected) in REVIEW.items():
            out = k.judge(case)
            got = {plat: res['verdict'] for plat, res in out['platforms'].items()}
            self.assertEqual(got, expected, name)

    def test_case3_pay_sheet_email_stays_off_on_ltv_to_cac(self):
        out = k.judge(PAY_EMAIL)
        web = out['platforms']['web']
        self.assertEqual(web['verdict'], 'keep off')
        self.assertEqual(web['ci_pts'], (-2.36, 1.08))
        self.assertIn('LTV:CAC 0.77 vs 0.94', web['deciding'])
        self.assertIn('not significant', web['deciding'])
        # the provider match left buyers unmatched on both arms; the engine names each one
        self.assertEqual(len(out['mismatches']), 2)

    def test_case4_zero_dealt_with_closed_offers_is_expected(self):
        res = k.judge(ZERO_DEALT)['platforms']['all']
        self.assertEqual(res['verdict'], 'expected')
        self.assertIn('0 eligible', res['deciding'])
        broken = dict(ZERO_DEALT, eligible=24)
        self.assertEqual(k.judge(broken)['platforms']['all']['verdict'], 'investigate')

    def test_reported_p_values_and_ltv_to_cac_rederive(self):
        cases = {c['test']: c for c, _ in REVIEW.values()}
        cases['pay-sheet-email'] = PAY_EMAIL
        for (test, plat), p in REPORTED_P.items():
            got = k.judge(cases[test])['platforms'][plat]['p']
            self.assertAlmostEqual(got, p, delta=0.015, msg=f'{test} {plat}')
        for (test, plat, side), ratio in REPORTED_LTV_CAC.items():
            got = k.judge(cases[test])['platforms'][plat][side]['ltv_cac']
            self.assertAlmostEqual(got, ratio, delta=0.02, msg=f'{test} {plat} {side}')


class DoubleCheck(unittest.TestCase):
    def test_missing_second_derivation_blocks_corroboration(self):
        case = {'test': 't', 'platforms': {'web': {'control': {'dealt': 10, 'buyers': 1},
                                                   'challenger': {'dealt': 10, 'buyers': 2}}}}
        out = k.judge(case)
        self.assertFalse(out['corroborated'])
        self.assertEqual(len(out['gaps']), 2)

    def test_fisher_matches_scipy_reference_values(self):
        # scipy.stats.fisher_exact([[3, 1], [1, 3]]) -> p 0.4857; [[8, 2], [1, 5]] -> p 0.0350
        self.assertAlmostEqual(k.fisher_two_sided(3, 4, 1, 4), 0.4857, places=4)
        self.assertAlmostEqual(k.fisher_two_sided(8, 10, 1, 6), 0.0350, places=4)


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, AGENT_VERDICT_STATE=str(Path(self.tmp.name) / 'v.jsonl'))
        env.start()
        self.addCleanup(env.stop)

    def test_record_prior_compare_outcome_and_score(self):
        day = dt.date(2026, 12, 18)
        row = k.record(dict(GIFT, definitions='rev/dealt, LTV=first+0.748x renewal', observe_days=7), today=day)
        self.assertEqual(k.prior('gift-price')['id'], row['id'])
        self.assertEqual(k.due(today=day), [])
        self.assertEqual([r['id'] for r in k.due(today=day + dt.timedelta(days=7))], [row['id']])
        again = k.compare(dict(GIFT, definitions='rev/dealt, LTV=first+0.748x renewal'))
        self.assertEqual(again['platforms']['web'], 'confirms')
        self.assertTrue(again['platforms']['iphone'].startswith('too small'))
        drift = k.compare(dict(GIFT, definitions='rev/viewer'))
        self.assertIn('NO', drift['apples_to_apples'])
        k.outcome(row['id'], 'confirmed', 'web sold 9/74 at the usual price the next week')
        self.assertEqual(k.score(), {'scored': 1, 'confirmed': 1, 'accuracy': 1.0, 'contradicted': []})
        self.assertEqual(k.due(today=day + dt.timedelta(days=30)), [])

    def test_ledger_failure_is_isolated_from_the_verdict(self):
        with patch.dict(os.environ, AGENT_VERDICT_STATE='/dev/null/verdicts.jsonl'):
            row = k.record(GIFT, today=dt.date(2026, 12, 18))
        self.assertEqual(row['result']['platforms']['web']['verdict'], 'revert')
        self.assertTrue(row['ledger'].startswith('unwritten'))


if __name__ == '__main__':
    unittest.main()
