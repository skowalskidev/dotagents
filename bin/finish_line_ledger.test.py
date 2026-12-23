#!/usr/bin/env python3
"""Tests for bin/finish_line_ledger.py: every verdict-outcome pair classifies as held, wrong or open."""
import importlib.util
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout

spec = importlib.util.spec_from_file_location(
    "fll", os.path.join(os.path.dirname(os.path.abspath(__file__)), "finish_line_ledger.py"))
fll = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fll)

failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)


H = "a" * 40
CASES = [  # verdict, facts, expected held
    ("MERGE", {"state": "MERGED", "head": H}, True),
    ("MERGE", {"state": "MERGED", "head": H, "reverted": True}, False),
    ("MERGE", {"state": "OPEN", "head": H}, False),
    ("CLOSE", {"state": "CLOSED", "head": H}, True),
    ("CLOSE", {"state": "OPEN", "head": H}, False),
    ("CLOSE", {"state": "MERGED", "head": H}, False),
    ("FLAG", {"state": "MERGED", "head": H}, False),
    ("FLAG", {"state": "MERGED", "head": "b" * 40}, True),
    ("FLAG", {"state": "CLOSED", "head": H}, True),
    ("FLAG", {"state": "OPEN", "head": H}, None),
    ("MERGE", {}, None),
]
for verdict, facts, want in CASES:
    _, held = fll.classify({"verdict": verdict, "head": H}, facts)
    check(held is want, f"{verdict} with {facts}: held={held}, want {want}")

with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, "v.jsonl")
    fll.record("o/r", "#12", "merge", H, "green and still valid", path=path)
    rows = fll.read(path)
    check(rows and rows[0]["pr"] == "12" and rows[0]["verdict"] == "MERGE", f"record wrote {rows}")
    for bad in (("o/r", "1", "SHIP", H, "x"), ("o/r", "1", "MERGE", H, " ")):
        try:
            fll.record(*bad, path=path)
            failures.append(f"record accepted {bad}")
        except SystemExit:
            pass
    buf = io.StringIO()
    with redirect_stdout(buf):
        fll.outcomes(30, path=path, facts_for=lambda repo, pr: {"state": "MERGED", "head": H, "reverted": True})
    check("WRONG" in buf.getvalue() and "1 of 1 verdicts wrong" in buf.getvalue(), buf.getvalue())



