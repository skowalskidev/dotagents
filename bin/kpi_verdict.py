#!/usr/bin/env python3
# mainstream: {"capability":"kpi-verdict-statistics","option":"Python standard library","selected":"Python standard library","adoption":{"kind":"official","value":"Python Software Foundation","source":"https://docs.python.org/3/library/statistics.html"},"maintenance":{"at":"2026-12-08","source":"https://www.python.org/downloads/","event":"Python 3.15.3 released 2026-12-08"},"decision":{"kind":"extend"}}
"""Corroborated KPI verdicts for a business question ("revert X?", "which tests to keep?", "turn on Y?").

The deterministic half of /sk:plan-corroborated-data-verdict-ltv-cac-revenue-per-user. The agent gathers
per-arm, per-platform counts from production through the connector routes; this engine does the parts
that drifted when done by hand:

  judge <case.json>   KPI table per platform and arm (paid %, revenue per user dealt, revenue per paying
                      customer, first-year LTV per buyer and per dealt from net revenue plus a stated renewal
                      assumption, CAC from real spend over arrivals, LTV:CAC), Fisher exact two-sided p on
                      buyers/dealt, the economic p (revenue per dealt, from per-user rows) whenever revenue
                      per payer differs between arms, a Newcombe 95% CI on the paid-rate difference, the
                      sample each arm still needs, the double check, and one verdict per platform from the
                      rule table below with its deciding number. A gap or an unexplained mismatch sets
                      corroborated false and a hold: the verdict is not deliverable yet.
  record <case.json>  judge, then append the verdict to the private ledger (state/verdicts.jsonl) with the
                      date its real outcome can be read (observe_after). A ledger failure never loses it.
  prior <test>        the newest recorded verdict for a test.
  compare <case.json> a restarted or redesigned test against its prior, apples to apples: same metric
                      definitions, then confirms / contradicts (by winning arm) / too small per platform.
  outcome <id> confirmed|contradicted|too-small --quote '<later reading>'
  replies --root DIR [--days 1]
                      how many business picks in the replies to him showed LTV:CAC and revenue per user, or why
                      they do not exist yet (KPIS.md 7). One model call decides which replies hold such a pick;
                      an unread reply is never counted as fine. The nightly learning reads it.
  due | score         verdicts past observe_after with no outcome; accuracy of scored verdicts. The
                      end-of-session learning reads both.
  per_ad <case.json>  per-ad (or ad set) money from the payment ledger: buyers = ledger kind new, upgrades
                      (kind update) as dollars, net of refunds and disputes, last touch (ledger ad_content at
                      pay) with first touch (the attribution audit's acquired_ad) beside it; cash and LTV:CAC
                      since the ad's launch beside the recent window, with the ad platform's value. Refuses a
                      buyer count from funnel enrollment rows (they drop in-app payers and upgrades).
  budget <case.json>  budget moves from the ad platform's budget-edit activity log (old -> new, % per edit,
                      edits over 20% a day named), delivered spend shown apart; a spend jump never reads as
                      a budget jump. With `pace`, a day's spend projection capped at the active budget sum
                      (1.75x printed as the one-day overdelivery ceiling), budget sum printed.
  steps <case.json>   a claim naming a funnel step: every step's before/after rate with Fisher p for the SAME
                      hours of day, the first step that moved, and whether the claimed step is it. A partial
                      day without a same-hours window is held.
  decompose <case.json> why a day or period made or lost money against a baseline: the net swing split
                      into spend, renewals, store, disputes and new sales (per platform: traffic,
                      conversion, price; plus sales outside the first flow), a sum check, and every
                      losing day in the window so a "first day down" premise is tested, not assumed.
                      With `ratio_days`, it also prints cash per $ of spend over the last 7 days beside the
                      target days, per platform, so neither the average nor the trend stands alone.

A merge or switch regression is a judge case too: control = the window before the change, challenger =
the window after it, dealt = the people who reached the step that changed.

Rule table (first match wins, per platform):
  0. only one arm deals on a live or paused split      -> investigate (dealing broken or the split moved)
  1. registry stopped/paused and no live readout      -> delete (control for everyone, drop switch + arm)
  2. switch at 0 or 100 and no live readout           -> lock in as running (drop switch + dead arm)
  3. an arm with 0 dealt: 0 eligible opportunities    -> expected (no eligible traffic)
                          eligible > 0 or unknown     -> investigate (count eligibility / dealing is broken)
  4. decision p < alpha / comparisons                 -> the winner on the same KPI the p tested (per unit of
     (ltv_cac_p when arms carry their own CAC;           CAC when arms carry their own) is locked in; a losing
      per-user LTV p, from ltv_p or a seeded             challenger is reverted (live) or kept off (off);
      permutation over per-buyer amounts; else
      per-user revenue p; else Fisher on buyers/dealt    revenue and LTV leaning apart, or paid % significantly
      only when payers pay alike; else hold)             against the winner: keep, conflict
  5. not significant, pay feature                     -> ships on unless LTV per dealt leans worse (a lean)
  6. not significant, days < horizon                  -> keep (too small; sample per arm printed)
  7. not significant, days >= horizon                 -> lock in the registry's inconclusive default

Reuse: scipy.stats.fisher_exact (scipy/scipy, 15k stars) is the mainstream call. Config Python is
stdlib-only (references/code-best-practices.md § Mainstream first), so its two-sided definition (sum of
tables no more likely than the observed one) is copied, not imported, and the test pins scipy's values:
https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.fisher_exact.html
Fisher runs in log space, so it stays exact at production volume. The CI is Newcombe's hybrid score interval, equal to statsmodels confint_proportions_2indep(method='newcomb'),
which stays honest at 0 buyers.
Env: AGENT_VERDICT_STATE (ledger path, tests). No daemon.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path
from statistics import NormalDist
import re
import sys
import time

ALPHA = 0.05
TOLERANCE = 0.05  # a second derivation more than 5% (or 1 buyer, or 1 cent) off is a named mismatch
PAYER_REVENUE_GAP = 0.05  # payer revenue differing more than this needs its own economic test
Z = NormalDist().inv_cdf


def ledger_path() -> Path:
    return Path(os.environ.get('AGENT_VERDICT_STATE') or Path.home() / '.agents/state/verdicts.jsonl')


# ------------------------------------------------------------------ statistics
def fisher_two_sided(a: int, n1: int, c: int, n2: int) -> float:
    """Two-sided Fisher exact p for a/n1 vs c/n2 successes, in log space so it stays fast at any volume."""
    k, n = a + c, n1 + n2
    lo, hi = max(0, k - n2), min(k, n1)
    lg = math.lgamma

    def logp(x: int) -> float:
        return (lg(n1 + 1) - lg(x + 1) - lg(n1 - x + 1) + lg(n2 + 1) - lg(k - x + 1) - lg(n2 - k + x + 1)
                - lg(n + 1) + lg(k + 1) + lg(n - k + 1))

    observed = logp(a)
    total = sum(math.exp(lp) for lp in (logp(x) for x in range(lo, hi + 1)) if lp <= observed + 1e-7)
    return min(1.0, total)


def wilson(x: int, n: int, z: float) -> tuple[float, float]:
    p = x / n
    centre, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre - half) / (1 + z * z / n), (centre + half) / (1 + z * z / n)


def diff_ci(a: int, n1: int, c: int, n2: int) -> tuple[float, float]:
    """Newcombe hybrid score 95% CI on rate(challenger) - rate(control), in percentage points."""
    z = Z(0.975)
    p1, p2 = a / n1, c / n2
    l1, u1 = wilson(a, n1, z)
    l2, u2 = wilson(c, n2, z)
    d = p1 - p2
    lo = d - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2)
    hi = d + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2)
    return (round(lo * 100, 2), round(hi * 100, 2))


def n_needed(p1: float, p2: float, alpha: float = ALPHA, power: float = 0.8) -> int | None:
    """Per-arm sample for a two-sided two-proportion z test at this alpha to detect the observed gap."""
    if p1 == p2:
        return None
    pbar = (p1 + p2) / 2
    num = (Z(1 - alpha / 2) * math.sqrt(2 * pbar * (1 - pbar))
           + Z(power) * math.sqrt(p1 * (1 - p1) + p2 * (1 - p2))) ** 2
    return math.ceil(num / (p1 - p2) ** 2)


# ------------------------------------------------------------------ KPI table
def renewal_per_buyer(amount: float, renewal: dict | None) -> float:
    if not renewal:
        return 0.0
    return renewal['rate'] * renewal.get('price', amount)


def first_year_ltv(arm: dict, renewal: dict | None) -> float:
    """Net first payments plus the expected renewal: rate x renewal price per buyer, or rate x net."""
    rev = arm.get('revenue', 0.0)
    if 'ltv' in arm:
        return arm['ltv']
    if not renewal:
        return rev
    if 'price' in renewal:
        return rev + arm['buyers'] * renewal['rate'] * renewal['price']
    return rev * (1 + renewal['rate'])


def cac_per_dealt(scope: dict) -> float | None:
    """Real ad spend over arrivals on the same days (never synthesized); an arm's own figures win."""
    if scope.get('spend') and scope.get('arrivals'):
        return scope['spend'] / scope['arrivals']
    return scope.get('cac_per_dealt')


