#!/usr/bin/env python3
"""Count-only quiet-report audit. Replay stays in the source profile; stdout is aggregates, never text."""
import argparse
import json
import math
import os
import sys
from pathlib import Path

LATE_MINUTES = 30
HELD = 'would_have_been_held'
THROUGH = 'would_have_gone_through'


def finite(value):
    return type(value) in (int,float) and math.isfinite(value)


def audit(kind,sender,recipient,at,source_at=None,rules=None,expected_kind=None):
    """The policy is simulated even if its future writer switch changes. No command or message is withheld."""
    rules=rules or {};kinds=rules.get('kinds',{})
    same_profile=bool(recipient.get('profile')) and sender.get('profile')==recipient['profile']
    parent=bool(sender.get('parent')) and sender['parent']==recipient.get('address')
    top=recipient.get('role')=='orchestrator' and (same_profile or sender.get('scope')=='config')
    upstream=sender.get('role') in ('worker','sub-orchestrator') and bool(parent or top)
    routine=kinds.get(kind,{}).get('routine') is True
    minutes=(at-source_at)/60 if finite(at) and finite(source_at) and source_at<=at else None
    truth=expected_kind if expected_kind in kinds else None
    return dict(decision=HELD if upstream and routine else THROUGH,minutes=minutes,actual_held=False,
                configured_enabled=(rules.get('quiet_reports') or {}).get('enabled') is True,
                expected_kind=truth,expected_routine=kinds[truth]['routine'] if truth else None)


def summarize(rows):
    from agent_door import table
    known=table()['kinds'];groups={}
    for row in rows:
        kind=row.get('kind');decision=row.get('decision')
        key=(kind if isinstance(kind,str) and kind in known else 'unknown',
             decision if decision in (HELD,THROUGH) else 'unobserved_audit')
        out=groups.setdefault(key,dict(kind=key[0],decision=key[1],count=0,late=0,minutes_late=0.0,
                                      unknown_minutes=0,unknown_truth=0,must_know_would_hold=0,unobserved_audit=0))
        out['count']+=1;minutes=row.get('minutes')
        if finite(minutes):
            out['late']+=int(minutes>LATE_MINUTES);out['minutes_late']+=max(0,minutes-LATE_MINUTES)
        else:out['unknown_minutes']+=1
        out['unknown_truth']+=int(row.get('expected_routine') is None)
        out['must_know_would_hold']+=int(row.get('expected_routine') is False and row.get('decision')==HELD)
        out['unobserved_audit']+=int(key[1]=='unobserved_audit' or row.get('audit_unavailable',False))
    for out in groups.values():
        if out['unknown_minutes']==out['count']:out['minutes_late']=None
    return [groups[key] for key in sorted(groups)]


def replay(path,rules):
    from agent_door import message_kind
    from agent_sends import digests
    rows=[]
    with Path(path).open(encoding='utf-8') as source:
        for number,line in enumerate(source,1):
            if not line.strip():continue
            record=json.loads(line)
            if not isinstance(record,dict) or not isinstance(record.get('text'),str) or not record['text'].strip():
                raise ValueError('invalid replay message at row '+str(number))
            expected=record.get('expected_kind')
            if expected is not None and expected not in (*rules['kinds'],'unknown'):raise ValueError('invalid expected kind at row '+str(number))
            sender=record.get('sender') or {};recipient=record.get('recipient') or {}
            if not isinstance(sender,dict) or not isinstance(recipient,dict):raise ValueError('invalid native identity at row '+str(number))
            kind=message_kind(record['text'],rules)
            rows.append(dict(at=record.get('at') if finite(record.get('at')) else None,kind=kind,hashes=digests(record['text']),
                             **audit(kind,sender,recipient,record.get('at'),record.get('source_at'),rules,expected)))
    if not rows:raise ValueError('no replay messages')
    return rows


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='cmd',required=True)
    replay_=sub.add_parser('replay');replay_.add_argument('--file',type=Path,required=True);replay_.add_argument('--output',type=Path,required=True)
    sub.add_parser('report')
    args=parser.parse_args(argv)
    try:
        from agent_door import table,rows as observed
        if args.cmd=='replay':
            data=replay(args.file,table())
            args.output.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            with open(os.open(args.output,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w',encoding='utf-8') as out:
                for row in data:out.write(json.dumps(row)+'\n')
        else:
            data=observed(2)
            if data is None:raise ValueError('unobserved counter source')
        result=summarize(data)
        print(json.dumps(result))
        if result:
            try:
                import time,orchestrator_log
                orchestrator_log._append([dict(t='quiet-report-audit',at=time.time(),count_only=True,messages=len(data),
                    actual_held=0,would_hold=sum(r.get('decision')==HELD for r in data))],orchestrator_log.log_path())
            except Exception:pass
        return 0
    except (OSError,ValueError,KeyError,TypeError) as error:
        print('quiet-report replay/report unavailable: '+type(error).__name__,file=sys.stderr)
        return 1


if __name__=='__main__':sys.exit(main())