def test_flag_guard_and_disarm():
    from pathlib import Path
    from unittest.mock import patch
    import decision_ledger
    import monitoring_only
    with tempfile.TemporaryDirectory() as folder:
        root=Path(folder); ledger=root/'verdicts.jsonl'
        def save(rows): ledger.write_text(''.join(json.dumps(r)+'\n' for r in rows))
        def verdict(verdict='FLAG',head=H,at='2026-12-23T01:00:00Z',pr='12',repo='o/r'):
            return dict(at=at,repo=repo,pr=pr,head=head,verdict=verdict,reason='unresolved native check')
        def status(head=H): return fll.merge_status(root,'o/r','12',head,path=ledger)
        with patch.object(decision_ledger,'replay',return_value={}),patch.object(monitoring_only,'origin_slug',return_value='o/r'):
            check(status()['state']=='clear','no FLAG changes ordinary merge')
            save([verdict()]);check(status()['state']=='hold','current FLAG must hold')
            check('unresolved native check' in status()['reason'],'FLAG open point not named')
            check(status('b'*40)['state']=='review','new head must be judged, not held by old head')
            save([verdict(),verdict('MERGE','b'*40,'2026-12-23T02:00:00Z')])
            check(status('b'*40)['state']=='clear','new-head MERGE must free judgement hold')
            check(status()['state']=='hold','MERGE verdict on another head released FLAG')
            save([verdict(pr='13'),verdict(repo='other/repo')]);check(status()['state']=='clear','another PR or repo FLAG leaked')
            save([verdict(),verdict('MERGE',at='2026-12-23T02:00:00Z')]);check(status()['state']=='clear','later MERGE failed to release FLAG')
            save([verdict('MERGE',at='2026-12-23T00:00:00Z'),verdict()]);check(status()['state']=='hold','old verdict released FLAG')
            save([verdict()])
            for ts,action,expected in [('2026-12-23T00:00:00Z','merge','hold'),('2026-12-23T02:00:00Z','merge','clear'),('2026-12-23T02:00:00Z','approve','hold')]:
                native=dict(id='native',ts=ts,pr='12',action=action,status='pending',quote='merge #12',kind='explicit')
                with patch.object(decision_ledger,'replay',return_value={'native':native}),patch.object(decision_ledger,'order_quote',return_value='merge #12') as gate:
                    check(status()['state']==expected,'native order timing/action incorrectly freed FLAG')
                    if expected=='clear':check(gate.called,'existing human gate was bypassed')
            for kind,asked,expected in [('explicit','2026-12-23T02:00:00Z','clear'),('delegated-choice',None,'hold'),('delegated-choice','2026-12-23T02:00:00Z','clear')]:
                native=dict(id='native',ts='2026-12-23T00:00:00Z' if asked else '2026-12-23T02:00:00Z',asked_at=asked,pr='12',action='merge',status='pending',quote='merge #12',kind=kind)
                with patch.object(decision_ledger,'replay',return_value={'native':native}),patch.object(decision_ledger,'order_quote',return_value='merge #12'):
                    check(status()['state']==expected,'native reaffirmation or peer choice incorrectly freed FLAG')
            # A relay's forwarding time cannot supply a native order newer than the FLAG.
            with patch.object(decision_ledger,'waiver_order',return_value=dict(ts='2099-01-01T00:00:00Z',action='merge')):
                check(status()['state']=='hold','relay forwarding time released old FLAG')
            ledger.write_text('{broken\n');check(status()['state']=='hold','unreadable verdict data must hold')
            ledger.write_text('[]\n');check(status()['state']=='hold','invalid verdict row must hold')
            save([verdict()])
            calls=[]
            def route(args):
                calls.append(args)
                if args[1]=='graphql' and '-f' in args:
                    return {'data':{'off':{'pullRequest':{'id':'PR_12'}}}}
                raise AssertionError('unexpected route command')
            route.graphql=lambda query:{'data':{'repository':{'pullRequest':dict(number=12,state='OPEN',headRefOid=H,id='PR_12',autoMergeRequest={'enabledAt':'now'},mergeQueueEntry=None)}}}
            result=fll.disarm(root,'o/r','12',H,path=ledger,route=route)
            check(result['state']=='disarmed','FLAG failed to disarm current armed merge')
            check(any('disablePullRequestAutoMerge' in ' '.join(c) for c in calls),'native disarm mutation absent')
            calls.clear()
            with patch.object(fll,'pull_state',return_value=dict(number=12,state='OPEN',headRefOid='b'*40,id='PR_12',autoMergeRequest={'on':True})):
                result=fll.disarm(root,'o/r','12',H,path=ledger,route=route)
            check(not calls,'old-head FLAG wrote to new head')
            save([verdict(pr='13')]);calls.clear();fll.disarm(root,'o/r','12',H,path=ledger,route=route)
            check(not calls,'unflagged PR changed')

def test_record_flag_uses_the_disarm_owner_and_requires_exact_head():
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as folder:
        path=os.path.join(folder,'verdicts.jsonl')
        with patch.object(fll,'disarm',return_value=dict(state='disarmed',reason='open point')) as off:
            result=fll.record('o/r','12','FLAG',H,'open point',path=path,root=folder)
        check(off.called and result['merge_safety']['state']=='disarmed','recording FLAG bypassed disarm')
        with patch.object(fll,'disarm') as off:
            fll.record('o/r','12','MERGE',H,'new judgement',path=path,root=folder)
        check(not off.called,'MERGE verdict made a service write')
        try:
            fll.record('o/r','12','FLAG','','open point',path=path,root=folder)
            failures.append('FLAG accepted no exact head')
        except SystemExit:
            pass


try:
    test_flag_guard_and_disarm()
    test_record_flag_uses_the_disarm_owner_and_requires_exact_head()
except Exception as error:
    failures.append('FLAG regression: '+type(error).__name__+': '+str(error))

for f in failures:
    print("FAIL", f)
print(f"{len(CASES) + 4 - len(failures)}/{len(CASES) + 4} passed")
sys.exit(1 if failures else 0)
