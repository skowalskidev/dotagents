#!/usr/bin/env python3
"""Observe intended outcomes before closure; reopen failed observations for existing learning.

Private records, shared by config landings and per-ask verdicts. Observations read fresh complete
records from the bound live log, never test results. Existing event hooks and nightly learning
check deadlines; no daemon or arbitrary execution. Atomic JSON under flock follows atomic_file.py.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file


def state_path():
    return Path(os.environ.get('AGENT_OUTCOME_STATE') or Path.home()/'.agents/state/outcomes.json')


def read():
    try:
        return json.loads(state_path().read_text())
    except FileNotFoundError:
        return {}


@contextlib.contextmanager
def transaction():
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = read()
        yield data
        atomic_file.write_text(path, json.dumps(data, indent=1), mode=0o600)


def record_id(session, ask):
    return hashlib.sha256((session+'\0'+ask).encode()).hexdigest()[:24]


def register(session, ask, outcome, observe, live_log='', required=3, within_h=24,
             placement=None, now=None, sha='', root='', owner=''):
    now = time.time() if now is None else now
    if not all(str(x).strip() for x in (session, ask, outcome, observe)) or required < 1 or not math.isfinite(within_h) or within_h <= 0:
        raise ValueError('session, ask, outcome, observe, positive observation count and deadline are required')
    ident = record_id(session, ask)
    with transaction() as data:
        if ident in data:
            row = data[ident]
            if row['outcome'] != outcome or row['observe'] != observe:
                raise ValueError('changed outcome needs a new ask/follow-up record')
            return row
        log = Path(live_log).expanduser().resolve() if live_log else None
        stat = log.stat() if log and log.exists() else None
        row = dict(id=ident, session=session, ask=ask, root=root, outcome=outcome, observe=observe,
                   owner=owner or os.environ.get('HC_TERMINAL_ID') or session,
                   sha=sha, registered_at=now, due_at=now+within_h*3600, within_h=within_h,
                   required=required, successes=0, state='pending', reopened=0, history=[],
                   live_log=str(log) if log else '', offset=0 if placement else (stat.st_size if stat else 0),
                   inode=stat.st_ino if stat else None, device=stat.st_dev if stat else None)
        if placement:
            row['placement'] = placement
        data[ident] = row
        return dict(row)


def reopen(row, reason, now):
    row.pop('waiting', None)
    if row['state'] != 'reopened':
        row['reopened'] += 1
        row.setdefault('history', []).append(dict(result='fail', at=now, reason=reason,
                                                  after_close=row['state']=='observed'))
    row.update(state='reopened', successes=0, next='fix the owning source, deploy, then reset the live baseline')


def fresh_record(row, offset):
    log = Path(row['live_log'])
    with log.open('rb') as stream:
        stat = os.fstat(stream.fileno())
        if row.get('inode') is not None and (stat.st_ino, stat.st_dev) != (row['inode'], row['device']):
            raise ValueError('live log rotated; reset the baseline after checking the source')
        if offset < row['offset']:
            raise ValueError('record predates baseline or was already observed')
        if offset:
            stream.seek(offset-1)
            if stream.read(1) != b'\n':
                raise ValueError('offset must start a complete record')
        raw = stream.readline(1024*1024)
        if not raw.endswith(b'\n'):
            raise ValueError('expected a complete live record')
        return raw.decode('utf-8'), stream.tell(), stat


TEST_EVIDENCE = re.compile(r'\b(?:fixture|replay|pytest|unit tests?|tests? (?:passed|green)|\d+ tests? pass(?:ed)?)\b', re.I)


def observe(ident, offset, quote, result, now=None):
    now = time.time() if now is None else now
    with transaction() as data:
        row = data[ident]
        if row.get('waiting') and result != 'fail':
            raise ValueError('resume the recorded dependency before observing its outcome')
        if row['state'] == 'reopened':
            raise ValueError('apply the follow-up fix and reset the baseline before observing again')
        raw, end, stat = fresh_record(row, offset)
        if not quote.strip() or quote not in raw or TEST_EVIDENCE.search(raw):
            raise ValueError('quote must occur in fresh real-use evidence; tests and replays are ineligible')
        row.update(offset=end, inode=stat.st_ino, device=stat.st_dev)
        if result == 'fail':
            reopen(row, 'intended outcome did not hold: '+quote, now)
        else:
            row['successes'] += 1
            row['history'].append(dict(result='pass', at=now, evidence=row['live_log']+'@'+str(offset)))
            if row['successes'] >= row['required']:
                row.update(state='observed', observed_at=row.get('observed_at',now))
                row['history'].append(dict(result='observed',at=now))
        return dict(row)


def reset(ident, now=None, live_log=None):
    now = time.time() if now is None else now
    with transaction() as data:
        row = data[ident]
        if row.get('waiting'):
            raise ValueError('resume the recorded dependency with event evidence before resetting')
        if live_log:
            row['live_log'] = str(Path(live_log).expanduser().resolve())
        log = Path(row['live_log']) if row['live_log'] else None
        stat = log.stat() if log and log.exists() else None
        row['history'].append(dict(result='reset',at=now))
        row.update(state='pending', successes=0, registered_at=now, due_at=now+row['within_h']*3600,
                   offset=stat.st_size if stat else 0, inode=stat.st_ino if stat else None,
                   device=stat.st_dev if stat else None)
        row.pop('observed_at', None)
        row.pop('window_rows', None)
        return dict(row)


def park(ident, owner, trigger, next_observation, reason, now=None):
    """Record an external dependency without marking success or granting any approval."""
    if not all(str(x).strip() for x in (owner, trigger, next_observation, reason)):
        raise ValueError('parking requires owner, trigger, next observation and dependency evidence')
    now = time.time() if now is None else now
    with transaction() as data:
        row = data[ident]
        if row['state'] != 'pending':
            raise ValueError('only pending observations can wait; repair a reopened outcome first')
        waiting = dict(trigger=trigger, next=next_observation, reason=reason)
        if row.get('waiting') != waiting or row.get('owner') != owner:
            row['owner'] = owner
            row['waiting'] = waiting
            row['history'].append(dict(result='parked', at=now, owner=owner, **waiting))
        return dict(row)


def resume(ident, evidence, now=None, live_log=None):
    """A recorded event resumes observation, never an approval or a successful outcome."""
    if not str(evidence).strip():
        raise ValueError('resuming requires the dependency event evidence')
    now = time.time() if now is None else now
    with transaction() as data:
        row = data[ident]
        if not row.get('waiting'):
            raise ValueError('outcome has no parked dependency')
        log = Path(live_log).expanduser().resolve() if live_log else (Path(row['live_log']) if row['live_log'] else None)
        stat = log.stat() if log and log.exists() else None
        row.pop('waiting')
        row.pop('window_rows', None)
        row['history'].append(dict(result='resumed', at=now, evidence=evidence))
        row.update(registered_at=now, due_at=now+row['within_h']*3600,
                   live_log=str(log) if log else '', offset=stat.st_size if stat else 0,
                   inode=stat.st_ino if stat else None, device=stat.st_dev if stat else None)
        return dict(row)


def scan(now=None):
    """Observe placement windows on their real events; reopen missed deadlines for nightly learning."""
    now = time.time() if now is None else now
    with transaction() as data:
        for row in data.values():
            if row.get('waiting'):
                continue  # Human/event time is not a missed real-use opportunity.
            if row['state'] == 'reopened':
                continue
            policy = row.get('placement')
            if policy and row.get('live_log'):
                try:
                    for _ in range(2000):
                        offset = row['offset']
                        raw, end, stat = fresh_record(row, offset)
                        row.update(offset=end, inode=stat.st_ino, device=stat.st_dev)
                        try:
                            event = json.loads(raw)
                        except ValueError:
                            continue
                        if (not isinstance(event,dict) or event.get('t') != 'placement' or
                                event.get('phase') != 'started' or event.get('os') != 'linux' or
                                event.get('epoch', 0) < row['registered_at'] or TEST_EVIDENCE.search(raw)):
                            continue
                        window = row.setdefault('window_rows', [])
                        window.append(dict(machine=event['machine'], offset=offset))
                        if len(window) < policy['events']:
                            continue
                        share = sum(e['machine']==policy['machine'] for e in window)/len(window)
                        evidence = dict(result='pass' if share >= policy['min_share'] else 'fail',
                                        at=now, count=len(window), share=share, evidence=row['live_log']+'@'+str(offset))
                        row['history'].append(evidence)
                        row['window_rows'] = []
                        if share < policy['min_share']:
                            reopen(row, 'placement share %.3f below %.3f'%(share, policy['min_share']), now)
                            break
                        row['successes'] += 1
                        if row['successes'] >= row['required']:
                            if row['state'] != 'observed':
                                row['history'].append(dict(result='observed',at=now))
                            row.update(state='observed', observed_at=row.get('observed_at',now))
                except (OSError, ValueError, KeyError) as exc:
                    row['waiting_reason'] = str(exc)
            if row['state'] == 'pending' and now >= row['due_at']:
                reopen(row, 'observation deadline missed; inspect real opportunities and follow up', now)
        rows = list(data.values())
    lessons = state_path().with_name('outcome-lessons.md')
    text = '# Outcome follow-ups\n\n'+'\n'.join(
        '- [%s] %s; outcome: %s; observe: %s; next: %s'%(r['id'],r['state'],r['outcome'],r['observe'],r['next'])
        for r in rows if r['state']=='reopened')+'\n'
    if not lessons.exists() or lessons.read_text()!=text:
        atomic_file.write_text(lessons, text, mode=0o600)
    return rows


def verdict(session, ask, before=None, records=None):
    row = (read() if records is None else records).get(record_id(session, ask), {})
    return bool(row.get('state')=='observed' and row.get('observed_at', float('inf')) <=
                (time.time() if before is None else before))


def metadata(bodies):
    """Retain every contributing commit's declared outcome and bounded observation."""
    fields = {}
    for key in ('outcome','observe'):
        values=[]
        for hit in re.finditer(r'^'+key+r':[ \t]*(\S.*(?:\n(?![A-Za-z][\w-]*:|\n).+)*)', bodies, re.I|re.M):
            value=' '.join(hit.group(1).split())
            if key=='observe' and not re.search(r'\b(?:within|after|next)\s+\d+\b|\b\d+[- ](?:hours?|minutes?|days?|events?|uses?|placements?)\b',value,re.I):
                continue
            values.append(value)
        if values:
            fields[key]='; '.join(dict.fromkeys(values))
    return fields