def kpis(arm: dict, cac: float | None, renewal: dict | None) -> dict:
    dealt, buyers, rev = arm['dealt'], arm['buyers'], arm.get('revenue', 0.0)
    ltv = first_year_ltv(arm, renewal)
    cac = cac_per_dealt(arm) or cac
    return {
        'dealt': dealt, 'buyers': buyers, 'paid_pct': round(100 * buyers / dealt, 2),
        'rev_per_dealt': round(rev / dealt, 4),
        'rev_per_payer': round(rev / buyers, 2) if buyers else None,
        'ltv_per_buyer': round(ltv / buyers, 2) if buyers else None,
        'ltv_per_dealt': round(ltv / dealt, 4),
        'cac_per_dealt': round(cac, 4) if cac else None,
        'ltv_cac': round(ltv / dealt / cac, 2) if cac else None,
    }


def permutation_p(ctl: dict, chg: dict, renewal: dict | None, rounds: int = 20000) -> float:
    """Two-sided permutation p on per-user first-year LTV; non-buyers are 0. Seeded, so repeatable."""
    import bisect
    import random
    for arm in (ctl, chg):
        if len(arm['amounts']) != arm['buyers']:
            raise ValueError(f"amounts has {len(arm['amounts'])} entries for {arm['buyers']} buyers")
    values = [a + renewal_per_buyer(a, renewal) for a in ctl['amounts'] + chg['amounts']]
    n1, n2, b = chg['dealt'], ctl['dealt'], len(values)
    total = math.comb(n1 + n2, b)
    lo, hi = max(0, b - n2), min(b, n1)
    cdf, acc = [], 0.0
    for k in range(lo, hi + 1):
        acc += math.comb(n1, k) * math.comb(n2, b - k) / total
        cdf.append(acc)
    grand = sum(values)
    split = len(ctl['amounts'])
    observed = abs(sum(values[split:]) / n1 - sum(values[:split]) / n2)
    rng, hits = random.Random(20261219), 0
    for _ in range(rounds):
        k = lo + min(bisect.bisect_left(cdf, rng.random() * acc), hi - lo)
        s1 = sum(rng.sample(values, k))
        if abs(s1 / n1 - (grand - s1) / n2) >= observed - 1e-9:
            hits += 1
    return (hits + 1) / (rounds + 1)


