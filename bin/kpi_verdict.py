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
  due | score         verdicts past observe_after with no outcome; accuracy of scored verdicts. The
                      end-of-session learning reads both.

Rule table (first match wins, per platform):
  1. registry stopped/paused and no live readout      -> delete (control for everyone, drop switch + arm)
  2. switch at 0 or 100 and no live readout           -> lock in as running (drop switch + dead arm)
  3. an arm with 0 dealt: 0 eligible opportunities    -> expected (no eligible traffic)
                          eligible > 0 or unknown     -> investigate (count eligibility / dealing is broken)
  4. decision p < alpha / comparisons                 -> the winner on LTV per dealt is locked in; a losing
     (economic p when payer revenue differs,             challenger is reverted (live) or kept off (off);
      else Fisher on buyers/dealt)                       paid % significantly against the winner: keep, conflict
  5. not significant, pay feature                     -> ships on unless LTV per dealt leans worse (a lean)
  6. not significant, days < horizon                  -> keep (too small; sample per arm printed)
  7. not significant, days >= horizon                 -> lock in the registry's inconclusive default

Reuse: scipy.stats.fisher_exact (scipy/scipy, 15k stars) is the mainstream call. Config Python is
stdlib-only (references/code-best-practices.md § Mainstream first), so its two-sided definition (sum of
tables no more likely than the observed one) is copied, not imported, and the test pins scipy's values:
https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.fisher_exact.html
The CI is Newcombe's hybrid score interval, equal to statsmodels confint_proportions_2indep(method='newcomb'),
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
import sys

ALPHA = 0.05
TOLERANCE = 0.05  # a second derivation more than 5% (or 1 buyer, or 1 cent) off is a named mismatch
PAYER_REVENUE_GAP = 0.05  # payer revenue differing more than this needs its own economic test
Z = NormalDist().inv_cdf


def ledger_path() -> Path:
    return Path(os.environ.get('AGENT_VERDICT_STATE') or Path.home() / '.agents/state/verdicts.jsonl')


# ------------------------------------------------------------------ statistics
def fisher_two_sided(a: int, n1: int, c: int, n2: int) -> float:
    """Two-sided Fisher exact p for a/n1 vs c/n2 successes."""
    k, n = a + c, n1 + n2
    lo, hi = max(0, k - n2), min(k, n1)
    total = math.comb(n, k)

    def prob(x: int) -> float:
        return math.comb(n1, x) * math.comb(n2, k - x) / total

    observed = prob(a)
    return min(1.0, sum(p for p in (prob(x) for x in range(lo, hi + 1)) if p <= observed * (1 + 1e-7)))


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


def cac_per_dealt(plat: dict) -> float | None:
    """Real ad spend over the platform's arrivals on the same days; one CAC for every arm."""
    if plat.get('spend') and plat.get('arrivals'):
        return plat['spend'] / plat['arrivals']
    return None


def kpis(arm: dict, cac: float | None, renewal: dict | None) -> dict:
    dealt, buyers, rev = arm['dealt'], arm['buyers'], arm.get('revenue', 0.0)
    ltv = first_year_ltv(arm, renewal)
    return {
        'dealt': dealt, 'buyers': buyers, 'paid_pct': round(100 * buyers / dealt, 2),
        'rev_per_dealt': round(rev / dealt, 2),
        'rev_per_payer': round(rev / buyers, 2) if buyers else None,
        'ltv_per_buyer': round(ltv / buyers, 2) if buyers else None,
        'ltv_per_dealt': round(ltv / dealt, 4),
        'ltv_cac': round(ltv / dealt / cac, 2) if cac else None,
    }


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
    """Every headline cell needs a second derivation, per arm or as a whole-test provider total."""
    gaps, mismatches = [], []
    total = case.get('second_total')
    if isinstance(total, dict) and any(k in total for k in ('buyers', 'revenue')):
        arms = [a for p in case['platforms'].values() for k, a in p.items()
                if k in ('control', 'challenger') and a.get('dealt')]
        summed = {'buyers': sum(a['buyers'] for a in arms), 'revenue': round(sum(a.get('revenue', 0) for a in arms), 2)}
        return gaps, _mismatch('all arms', summed, total)
    for plat, arms in case['platforms'].items():
        for side in ('control', 'challenger'):
            arm = arms.get(side)
            if not arm or not arm.get('dealt'):
                continue
            second = arm.get('second')
            if not isinstance(second, dict) or not any(k in second for k in ('buyers', 'revenue')):
                why = second if isinstance(second, str) else 'add "second" with buyers or revenue from another source'
                gaps.append(f'{plat} {side}: no second derivation ({why})')
            else:
                mismatches += _mismatch(f'{plat} {side}', arm, second)
    return gaps, mismatches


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
        p_exact, payer_gap = None, False
        if ctl['dealt'] and chg['dealt']:
            paid_p = fisher_two_sided(chg['buyers'], chg['dealt'], ctl['buyers'], ctl['dealt'])
            res['paid_p'] = round(paid_p, 4)
            res['ci_pts'] = diff_ci(chg['buyers'], chg['dealt'], ctl['buyers'], ctl['dealt'])
            res['n_per_arm_needed'] = n_needed(chg['buyers'] / chg['dealt'], ctl['buyers'] / ctl['dealt'], alpha)
            rc, rh = res['control']['rev_per_payer'], res['challenger']['rev_per_payer']
            payer_gap = bool(rc and rh and abs(rc - rh) / max(rc, rh) > PAYER_REVENUE_GAP)
            if payer_gap and 'rev_p' not in arms:
                out['gaps'].append(f'{plat}: revenue per payer {rh} vs {rc}; add rev_p from a per-user test of '
                                   'revenue per dealt (conversion alone does not decide it)')
            p_exact = arms['rev_p'] if payer_gap and 'rev_p' in arms else paid_p
            res['p'] = round(p_exact, 4)
            res['p_basis'] = 'revenue per dealt' if payer_gap and 'rev_p' in arms else 'buyers per dealt'
        res['verdict'], res['deciding'], res['winner'] = decide(case, arms, res, p_exact, alpha)
        if p_exact is not None and res['p_basis'] == 'buyers per dealt' and payer_gap:
            res['verdict'], res['winner'] = 'hold (needs revenue test)', None
        if res['verdict'] == 'keep (too small)' and ('days' not in case or 'horizon_days' not in case):
            out['gaps'].append(f'{plat}: days or horizon_days missing; take the horizon from the test registry')
        out['platforms'][plat] = res
    out['corroborated'] = not out['gaps'] and not out['mismatches']
    if not out['corroborated']:
        out['hold'] = 'not deliverable as a verdict: close every gap and explain or fix every mismatch first'
    return out