def config_landed(root, sha, bodies, now=None):
    fields = metadata(bodies)
    if set(fields) != {'outcome','observe'}:
        raise ValueError('config changes require Outcome: and Observe: fields')
    return register('config',sha,fields['outcome'],fields['observe'],sha=sha,root=str(root),now=now)


def metrics(asks, records=None):
    data = read() if records is None else records
    done = [a for a in asks if a.get('first_closed_at') or a['verdict']=='done']
    held = 0
    for ask in done:
        row = data.get(record_id(ask['session'],ask['id']),{})
        events = [h for h in row.get('history',[]) if h.get('at',0) <= (ask.get('first_closed_at') or ask.get('closed_at') or 0)
                  and h.get('result') in ('observed','fail','reset')]
        held += bool(events and events[-1]['result']=='observed')
    reopened=0
    for ask in done:
        row=data.get(record_id(ask['session'],ask['id']),{})
        closed_at=ask.get('first_closed_at') or ask.get('closed_at') or float('inf')
        reopened += any(h.get('result')=='fail' and h.get('at',0)>closed_at for h in row.get('history',[]))
    return dict(asksDone=len(done),asksObservedBeforeClose=held,
                observedBeforeCloseRatio=held/len(done) if done else None,
                asksReopenedAfterClose=reopened,
                configOutcomesPending=sum(r['session']=='config' and r['state']!='observed' for r in data.values()),
                observedBeforeCloseSloMet=(held==len(done)),reopenedAfterCloseSloMet=(reopened==0))


