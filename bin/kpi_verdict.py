#!/usr/bin/env python3
# mainstream: {"capability":"kpi-verdict-statistics","option":"Python standard library","selected":"Python standard library","adoption":{"kind":"official","value":"Python Software Foundation","source":"https://docs.python.org/3/library/statistics.html"},"maintenance":{"at":"2026-12-08","source":"https://www.python.org/downloads/","event":"Python 3.15.3 released 2026-12-08"},"decision":{"kind":"extend"}}
"""Corroborated KPI verdicts for a business question ("revert X?", "which tests to keep?", "turn on Y?").

The deterministic half of /sk:plan-corroborated-data-verdict-ltv-cac-revenue-per-user. The agent gathers
per-arm, per-platform counts from production through the connector routes; this engine does the parts
that drifted when done by hand:

  judge <case.json>   KPI table per platform and arm (revenue per user dealt, revenue per paying customer,
                      first-year LTV per buyer and per dealt, LTV:CAC), Fisher exact two-sided p on
                      buyers/dealt, a 95% CI on the paid-rate difference, the sample each arm needs for
                      80% power when the read is too small, the double check (every headline cell carries a
                      second, independent derivation; each mismatch is named), and one verdict per platform
                      from the fixed rule table below, with the one deciding number.
  record <case.json>  judge, then append the verdict to the private ledger (state/verdicts.jsonl) with the
                      date its real outcome can be read (observe_after).
  prior <test>        the newest recorded verdict for a test: a restarted or redesigned test is compared
                      to it apples to apples (same metric definitions, same exclusions).
  compare <case.json> judge the new reading and state confirms / contradicts / too small against its prior.
  outcome <id> confirmed|contradicted|too-small --quote '<later reading>'
                      the later real outcome, scored by the end-of-session learning.
  due | score         verdicts past observe_after with no outcome; accuracy of scored verdicts.

Rule table (first match wins, per platform):
  1. registry stopped/paused                          -> delete (control for everyone, drop switch + arm)
  2. switch at 0 or 100 with no arm data              -> lock in as running (drop switch + dead arm)
  3. an arm with 0 dealt: 0 eligible opportunities    -> expected (no eligible traffic; name when it can read)
                          eligible > 0 or unknown     -> investigate (count eligibility / dealing is broken)
  4. p < alpha on buyers/dealt (alpha / comparisons)  -> challenger worse on LTV per dealt: revert (on) /
                                                         keep off (off); better: lock in challenger
  5. not significant, challenger off, pay feature     -> lean on LTV per dealt: better turn on, else keep off
  6. not significant, days < horizon                  -> keep (too small; n per arm needed printed)
  7. not significant, days >= horizon                 -> lock in the registry's inconclusive default

Reuse: scipy.stats.fisher_exact (scipy/scipy, 15k stars) is the mainstream call. Config Python is
stdlib-only (references/code-best-practices.md § Mainstream first), so its two-sided definition (sum of
tables no more likely than the observed one) is copied, not imported:
https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.fisher_exact.html
Env: AGENT_VERDICT_STATE (ledger path, tests). No daemon; the end-of-session learning reads `due`/`score`.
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


def diff_ci(a: int, n1: int, c: int, n2: int) -> tuple[float, float]:
    """95% Wald CI on rate(challenger) - rate(control), in percentage points."""
    p1, p2 = a / n1, c / n2
    se = math.sqrt(p1 * (1 - p1) / n1 + p2 * (1 - p2) / n2)
    z = NormalDist().inv_cdf(0.975)
    return (round((p1 - p2 - z * se) * 100, 2), round((p1 - p2 + z * se) * 100, 2))


def n_needed(p1: float, p2: float, power: float = 0.8) -> int | None:
    """Per-arm sample for a two-sided two-proportion z test to detect the observed gap."""
    if p1 == p2:
        return None
    z = NormalDist().inv_cdf
    pbar = (p1 + p2) / 2
    num = (z(1 - ALPHA / 2) * math.sqrt(2 * pbar * (1 - pbar))
           + z(power) * math.sqrt(p1 * (1 - p1) + p2 * (1 - p2))) ** 2
    return math.ceil(num / (p1 - p2) ** 2)


# ------------------------------------------------------------------ KPI table
def kpis(arm: dict, cac_per_dealt: float | None) -> dict:
    dealt, buyers, rev = arm['dealt'], arm['buyers'], arm.get('revenue', 0.0)
    ltv = arm.get('ltv', rev)
    row = {
        'dealt': dealt, 'buyers': buyers, 'paid_pct': round(100 * buyers / dealt, 2) if dealt else None,
        'rev_per_dealt': round(rev / dealt, 2) if dealt else None,
        'rev_per_payer': round(rev / buyers, 2) if buyers else None,
        'ltv_per_buyer': round(ltv / buyers, 2) if buyers else None,
        'ltv_per_dealt': round(ltv / dealt, 2) if dealt else None,
    }
    cac = arm.get('cac_per_dealt', cac_per_dealt)
    row['ltv_cac'] = round(ltv / dealt / cac, 2) if dealt and cac else None
    return row


def double_check(name: str, arm: dict) -> list[str]:
    """Every headline cell needs a second derivation; return each named mismatch or gap."""
    second = arm.get('second')
    if isinstance(second, str) and second.startswith('n/a:'):
        return []
    if not isinstance(second, dict):
        return [f'{name}: no second derivation (add "second" or "n/a: <why>")']
    out = []
    for key in ('buyers', 'revenue'):
        if key in second and key in arm:
            first, other = arm[key], second[key]
            slack = max(1 if key == 'buyers' else 0.01, TOLERANCE * max(abs(first), abs(other)))
            if abs(first - other) > slack:
                out.append(f'{name}: {key} {first} vs {other} ({second.get("source", "second route")})')
    return out


def judge(case: dict) -> dict:
    out = {'test': case['test'], 'platforms': {}, 'mismatches': [], 'gaps': []}
    empty = {'dealt': 0, 'buyers': 0}
    for plat, arms in case['platforms'].items():
        ctl, chg = arms.get('control', empty), arms.get('challenger', empty)
        cac = arms.get('cac_per_dealt')
        res = {'control': kpis(ctl, cac) if ctl['dealt'] else dict(empty),
               'challenger': kpis(chg, cac) if chg['dealt'] else dict(empty)}
        for side, arm in (('control', ctl), ('challenger', chg)):
            if arm['dealt']:
                for line in double_check(f'{plat} {side}', arm):
                    (out['gaps'] if 'no second' in line else out['mismatches']).append(line)
        if ctl['dealt'] and chg['dealt']:
            res['p'] = round(fisher_two_sided(chg['buyers'], chg['dealt'], ctl['buyers'], ctl['dealt']), 4)
            res['ci_pts'] = diff_ci(chg['buyers'], chg['dealt'], ctl['buyers'], ctl['dealt'])
            res['n_per_arm_needed'] = n_needed(chg['buyers'] / chg['dealt'], ctl['buyers'] / ctl['dealt'])
        res['verdict'], res['deciding'] = decide(case, arms, res)
        out['platforms'][plat] = res
    out['corroborated'] = not out['gaps']
    return out


def decide(case: dict, arms: dict, res: dict) -> tuple[str, str]:
    registry, state = case.get('registry', 'running'), str(case.get('state', 'split'))
    alpha = ALPHA / max(1, case.get('comparisons', 1))  # Bonferroni when several arms share one control
    if registry in ('stopped', 'paused'):
        return 'delete', f'registry {registry}'
    if state in ('0', '100') and 'p' not in res:
        return 'lock in as running', f'switch at {state}%'
    if 'p' not in res:
        eligible = arms.get('eligible', case.get('eligible'))
        if eligible is None:
            return 'investigate', 'an arm has 0 dealt; count eligible opportunities before judging'
        if eligible == 0:
            return 'expected', f'0 dealt, 0 eligible opportunities ({case.get("eligible_note", "no eligible traffic")})'
        return 'investigate', f'0 dealt but {eligible} eligible opportunities: dealing is broken'
    c, h = res['control'], res['challenger']
    lean = (h.get('ltv_per_dealt') or 0) - (c.get('ltv_per_dealt') or 0)
    rate = f"{h['buyers']}/{h['dealt']} vs {c['buyers']}/{c['dealt']}, p {res['p']}"
    if c.get('ltv_cac') and h.get('ltv_cac'):
        rate += f", LTV:CAC {h['ltv_cac']} vs {c['ltv_cac']}"
    challenger_on = case.get('challenger_on', state == 'split')
    if res['p'] < alpha:
        if lean < 0 or (lean == 0 and h['buyers'] < c['buyers']):
            return ('revert' if challenger_on else 'keep off'), rate
        return 'lock in challenger', rate
    if case.get('pay_feature') and not challenger_on:
        return ('turn on' if lean > 0 else 'keep off'), rate + ' (lean, not significant)'
    need = res.get('n_per_arm_needed')
    if case.get('days', 0) < case.get('horizon_days', math.inf):
        return 'keep (too small)', rate + (f'; about {need} per arm to call it' if need else '')
    return f"lock in {case.get('inconclusive_default', 'control')}", rate + '; horizon reached, inconclusive'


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
    row = {'id': f"{case['test']}@{today.isoformat()}#{len(_rows()) + 1}", 'kind': 'verdict', 'test': case['test'],
           'recorded': today.isoformat(), 'window': case.get('window'), 'definitions': case.get('definitions'),
           'observe_after': (today + dt.timedelta(days=case.get('observe_days', 14))).isoformat(),
           'result': result}
    try:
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
        elif res.get('p', 1) >= ALPHA:
            out['platforms'][plat] = f"too small (prior {old['verdict']})"
        elif res['verdict'] == old['verdict']:
            out['platforms'][plat] = 'confirms'
        else:
            out['platforms'][plat] = f"contradicts (prior {old['verdict']}, now {res['verdict']})"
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