def _mismatch(name: str, first: dict, second: dict) -> list[str]:
    out = []
    for key in ('buyers', 'revenue'):
        if key in second:
            a, b = first.get(key, 0), second[key]
            slack = max(1 if key == 'buyers' else 0.01, TOLERANCE * max(abs(a), abs(b)))
            if abs(a - b) > slack and not second.get('explained'):
                out.append(f'{name}: {key} {a} vs {b} ({second.get("source", "second route")})')
    return out


def double_check(case: dict) -> tuple[list[str], list[str]]:
    """Every arm's headline cells need their own second derivation; a whole-test total is checked too."""
    gaps, mismatches, dealt_arms = [], [], []
    for plat, arms in case['platforms'].items():
        for side in ('control', 'challenger'):
            arm = arms.get(side)
            if not arm or not arm.get('dealt'):
                continue
            dealt_arms.append(arm)
            second = arm.get('second')
            if not isinstance(second, dict) or not any(k in second for k in ('buyers', 'revenue')):
                why = second if isinstance(second, str) else 'add "second" with buyers or revenue from another source'
                gaps.append(f'{plat} {side}: no second derivation ({why})')
            else:
                mismatches += _mismatch(f'{plat} {side}', arm, second)
    total = case.get('second_total')
    if isinstance(total, dict):
        summed = {'buyers': sum(a['buyers'] for a in dealt_arms),
                  'revenue': round(sum(a.get('revenue', 0) for a in dealt_arms), 2)}
        mismatches += _mismatch('all arms', summed, total)
    return gaps, mismatches


def own_cac(ctl: dict, chg: dict) -> bool:
    a, b = cac_per_dealt(ctl), cac_per_dealt(chg)
    return bool(a and b and abs(a - b) / max(a, b) > TOLERANCE)


def economic_p(arms: dict, ctl: dict, chg: dict, renewal: dict | None, payer_gap: bool):
    """The p and KPI that decide: per-user LTV:CAC when arms carry their own CAC, else per-user LTV,
    else per-user revenue, else conversion when payers pay alike."""
    if own_cac(ctl, chg):
        return (arms['ltv_cac_p'], 'LTV:CAC per dealt') if 'ltv_cac_p' in arms else (None, None)
    if 'ltv_p' in arms:
        return arms['ltv_p'], 'LTV per dealt'
    if 'amounts' in ctl and 'amounts' in chg and 'ltv' not in ctl and 'ltv' not in chg:
        return permutation_p(ctl, chg, renewal), 'LTV per dealt'
    if 'rev_p' in arms:
        return arms['rev_p'], 'revenue per dealt'
    if not payer_gap:
        return None, 'buyers per dealt'
    return None, None


LEAD = ('ltv_cac', 'rev_per_dealt', 'rev_per_payer')


def lead_gaps(plat: str, arms: dict, res: dict) -> list[str]:
    """Every verdict leads with LTV:CAC and revenue per user: an arm that deals without revenue or real
    CAC has no deciding number, so a conversion-only case holds instead of shipping a verdict."""
    gaps = []
    for side in ('control', 'challenger'):
        arm = arms.get(side) or {}
        if not arm.get('dealt'):
            continue
        if 'revenue' not in arm and 'ltv' not in arm:
            gaps.append(f'{plat} {side}: no revenue; revenue per user and LTV:CAC decide every verdict, '
                        'conversion and step p-values only support it')
        if res[side].get('ltv_cac') is None:
            gaps.append(f'{plat} {side}: no LTV:CAC; add real ad spend and arrivals for the same platform '
                        'and days (or cac_per_dealt) over all paid channels')
    return gaps


def lead(res: dict) -> dict:
    """The deciding columns, control then challenger, printed ahead of conversion and p-values."""
    return {key: {side: res[side].get(key) for side in ('control', 'challenger')} for key in LEAD}


