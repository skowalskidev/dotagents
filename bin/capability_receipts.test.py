#!/usr/bin/env python3
"""Unchanged landing receipt cases moved with their parser; no runtime guard tests."""
import json

import time

from datetime import date, timedelta

import importlib.util

import os

import subprocess

import sys

import tempfile

from pathlib import Path

GUARD = Path(__file__).with_name("capability_receipts.py")
FAILS=[]
spec=importlib.util.spec_from_file_location("capability_receipts",GUARD)
guard=importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

def receipt(**changes):
    record = dict(capability='retry',option='Python stdlib',selected='Python stdlib',
                  adoption=dict(kind='official',value='Python Software Foundation',source='https://docs.python.org/3/library/'),
                  maintenance=dict(event='maintainer release event',at=date.today().isoformat(),source='https://www.python.org/downloads/'))
    record.update(changes)
    return record

def test_mainstream_capability_decision():
    today=date(2026,12,17)
    now=today.isoformat()
    existing=receipt(option='OpenAI Realtime API',selected='OpenAI Realtime API',
                     adoption=dict(kind='official',value='OpenAI',source='https://developers.openai.com/api/docs/guides/realtime'),
                     maintenance=dict(at=now,event='fixture release',source='https://developers.openai.com/api/docs/changelog'))
    selected=receipt(maintenance=dict(at=now,event='fixture release',source='https://www.python.org/downloads/'))
    row=dict(id='offline',status='unsupported',source='https://developers.openai.com/api/docs/guides/realtime#sessions',
             checked_at=now,finding='Hosted session setup requires connectivity.',impact='blocks-requested-outcome',
             requirement='offline calls',quote='Calls must work offline.',request_source='fixture brief / offline',
             consequence='A caller without connectivity cannot start a session.',
             probe=dict(kind='unavailable',evidence='The offline fixture can check transport shape only.'))
    decision=dict(kind='custom',decided_at=now,capabilities=[row],blocking='offline',
                  extension_limit='A local wrapper cannot reach a hosted session offline.')
    replacement=dict(existing,selected='Python stdlib',reason='Offline operation is required.',selected_evidence=selected)
    def valid(record):
        return not guard.validate_capability(record,today)
    assert valid(existing) and valid(dict(existing,decision={'kind':'extend'}))
    assert valid(dict(replacement,decision=decision))
    assert valid(dict(replacement,decision=dict(decision,kind='alternative')))
    assert valid(dict(existing,decision=dict(decision,kind='unavailable')))
    assert not valid(replacement) and not valid(dict(replacement,decision={'kind':'reuse'}))
    assert not valid(dict(replacement,decision=dict(decision,capabilities=[])))
    for field,wrong in (('status','supported'),('status','unknown'),('impact','minor'),('impact','unrequested'),
                        ('quote',''),('request_source',''),('requirement',''),('consequence',''),('finding',''),
                        ('source','https://unrelated.example/docs'),('probe',{}),('checked_at','2025-01-01')):
        changed=dict(decision,capabilities=[dict(row,**{field:wrong})])
        assert not valid(dict(replacement,decision=changed)), field
    repo=receipt(option='fixture',selected='fixture',
                 adoption=dict(kind='stars',value=1000,source='https://github.com/example/fixture'),
                 maintenance=dict(at=now,event='fixture release',source='https://github.com/example/fixture/releases'))
    for other in ('fixture-other/releases/v1','fixture/%2e%2e/other/releases/v1'):
        changed=dict(repo,maintenance=dict(repo['maintenance'],source='https://github.com/example/'+other))
        assert not valid(changed), 'a different repository supplied maintenance'
    brew=dict(repo,option='libexample',selected='libexample',package_source='https://formulae.brew.sh/formula/libexample')
    assert valid(brew), 'a Homebrew name is tied to its repository by its page in the Homebrew index'
    for page in ('https://formulae.brew.sh/formula/other','https://brew.example/formula/libexample',''):
        assert not valid(dict(brew,package_source=page)), page
    assert not valid(dict(brew,adoption=dict(repo['adoption'],value=999))), 'too few stars'
    finding=dict(row,source='https://github.com/example/fixture/blob/main/docs.md')
    assert valid(dict(repo,decision=dict(decision,kind='unavailable',capabilities=[finding])))
    for foreign in ('https://github.com/example/other/issues/1','https://github.com/example/fixture/%2e%2e/other/docs'):
        assert not valid(dict(repo,decision=dict(decision,kind='unavailable',capabilities=[dict(finding,source=foreign)])))
    assert guard.capability_inventory('Capabilities: ["retry"]\nmainstream: '+json.dumps(replacement),today)[2]
    old_day=today-timedelta(days=30)
    stale=dict(existing,maintenance=dict(existing['maintenance'],at=old_day.isoformat()),decision=dict(decision,kind='unavailable',
        decided_at=old_day.isoformat(),capabilities=[dict(row,checked_at=old_day.isoformat())]))
    assert not valid(stale) and not guard.validate_capability(stale,old_day)
    assert not valid(dict(existing,decision=dict(kind='unavailable')))
    assert not valid(dict(replacement,decision=dict(decision,extension_limit='')))
    misses=dict(source='fixture / timed-out turns',outcome='latency target missed',observed_at=now)
    assert not valid(dict(existing,decision=dict(kind='reuse',underperformance=misses)))
    assert not valid(dict(replacement,decision=dict(decision,underperformance=misses,
                     capabilities=[dict(row,checked_at='2026-12-16')])))
    assert valid(dict(existing,decision=dict(decision,kind='reuse',underperformance=misses,
                 capabilities=[dict(row,status='supported')])))
    assert not valid(dict(replacement,decision=decision,selected_evidence={'adoption':{'kind':'stars','value':23}}))