def completion_problem(root, session, said):
    """A hand-back may report progress; an ask declared done needs its live verdict first."""
    # A quoted example or a negated status is not the agent claiming an outcome.
    import obligations
    said = obligations._strip_quoted(said)
    said = re.sub(r"\b(?:nothing|none|no (?:items?|prs?|changes?|tasks?|work))\b(?:\s+in\s+[\w./-]+)?\s+"
                  r"(?:(?:has|have|is|are|was|were)\s+)?(?:been\s+)?(?:yet\s+)?"
                  r"\b(?:landed|merged|shipped|deployed|implemented|done|complete|completed|fixed|resolved|finished)\b",
                  'pending', said, flags=re.I)
    said = re.sub(r"\b(?:not|never|hasn't|haven't|isn't|aren't|wasn't|weren't)\s+(?:yet\s+)?"
                  r"(?:been\s+)?(?:landed|merged|shipped|deployed|implemented)\b", 'pending', said, flags=re.I)
    plain=re.sub(r'\bnot(?:\s+yet)?\s+(?:done|complete|completed|fixed|resolved|finished)\b','pending',said,flags=re.I)
    explicit=re.search(r'^(?:[-*]\s*)?(?:done|completed|fixed|resolved|finished|accomplished)\b|\b(?:asks?|repairs?|tasks?|work|changes?|requests?)\b[^.\n]{0,50}\b(?:done|complete|completed|fixed|resolved|finished)\b|\ball (?:done|complete)\b',plain,re.I|re.M)
    implicit=re.search(r'\b(?:landed|merged|shipped|deployed|implemented)\b',plain,re.I)
    pending=re.search(r'\bunverified\b|\b(?:outcomes?|observations?|acceptance|verification)\b[^.\n]{0,70}\b(?:pending|open|remaining|awaiting)\b|\b(?:pending|open|remaining|awaiting)\b[^.\n]{0,40}\b(?:outcomes?|observations?|acceptance|verification)\b',plain,re.I)
    if not explicit and (not implicit or pending):
        return ''
    records = read()
    def waiting(ask):
        row = records.get(record_id(session,ask['id']),{})
        wait = row.get('waiting') or {}
        return isinstance(wait,dict) and row.get('state') == 'pending' and all(
            isinstance(value,str) and value.strip()
            for value in (row.get('owner'),wait.get('trigger'),wait.get('next'),wait.get('reason')))
    text = obligations._ledger_text(root)
    asks = obligations.ask_verdicts(obligations.ledger_asks(text,session),text)
    if asks:
        latest=asks[-1]
        if (latest['verdict'] in ('answered','none') and obligations.question_only(latest['ask'])
                and all((a.get('closed_at') or 0) <= latest.get('ts',0) for a in asks if a['verdict']=='done')):
            return ''
    current_close=max((a.get('closed_at') or 0 for a in asks),default=0)
    missing = [a for a in asks if a['verdict']=='done' and (a.get('closed_at') or 0)==current_close
               and not verdict(session,a['id'],records=records) and not waiting(a)]
    if asks:
        latest=asks[-1]
        if (latest['verdict'] in ('none','open') and not obligations.question_only(latest['ask'])
                and not verdict(session,latest['id'],records=records) and not waiting(latest)):
            missing.append(latest)
    symptoms=[r for r in obligations.store_state(root)[0].values()
              if r.get('source')=='symptom' and r.get('session')==session and r.get('state') not in ('closed','cancelled')]
    if symptoms:
        return 'Keep the reported symptom open until consecutive real-use observations close it: '+', '.join(r['id'] for r in symptoms)
    if not missing:
        return ''
    return ('Outcome proof is missing for '+', '.join(a['id'] for a in missing)+'. '
            'Use outcome_verification.py register with the actual outcome and observation. For a human or future-event '
            'dependency, use park <record-id> --owner <owner> --trigger <event> --next-observation <check> '
            '--reason <dependency-evidence>. Keep the ask open and unobserved. Record the next step with a tool; '
            'do not send filler, repeat a status, or manufacture evidence.')