def judge(case: dict) -> dict:
    out = {'test': case['test'], 'platforms': {}}
    out['gaps'], out['mismatches'] = double_check(case)
    empty = {'dealt': 0, 'buyers': 0}
    alpha = ALPHA / max(1, case.get('comparisons', 1))  # Bonferroni when several arms share one control
    for plat, arms in case['platforms'].items():
        ctl, chg = arms.get('control', empty), arms.get('challenger', empty)
        cac, renewal = cac_per_dealt(arms), arms.get('renewal', case.get('renewal'))
        res = {'alpha': alpha,
               'control': kpis(ctl, cac, renewal) if ctl['dealt'] else dict(empty),
               'challenger': kpis(chg, cac, renewal) if chg['dealt'] else dict(empty)}
        exact = {}
        if ctl['dealt'] and chg['dealt']:
            exact['paid'] = fisher_two_sided(chg['buyers'], chg['dealt'], ctl['buyers'], ctl['dealt'])
            res['paid_p'] = round(exact['paid'], 4)
            res['ci_pts'] = diff_ci(chg['buyers'], chg['dealt'], ctl['buyers'], ctl['dealt'])
            res['n_per_arm_needed'] = n_needed(chg['buyers'] / chg['dealt'], ctl['buyers'] / ctl['dealt'], alpha)
            rc, rh = res['control']['rev_per_payer'], res['challenger']['rev_per_payer']
            payer_gap = bool(rc and rh and abs(rc - rh) / max(rc, rh) > PAYER_REVENUE_GAP)
            p_econ, basis = economic_p(arms, ctl, chg, renewal, payer_gap)
            if basis is None and own_cac(ctl, chg):
                out['gaps'].append(f'{plat}: arms carry different CAC; add ltv_cac_p from a per-user test of '
                                   'LTV:CAC (conversion and LTV per dealt do not decide it)')
            elif basis is None:
                out['gaps'].append(f'{plat}: revenue per payer {rh} vs {rc}; add ltv_p or rev_p from a per-user '
                                   'test, or per-buyer amounts (conversion alone does not decide it)')
            if basis not in (None, 'buyers per dealt'):
                res['n_per_arm_needed'] = None  # a conversion sample size says nothing about an economic test
                for side, arm in (('control', ctl), ('challenger', chg)):
                    second = arm.get('second')
                    if isinstance(second, dict) and 'revenue' not in second and 'ltv' not in arm:
                        out['gaps'].append(f'{plat} {side}: the verdict rests on revenue but the second '
                                           'derivation checks buyers only')
            exact['decide'] = exact['paid'] if basis == 'buyers per dealt' else p_econ
            res['p_basis'] = basis
            res['p'] = None if exact['decide'] is None else round(exact['decide'], 4)
        out['gaps'] += lead_gaps(plat, arms, res)
        res['lead'] = lead(res)
        res['verdict'], res['deciding'], res['winner'] = decide(case, arms, res, exact, alpha)
        if res['verdict'] == 'keep (too small)' and ('days' not in case or 'horizon_days' not in case):
            out['gaps'].append(f'{plat}: days or horizon_days missing; take the horizon from the test registry')
        out['platforms'][plat] = res
    out['corroborated'] = not out['gaps'] and not out['mismatches']
    if not out['corroborated']:
        out['hold'] = 'not deliverable as a verdict: close every gap and explain or fix every mismatch first'
    return out


def inputs_gaps(case: dict) -> list[str]:
    """What a verdict handed to Simon must say beside its numbers: which connectors could know them and were read, and that somebody
    looked at each arm that dealt. An arm that lost its element in a redesign tests nothing, whatever its numbers say."""
    dealt = [(f'{plat} {side}', arms[side]) for plat, arms in case['platforms'].items()
             for side in ('control', 'challenger') if arms.get(side) and arms[side].get('dealt')]
    if not dealt:
        return []
    sources = case.get('sources') or {}
    gaps = [f'{name}: nobody looked at this arm; add "seen" with its phone-width screenshot, or why it cannot be shown'
            for name, arm in dealt if not str(arm.get('seen') or '').strip()]
    silent = sorted(n for n, said in sources.items() if not str(said or '').strip())
    if sum(said == 'read' for said in sources.values()) < 2 or silent:
        gaps.append('sources: name every connector that could know these numbers (connector_registry.py resolve <capability>) with "read" '
                    'or why not; two must be read' + (f'; nothing said about {", ".join(silent)}' if silent else ''))
    return gaps


def checked(case: dict) -> dict:
    """The verdict as it may be handed over: judge() plus inputs_gaps()."""
    out, gaps = judge(case), inputs_gaps(case)
    if gaps:
        out['gaps'] += gaps
        out['corroborated'] = False
        out['hold'] = 'not deliverable as a verdict: close every gap and explain or fix every mismatch first'
    return out


def _lean(res: dict, kpi: str) -> float:
    """Challenger minus control on a per-dealt KPI, per unit of CAC when both arms carry one."""
    c, h = res['control'], res['challenger']
    if c.get('cac_per_dealt') and h.get('cac_per_dealt'):
        return h[kpi] / h['cac_per_dealt'] - c[kpi] / c['cac_per_dealt']
    return h[kpi] - c[kpi]