REUSE_OK = """## Reuse

| Component | Upstream | Source | Verdict |
|---|---|---|---|
| Realtime session loop | OpenAI Agents SDK RealtimeSession | https://openai.github.io/openai-agents-js/guides/voice-agents/ | reuse |
| Talk-over cancel | semantic_vad with interrupt_response | https://platform.openai.com/docs/guides/realtime-vad | replace |
| Points ledger rounding | nothing upstream does our partner-specific rounding | https://example.com/partner-api | custom |

## Test matrix
"""

REUSE_CONFIG = """fix(x): y

Reuse: deferred follow-up after a PR event
| Component | Upstream | Adoption | Source | Verdict |
|---|---|---|---|---|
| Conditional trigger | Beads issue tracker | 29.7k stars | https://github.com/gastownhall/beads | decide whole tracker swap; migrates obligations.py |
| Conditional trigger | GitHub Actions pull_request closed | official | https://docs.github.com/actions | reject fires in CI, not in the session |
| Conditional trigger | nothing upstream does a session-local wait on a PR merge | n/a | https://docs.temporal.io/ | custom |

Evidence:
"""

def test_reuse_candidates_for_config_repairs():
    check = lambda cond, label: None if cond else FAILS.append(label)
    check(guard.reuse_errors(REUSE_CONFIG, candidates=True) == [], f"valid candidate table: {guard.reuse_errors(REUSE_CONFIG, candidates=True)}")
    check(len(guard.reuse_rows(REUSE_CONFIG)) == 3, "a commit-body Reuse: table stops at the first non-table line")
    check(guard.reuse_decisions(REUSE_CONFIG) == ["Conditional trigger: Beads issue tracker (https://github.com/gastownhall/beads) whole tracker swap; migrates obligations.py"],
          f"decide row not surfaced: {guard.reuse_decisions(REUSE_CONFIG)}")
    check("no ## Reuse" in guard.reuse_errors("fix(x): y\n\nKPI: q", candidates=True)[0], "missing block passed")
    custom_only = "Reuse:\n| Component | Upstream | Adoption | Source | Verdict |\n|---|---|---|---|---|\n| T | nothing upstream does X | n/a | https://a.b | custom |\n"
    check(any("no candidate searched" in e for e in guard.reuse_errors(custom_only, candidates=True)), "custom with no searched candidate passed")
    no_col = REUSE_OK
    check(any("Adoption column" in e for e in guard.reuse_errors(no_col, candidates=True)), "candidate table without Adoption passed")
    check(guard.reuse_errors(no_col) == [], "PR tables stay valid without the Adoption column")
    no_signal = REUSE_CONFIG.replace("29.7k stars", "popular")
    check(any("adoption signal" in e for e in guard.reuse_errors(no_signal, candidates=True)), "candidate with no adoption signal passed")
    no_reason = REUSE_CONFIG.replace("reject fires in CI, not in the session", "reject")
    check(any("reason" in e for e in guard.reuse_errors(no_reason, candidates=True)), "reject without a reason passed")

def test_reuse_table_and_hand_rolled_notes():
    check = lambda cond, label: None if cond else FAILS.append(label)
    check(guard.reuse_errors(REUSE_OK) == [], f"valid reuse table: {guard.reuse_errors(REUSE_OK)}")
    check(len(guard.reuse_rows(REUSE_OK)) == 3, "reuse table rows stop at the next heading")
    check(guard.reuse_errors("## TLDR\nno table") and "no ## Reuse" in guard.reuse_errors("x")[0], "missing section")
    check("no table rows" in guard.reuse_errors("## Reuse\n\nsee plan\n")[0], "section with no table")
    check("header" in guard.reuse_errors("## Reuse\n| A | B |\n|---|---|\n| x | y |\n")[0], "wrong columns")
    bad = REUSE_OK.replace("| custom |", "| bespoke |").replace("https://platform.openai.com/docs/guides/realtime-vad", "docs")
    errs = guard.reuse_errors(bad)
    check(any("verdict" in e for e in errs) and any("Source" in e for e in errs), f"bad verdict and link: {errs}")
    unjustified = REUSE_OK.replace("nothing upstream does our partner-specific rounding", "hand-written")
    check(any("nothing upstream does" in e for e in guard.reuse_errors(unjustified)), "custom row needs justification")


if __name__ == '__main__':
    test_mainstream_capability_decision()
    test_reuse_candidates_for_config_repairs()
    test_reuse_table_and_hand_rolled_notes()
    for failure in FAILS:
        print('FAIL:',failure)
    print('receipt cases passed' if not FAILS else 'receipt cases failed')
    sys.exit(bool(FAILS))