def stop_problem(root, session, said, stop_hook_active=False):
    """Notify once per unchanged condition; native continuation never retries an impossible wait."""
    if stop_hook_active:
        return ''
    problem = completion_problem(root, session, said)
    if not problem:
        return ''
    # This latch is not a verdict. No outcome, ledger or KPI is closed or credited here.
    path = state_path().with_name('outcome-stop-notices.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256((str(Path(root).resolve())+'\0'+session).encode()).hexdigest()
    states = [(r['id'], r['state'], r.get('reopened',0), r.get('registered_at'), r.get('waiting'))
              for r in read().values() if r.get('session') == session and r.get('ask','') in problem]
    symptoms = []
    if problem.startswith('Keep the reported symptom open'):
        import obligations
        symptoms = [(r['id'],r['state'],r.get('recurrence'),r.get('since'),r.get('successes',0))
                    for r in obligations.store_state(root)[0].values()
                    if r.get('source')=='symptom' and r.get('session')==session and r['id'] in problem]
    fingerprint = hashlib.sha256((problem+json.dumps([sorted(states),sorted(symptoms)],sort_keys=True)).encode()).hexdigest()
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            notices = json.loads(path.read_text())
        except FileNotFoundError:
            notices = {}
        if notices.get(key) == fingerprint:
            return ''
        notices[key] = fingerprint
        atomic_file.write_text(path, json.dumps(notices), mode=0o600)
    return problem


def pending_context(session, owner, records=None):
    """Return the live owner's changed observation state for existing deduplicated next-input context."""
    data=read() if records is None else records
    findings=[]
    for row in data.values():
        if row.get('state')=='observed' or not (row.get('session')==session or owner and row.get('owner')==owner):
            continue
        if row.get('waiting'):
            wait = row['waiting']
            findings.append(('outcome:'+row['id'],f"Outcome {row['id']}: parked, unobserved; owner {row['owner']}; "
                             f"trigger {wait['trigger']}; next observation {wait['next']}; dependency {wait['reason']}. "
                             "Resume with event evidence when the dependency changes; no approval is granted."))
            continue
        events=len(row.get('window_rows',[])); policy=row.get('placement') or {}
        count=(f"; real starts {events}/{policy['events']}" if policy else '')
        next_step=row.get('next') or 'observe the next real opportunity; keep the ask open'
        findings.append(('outcome:'+row['id'],f"Outcome {row['id']}: {row['state']}; clean observations "
            f"{row.get('successes',0)}/{row['required']}{count}; {next_step}. Metric: {row['outcome']}"))
    return findings


def main():
    p=argparse.ArgumentParser(description=__doc__.split('\n')[0]);sub=p.add_subparsers(dest='cmd',required=True)
    reg=sub.add_parser('register')
    for key in ('session','ask','outcome','observe'):reg.add_argument('--'+key,required=True)
    reg.add_argument('--live-log',default='');reg.add_argument('--required',type=int,default=3)
    reg.add_argument('--within-h',type=float,default=24);reg.add_argument('--root',default='');reg.add_argument('--owner',default='')
    reg.add_argument('--placement-events',type=int);reg.add_argument('--machine');reg.add_argument('--min-share',type=float,default=.6)
    obs=sub.add_parser('observe');obs.add_argument('id');obs.add_argument('result',choices=('pass','fail'))
    obs.add_argument('--offset',type=int,required=True);obs.add_argument('--quote',required=True)
    rst=sub.add_parser('reset');rst.add_argument('id');rst.add_argument('--live-log')
    parked=sub.add_parser('park');parked.add_argument('id')
    for key in ('owner','trigger','next-observation','reason'):parked.add_argument('--'+key,required=True)
    resumed=sub.add_parser('resume');resumed.add_argument('id');resumed.add_argument('--evidence',required=True)
    resumed.add_argument('--live-log')
    sub.add_parser('scan');sub.add_parser('status')
    a=p.parse_args()
    if a.cmd=='register':
        policy=None
        if a.placement_events:
            if a.placement_events<1 or not a.machine or not 0<a.min_share<=1:p.error('placement window needs events, machine and share (0,1]')
            policy=dict(events=a.placement_events,machine=a.machine,min_share=a.min_share)
        result=register(a.session,a.ask,a.outcome,a.observe,a.live_log,a.required,a.within_h,policy,root=a.root,owner=a.owner)
    elif a.cmd=='observe':result=observe(a.id,a.offset,a.quote,a.result)
    elif a.cmd=='reset':result=reset(a.id,live_log=a.live_log)
    elif a.cmd=='park':result=park(a.id,a.owner,a.trigger,a.next_observation,a.reason)
    elif a.cmd=='resume':result=resume(a.id,a.evidence,live_log=a.live_log)
    elif a.cmd=='scan':result=scan()
    else:result=list(read().values())
    print(json.dumps(result,indent=1))


if __name__=='__main__':main()