def decide(case: dict, arms: dict, res: dict, exact: dict, alpha: float) -> tuple[str, str, str | None]:
    registry, state = case.get('registry', 'running'), str(case.get('state', 'split'))
    if 'paid' not in exact:
        c_dealt = arms.get('control', {}).get('dealt', 0)
        h_dealt = arms.get('challenger', {}).get('dealt', 0)
        live_split = state == 'split' and registry not in ('stopped', 'paused')
        if (c_dealt or h_dealt) and (live_split or registry == 'paused'):
            return 'investigate', f'only one arm deals ({h_dealt} vs {c_dealt}): dealing is broken or the split moved', None
        if registry in ('stopped', 'paused'):
            return 'delete', f'registry {registry}', None
        if state in ('0', '100'):
            return 'lock in as running', f'switch at {state}%', None
        eligible = arms.get('eligible', case.get('eligible'))
        if eligible is None:
            return 'investigate', '0 dealt; count eligible opportunities before judging', None
        if eligible == 0:
            note = case.get('eligible_note', 'no eligible traffic')
            return 'expected', f'0 dealt, 0 eligible opportunities ({note})', None
        return 'investigate', f'0 dealt but {eligible} eligible opportunities: dealing is broken', None
    if exact['decide'] is None:
        return 'hold (needs an economic test)', 'payer revenue or CAC differs and no per-user test was supplied', None
    c, h = res['control'], res['challenger']
    kpi = 'rev_per_dealt' if res['p_basis'] == 'revenue per dealt' else 'ltv_per_dealt'
    lean, ltv_lean = _lean(res, kpi), _lean(res, 'ltv_per_dealt')
    rate = f"{h['buyers']}/{h['dealt']} vs {c['buyers']}/{c['dealt']}, p {res['p']} ({res['p_basis']})"
    if c.get('ltv_cac') is not None and h.get('ltv_cac') is not None:
        rate += f", LTV:CAC {h['ltv_cac']} vs {c['ltv_cac']}"
    if registry in ('stopped', 'paused'):
        rate += f'; registry says {registry} but it deals: refresh the registry'
    if lean and ltv_lean and (lean > 0) != (ltv_lean > 0):
        return 'keep (conflict)', rate + '; revenue and LTV per dealt point different ways', None
    challenger_on = case.get('challenger_on', state in ('split', '100'))
    winner = 'challenger' if lean > 0 else 'control' if lean < 0 else None
    # the direction the p actually tested: per CAC for an LTV:CAC test, else per dealt
    tested = lean if res['p_basis'] == 'LTV:CAC per dealt' else h[kpi] - c[kpi]
    if exact['decide'] < alpha and winner and tested and (lean > 0) != (tested > 0):
        return 'keep (conflict)', rate + '; per-arm CAC reverses the tested direction: test LTV:CAC per user', None
    if exact['decide'] < alpha and winner:
        converts_more = h['buyers'] / h['dealt'] > c['buyers'] / c['dealt']
        if exact['paid'] < alpha and converts_more != (winner == 'challenger'):
            return 'keep (conflict)', rate + '; paid % moves against the KPI winner: test LTV per user', None
        if winner == 'challenger':
            return 'lock in challenger', rate, winner
        return ('revert' if challenger_on else 'keep off'), rate, winner
    if case.get('pay_feature'):  # a pay feature ships on unless the data leans against it
        if lean < 0:
            return ('revert' if challenger_on else 'keep off'), rate + ' (lean, not significant)', None
        return ('lock in challenger' if challenger_on else 'turn on'), rate + ' (lean, not significant)', None
    need = res.get('n_per_arm_needed')
    if case.get('days', 0) < case.get('horizon_days', math.inf):
        if need and res['p_basis'] == 'buyers per dealt':
            rate += f'; about {need} per arm to call it'
        return 'keep (too small)', rate, None
    default = case.get('inconclusive_default', 'control')
    return f'lock in {default}', rate + '; horizon reached, inconclusive', None


# ------------------------------------------------------------------ period decomposition
MONEY = ('new', 'renewals', 'store', 'disputes', 'spend')


def day_net(row: dict) -> float:
    """Net cash of one day: new sales + renewals + app store - disputes and refunds - ad spend."""
    return row.get('new', 0) + row.get('renewals', 0) + row.get('store', 0) - row.get('disputes', 0) - row['spend']


def _per_day(block: dict) -> tuple[float, float, float]:
    n = block.get('days', 1)
    return block['viewers'] / n, block['buyers'] / n, block['revenue'] / n


def platform_parts(base: dict, target: dict) -> dict:
    """Split one platform's new-sale revenue change into traffic, conversion and price (sequential, exact)."""
    v0, b0, r0 = _per_day(base)
    v1, b1, r1 = _per_day(target)
    c0, p0 = (b0 / v0 if v0 else 0.0), (r0 / b0 if b0 else 0.0)
    c1, p1 = (b1 / v1 if v1 else 0.0), (r1 / b1 if b1 else 0.0)
    parts = {'traffic': (v1 - v0) * c0 * p0, 'conversion': v1 * (c1 - c0) * p0, 'price': b1 * (p1 - p0)}
    parts['total'] = r1 - r0
    return {k: round(v, 2) for k, v in parts.items()}


