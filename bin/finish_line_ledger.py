#!/usr/bin/env python3
"""The verdict ledger behind /sk:ship-finish-line-merge-or-close: each MERGE, CLOSE or FLAG it gives, then the
PR's later outcome, so the end-of-session learning can tune the skill's bar from evidence.

  finish_line_ledger.py record --repo <owner/name> --pr <N> --verdict MERGE|CLOSE|FLAG --head <sha> --reason "<one line>"
  finish_line_ledger.py outcomes [--days 30]     # one line per verdict: its outcome and whether it held

A verdict is WRONG when a MERGE was later reverted or its PR is still open, a CLOSE was reopened or merged, or a
FLAG was merged unchanged at the flagged head (the bar was too cautious). Records live in the untracked
state/finish-line-verdicts.jsonl, never in the public repo: they carry repository names.
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys

LEDGER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "state", "finish-line-verdicts.jsonl")
VERDICTS = ("MERGE", "CLOSE", "FLAG")


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def read(path: str = LEDGER) -> list:
    if not os.path.exists(path):
        return []
    rows = []
    with open(path) as fh:
        for line in fh:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def record(repo: str, pr: str, verdict: str, head: str, reason: str, path: str = LEDGER, *, root=None) -> dict:
    verdict = verdict.upper()
    if verdict not in VERDICTS:
        raise SystemExit(f"verdict must be one of {', '.join(VERDICTS)}")
    if verdict=="FLAG" and not re.fullmatch(r"[0-9a-f]{40}",head):
        raise SystemExit("a FLAG needs the exact current head")
    if not reason.strip():
        raise SystemExit("a verdict needs its one-line reason")
    row = {"at": _now(), "repo": repo, "pr": str(pr).lstrip("#"), "verdict": verdict, "head": head, "reason": reason}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as fh:
        fh.write(json.dumps(row) + "\n")
    if verdict=="FLAG":
        row["merge_safety"]=disarm(root or os.getcwd(),repo,str(pr).lstrip("#"),head,path=path)
    return row


def _strict_rows(path=None):
    """Operational decisions never skip a corrupt row as the analytics reader may."""
    from pathlib import Path
    path = Path(path or LEDGER)
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return []
    rows=[]
    for line in text.splitlines():
        if not line.strip():
            continue
        row=json.loads(line)
        if (not isinstance(row,dict) or row.get('verdict') not in VERDICTS
                or not all(isinstance(row.get(k),str) for k in ('at','repo','pr','head','reason'))
                or not _time(row['at'])):
            raise ValueError('invalid verdict row')
        rows.append(row)
    return rows


def _time(value):
    try:
        stamp=dt.datetime.fromisoformat(str(value).replace('Z','+00:00'))
        return stamp if stamp.tzinfo else None
    except (ValueError,TypeError):
        return None


def merge_status(root,repo,pr,head,*,path=None):
    """Tighten the existing native merge gate; a clear result grants no merge authority."""
    from pathlib import Path
    try:
        rows=[r for r in _strict_rows(path) if r['repo'].casefold()==repo.casefold() and r['pr']==str(pr).lstrip('#')]
        flags=[r for r in rows if r['verdict']=='FLAG']
        if not flags:
            return dict(state='clear',reason='no FLAG')
        matching=[r for r in flags if not r['head'] or not head or r['head']==head]
        flag=max(matching or flags,key=lambda r:_time(r['at']))
        later=lambda r:not matching or _time(r['at'])>_time(flag['at'])
        if head and any(r['verdict']=='MERGE' and r['head']==head and later(r) for r in rows):
            return dict(state='clear',reason='later MERGE verdict on current head')
        import decision_ledger
        import monitoring_only
        if monitoring_only.origin_slug(root).casefold()==repo.casefold():
            for ident,order in decision_ledger.replay(Path(root)).items():
                reaffirmed=decision_ledger._instant(order.get('asked_at'))
                direct=order.get('kind') in (None,'explicit','finish-line')
                instants=[stamp for stamp in (decision_ledger._instant(order.get('ts')) if direct else None,reaffirmed) if stamp]
                stamp=max(instants) if instants else None
                if (order.get('action')=='merge' and order.get('pr')==str(pr) and order.get('kind')!='standing'
                        and stamp and stamp>_time(flag['at'])
                        and decision_ledger.order_quote(Path(root),ident,head=head)):
                    return dict(state='clear',reason='later verified native merge order')
        state='hold' if not head or not flag['head'] or flag['head']==head else 'review'
        reason=('FLAG: '+flag['reason'] if state=='hold' else
                'New head needs its own finish-line judgement; earlier FLAG: '+flag['reason'])
        return dict(state=state,reason=reason,flag=flag)
    except (OSError,ValueError,KeyError,TypeError,AttributeError,RuntimeError) as error:
        return dict(state='hold',reason='Finish-line verdict ledger unreadable: '+type(error).__name__)


def pull_state(route,repo,pr):
    owner,name=repo.split('/')
    query=('query { repository(owner:'+json.dumps(owner)+',name:'+json.dumps(name)+') {'
           'pullRequest(number:'+str(int(pr))+'){id number state headRefOid autoMergeRequest{enabledAt} mergeQueueEntry{id}}}}')
    result=route.graphql(query)
    return result['data']['repository']['pullRequest']


def disarm(root,repo,pr,head,*,path=None,route=None):
    """Remove only the matching currently armed merge through the existing scoped write route."""
    status=merge_status(root,repo,pr,head,path=path)
    if status['state']!='hold' or not status.get('flag'):
        return status
    try:
        import monitoring_only
        import guarded_rollback
        import re
        if (monitoring_only.origin_slug(root).casefold()!=repo.casefold()
                or not re.fullmatch(r'[\w.-]+/[\w.-]+',repo) or not re.fullmatch(r'[1-9]\d*',str(pr))):
            raise ValueError('FLAG origin or PR mismatch')
        route=route or guarded_rollback.github(root,'github.write')
        current=pull_state(route,repo,pr)
        if str(current['number'])!=str(pr) or current['headRefOid']!=head or current['state']!='OPEN':
            return dict(state='unchanged',reason='FLAG does not match the current open head')
        mutations=[]
        if current.get('autoMergeRequest'):
            mutations.append('off:disablePullRequestAutoMerge(input:{pullRequestId:'+json.dumps(current['id'])+'}){pullRequest{id}}')
        if current.get('mergeQueueEntry'):
            mutations.append('out:dequeuePullRequest(input:{id:'+json.dumps(current['id'])+'}){clientMutationId}')
        if not mutations:
            return dict(state='held',reason=status['reason']+'; merge already disarmed')
        # Re-read local authority immediately before the tightening write.
        if merge_status(root,repo,pr,head,path=path)['state']!='hold':
            return dict(state='unchanged',reason='FLAG was superseded before disarm')
        result=route(['api','graphql','-f','query=mutation {'+' '.join(mutations)+'}'])
        if not isinstance(result,dict) or result.get('errors') or not isinstance(result.get('data'),dict):
            raise ValueError('disarm receipt unavailable')
        return dict(state='disarmed',reason=status['reason'])
    except (OSError,ValueError,KeyError,TypeError,RuntimeError,subprocess.SubprocessError) as error:
        return dict(state='hold',reason=status['reason']+'; disarm not confirmed: '+type(error).__name__)


def classify(row: dict, facts: dict) -> tuple:
    """(outcome, held) for one verdict. facts: {state: OPEN|CLOSED|MERGED, head: sha, reverted: bool}; held is
    True, False or None (not decided yet)."""
    state, verdict = facts.get("state", ""), row.get("verdict")
    if not state:
        return "unknown: the PR could not be read", None
    if verdict == "MERGE":
        if facts.get("reverted"):
            return "reverted after merge", False
        return ("merged, no revert", True) if state == "MERGED" else (f"still {state.lower()} after a MERGE", False)
    if verdict == "CLOSE":
        return ("stayed closed", True) if state == "CLOSED" else (f"{state.lower()} again after a CLOSE", False)
    if state == "MERGED" and facts.get("head") and facts.get("head") == row.get("head"):
        return "merged unchanged after a FLAG: the bar was too cautious", False
    if state == "OPEN":
        return "still open, awaiting Simon", None
    return f"{state.lower()} after changes: the FLAG was warranted", True


def gh_facts(repo: str, pr: str) -> dict:
    try:
        view = subprocess.run(["gh", "pr", "view", pr, "-R", repo, "--json", "state,headRefOid"],
                              capture_output=True, text=True, timeout=20)
        info = json.loads(view.stdout) if view.returncode == 0 else {}
        found = subprocess.run(["gh", "pr", "list", "-R", repo, "--state", "all", "--search",
                                f"Revert in:title {repo}#{pr} in:body", "--json", "number"],
                               capture_output=True, text=True, timeout=20)
        reverted = bool(json.loads(found.stdout or "[]")) if found.returncode == 0 else False
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    return {"state": info.get("state", ""), "head": str(info.get("headRefOid", "")).lower(), "reverted": reverted}


def outcomes(days: int, path: str = LEDGER, facts_for=gh_facts) -> int:
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [r for r in read(path) if r.get("at", "") >= cutoff]
    if not rows:
        print(f"no finish-line verdicts in the last {days} days")
        return 0
    wrong = 0
    for r in rows:
        outcome, held = classify(r, facts_for(r["repo"], r["pr"]))
        wrong += held is False
        mark = {True: "held", False: "WRONG", None: "open"}[held]
        print(f"{mark:5} {r['verdict']:5} {r['repo']}#{r['pr']} {r['at'][:10]}: {outcome} (reason: {r['reason']})")
    print(f"{wrong} of {len(rows)} verdicts wrong")
    return 0


def main(argv: list) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--repo", required=True)
    rec.add_argument("--root", default=os.getcwd())
    rec.add_argument("--pr", required=True)
    rec.add_argument("--verdict", required=True)
    rec.add_argument("--head", default="")
    rec.add_argument("--reason", required=True)
    out = sub.add_parser("outcomes")
    out.add_argument("--days", type=int, default=30)
    a = ap.parse_args(argv)
    if a.cmd == "record":
        row=record(a.repo,a.pr,a.verdict,a.head.lower(),a.reason,root=a.root)
        print(json.dumps(row))
        return int(row.get('merge_safety',{}).get('state')=='hold')
    return outcomes(a.days)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