def decide(case: dict, arms: dict, res: dict, p: float | None, alpha: float) -> tuple[str, str, str | None]:
    registry, state = case.get('registry', 'running'), str(case.get('state', 'split'))
    if p is None:
        if registry in ('stopped', 'paused'):
            return 'delete', f'registry {registry}', None
        if state in ('0', '100'):
            return 'lock in as running', f'switch at {state}%', None
        eligible = arms.get('eligible', case.get('eligible'))
        if eligible is None:
            return 'investigate', 'an arm has 0 dealt; count eligible opportunities before judging', None
        if eligible == 0:
            note = case.get('eligible_note', 'no eligible traffic')
            return 'expected', f'0 dealt, 0 eligible opportunities ({note})', None
        return 'investigate', f'0 dealt but {eligible} eligible opportunities: dealing is broken', None
    c, h = res['control'], res['challenger']
    lean = h['ltv_per_dealt'] - c['ltv_per_dealt']
    rate = f"{h['buyers']}/{h['dealt']} vs {c['buyers']}/{c['dealt']}, p {res['p']} ({res['p_basis']})"
    if c.get('ltv_cac') and h.get('ltv_cac'):
        rate += f", LTV:CAC {h['ltv_cac']} vs {c['ltv_cac']}"
    if registry in ('stopped', 'paused'):
        rate += f'; registry says {registry} but it deals: refresh the registry'
    challenger_on = case.get('challenger_on', state in ('split', '100'))
    winner = 'challenger' if lean > 0 else 'control' if lean < 0 else None
    if p < alpha and winner:
        paid_against = res['paid_p'] < alpha and (h['buyers'] / h['dealt'] > c['buyers'] / c['dealt']) != (winner == 'challenger')
        if paid_against and res['p_basis'] == 'revenue per dealt':
            return 'keep (conflict)', rate + '; paid % moves against the LTV winner', None
        if winner == 'challenger':
            return 'lock in challenger', rate, winner
        return ('revert' if challenger_on else 'keep off'), rate, winner
    if case.get('pay_feature'):  # a pay feature ships on unless the data leans against it
        if lean < 0:
            return ('revert' if challenger_on else 'keep off'), rate + ' (lean, not significant)', None
        return ('lock in challenger' if challenger_on else 'turn on'), rate + ' (lean, not significant)', None
    need = res.get('n_per_arm_needed')
    if case.get('days', 0) < case.get('horizon_days', math.inf):
        return 'keep (too small)', rate + (f'; about {need} per arm to call it' if need else ''), None
    default = case.get('inconclusive_default', 'control')
    return f'lock in {default}', rate + '; horizon reached, inconclusive', None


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
    result = judge(case)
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
    before, now = prior(case['test']), judge(case)
    out = {'test': case['test'], 'prior': before and before['id'], 'platforms': {}}
    if before and before.get('definitions') != case.get('definitions'):
        out['apples_to_apples'] = 'NO: metric definitions differ from the prior; align them before comparing'
    for plat, res in now['platforms'].items():
        old = (before or {}).get('result', {}).get('platforms', {}).get(plat)
        if not old:
            out['platforms'][plat] = 'no prior'
        elif not res.get('winner'):
            out['platforms'][plat] = f"too small (prior {old['verdict']})"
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


def score() -> dict:
    judged = [r for r in _rows() if r.get('kind') == 'outcome' and r['result'] != 'too-small']
    right = sum(r['result'] == 'confirmed' for r in judged)
    return {'scored': len(judged), 'confirmed': right, 'accuracy': round(right / len(judged), 3) if judged else None,
            'contradicted': [r['id'] for r in judged if r['result'] == 'contradicted']}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='Corroborated KPI verdicts and their outcome ledger.')
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('judge', 'record', 'compare'):
        sub.add_parser(name).add_argument('case')
    sub.add_parser('prior').add_argument('test')
    o = sub.add_parser('outcome')
    o.add_argument('id')
    o.add_argument('result', choices=('confirmed', 'contradicted', 'too-small'))
    o.add_argument('--quote', required=True)
    sub.add_parser('due')
    sub.add_parser('score')
    a = ap.parse_args(argv)

    def load(p):
        return json.loads(Path(p).read_text())

    run = {'judge': lambda: judge(load(a.case)), 'record': lambda: record(load(a.case)),
           'compare': lambda: compare(load(a.case)), 'prior': lambda: prior(a.test),
           'outcome': lambda: outcome(a.id, a.result, a.quote), 'due': due, 'score': score}
    print(json.dumps(run[a.cmd](), indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