def decompose(case: dict) -> dict:
    """Why a day (or period) made or lost money against a baseline, in dollars that sum to the swing.

    case: days {key: {new, renewals, store, disputes, spend}}, baseline [keys], target key or [keys],
    optional platforms {name: {baseline: {viewers, buyers, revenue, days}, target: {...}}} whose
    first-flow revenue is part of `new`, and optional named [{name, dollars, within}] parts that carve a
    traced cause out of a component. Also lists every losing day, to test a "first day down" premise.
    """
    days, base_keys = case['days'], case['baseline']
    target = case['target'] if isinstance(case['target'], list) else [case['target']]
    missing = [k for k in base_keys + target if k not in days]
    if missing:
        raise ValueError(f'days missing from the table: {missing}')

    def avg(keys, field):
        return sum(days[k].get(field, 0) for k in keys) / len(keys)

    base = {f: avg(base_keys, f) for f in MONEY}
    now = {f: avg(target, f) for f in MONEY}
    swing = day_net(now) - day_net(base)
    comp = {'spend': -(now['spend'] - base['spend']), 'renewals': now['renewals'] - base['renewals'],
            'store': now['store'] - base['store'], 'disputes': -(now['disputes'] - base['disputes'])}
    new_change = now['new'] - base['new']
    platforms = {name: platform_parts(p['baseline'], p['target'])
                 for name, p in (case.get('platforms') or {}).items()}
    if platforms:
        inside = sum(p['total'] for p in platforms.values())
        comp['new sales: first flow'] = inside
        comp['new sales: outside the first flow'] = new_change - inside
    else:
        comp['new sales'] = new_change
    named = [{'name': i['name'], 'dollars': round(i['dollars'], 2), 'within': i.get('within')}
             for i in case.get('named') or []]
    total = sum(comp.values())
    nets = {k: round(day_net(days[k]), 2) for k in sorted(days)}
    losing = [k for k, v in nets.items() if v < 0]
    return {
        'baseline_net_per_day': round(day_net(base), 2), 'target_net': round(day_net(now), 2),
        'swing': round(swing, 2), 'components': {k: round(v, 2) for k, v in comp.items()},
        'platforms': platforms, 'named': named,
        'sum_check': 'OK' if abs(total - swing) <= 0.05 else f'parts sum to {total:.2f}, swing is {swing:.2f}',
        'daily_net': nets, 'losing_days': losing,
        'target_is_first_loss': bool(losing) and losing[0] == target[0],
        'cash_per_spend': ratio_windows(case.get('ratio_days'), target),
    }


def _ratio(rows: list[dict]) -> float | None:
    spend = sum(r['spend'] for r in rows)
    return round(sum(r['cash'] for r in rows) / spend, 2) if spend else None


def ratio_windows(ratio_days: dict | None, target: list[str], last_n: int = 7) -> dict:
    """Per platform cash per $ of spend: the last 7 days AND the target days AND each day, side by side.

    ratio_days: {platform: {day: {cash, spend}}}. A 7-day average and a recent-days trend are both true
    and each misleads alone (e.g. iPhone 1.23x over 7 days while its last 3 days read 1.08x).
    """
    out = {}
    for plat, by_day in (ratio_days or {}).items():
        keys = sorted(by_day)
        out[plat] = {'last_7_days': _ratio([by_day[k] for k in keys[-last_n:]]),
                     'target_days': _ratio([by_day[k] for k in target if k in by_day]),
                     'by_day': {k: _ratio([by_day[k]]) for k in keys}}
    return out


# ------------------------------------------------------------------ per-ad money from the payment ledger
LEDGER_SOURCES = ('payment_ledger',)
BUDGET_STEP_LIMIT = 0.20  # the ad platform's learning guidance: budget edits over ~20% a day can reset learning
OVERDELIVERY = 1.75  # a daily budget may deliver up to 75% over on one day (weekly cap 7x)


def _money(block: dict, spend: float, renewal_rate: float) -> dict:
    net = block.get('net', 0.0)
    cash = round(net / spend, 2) if spend else None
    return {'buyers': block.get('buyers', 0), 'upgrades': block.get('upgrades', 0), 'net': round(net, 2),
            'spend': round(spend, 2), 'cash_per_spend': cash,
            'ltv_cac': round(cash * (1 + renewal_rate), 2) if cash is not None else None}


def per_ad(case: dict) -> dict:
    """Per-ad verdict inputs from the payment ledger, since launch beside the recent window.

    case: renewal {rate}, ads {name: {platform, launched, recent_from, buyer_source, tag_coverage?,
    spend {life, recent}, platform_value {life, recent}, last_touch {life {buyers, upgrades, net},
    recent {...}}, first_touch {life {...}, recent {...}}}}.
    """
    rate = (case.get('renewal') or {}).get('rate', 0.0)
    out = {}
    for name, ad in case['ads'].items():
        src = ad.get('buyer_source')
        if src not in LEDGER_SOURCES:
            raise ValueError(f'{name}: buyers from {src!r} refused; count buyers from the payment ledger '
                             '(kind new, upgrades as dollars, net of refunds and disputes): funnel enrollment '
                             'rows drop in-app payers and upgrades')
        if not ad.get('launched') or not ad.get('recent_from'):
            raise ValueError(f'{name}: name the launch day and the recent window start; both windows print')
        row = {'platform': ad.get('platform'), 'launched': ad['launched'], 'recent_from': ad['recent_from']}
        for window in ('life', 'recent'):
            spend = ad['spend'][window]
            w = {'last_touch': _money(ad['last_touch'][window], spend, rate)}
            if ad.get('first_touch'):
                w['first_touch'] = _money(ad['first_touch'][window], spend, rate)
            value = (ad.get('platform_value') or {}).get(window)
            w['platform_value_per_spend'] = round(value / spend, 2) if value is not None and spend else None
            cov = ad.get('tag_coverage')
            if cov:
                w['last_touch']['cash_per_spend_scaled'] = round(w['last_touch']['net'] / cov / spend, 2) if spend else None
            row[window] = w
        if ad['recent_from'] > ad['launched']:
            row['window_note'] = f"recent window starts {ad['recent_from']}, after launch {ad['launched']}: read both"
        out[name] = row
    return {'rule': 'last touch = ledger ad tag at payment; first touch = attribution audit acquired_ad',
            'ads': out}


def budget_steps(case: dict) -> dict:
    """Budget moves from budget-edit activities, never from delivered spend; spend projections capped.

    case: edits [{at, old, new}] (one ad set or campaign), optional spend_by_day {day: spend}, optional
    pace {spent, hours, budgets [daily budgets of every active ad set and campaign]}.
    """
    steps = []
    for e in sorted(case.get('edits') or [], key=lambda x: x['at']):
        pct = (e['new'] - e['old']) / e['old'] if e['old'] else None
        steps.append({'at': e['at'], 'old': e['old'], 'new': e['new'],
                      'change': None if pct is None else round(pct, 3),
                      'over_limit': pct is not None and pct > BUDGET_STEP_LIMIT + 1e-9})
    out = {'source': 'budget-edit activity log', 'steps': steps,
           'over_limit': [s['at'] for s in steps if s['over_limit']]}
    spend = case.get('spend_by_day') or {}
    if spend:
        keys = sorted(spend)
        out['delivered_spend'] = {
            'note': 'delivered spend, not a budget edit: delivery may run up to 75% over budget on a day',
            'by_day': {k: spend[k] for k in keys},
            'day_change': {keys[i]: round(spend[keys[i]] / spend[keys[i - 1]] - 1, 3)
                           for i in range(1, len(keys)) if spend[keys[i - 1]]}}
    pace = case.get('pace')
    if pace:
        budget_sum = sum(pace['budgets'])
        straight = pace['spent'] / pace['hours'] * 24 if pace['hours'] else None
        cap = budget_sum * OVERDELIVERY
        # a day's spend tracks the active budget sum; overdelivery up to 1.75x is a ceiling, not a forecast
        out['pace'] = {'budget_sum': round(budget_sum, 2), 'straight_line': straight and round(straight, 2),
                       'ceiling': round(cap, 2),
                       'projected': None if straight is None else round(min(straight, budget_sum), 2),
                       'capped': straight is not None and straight > budget_sum}
    return out


def steps(case: dict) -> dict:
    """Split a step claim by step for the same hours: which step moved first, and is it the claimed one.

    case: claim_step, partial_day (bool), same_hours ('00:00-09:00 PT' or None),
    steps [{name, before [x, n], after [x, n]}] in funnel order.
    """
    if case.get('partial_day') and not case.get('same_hours'):
        return {'hold': 'a partial day compared without a same-hours window: re-read every day to the same hour'}
    rows = []
    for st in case['steps']:
        (a, n1), (c, n2) = st['before'], st['after']
        rows.append({'step': st['name'], 'before': round(a / n1, 4) if n1 else None,
                     'after': round(c / n2, 4) if n2 else None, 'p': round(fisher_two_sided(a, n1, c, n2), 4)})
    moved = next((r['step'] for r in rows if r['p'] < ALPHA), None)
    claim = case.get('claim_step')
    return {'same_hours': case.get('same_hours'), 'steps': rows, 'first_moved': moved,
            'claim_step': claim, 'claim_matches': None if claim is None else claim == moved}


# ------------------------------------------------------------------ ledger
def _rows() -> list[dict]:
    path = ledger_path()
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def _append(row: dict) -> None:
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as f:
        f.write(json.dumps(row, sort_keys=True) + '\n')


def record(case: dict, today: dt.date | None = None) -> dict:
    today = today or dt.date.today()
    result = checked(case)
    row = {'kind': 'verdict', 'test': case['test'], 'recorded': today.isoformat(), 'window': case.get('window'),
           'definitions': case.get('definitions'),
           'observe_after': (today + dt.timedelta(days=case.get('observe_days', 14))).isoformat(), 'result': result}
    try:
        row['id'] = f"{case['test']}@{today.isoformat()}#{len(_rows()) + 1}"
        _append(row)
    except OSError as exc:  # the ledger is side work: a failed write never loses the verdict
        row['ledger'] = f'unwritten: {exc.__class__.__name__}'
    return row


def prior(test: str) -> dict | None:
    rows = [r for r in _rows() if r.get('kind') == 'verdict' and r['test'] == test]
    return rows[-1] if rows else None


def compare(case: dict) -> dict:
    before, now = prior(case['test']), checked(case)
    out = {'test': case['test'], 'prior': before and before['id'], 'platforms': {}}
    if before and before.get('definitions') != case.get('definitions'):
        out['apples_to_apples'] = 'NO: metric definitions differ from the prior; align them before comparing'
        out['platforms'] = dict.fromkeys(now['platforms'], 'held: other metric definitions than the prior, nothing to compare')
        return out
    if not now['corroborated']:
        out['hold'] = now['hold']
    for plat, res in now['platforms'].items():
        old = (before or {}).get('result', {}).get('platforms', {}).get(plat)
        if not now['corroborated']:
            out['platforms'][plat] = 'held: the new reading is not corroborated'
        elif not old:
            out['platforms'][plat] = 'no prior'
        elif not (before or {}).get('result', {}).get('corroborated', True):
            out['platforms'][plat] = 'prior was held (not corroborated): no comparison'
        elif not res.get('winner'):
            out['platforms'][plat] = f"too small (prior {old['verdict']})"
        elif not old.get('winner'):
            out['platforms'][plat] = f"no prior winner (prior {old['verdict']})"
        elif res['winner'] == old.get('winner'):
            out['platforms'][plat] = f"confirms ({res['winner']} wins)"
        else:
            out['platforms'][plat] = f"contradicts (prior winner {old.get('winner')}, now {res['winner']})"
    return out


def outcome(vid: str, result: str, quote: str) -> dict:
    row = {'kind': 'outcome', 'id': vid, 'result': result, 'quote': quote, 'at': dt.date.today().isoformat()}
    _append(row)
    return row


def due(today: dt.date | None = None) -> list[dict]:
    today_s = (today or dt.date.today()).isoformat()
    rows = _rows()
    scored = {r['id'] for r in rows if r.get('kind') == 'outcome'}
    return [r for r in rows if r.get('kind') == 'verdict' and r['id'] not in scored and r['observe_after'] <= today_s]


PICK = re.compile(r'\(recommended|\brecommend|\bmy pick\b|\bshould (?:we|i)\b|\bi(?:\'d|’d| would) \w+|\byour (?:part|call)\b|\breply [`"“\']', re.I)
SALES = re.compile(r"\b(?:arms?|a/b|variants?|experiments?|test|pric(?:e|es|ing)|paywalls?|offers?|discounts?|trials?|onboarding|ads?|"
                   r"campaigns?|budgets?|plans?|members?|revenue|sales|ltv|conversion|revert\w*)\b|\$\d", re.I)
BATCH, TEXT_CAP = 40, 1500
ASK_WHICH = """You get numbered replies an agent wrote to the owner of an app. For each reply decide two things.
business: does it recommend, ask for or announce a choice about an A/B test arm (keep, turn off, lock in), a price, an offer, the paywall, onboarding, ads or ad budget, taking a change back because sales moved, or which product work goes first for revenue? No for bugs, repairs, security, legal or store rules, looks with no sales claim, agent tools and settings, sending a message, walking through a test, and merging something whose choice was made before.
shown: "both" when the reply gives a value for lifetime value against acquisition cost (LTV:CAC) and one for revenue per user; "not yet" when it says why they cannot be measured yet, names the number it should move and the date or sample at which it is read; else "missing".
Answer with one JSON object: {"replies": [{"n": 1, "business": true, "shown": "missing", "pick": "the choice in at most 12 words"}]}, one entry per reply."""


def replies(root: str, days: float = 1, now: float | None = None, ask=None) -> dict:
    """Score 1 of KPIS.md 7 over the replies he got, kept in the ledger."""
    import ask_audit
    import auditor
    now, ask = now or time.time(), ask or (lambda text: auditor.model(ASK_WHICH, text))
    found = [r for r in ask_audit.read_chats(root, now - days * 86400, now)[1]
             if any(PICK.search(p) and SALES.search(p) for p in re.split(r'\n\s*\n', r['text']))]
    out = {'kind': 'replies', 'root': root, 'at': dt.datetime.fromtimestamp(now).astimezone().isoformat(timespec='minutes'), 'days': days,
           'read': 0, 'unread': 0, 'decisions': 0, 'shown': 0, 'missing': []}
    for i in range(0, len(found), BATCH):
        part = found[i:i + BATCH]
        got = ask('\n\n'.join(f"=== REPLY {n} ===\n{r['text'][:TEXT_CAP]}" for n, r in enumerate(part, 1)))[0]
        rows = got.get('replies') if isinstance(got, dict) else None
        by = {r['n']: r for r in rows or [] if isinstance(r, dict) and isinstance(r.get('business'), bool) and r.get('shown') in ('both', 'not yet', 'missing')}
        for n, reply in enumerate(part, 1):
            if n not in by:
                out['unread'] += 1
                continue
            out['read'] += 1
            if by[n]['business']:
                out['decisions'] += 1
                out['shown'] += by[n]['shown'] != 'missing'
                if by[n]['shown'] == 'missing':
                    out['missing'].append({'at': dt.datetime.fromtimestamp(reply['t']).astimezone().isoformat(timespec='minutes'),
                                           'chat': reply['sid'], 'pick': str(by[n].get('pick') or '')[:160]})
    out['share'] = round(out['shown'] / out['decisions'], 3) if out['decisions'] else None
    _append(out)
    return out


def score() -> dict:
    judged = [r for r in _rows() if r.get('kind') == 'outcome' and r['result'] != 'too-small']
    right = sum(r['result'] == 'confirmed' for r in judged)
    return {'scored': len(judged), 'confirmed': right, 'accuracy': round(right / len(judged), 3) if judged else None,
            'contradicted': [r['id'] for r in judged if r['result'] == 'contradicted']}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='Corroborated KPI verdicts and their outcome ledger.')
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('judge', 'record', 'compare', 'decompose', 'per_ad', 'budget', 'steps'):
        sub.add_parser(name).add_argument('case')
    sub.add_parser('prior').add_argument('test')
    o = sub.add_parser('outcome')
    o.add_argument('id')
    o.add_argument('result', choices=('confirmed', 'contradicted', 'too-small'))
    o.add_argument('--quote', required=True)
    r = sub.add_parser('replies')
    r.add_argument('--root', required=True)
    r.add_argument('--days', type=float, default=1)
    sub.add_parser('due')
    sub.add_parser('score')
    a = ap.parse_args(argv)

    def load(p):
        return json.loads(Path(p).read_text())

    run = {'judge': lambda: checked(load(a.case)), 'record': lambda: record(load(a.case)),
           'compare': lambda: compare(load(a.case)), 'decompose': lambda: decompose(load(a.case)),
           'per_ad': lambda: per_ad(load(a.case)), 'budget': lambda: budget_steps(load(a.case)),
           'steps': lambda: steps(load(a.case)),
           'prior': lambda: prior(a.test),
           'outcome': lambda: outcome(a.id, a.result, a.quote), 'due': due, 'score': score,
           'replies': lambda: replies(a.root, a.days)}
    print(json.dumps(run[a.cmd](), indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
