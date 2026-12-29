#!/usr/bin/env python3
"""Observe intended outcomes before closure; reopen failed observations for existing learning.

Private records, shared by config landings and per-ask verdicts. Observations read fresh complete
records from the bound live log, never test results. Existing event hooks and nightly learning
check deadlines; no daemon or arbitrary execution. Atomic JSON under flock follows atomic_file.py.
"""
import argparse
import ast
import contextlib
import copy
import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import re
import stat as stat_module
import subprocess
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


LANDING_WAIT_S = 30  # a landing waits this long for the store: giving up at once cost a finished landing its place in the queue (27 Dec 2026)


@contextlib.contextmanager
def transaction(*, skip_busy=False, wait_s=0):
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        end = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if skip_busy else 0))
                break
            except BlockingIOError:
                if not skip_busy:
                    raise
                if time.monotonic() >= end:
                    yield None
                    return
                time.sleep(.1)
        data = read()
        first = {i: first_due(r) for i, r in data.items() if not r.get('staged') and (r.get('first_due_at') or r.get('due_at'))}  # one row without a date stops no writer
        yield data
        for ident in first.keys() & data.keys():
            data[ident]['first_due_at'] = first[ident]  # no verb moves it, one that is written later neither
        atomic_file.write_text(path, json.dumps(data, indent=1), mode=0o600)
    import config_db
    config_db.share_items()


def record_id(session, ask):
    return hashlib.sha256((session+'\0'+ask).encode()).hexdigest()[:24]


# "The ask's intended result holds in real use" says nothing anybody could look at: 21 rows held only that (25 Dec 2026).
NO_RESULT = re.compile(r"(?:(?:the|his|asks?|ask's|asked|intended|expected|requested|desired|real-use) )*(?:results?|outcomes?|behaviou?rs?|asks?|requests?|works?|changes?) "
                       r"(?:holds?|works?|(?:is|are|was) (?:met|done|delivered|right))(?: as (?:asked|intended|expected))?(?: in (?:real|actual) use)?"
                       r"|delivered(?: as asked)?", re.I)
# Waiting to see whether he says it again reads his patience, not the result: 21 rows waited for only that (25 Dec 2026).
WATCHES_HIM = re.compile(r"(?:read |see |watch )?(?:whether|if) (?:he|she|they|the user|the owner|Simon) (?:repeats?|corrects?|complains?|asks?|objects?|says?)\b"
                         r"(?:(?:,| or| and|,? nor) (?:repeats?|corrects?|complains?|asks?|objects?|says?))*(?: (?:about|for|to|the|it|that|this|again|question|ask|same|thing|answer|anything|once|more)\b)*", re.I)
MISSED = 'observation deadline missed'
CLOSED = ('observed', 'unnamed')  # `unnamed`: closed because no result was named; never a pass


def names_result(outcome):
    return not NO_RESULT.fullmatch(' '.join(str(outcome).split()).rstrip(' .:;'))


def local_time(at):
    return datetime.datetime.fromtimestamp(at).astimezone().strftime('%d %b %H:%M')


def register(session, ask, outcome, observe, live_log='', required=3, within_h=24,
             placement=None, now=None, sha='', root='', owner='', prepared=None, skip_busy=False, wait_s=0):
    now = time.time() if now is None else now
    if not all(str(x).strip() for x in (session, ask, outcome, observe)) or required < 1 or not math.isfinite(within_h) or within_h <= 0:
        raise ValueError('session, ask, outcome, observe, positive observation count and deadline are required')
    if not names_result(outcome):
        raise ValueError(f'"{outcome}" names no result: write what somebody will see when it holds, such as '
                         '"the export opens on his phone within 2 s"')
    if owner:
        import obligations
        if obligations.owner_kind(owner) == 'simon':
            raise ValueError('the person who asked never owns a record: name an agent role or area')
    ident, before = record_id(session, ask), {}
    with transaction(skip_busy=skip_busy, wait_s=wait_s) as data:
        if data is None:
            raise BlockingIOError('required observation declaration store is busy; retry the gate')
        if ident in data:
            row = data[ident]
            if row['state'] != 'observed' and not names_result(row['outcome']):
                before = row  # it gets its name now; what happened to it stays on record
            elif row['outcome'] != outcome or row['observe'] != observe:
                raise ValueError('changed outcome needs a new ask/follow-up record')
            else:
                return row
        log = Path(live_log).expanduser().resolve() if live_log else None
        stat = log.stat() if log and log.exists() else None
        row = dict(id=ident, session=session, ask=ask, root=root, outcome=outcome, observe=observe,
                   owner=owner or os.environ.get('HC_TERMINAL_ID') or session,
                   sha=sha, registered_at=now, due_at=now+within_h*3600, within_h=within_h,
                   first_registered_at=now, first_due_at=now+within_h*3600,
                   required=required, successes=0, state='pending', reopened=0, history=[],
                   live_log=str(log) if log else '', offset=0 if placement else (stat.st_size if stat else 0),
                   inode=stat.st_ino if stat else None, device=stat.st_dev if stat else None)
        if placement:
            row['placement'] = placement
        if prepared:
            row.update(prepared)
        if before:
            row.update({k: before[k] for k in ('first_registered_at','first_due_at','reopened') if k in before},
                       history=before['history']+[dict(result='named', at=now, was=before['outcome'])])
        data[ident] = row
        return dict(row)


def reopen(row, reason, now, evidence=None):
    row.pop('waiting', None)
    if row['state'] != 'reopened':
        row['reopened'] += 1
        failure = dict(result='fail', at=now, reason=reason, after_close=row['state']=='observed')
        if evidence:
            failure['evidence'] = evidence
        row.setdefault('history', []).append(failure)
    row.update(state='reopened', successes=0, next='fix the owning source, deploy, then reset the live baseline')


def fresh_record(row, offset, *, max_bytes=1024*1024):
    if not row.get('live_log'):  # Path('') is '.', which crashed observe with IsADirectoryError
        raise ValueError('no live log bound; run `outcome_verification.py reset <id> --live-log <path>` first')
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
        raw = stream.readline(max_bytes)
        if len(raw)==max_bytes and max_bytes < 1024*1024 and not raw.endswith(b'\n'):
            raise ValueError('scan byte budget exhausted')
        if not raw.endswith(b'\n'):
            raise ValueError('expected a complete live record')
        return raw.decode('utf-8'), stream.tell(), stat


TEST_EVIDENCE = re.compile(r'\b(?:fixture|replay|pytest|unit tests?|tests? (?:passed|green)|\d+ tests? pass(?:ed)?)\b', re.I)


def observe(ident, offset, quote, result, now=None):
    now = time.time() if now is None else now
    with transaction() as data:
        row = data[ident]
        if row.get('staged') or row.get('criteria'):
            raise ValueError('structured acceptance is decided by its bound native criterion reader')
        if result not in ('pass','fail'):
            raise ValueError('a real-use result must be pass or fail')
        if row.get('waiting') and result != 'fail':
            raise ValueError('resume the recorded dependency before observing its outcome')
        if row['state'] == 'reopened':
            raise ValueError('apply the follow-up fix and reset the baseline before observing again')
        raw, end, stat = fresh_record(row, offset)
        if not quote.strip() or quote not in raw or TEST_EVIDENCE.search(raw):
            raise ValueError('quote must occur in fresh real-use evidence; tests and replays are ineligible')
        row.update(offset=end, inode=stat.st_ino, device=stat.st_dev)
        if result == 'fail':
            reopen(row, 'intended outcome did not hold: '+quote, now, row['live_log']+'@'+str(offset))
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
        row = data[resolve_ident(data, ident)]
        if row.get('waiting'):
            raise ValueError('resume the recorded dependency with event evidence before resetting')
        path = str(Path(live_log).expanduser().resolve()) if live_log else row['live_log']
        log = Path(path) if path else None
        stat = log.stat() if log and log.exists() else None
        if row['live_log'] and (path != row['live_log'] or stat and stat.st_size > row.get('offset', 0)):
            row['unread'] = True   # lines nobody read, or another log: from now on only a reading closes this row (silent_reader)
        row['live_log'] = path
        row['history'].append(dict(result='reset',at=now))
        row.update(state='pending', successes=0, registered_at=now, due_at=now+row['within_h']*3600,
                   offset=stat.st_size if stat else 0, inode=stat.st_ino if stat else None,
                   device=stat.st_dev if stat else None)
        row.pop('observed_at', None)
        row.pop('window_rows', None)
        new_cycle(row, now)
        return dict(row)


def new_cycle(row, now):
    for c in row.get('criteria',[]):
        native = source_path(c['source']).stat()
        c.update(offset=native.st_size,inode=native.st_ino,device=native.st_dev,cycle_at=now,
                 next_read_at=now,cycle_due_at=now+c['deadline_seconds'])


def resolve_ident(data, ident, session=''):
    """A record id, or an ask id (`ask-...`) resolved to its one record; --session settles an ask shared by sessions."""
    if ident in data:
        return ident
    short = [k for k in data if k.startswith(ident)] if re.fullmatch('[0-9a-f]{8,23}', ident) else []
    if len(short) == 1:
        return short[0]
    rows = [r['id'] for r in data.values() if r.get('ask') == ident and (not session or r.get('session') == session)]
    if len(rows) == 1:
        return rows[0]
    if not rows:
        raise ValueError(f'no outcome record for {ident}; register it with `register --session <sid> --ask {ident} '
                         '--outcome ... --observe ... --park --by ... --owner ... --trigger ... --next-observation ... --reason ...`')
    raise ValueError(f'{ident} has records in several sessions; add --session <sid>')


PARK_DAYS = 14  # a wait until 2099 was accepted (25 Dec 2026)


def look_again(by, now, flag='--by'):
    """The time a wait is looked at again. A wait without one stood silent for nine days (48 rows, 25 Dec 2026)."""
    if type(by) in (int, float) and math.isfinite(by):
        at = by
    else:
        try:
            at = datetime.datetime.fromisoformat(str(by or '').strip().replace('Z','+00:00')).timestamp()
        except ValueError:
            raise ValueError('a wait needs the date to look again: --by 2026-12-31 or --by 2026-12-31T18:00') from None
    if at <= now:
        raise ValueError(f'the date to look again ({flag}) must lie ahead')
    if at > now + PARK_DAYS*DAY_S:
        raise ValueError(f'the date to look again ({flag}) lies at most {PARK_DAYS} days ahead')
    return at


def waiting_owner(owner, live):
    """(the role or area that owns a wait, the terminal it was named by). `live` is agent_roles.seats(), None when unread."""
    import agent_roles
    import obligations
    name = str(owner).strip()
    if obligations.owner_kind(name) == 'simon':
        raise ValueError('the person who asked never owns a wait: name the role or area that looks again, '
                         'orchestrator, reviewer, sub-orchestrator or sub-orchestrator:<area>')
    role, _, area = name.partition(':')
    if role in agent_roles.ROLE_NAMES and (not area or role == agent_roles.SUB):
        areas = sorted(s['area'] for s in live['subs'].values() if s['area']) if live else []
        if area and live and area not in areas:
            raise ValueError(f'no lead of area {area} is live: name one of {", ".join(areas) or "no area"}, or orchestrator')
        return name, ''
    address = agent_roles.terminal_of(name)
    if not address:
        raise ValueError(f'"{name}" is no agent role, area or terminal: name orchestrator, reviewer, sub-orchestrator or '
                         'sub-orchestrator:<area>')
    seat = live['terms'].get(address) if live else None
    if live and not (seat or {}).get('live') and (seat or '/' not in address):  # a far terminal that is not listed proves nothing
        raise ValueError(f'the agent in {address} has ended: name the lead of its area or orchestrator')
    lead = live['subs'].get(agent_roles.area_of(address, live)) if live else None
    if lead:
        return lead_role(lead), address
    return 'reviewer' if live and address in live['reviewers'] else 'orchestrator', address


def lead_role(seat):
    return 'sub-orchestrator' if seat['scope'] == 'config' else 'sub-orchestrator:'+seat['area']


def missed_only(row):
    """Reopened because nobody saw it in time, not because it was seen to fail."""
    last = next((h for h in reversed(row['history']) if h.get('result') == 'fail'), {})
    return row['state'] == 'reopened' and MISSED in str(last.get('reason'))


def park(ident, owner, trigger, next_observation, reason, now=None, session='', by=None):
    """Record an external dependency without marking success or granting any approval. It has a date to look again and an
    owner that lives: a role or area, since a terminal ends and the person who asked is not the one who looks."""
    if not all(str(x).strip() for x in (owner, trigger, next_observation, reason)):
        raise ValueError('parking requires owner, trigger, next observation and dependency evidence')
    if WATCHES_HIM.fullmatch(' '.join(str(next_observation).split()).rstrip(' .')):
        raise ValueError(f'"{next_observation}" only watches the person: write what is read and where it shows the result, such as "the export page opens, read in the access log"')
    now = time.time() if now is None else now
    until = look_again(by, now)
    import agent_roles
    role, terminal = waiting_owner(owner, agent_roles.seats())
    with transaction() as data:
        row = data[resolve_ident(data, ident, session)]
        if row['state'] != 'pending' and not (missed_only(row) and not row.get('criteria')):
            raise ValueError('only pending observations can wait; repair a reopened outcome first')
        waiting = dict(trigger=trigger, next=next_observation, reason=reason, until=until, **({'terminal':terminal} if terminal else {}))
        if row.get('waiting') != waiting or row.get('owner') != role:
            row.update(state='pending', owner=role, waiting=waiting)
            row['history'].append(dict(result='parked', at=now, owner=role, **waiting))
        return dict(row)


def resume(ident, evidence, now=None, live_log=None):
    """A recorded event resumes observation, never an approval or a successful outcome."""
    if not str(evidence).strip():
        raise ValueError('resuming requires the dependency event evidence')
    now = time.time() if now is None else now
    with transaction() as data:
        row = data[resolve_ident(data, ident)]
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
        new_cycle(row, now)  # its own checks waited too: without a new date they would miss the old one at once
        return dict(row)


def scan(now=None):
    """Observe placement windows on their real events; reopen missed deadlines for nightly learning."""
    now = time.time() if now is None else now
    if any(r.get('criteria') and not r.get('staged') for r in read().values()):
        scan_acceptance(now)
    with transaction() as data:
        for row in data.values():
            if row.get('staged') or row.get('criteria'):
                continue  # Structured sources are consumed only by the bounded criterion reader.
            if not names_result(row['outcome']) and past_date(row, now):
                row.update(state='unnamed', next='')
                row['history'].append(dict(result='no result was named', at=now))
                continue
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
                        if any(policy['machine'] in (event.get(k) or {}) for k in ('refused','busy')):
                            continue  # it could not take this start, so the choice says nothing about it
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
    own_misses(rows, now)
    return rows


def own_misses(rows, now, root=None):
    """A landed config change that missed its real-use check gets one open row with an owner, closed when it holds. Until
    23 Dec 2026 a miss was only a line in a file: 35 sat there up to eight days."""
    import obligations
    root = Path(root or os.environ.get('AGENT_HOME') or Path.home()/'.agents')
    if 'AGENT_OUTCOME_STATE' in os.environ and 'AGENT_HOME' not in os.environ:
        return  # a test store never writes into the live config
    try:
        have = obligations.store_state(root)[0]
        for r in rows:
            ident = 'outcome-'+r['id']
            live = have.get(ident,{}).get('state') in ('open','blocked')
            if r.get('session') != 'config' or r.get('staged'):
                continue
            if r['state'] == 'reopened' and not live:
                last = next((h for h in reversed(r['history']) if h.get('reason')), {})
                missed = last.get('why') or last.get('reason') or 'no reading'
                said = ' was not seen in real use by its date: ' if missed_only(r) else ' does not hold in real use: '
                import agent_roles
                obligations.store_add(root,dict(t='open',id=ident,ts=now,source='real-use',owner='sub-orchestrator',scope='config',reply_to=agent_roles.reply_route(str(root)),
                    item='landed '+r['sha'][:8]+said+missed+'. Promised: '+r['outcome'][:240],
                    next=r['next']+' ('+r['id']+')' if missed_only(r) and last.get('why') else
                         'find the cause, repair it at its source, land it, then outcome_verification.py reset '+r['id']),blocking=False)
            elif r['state'] == 'observed' and live:
                obligations.store_add(root,dict(t='close',id=ident,ts=now,evidence='holds in real use since the reading at '
                    +datetime.datetime.fromtimestamp(r.get('observed_at') or now).astimezone().strftime('%d %b %H:%M %Z')),blocking=False)
    except (OSError, ValueError, KeyError) as error:
        print('outcome_verification: misses not written down ('+type(error).__name__+')',file=sys.stderr)


def past_date(row, now):
    """The day this row should have been looked at, once it has passed with nothing decided, else None. A landing that was seen
    to fail is a repair with a row of its own (own_misses); a row with a reader is the reader's until it reopens."""
    if row['state'] in CLOSED or row.get('staged'):
        return None
    if row['state'] == 'reopened' and not missed_only(row):
        return None if row.get('session') == 'config' else next(h['at'] for h in reversed(row['history']) if h.get('result') == 'fail')
    if row['state'] == 'pending' and row.get('criteria') and not row.get('waiting'):
        return None
    missed = [i['event_at'] for c in row.get('criteria', []) for i in c.get('incidents', [])[-1:]] if row['state'] == 'reopened' else []
    due = min(missed) if missed else (row.get('waiting') or {}).get('until') or row['due_at']
    return due if now >= due else None


# The entries that ARE a reading of real use, and the closings by somebody's judgement. Every other entry leaves a row without a
# reading: a wait, a reset, a resume and whatever verb comes next. The last three are written by the store itself and move nothing.
READINGS = frozenset(('pass', 'fail', 'observed'))
JUDGED = frozenset(('holds', 'superseded'))
OWN_NOTES = frozenset(('owner', 'named', 'no result was named'))
STANDS_FROM, STANDS_AFTER_S = 3, 14 * 86400  # left without a reading that often or that long, a row stays on the daily list


def is_reading(entry):
    return entry.get('result') in READINGS and MISSED not in str(entry.get('reason') or '')  # a missed date is no reading


def first_due(row):
    """When this row's first reading was due: the one date no verb moves. A row from before that date was kept has it from its first entry."""
    return row.get('first_due_at') or min([row['due_at'], *(h['at']+row.get('within_h', 24)*3600 for h in row.get('history', [])[:1])])


def put_off(row):
    """(when this row was left without a reading, each time since its last reading or judged closing; when that was)"""
    last = max((n for n, h in enumerate(row['history'], 1) if is_reading(h) or h.get('result') in JUDGED), default=0)
    read = max([h['at'] for h in row['history'][:last][-1:]]+[h['at'] for c in row.get('criteria') or [] for h in c.get('checks') or []], default=0)
    times, stands = [], 0
    for h in row['history'][last:]:
        if h['at'] < read or h.get('result') in READINGS | OWN_NOTES:
            continue
        until = h.get('until') or 0
        if until and h['at'] < stands and until <= stands:
            continue  # the same date again, or an earlier one, puts nothing off: 104 rows fell due when a new owner got them (28 Dec 2026)
        times.append(h['at'])
        stands = until or stands
    return times, read


def list_date(row, now):
    """The date a row stands on the daily list with, None when it does not: past its date, or left without a reading three times or
    for 14 days after its first date. It leaves the list by a reading or a closing alone. scan() closes by past_date, so a row that
    stands here early is never closed early; a landing seen to fail is a repair with a row of its own."""
    past = past_date(row, now)
    if row['state'] in CLOSED or row.get('staged') or row['state'] == 'reopened' and not missed_only(row):
        return past
    times, read = put_off(row)
    late = max(first_due(row), read)+STANDS_AFTER_S
    return min([d for d in (past, late if now >= late else None, *times[STANDS_FROM-1:STANDS_FROM]) if d], default=None)


CASE = dict(few='only %d of %d real cases came by its date',
            none='no real case came by its date; the last one in %s was %s',
            field='its check is wrong: %s has the event, never with a usable field %s',
            row='its check is wrong: %s holds no such event at all (%s)',
            unknown='%s could not be searched in time, so whether a real case came is not known')


def unseen(criterion, required, deadline):
    """(kind, why) of a check without enough readings at its date: no real case came, or its log never holds such an event."""
    due = criterion.get('cycle_due_at', criterion['due_at'])
    seen = sum(h['at'] >= criterion.get('cycle_at', criterion['registered_at']) and h['event_at'] <= due for h in criterion.get('checks', []))
    if seen:
        return 'few', CASE['few'] % (seen, required)
    import mmap
    rule, source, bare = criterion['check'], criterion['source'], False
    names = [json.dumps(v) for v in rule['where'].values() if isinstance(v, str) and v.isascii()] or [json.dumps(k) for k in rule['where']]
    name, step = max(names, key=len).encode(), 16*1024*1024
    try:
        with source_path(source).open('rb') as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as log:
            end = len(log)
            while end > 0:
                if time.monotonic() >= deadline:
                    return 'unknown', CASE['unknown'] % source
                low = max(0, end-step)
                hit = log.rfind(name, low, end)
                if hit < 0:
                    end = low+len(name)-1 if low else 0  # a name that lies across two steps is still found
                    continue
                start = log.rfind(b'\n', 0, hit)+1
                stop = log.find(b'\n', hit)
                end = start
                try:
                    event = json.loads(log[start:stop if stop >= 0 else len(log)])
                except ValueError:
                    continue
                if not isinstance(event, dict) or any(type(event_field(event,k)) is not type(v) or event_field(event,k) != v
                                                      for k,v in rule['where'].items()):
                    continue
                actual, at = event_field(event, rule['field']), event_time(event)
                if at is None or actual is None or rule['op'] != 'eq' and type(actual) not in (int, float):
                    bare = True
                    continue
                return 'none', CASE['none'] % (source, local_time(at))
    except (OSError, ValueError):
        return 'unknown', CASE['unknown'] % source
    return ('field', CASE['field'] % (source, rule['field'])) if bare else ('row', CASE['row'] % (source, json.dumps(rule['where'])[:120]))


def explain_misses(budget_s=1):
    """Say on each check that missed its date why, once per date. The logs are searched with the store unlocked."""
    stop, found = time.monotonic()+budget_s, {}
    for row in read().values():
        for c in row.get('criteria', []) if missed_only(row) else []:
            due = next((i['event_at'] for i in reversed(c.get('incidents', [])) if str(i.get('evidence_id')).startswith('deadline:')), None)
            if due is not None and due == c.get('cycle_due_at', c.get('due_at')) and (c.get('unseen') or {}).get('due') != due and time.monotonic() < stop:
                kind, why = unseen(c, c.get('required_observations', row['required']), stop)
                found.setdefault(row['id'], {})[c['id']] = dict(due=due, kind=kind, why=why)
    if not found:
        return
    with transaction(skip_busy=True) as data:
        for ident, checks in found.items() if data is not None else ():
            row = data.get(ident, {})
            if not row or not missed_only(row):
                continue
            for c in row['criteria']:
                c.update({'unseen': checks[c['id']]} if c['id'] in checks else {})
            wrong = [c['id'] for c in row['criteria'] if (c.get('unseen') or {}).get('kind') in ('field','row')]
            row['next'] = ('correct the check '+', '.join(wrong)+' in a new landing, then judge this row superseded' if wrong else
                           'read whether a real case can come, then reset the row for a new date')
            next(h for h in reversed(row['history']) if h.get('result') == 'fail')['why'] = '; '.join(
                c['id']+': '+c['unseen']['why'] for c in row['criteria'] if c.get('unseen'))


DAY_S = 86400


def repo_of(row, rows=()):
    """The main checkout a row belongs to, None when no folder tells. A row without one takes that of its session's others."""
    if row.get('session') == 'config':
        return (Path(os.environ.get('AGENT_HOME') or Path.home()/'.agents')).resolve()
    for root in [row.get('root')]+[r.get('root') for r in rows if r.get('session') == row.get('session')]:
        path = Path(str(root or '').split('/.claude/worktrees/')[0])
        while root and path != path.parent:
            if (path/'.git').is_file():
                import obligations
                with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
                    path = obligations.product_root(path)
            if (path/'.git').is_dir():
                return path.resolve()
            path = path.parent
    return None


def lead_of(row, live, profile, config):
    """(changes to the row's owner or area, the target of bin/obligations.py alert_overdue that is told of it). A living owner's
    area is noted; the row of one that ended, or of a person, goes to the lead of that area, else to the Orchestrator."""
    import agent_roles
    import obligations
    owner, change = str(row.get('owner') or ''), {}
    address = agent_roles.terminal_of(owner)
    role = owner.partition(':')[0] in agent_roles.ROLE_NAMES
    config = config or owner == agent_roles.SUB
    if not live:  # areas are switched off
        return {}, obligations.CONFIG_CONTACT if config else ''
    seat = live['terms'].get(address)
    if address and (seat or {}).get('live'):
        lead = live['subs'].get(agent_roles.area_of(address, live)) or {}
        area = 'config' if lead.get('scope') == 'config' else lead.get('area')
        if area and area != row.get('area'):
            change['area'] = area
    area = change.get('area') or row.get('area') or ''
    config = config or area == 'config'
    ended = not role and not (seat or {}).get('live') and (seat or '/' not in address)  # a far terminal proves nothing
    known = dict(owner=owner if role or address else '', scope='config' if config else 'project', area=area, source='real-use')
    seat = live['subs'].get(agent_roles.home(known, live, profile)[0])
    if ended:
        change['owner'] = agent_roles.SUB if config else lead_role(seat) if seat else 'orchestrator'
    if config or seat and seat['scope'] == 'config':
        return change, obligations.CONFIG_CONTACT
    return change, f"{obligations.AREA_TARGET}{profile}:{seat['area']}" if seat else ''


def daily_list(home, send, now, live=None, profile_here=None, heard=None):
    """Once a day, one list for each lead: its rows past their date, to be closed or dated there. Receipts stand in the config's
    own journal; a list that is typed but not confirmed is looked up by the same text, never typed twice.
    send(root, text[, target]) as in bin/obligations.py alert_overdue. (lists delivered, targets written to, the rows whose
    lead has a delivered list of the last day: only they need no alert of their own). `heard(profile)` says whether this pass may write
    for that profile; the list of another one waits for a pass of its own, and its rows get no alert here."""
    import agent_roles
    import obligations
    from config_events import scrub
    if state_path().resolve().parent != Path(home).resolve()/'state' and 'AGENT_OUTCOME_STATE' not in os.environ:
        return 0, set(), set()  # a throwaway config never tells anybody about the machine's rows
    if live is None and agent_roles.load().get(agent_roles.SUB, {}).get('takes_rows', True):
        log_lists(now, 0)
        return 0, set(), told_rows(now)  # the terminals could not be read: the next pass
    rows, profiles, changes, groups = read(), {}, {}, {}
    for row in rows.values():
        if row['state'] in CLOSED or row.get('staged'):
            continue
        repo = repo_of(row, rows.values())
        if repo not in profiles:
            profiles[repo] = (profile_here or agent_roles.profile_here)(str(repo or home))[0]
        change, target = lead_of(row, live, profiles[repo], repo == Path(home).resolve())
        if change:
            changes[row['id']] = change
        if list_date(row, now):
            key = target if target else profiles[repo]
            root, _, items = groups.setdefault(key, (repo, target, []))
            groups[key] = (root or repo, target, items+[dict(row, **change)])
    if changes:
        with transaction(skip_busy=True) as data:
            for ident, change in changes.items() if data is not None else ():
                row = data.get(ident)
                if row and row['state'] not in CLOSED:
                    if 'owner' in change:
                        row['history'].append(dict(result='owner', at=now, was=row['owner'], owner=change['owner']))
                    row.update(change)
    told, told_to, covered, missed = 0, set(), told_rows(now), 0
    receipts = obligations.last_sent(obligations.store_rows(home), 'outcome-list')
    for key, (root, target, items) in sorted(groups.items()):
        if heard and not heard(obligations.receiver_profile(home, target) if target else key):
            covered |= {r['id'] for r in items}
            continue
        last = receipts.get(key)
        if last and now-last['ts'] < DAY_S:
            if not last.get('unconfirmed'):
                covered |= {r['id'] for r in items}  # what came past its date since stands on tomorrow's
                continue
            text, ids, at = last['unconfirmed'], last['ids'], last['ts']
        else:
            items.sort(key=lambda r: list_date(r, now))
            text, ids, at = list_text(items, now, scrub), [r['id'] for r in items], now
        try:
            got = send(root or home, text, *([target] if target else []))
        except SystemExit:  # typed and no receipt found (agent_roles.send): looked up once more, then it counts as told
            got = False if last and last.get('unconfirmed') == text else 'pending'
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            got = False
        missed += got is not True
        if got is False:
            if last and last.get('unconfirmed') == text:  # typed before, and no receipt is found: it counts as told and is not typed again
                obligations.store_add(home, dict(t='outcome-list', ts=at, to=key, ids=ids, unproven=True))
            continue  # else nothing was typed: the next pass
        told_to.add(target)
        obligations.store_add(home, dict(t='outcome-list', ts=at, to=key, ids=ids, **({} if got is True else {'unconfirmed': text})))
        if got is True:
            told += 1
            covered |= {r['id'] for r in items}
            with transaction() as data:
                for row in (data[i] for i in ids if i in data and data[i]['state'] not in CLOSED):
                    row['listed'] = dict(at=at, to=key)
    if told or missed:
        log_lists(now, told, missed)
    return told, told_to, covered


def told_rows(now):
    """The rows a list delivered within the last day names."""
    return {r['id'] for r in read().values() if now-(r.get('listed') or {}).get('at', now-DAY_S) < DAY_S}


def log_lists(now, told, missed=None):
    """One line for each pass with a list to bring, delivered or not; `missed` None: the terminals were unread.
    A list of two days ago is none."""
    with contextlib.suppress(Exception):  # the count is side work: the lists stand without it
        import orchestrator_log
        past = [r for r in read().values() if list_date(r, now)]
        if past:
            orchestrator_log._append([dict(t='outcome-list', epoch=now, lists=told, undelivered='unread' if missed is None else missed, past=len(past),
                                           on_no_list=sum((r.get('listed') or {}).get('at', 0) < now-2*DAY_S and list_date(r, now) < now-DAY_S for r in past))],
                                     str(source_path('orchestrator-log.jsonl')))


def list_text(items, now, scrub=lambda text, limit: text[:limit]):
    often = {r['id']: len(put_off(r)[0]) for r in items}
    delay = lambda r: '; first due %s, put off %d time%s' % (local_time(first_due(r)), often[r['id']], 's'*(often[r['id']] > 1)) if often[r['id']] else ''  # noqa: E731
    line = lambda r: f"- {r['id'][:12]} | {local_time(list_date(r, now))}{delay(r)} | " + scrub(' '.join(r['outcome'].split()), limit=90) + ' | ' + scrub(  # noqa: E731
        ' '.join(str(next((h['why'] for h in reversed(r['history']) if h.get('why')), '') if r.get('criteria') and not r.get('waiting')
                     else (r.get('waiting') or {}).get('next') or r['observe']).split()), limit=110)
    own = [r for r in items if r.get('criteria') and not r.get('waiting')]
    tool = 'python3 ~/.agents/bin/outcome_verification.py '
    return '\n'.join([
        f'[from obligation safety net] Daily list: {len(items)} results of your area are past the day somebody should have seen them in real use. '
        'Look at each one in production or in the config, and close or date it today. This list comes once a day.',
        f'Seen, or replaced by a later one: {tool}judge <id> holds|superseded --evidence "<file:line, commit on main, or log.jsonl and row id>"',
        f'It failed, or no real case yet: start the repair or name the case, then {tool}park <id> --by <date, {PARK_DAYS} days ahead at most> --owner <role or area> '
        '--trigger "<event>" --next-observation "<what to read>" --reason "<why not yet>"',
        *([f'A landing with a check of its own (marked *): correct the check in a new landing, or {tool}reset <id> for a new date'] if own else []),
        *([f'Left without a reading {STANDS_FROM} times, or {STANDS_AFTER_S//DAY_S} days after its first date: it stands here every day until it is read or closed.']
          if any(often[r['id']] >= STANDS_FROM or now >= first_due(r)+STANDS_AFTER_S for r in items) else []),
        'id | date that passed | the result | what to read',
        *[line(r).replace('- ', '- * ', 1) if r in own else line(r) for r in items]])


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


NATIVE_SOURCES = {'orchestrator-log.jsonl', 'supervisor/actions.jsonl', 'local-capacity/telemetry.jsonl'}


def source_path(source):
    if source not in NATIVE_SOURCES and not re.fullmatch(r'config-events/events-\d{4}-(?:0[1-9]|1[0-2])\.jsonl', source):
        raise ValueError('unrecognized native source')
    root = state_path().parent.resolve()
    path = root/source
    if path.resolve() != path:
        raise ValueError('native source must not cross a symlink')
    return path


def acceptance_rows(bodies):
    declarations = re.findall(r'^Acceptance:[ \t]*(.+)$', bodies, re.M | re.I)
    if not declarations:
        raise ValueError('missing Acceptance: JSON')
    replacements = re.findall(r'^Acceptance replaces:[ \t]*(.+)$',bodies,re.M|re.I)
    replace=json.loads(replacements[0]) if replacements else []
    if not isinstance(replace,list) or any(not isinstance(x,str) for x in replace):
        raise ValueError('Acceptance replaces must name criterion IDs')
    by_id = {}
    for line in declarations:
        rows = json.loads(line)
        if not isinstance(rows, list) or not rows:
            raise ValueError('Acceptance must contain one or more criteria')
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id'].strip():
                raise ValueError('each criterion requires an id')
            if row['id'] in by_id and by_id[row['id']] != row:
                if row['id'] not in replace or by_id[row['id']].get('capability')!=row.get('capability'):
                    raise ValueError('conflicting acceptance criterion '+row['id'])
                continue  # Explicit correction; native git log gives the newest committed declaration first.
            by_id[row['id']] = row
    return list(by_id.values())


def catalog_commands(function):
    """Resolve only literal command construction in the native catalog, never execute its code."""
    commands=[]
    def value(node, env):
        if isinstance(node,ast.Constant): return node.value
        if isinstance(node,ast.Name): return env[node.id]
        if isinstance(node,(ast.List,ast.Tuple)): return [value(n,env) for n in node.elts]
        if isinstance(node,ast.BinOp) and isinstance(node.op,ast.Div): return str(value(node.left,env))+'/'+str(value(node.right,env))
        if isinstance(node,ast.BinOp) and isinstance(node.op,ast.Add): return value(node.left,env)+value(node.right,env)
        if isinstance(node,ast.Call) and isinstance(node.func,ast.Name) and node.func.id=='str': return str(value(node.args[0],env))
        if isinstance(node,ast.Attribute) and isinstance(node.value,ast.Name) and node.value.id=='sys' and node.attr=='executable': return 'python'
        raise ValueError('nonliteral catalog command')
    def bind(node, item, env):
        if isinstance(node,ast.Name): env[node.id]=item
        else:
            for child,v in zip(node.elts,item): bind(child,v,env)
    def walk(nodes,env):
        for node in nodes:
            if isinstance(node,ast.For):
                try:
                    for item in value(node.iter,env):
                        local=dict(env);bind(node.target,item,local);walk(node.body,local)
                except (ValueError,KeyError,TypeError): pass
                continue
            for call in ast.walk(node):
                if isinstance(call,ast.Call) and isinstance(call.func,ast.Name) and call.func.id=='run' and call.args:
                    try: commands.append(value(call.args[0],env))
                    except (ValueError,KeyError,TypeError): pass
    walk(function.body,{'ROOT':'.'})
    return commands


def test_is_executed(tree,symbol,commands,testfile):
    """Require a defined test reachable by its actual catalog command, not a comment or filename."""
    definitions=[n for n in ast.walk(tree) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name==symbol]
    if len(definitions)!=1: return False
    test=definitions[0]
    parent=next((n for n in ast.walk(tree) if isinstance(n,ast.ClassDef) and test in n.body),None)
    matching=[c for c in commands if isinstance(c,list) and any(str(v).endswith('/'+testfile) or str(v)==testfile for v in c)]
    if not matching:return False
    if parent:
        if not any(isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and n.func.attr=='main' and isinstance(n.func.value,ast.Name) and n.func.value.id=='unittest' for n in ast.walk(tree)):
            return False
        for command in matching:
            index=next(i for i,v in enumerate(command) if str(v).endswith('/'+testfile) or str(v)==testfile)
            args=command[index+1:]
            if not args or parent.name in args or parent.name+'.'+symbol in args:return True
        return False
    # Standalone files invoke tests directly, or list them in a called main().
    direct={n.func.id for n in tree.body if isinstance(n,ast.Expr) and isinstance(n.value,ast.Call)
            for n in [n.value] if isinstance(n.func,ast.Name)}
    if symbol in direct:return True
    main=next((n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='main'),None)
    return bool(main and (symbol=='main' or any(isinstance(n,ast.Name) and n.id==symbol for n in ast.walk(main))) and
                any(isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='main' for n in ast.walk(tree)))


def acceptance_errors(bodies, root, capabilities):
    try:
        rows = acceptance_rows(bodies)
    except (TypeError, ValueError) as exc:
        return [str(exc)]
    root = Path(root).resolve()
    errors, covered = [], set()
    test_files = {row[k].partition('#')[0] for row in rows for k in ('test','isolation_test')
                  if isinstance(row.get(k),str)}
    tracked = test_files
    if (root/'.git').exists() and test_files:
        try:
            named = subprocess.run(['git','-C',str(root),'ls-tree','-rz','--name-only','HEAD','--',*sorted(test_files)],
                                   capture_output=True,timeout=5,check=True)
            tracked = set(os.fsdecode(named.stdout).split('\0'))
        except (OSError,subprocess.SubprocessError):
            return ['cannot verify criterion tests on the candidate git tree']
    try:
        suite = ast.parse((root/'hooks/config-contract.test.py').read_text())
        catalogue = next(node.value for node in suite.body if isinstance(node, (ast.AnnAssign, ast.Assign))
                         and any(isinstance(target,ast.Name) and target.id=='CRITERIA'
                                 for target in ([node.target] if isinstance(node,ast.AnnAssign) else node.targets)))
        known = {entry.elts[0].value for entry in catalogue.elts
                 if isinstance(entry,(ast.Tuple,ast.List)) and isinstance(entry.elts[0],ast.Constant)}
        functions = {node.name:node for node in suite.body if isinstance(node, ast.FunctionDef)}
    except (OSError, ValueError, SyntaxError, StopIteration, AttributeError, IndexError):
        return ['cannot read native acceptance test catalog']
    for row in rows:
        try:
            if any(not isinstance(row.get(k), str) or not row[k].strip()
                   for k in ('capability', 'signal', 'source', 'test', 'isolation_test', 'catalog')):
                raise ValueError('requires capability, signal, source, test, isolation_test and catalog')
            covered.add(row['capability'])
            if row['test']==row['isolation_test']:
                raise ValueError('criterion and telemetry isolation require distinct executed tests')
            for test in ('test', 'isolation_test'):
                catalog = row.get('isolation_catalog',row['catalog']) if test=='isolation_test' else row['catalog']
                if not isinstance(catalog,str) or not catalog:
                    raise ValueError('test catalog must name an existing criterion')
                name = 'check_'+catalog.replace('-','_')
                if catalog not in known or name not in functions:
                    raise ValueError('unknown acceptance test catalog criterion '+catalog)
                testfile, sep, symbol = row[test].partition('#')
                path = (root/testfile).resolve()
                if (testfile not in tracked or not sep or not symbol or root not in path.parents or Path(testfile).is_absolute()
                        or not path.is_file() or path.stat().st_size > 4*1024*1024):
                    raise ValueError(test+' file#symbol is missing')
                if testfile == 'hooks/config-contract.test.py':
                    mapped = name == symbol
                else:
                    mapped = test_is_executed(ast.parse(path.read_text()),symbol,catalog_commands(functions[name]),testfile)
                if not mapped:
                    raise ValueError('catalog '+catalog+' does not map to '+row[test])
            period, deadline = row.get('cadence_seconds'), row.get('deadline_seconds')
            if type(period) is not int or type(deadline) is not int or not 300 <= period <= deadline:
                raise ValueError('require 300 <= cadence_seconds <= deadline_seconds')
            source = source_path(row['source'])
            if source.exists() and not stat_module.S_ISREG(source.stat().st_mode):
                raise ValueError('source must be a regular native log')
            if type(row.get('required_observations',3)) is not int or row.get('required_observations',3)<1:
                raise ValueError('required_observations must be positive')
            rule = row.get('check')
            if not isinstance(rule, dict) or rule.get('op') not in ('eq', 'ge', 'le') or 'value' not in rule:
                raise ValueError('check requires field, op and value')
            where = rule.get('where')
            if (not isinstance(where, dict) or not where or not isinstance(rule.get('field'), str)
                    or any(not isinstance(k, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', k)
                           for k in [*where, rule['field']])
                    or any(not isinstance(v, (str, float, int, bool)) or (type(v) is float and not math.isfinite(v))
                           for v in [*where.values(), rule['value']])):
                raise ValueError('check needs named native fields and scalar filters')
            if rule['op'] != 'eq' and type(rule['value']) not in (float, int):
                raise ValueError('ordered check requires a number')
            discriminator = ('t' if row['source']=='orchestrator-log.jsonl' else
                             'kind' if row['source'].startswith('config-events/') else 'event')
            if discriminator not in where or rule['field'] in where:
                raise ValueError('select a native event type and compare an independent measured field')
        except (ValueError, OSError, TypeError) as exc:
            errors.append(row['id']+': '+str(exc))
    if covered != set(capabilities):
        errors.append('acceptance criteria must cover every declared capability exactly by name')
    return errors


def event_time(event):
    for key in ('epoch', 'ts', 'at', 'time'):
        v = event.get(key)
        if type(v) in (int, float) and math.isfinite(v):
            return v
        if isinstance(v, str):
            try:
                d = datetime.datetime.fromisoformat(v.replace('Z','+00:00'))
                if d.tzinfo:
                    return d.timestamp()
            except ValueError:
                pass
    return None


def event_field(event, key):
    for part in key.split('.'):
        if not isinstance(event, dict) or part not in event:
            return None
        event = event[part]
    return event


BEHIND = 'scan budget exhausted'


def fresh_records(row, max_bytes):
    """(complete records after the row's offset, the log's stat, whether more is left), read in one go. Opening the log once
    per record left 34 checks up to 178 MB behind a log that grows 20 MB a day, each a miss in waiting (24 Dec 2026)."""
    with Path(row['live_log']).open('rb') as stream:
        stat, at = os.fstat(stream.fileno()), row['offset']
        if row.get('inode') is not None and (stat.st_ino, stat.st_dev) != (row['inode'], row['device']):
            raise ValueError('live log rotated; reset the baseline after checking the source')
        stream.seek(max(at-1, 0))
        if at and stream.read(1) != b'\n':
            raise ValueError('offset must start a complete record')
        data = stream.read(max_bytes)
        more = at+len(data) < stat.st_size
    lines = data[:data.rfind(b'\n')+1].splitlines(keepends=True)
    if more and not lines and len(data) >= 1024*1024:
        raise ValueError('expected a complete live record')
    return lines, stat, more


def scan_criterion(criterion, at, *, deadline, max_bytes=64*1024*1024):
    """Read bounded fresh native records. An empty, malformed or unavailable source proves nothing."""
    criterion['last_read_at'] = at
    rule = criterion['check']
    named = [json.dumps(v).encode() for v in rule['where'].values() if isinstance(v, str) and v.isascii()]
    try:
        lines, stat, more = fresh_records(criterion, max_bytes)
    except (OSError, ValueError) as exc:
        criterion['read_state'] = str(exc)
        return
    criterion['reader_healthy'] = True
    criterion.update(inode=stat.st_ino, device=stat.st_dev)
    end, last = criterion['offset'], None
    for line in lines:
        if time.monotonic() >= deadline:
            criterion['read_state'] = BEHIND
            return
        offset, end = end, end+len(line)
        criterion['offset'] = end
        if not all(name in line for name in named):
            continue
        try:
            raw = line.decode('utf-8')
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict) or TEST_EVIDENCE.search(raw):
            continue
        ts = event_time(event)
        if ts is None or not criterion.get('cycle_at',criterion['registered_at']) <= ts <= at:
            continue
        if any(type(event_field(event,k)) is not type(v) or event_field(event,k) != v for k,v in rule['where'].items()):
            continue
        actual, expected = event_field(event,rule['field']), rule['value']
        if actual is None:
            continue
        if rule['op'] == 'eq':
            passed = type(actual) is type(expected) and actual == expected
        elif type(actual) in (int, float) and math.isfinite(actual):
            passed = actual >= expected if rule['op'] == 'ge' else actual <= expected
        else:
            continue
        window = int((ts-criterion.get('cycle_at',criterion['registered_at']))//criterion['cadence_seconds'])
        prior = criterion.setdefault('checks', [])
        same=next((h for h in prior if h.get('window_id')==window and h.get('cycle_at')==criterion.get('cycle_at')),None)
        if same and (passed or same['result']=='fail'):
            continue
        evidence = criterion['source']+'@'+str(offset)
        check = dict(result='pass' if passed else 'fail', at=at, checked_at=at, event_at=ts,
                     cycle_at=criterion.get('cycle_at'), window_id=window,
                     due_at=criterion.get('cycle_at',criterion['registered_at'])+(window+1)*criterion['cadence_seconds'],
                     evidence=evidence,evidence_id=evidence)
        if event.get('t') == 'noticed' and event.get('result') == 'open-records':
            counts = dict(dropped=(event.get('parts') or {}).get('dropped'), dated=event.get('dated'))
            check['counts'] = counts
            check['reading'] = ', '.join(f"{key} {value if value is not None else 'unread'}" for key, value in counts.items())
            criterion['last_reading'] = check['reading']
        if same:
            check['first_read']=same  # Preserve the original scheduled read and its separate detection time.
            prior[prior.index(same)]=check  # A later failure in a sampled window must replace its success.
        else:
            prior.append(check)
        last = check['result']
    # A quiet readable source is a successful read, not outcome proof.
    criterion['read_state'] = BEHIND if more else last or 'expected a complete live record'


def judged(row):
    """The judgement a closed row stands on, or {}: a row opened again or reset since then stands on none."""
    last = next((h for h in reversed(row.get('history', [])) if h.get('result') not in ('pass', 'fail', 'unknown')), {})
    return last if row.get('state') == 'observed' and last.get('judged') else {}


KEPT, FAILURES_DAYS, FAILURES_BYTES = 10, 35, 4_000_000


def failures_path():
    return state_path().with_name('outcome-failures.jsonl')


def keep_failures(gone, now):
    """Failures that leave their criterion stay in a file of this machine for 35 days: bin/kpi.py counts each one and when it was seen."""
    path = failures_path()
    if gone:
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), 'a', encoding='utf-8') as out:
            out.write('\n'+''.join(json.dumps(g)+'\n' for g in gone))  # a line cut by a crash takes no other with it
        if path.stat().st_size > FAILURES_BYTES:
            rows = [g for g in _failures() if g['at'] >= now-FAILURES_DAYS*86400]
            size = path.stat().st_size
            if len(text := ''.join(json.dumps(g)+'\n' for g in rows)) < size*3//4:  # else each new failure would write the whole file again
                atomic_file.write_text(path, text, mode=0o600)


def _failures():
    with contextlib.suppress(FileNotFoundError):
        for line in failures_path().read_text(encoding='utf-8').splitlines():
            with contextlib.suppress(ValueError):  # a line cut by a crash
                yield json.loads(line)


def _same(check):
    """What names one check: the daily cut of the log rewrites `evidence`, never `evidence_id`, and gives an old place to a later event."""
    return check.get('evidence_id') or check.get('evidence'), check.get('event_at')


def with_failures(data):
    """The rows with the failures that left them, for the numbers. For reading only: never write this back."""
    left = {}
    for g in _failures():
        left.setdefault((g['row'], g['criterion']), {})[_same(g['check'])] = dict(g['check'])
    for row in data.values():
        for criterion in row.get('criteria') or []:
            more = left.get((row.get('id'), criterion.get('id'))) or {}
            checks = criterion.get('checks') or []
            here = {_same(h) for h in checks}
            if more:
                criterion['checks'] = sorted([*checks, *(h for e, h in more.items() if e not in here)], key=lambda h: h['at'])
    return data


def shorten(criterion, required=0):
    """Keep of its checks the first of all, of this cycle and of those on time, the newest, and of the failures the first of this cycle and the
    newest; `older` counts what went, by result. Every verdict asks only for those: enough readings by a date, any
    failure, the newest failure, the newest reading. Returns the failures that went. Each check still stands in the log its `evidence`
    names. One criterion had 3,435 checks and one row 1.8 MB, copied whole to the database at every reading (29 Dec 2026)."""
    checks = criterion.get('checks') or []
    start = criterion.get('cycle_at', criterion.get('registered_at', 0))
    cycle = [n for n, h in enumerate(checks) if h['at'] >= start]
    fails = [n for n, h in enumerate(checks) if h['result'] == 'fail']
    many, every, now = max(KEPT, required), range(len(checks)), set(cycle)
    keep = {*every[:many], *cycle[:many], *every[-KEPT:], *fails[-KEPT:], *[n for n in fails if n in now][:1],
            *[n for n in every if checks[n]['at'] <= checks[n].get('due_at', math.inf)][:required]}
    if len(keep) == len(checks):
        return []
    older = criterion.setdefault('older', {})
    for n, h in enumerate(checks):
        if n not in keep:
            older[h['result']] = older.get(h['result'], 0)+1
    criterion['checks'] = [h for n, h in enumerate(checks) if n in keep]
    return [h for n, h in enumerate(checks) if n not in keep and h['result'] == 'fail']


def scan_acceptance(now=None, budget_s=1):
    """Run due checks fairly under a time budget. Retry unknown reads at the declared cadence."""
    now = time.time() if now is None else now
    recover_config_landings(now)
    stop = time.monotonic()+budget_s
    observed, failed, incidents = 0, [], []
    with transaction(skip_busy=True) as data:
        if data is None:
            return dict(part='config-outcomes',result='unknown',source='outcomes',reason='outcome store busy')
        def current(c):
            return [h for h in c.get('checks',[]) if h['at']>=c.get('cycle_at',c['registered_at'])]
        due = sorted(((c.get('next_read_at',0), r['id'], c['id'], r, c) for r in data.values()
                      if not r.get('staged')  # a parked row too: what it waits for shows in these checks
                      and judged(r).get('result') != 'superseded'  # what replaced it is read in its place
                      for c in r.get('criteria', []) if c.get('next_read_at',0)<=now),
                     key=lambda x:x[:3])
        for index,(scheduled_at, _, _, row, criterion) in enumerate(due):
            tick = time.monotonic()
            if tick >= stop:
                break
            previous = {h.get('evidence_id') for h in criterion.get('checks',[])}
            criterion['reader_healthy'] = False
            scan_criterion(criterion, now, deadline=tick+(stop-tick)/(len(due)-index))
            fresh=[h for h in criterion.get('checks',[]) if h.get('evidence_id') not in previous]
            observed+=bool(fresh)
            for h in fresh:
                if h['result']=='fail':
                    failed.append(h['event_at'])
                    incidents.append(dict(id=h['evidence_id'],failed_at=h['event_at'],detected_at=h['at']))
            kept, was = list(criterion.get('checks') or []), dict(criterion.get('older') or {})
            try:
                keep_failures([dict(row=row['id'], criterion=criterion['id'], at=h['at'], evidence=h['evidence'], check=h)
                               for h in shorten(criterion, criterion.get('required_observations',row['required']))], now)
            except OSError:  # the long list stays until its failures can be kept
                criterion.update(checks=kept, older=was)
            period = criterion['cadence_seconds']
            behind = criterion.get('read_state')==BEHIND  # read on at the next pass; a late reader is no miss
            criterion['next_read_at'] = now if behind else scheduled_at + (int((now-scheduled_at)//period)+1)*period
            checks = current(criterion)
            # A wait holds back the deadline, never a reading. What failed before it began is what it was told about.
            since = next((h['at'] for h in reversed(row['history']) if h.get('result')=='parked'),0) if row.get('waiting') else 0
            # Nor does a failure from before a judgement undo it (28 Dec 2026: two rows judged on 27 Dec were to open again a day later).
            decided = judged(row).get('at',0)
            failure=next((h for h in reversed(checks) if h['result']=='fail' and h['event_at']>=since and h['event_at']>decided),None)
            if failure:
                reopen(row, 'criterion failed: '+criterion['id'], now, failure['evidence'])
            elif (not behind and not row.get('waiting') and criterion.get('cycle_due_at',criterion['due_at'])>decided and now >= criterion.get('cycle_due_at',criterion['due_at']) and
                  sum(h['event_at']<=criterion.get('cycle_due_at',criterion['due_at']) for h in checks)<criterion.get('required_observations',row['required'])):
                deadline = criterion.get('cycle_due_at',criterion['due_at'])
                incident = 'deadline:'+row['id']+':'+criterion['id']+':'+str(deadline)
                if not any(i.get('evidence_id')==incident for i in criterion.get('incidents',[])):
                    criterion.setdefault('incidents',[]).append(dict(result='fail',event_at=deadline,at=now,
                        checked_at=now,evidence_id=incident,evidence=incident))
                failed.append(deadline)
                incidents.append(dict(id=incident,failed_at=deadline,detected_at=now))
                reopen(row, 'criterion observation deadline missed: '+criterion['id'], now)
            elif row['state']=='pending' and all(len(current(c)) >= c.get('required_observations',row['required']) and
                                                  all(h['result']=='pass' for h in current(c))
                                                  for c in row['criteria']):
                row.pop('waiting', None)
                row.update(state='observed', observed_at=now, successes=row['required'])
                row['history'].append(dict(result='observed',at=now))
        healthy = all(c.get('reader_healthy') for _,_,_,_,c in due)
    explain_misses()
    return dict(part='config-outcomes',result='fail' if failed else 'pass' if healthy else 'unknown',
                source='outcomes',values=dict(due=len(due),observed=observed,missing=len(due)-observed),
                failed_at=min(failed,default=None),incidents=incidents)


# What a landing without its own criterion is read by (an automatic revert): the next full suite on main. 28 such rows had no
# reader at all, so each one missed its deadline by itself (24 Dec 2026).
MAIN_PASSES = dict(id='main-passes-its-suite', source='orchestrator-log.jsonl', cadence_seconds=3600, deadline_seconds=86400,
                   required_observations=1, check=dict(where=dict(t='post-merge-suite'), field='result', op='eq', value='pass'))


FILE_LINE = re.compile(r'(?<![\w./~-])([~/\w.-][\w./~-]*\.\w+):(\d+)\b')
LOG_ROW = re.compile(r'(?<![\w./~-])([~/\w.-][\w./~-]*\.jsonl)[ :#,]+(?:(?:row|id) )?([A-Za-z0-9][\w.:-]{5,})')
CHAT_FILE = re.compile(r'[0-9a-f]{8}-[0-9a-f-]{27}\.jsonl')
MAIN_REFS = ('main', 'master', 'origin/main', 'origin/master')


FRESH_S, WROTE_S = 3600, 600


def user_home():
    return Path(pwd.getpwuid(os.getuid()).pw_dir)  # not HOME: a command can set that


def running_session():
    """The Claude session this command runs under, from the record the running program keeps under its process id, '' when no
    parent process has one. CLAUDE_CODE_SESSION_ID proves nothing: a command can empty or invent it."""
    import session_park
    with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
        for pid in session_park.ancestors(os.getpid()):
            for path in user_home().glob(f'.claude*/sessions/{pid}.json'):
                with contextlib.suppress(OSError, ValueError, KeyError):
                    return str(json.loads(path.read_text())['sessionId'])
    return ''


def written_at(path):
    """When this file last changed; a log grows with every line, so there it is when the file was made, where the system knows it."""
    stat = path.stat()
    return getattr(stat, 'st_birthtime', 0) if path.suffix == '.jsonl' and hasattr(stat, 'st_birthtime') else max(stat.st_mtime, stat.st_ctime)


def of_another(path, session, now):
    """Whether this file is no note the closer just wrote: it stood for an hour, or another session wrote it. This session wrote it when
    one of its tool calls named the file in the ten minutes before its last change. Unknown session: only the hour counts."""
    import obligations
    at = written_at(path)
    if now-at >= FRESH_S:
        return True
    chats = [p for p in user_home().glob(f'.claude*/projects/*/{session}*') if session] if now-at >= 60 else []
    chats = [f for p in chats for f in ([p] if p.suffix == '.jsonl' else p.glob('subagents/*.jsonl')) if f.stat().st_mtime >= at-WROTE_S]
    for chat in chats:
        for raw in obligations._transcript_index().reverse_lines(chat):
            with contextlib.suppress(ValueError, AttributeError, TypeError):
                entry = json.loads(raw)
                when = _epoch(entry.get('timestamp'))
                if when and when < at-WROTE_S:
                    break
                parts = (entry.get('message') or {}).get('content')
                if when and when <= at+5 and isinstance(parts, list) and any(p.get('type') == 'tool_use' and path.name in json.dumps(p.get('input')) for p in parts):
                    return False
    return bool(chats)


def evidence_found(evidence, row, rows=(), session=''):
    """What this evidence names that exists and that the closer did not just write: a file with that line, a commit on main, a row of a
    log by its id or a line of a chat. '' for none: `notes.md` closed a row as seen though no such file was there (25 Dec 2026)."""
    roots = [Path(os.environ.get('AGENT_HOME') or Path.home()/'.agents'), *filter(None, [repo_of(row, rows)])]
    reports = Path.home()/'.local/state/agents'
    def lines(name):
        path = Path(name).expanduser()
        for at in [path] if path.is_absolute() else [r/d/path for r in roots for d in ('', 'state', '.context')]+[reports/path, reports/'worker-reports'/path]+(
                list(user_home().glob('.claude*/projects/*/'+path.name)) if CHAT_FILE.fullmatch(name) else []):
            if at.is_file() and at.resolve() != state_path().resolve() and (CHAT_FILE.fullmatch(at.name) or of_another(at, session, time.time())):
                with contextlib.suppress(OSError), at.open(errors='replace') as stream:
                    yield at, stream
    def said(at, text):  # of the closer's own chat only what was typed into it: its own replies prove nothing
        if not CHAT_FILE.fullmatch(at.name) or at.stem != session:
            return bool(text.strip())
        with contextlib.suppress(ValueError, AttributeError):
            entry = json.loads(text)
            return entry.get('type') == 'user' and isinstance((entry.get('message') or {}).get('content'), str)
        return False
    for name, number in FILE_LINE.findall(evidence):
        if any(n == int(number) and said(at, text) for at, stream in lines(name) for n, text in enumerate(stream, 1)):
            return f'{name}:{number}'
    for name, ident in LOG_ROW.findall(evidence):
        for _, stream in lines(name) if row['id'][:12] not in ident else ():
            for text in stream:
                if ident in text:
                    with contextlib.suppress(ValueError, AttributeError):
                        known = str(json.loads(text).get('id') or '')
                        if known == ident or len(ident) >= 8 and known.startswith(ident):
                            return f'{name} {known}'
    for sha in re.findall(r'\b[0-9a-f]{8,40}\b', evidence):
        if (row.get('sha') or '').startswith(sha):
            continue  # that it landed never shows that it works
        for root in roots:
            for ref in MAIN_REFS:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    if not subprocess.run(['git', '-C', str(root), 'merge-base', '--is-ancestor', sha, ref], capture_output=True, timeout=5).returncode:
                        return f'{sha} on {ref}'
    return ''


def taken_back(row, found):
    """Whether this commit on main reverts this landing."""
    sha, _, ref = found.partition(' on ')
    if not ref or len(row.get('sha') or '') < 12:
        return False
    body = subprocess.run(['git', '-C', str(repo_of(row)), 'log', '-1', '--format=%B', sha], capture_output=True, text=True, timeout=5).stdout
    return bool(re.match('revert', body, re.I)) and row['sha'][:12] in body


def builder_of(row):
    """The session that drafted a landing, '' when it is not known: its behaviour plan, else the branch the landing history names."""
    if row.get('session') != 'config':
        return ''
    known = (row.get('real_use_plan') or {}).get('builder')
    if not known and row.get('sha'):
        with contextlib.suppress(OSError, ValueError, KeyError, subprocess.SubprocessError):
            import config_branches
            import config_land_queue
            root = repo_of(row)
            branch = next((h['branch'] for h in config_land_queue.history(root) if h.get('sha') == row['sha'] and h.get('branch')), '')
            known = config_branches.load(root, branch).get('session') if branch else ''
    return known or ''


def silent_reader(row, now):
    """Is a log this row's only reader, and will nothing write to it any more? The row's date has passed, and the file is gone or got no
    line for a day with every line in it read. One reading, good or bad, and the reader decides; so do a line nobody read yet, a log
    that is still written to and one that does not exist yet."""
    if (row.get('criteria') or row.get('placement') or not row.get('live_log') or now < first_due(row)
            or row.get('unread') or any(is_reading(h) for h in row['history'])):
        return False
    try:
        log = os.stat(row['live_log'])
    except FileNotFoundError:
        return True
    return now-log.st_mtime > 86400 and log.st_size <= row.get('offset', 0)


ENDS = re.compile(r'^Ends:[ \t]*([a-z0-9][\w-]*)[ \t]*:[ \t]*(\S.{15,})$', re.M)  # Ends: <criterion>: <what it watched is gone, on whose word>


def ended_by(row):
    """The criteria whose watched part went away, as this landing's `Ends:` lines say."""
    if not re.fullmatch('[0-9a-f]{40}', row.get('sha') or '') or not re.fullmatch('[0-9a-f]{40}', row.get('range_base') or ''):
        return set()
    try:
        said = subprocess.run(['git', '-C', str(repo_of(row)), 'log', '--no-merges', '--format=%B', row['range_base']+'..'+row['sha']],
                              capture_output=True, text=True, timeout=5).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()
    return {name for name, _ in ENDS.findall(said)}


def signals_gone(root, base, head, bodies, rows=None):
    """What a landing leaves unread: an open criterion of this repo whose signal is named in the code of base and nowhere in that of head
    can only run out (27 Dec 2026: four, after the nightly backup went). The landing carries it on a signal that is written, or ends it."""
    root, open_ones = Path(root).resolve(), {}
    for row in (read() if rows is None else rows).values():
        if row.get('session') == 'config' and row.get('state') != 'observed':
            for c in row.get('criteria') or []:
                kind = ((c.get('check') or {}).get('where') or {}).get('t')
                if isinstance(kind, str) and re.fullmatch(r'[\w.-]+', kind) and Path(c.get('source') or '').name == 'orchestrator-log.jsonl':
                    open_ones.setdefault(c['id'], set()).add(kind)
    ends = dict(ENDS.findall(bodies))
    if not open_ones:
        return []

    def named(rev, kinds):
        if not kinds:
            return set()
        found = subprocess.run(['git', '-C', str(root), 'grep', '-ohE', '["\'](' + '|'.join(k.replace('.', '[.]') for k in sorted(kinds)) + ')["\']', rev,
                                '--', 'bin', 'hooks', ':(exclude)*.test.*'], capture_output=True, text=True, timeout=20)
        if found.returncode > 1:
            raise ValueError(found.stderr.strip()[:200])
        return {line.strip('"\'') for line in found.stdout.splitlines()}
    try:
        carried = {r['id']: r['check']['where'].get('t') for r in acceptance_rows(bodies)}
    except (KeyError, TypeError, ValueError, AttributeError):
        carried = {}  # acceptance_errors names what is wrong with them
    try:
        kinds = set().union(*open_ones.values(), {k for k in carried.values() if isinstance(k, str)})
        there = named(head, kinds)
        gone = named(base, kinds - there)
    except (OSError, ValueError, subprocess.SubprocessError) as why:
        return [f'cannot read which signals the code writes: {why}']
    out = [f'{name} reads the signal {kind}, and this landing takes out its last writer: carry it in Acceptance on a signal that is written, '
           f'or add the line `Ends: {name}: <what it watched is gone, on whose word>`'
           for name, read_from in sorted(open_ones.items()) for kind in sorted(read_from & gone) if name not in ends and carried.get(name) not in there]
    return out + [f'`Ends: {name}`: ' + ('its signal is still written, so its reader decides' if name in open_ones else 'no open criterion has this name')
                  for name in ends if not open_ones.get(name) or open_ones[name] <= there]


def reads_again(row, data, evidence):
    """Whether a later landing named in the evidence carries every criterion of this row that has not passed, or says that it ended."""
    passed = {c['id'] for c in row.get('criteria') or []
              if sum(h['result']=='pass' for h in c.get('checks',[])) >= c.get('required_observations',row['required'])
              and not any(h['result']=='fail' for h in c.get('checks',[]))}
    later = [r for r in data.values() if r is not row and len(r.get('sha') or '') >= 8 and r['sha'][:8] in evidence and not r.get('staged')]
    newer = {c['id'] for r in later for c in r.get('criteria', [])}.union(*map(ended_by, later))
    return {c['id'] for c in row.get('criteria') or [{'id': ''}]} - passed <= newer


UNREAD_AFTER_S = 7 * 86400


def never_read(row, now):
    """Is this row a week past its first date, and past every date it has now, with no reading at all, good or bad? Then its reader does
    not read, and a person's or another session's look decides (26 Dec 2026: 8 of 16 rows on the daily list could not be closed by
    anybody). What its reader has not read yet is read here first: a row with a reading waiting there is its reader's."""
    criteria = row.get('criteria') or []
    dates = [row['due_at'], (row.get('waiting') or {}).get('until') or 0, *(c.get('cycle_due_at', c.get('due_at', 0)) for c in criteria)]
    if (row.get('staged') or row.get('unread') or now-first_due(row) <= UNREAD_AFTER_S or now <= max(dates)
            or any(is_reading(h) for h in row['history']) or any(h.get('result') in READINGS for c in criteria for h in c.get('checks') or [])):
        return False
    for criterion in criteria:
        ahead = copy.deepcopy(criterion)
        if ahead.get('live_log'):
            scan_criterion(ahead, now, deadline=time.monotonic()+5)
        if ahead.get('checks') or ahead.get('read_state') == BEHIND:
            return False
    return True


def names_unread_line(log, offset, found):
    """Whether `found` is a line of this log that no reader has read yet."""
    name, number = re.fullmatch(r'(.*?):(\d+)', found).groups() if re.fullmatch(r'(.*?):(\d+)', found) else (found.partition(' ')[0], '')
    if Path(name).name != log.name:
        return False
    ident, at = found.partition(' ')[2], 0
    with log.open('rb') as stream:
        for n, line in enumerate(stream, 1):
            if at >= offset and (n == int(number) if number else ident and ident.encode() in line):
                return True
            at += len(line)
    return False


def shows_use(row, evidence, found, session):
    """Why this evidence can't stand in for a reader that never read, or ''. The look is another session's, it is younger than the row, and
    where the row names a log with lines nobody read, it names the line in that log."""
    if session == row['session']:
        return 'the session that promised this does not close it when its reader never read'
    log = Path(row.get('live_log') or os.devnull)
    with contextlib.suppress(OSError):
        if row.get('live_log') and log.stat().st_size > row.get('offset', 0) and not names_unread_line(log, row.get('offset', 0), found):
            return f'{log.name} holds lines nobody read: look there and name the line that shows the result ({log.name}:<line>)'
    root, (sha, _, ref) = repo_of(row), found.partition(' on ')
    def git(*args):
        return subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, timeout=5)
    if ref:
        made = git('show', '-s', '--format=%ct', sha).stdout.strip()
        return '' if made.isdigit() and int(made) > row.get('first_registered_at', row['registered_at']) else f'{sha} is older than this row'
    name = found.rpartition(':')[0]
    path = Path(name).expanduser()
    tracked = name and any(not subprocess.run(['git', '-C', str(at), 'ls-files', '--error-unmatch', '--', str(file)], capture_output=True, timeout=5).returncode
                           for at, file in ([(path.parent, path.resolve())] if path.is_absolute() else
                                            [(at, path) for at in (root, os.environ.get('AGENT_HOME') or Path.home()/'.agents') if at]))
    if tracked:
        return f'{name} belongs to the code: name what was seen in use'
    return ''


def judge(ident, result, evidence, now=None):
    """Close a row no program can read, on evidence of its real use that exists. A row with a reader is decided by its reader (one
    whose log fell silent or that gave no reading for a week has none: silent_reader, never_read), a landing never by the session that built it. The entry says it was judged and by whom; bin/kpi.py counts it apart."""
    now = time.time() if now is None else now
    proven = running_session()
    session = proven or os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('CODEX_THREAD_ID') or ''
    by = os.environ.get('HC_TERMINAL_ID') or session
    if not by:
        raise ValueError('no terminal or session is known here: judge from the agent session that read the evidence')
    records = read()
    row = records[resolve_ident(records, ident)]
    if row['session'] == 'config' and not proven:
        raise ValueError('no running session is on record for this command, so whether it built the landing is not known: judge from a Claude session that did not')
    builder, found = builder_of(row), evidence_found(evidence, row, records.values(), session)
    if builder and builder in (session, by):
        raise ValueError('this session built the landing; a reader that did not build it judges it')
    with transaction() as data:
        row = data[resolve_ident(data, ident)]
        unread = never_read(row, now)
        ended = silent_reader(row, now) or unread
        read_again = result == 'superseded' and (taken_back(row, found) or reads_again(row, data, evidence))
        if ended and row['session'] == 'config' and not builder and not read_again:
            raise ValueError('its reader is silent and nobody knows which session built this landing, so nobody can prove that another one judges it: reset it with a new reader')
        if (row.get('criteria') or row.get('live_log') or row.get('placement')) and not ended and not read_again:
            raise ValueError('this row has a reader; it decides, unless a later landing reads the same criteria again')
        if result not in ('holds','superseded') or not found:
            raise ValueError('needs holds or superseded, and evidence that exists: a file with its line (report.md:12) that this session '
                             'did not just write, a commit on main other than the landing itself, a log and the id of its row (name.jsonl <id>) or a line of a chat')
        amiss = shows_use(row, evidence, found, session) if ended and not read_again else ''
        if amiss:
            raise ValueError(amiss)
        row['history'].append(dict(result=result, at=now, evidence=evidence, found=found, judged=True, by=by, session=session,
                                   **({} if builder or row['session'] != 'config' else {'builder': 'not known'})))
        row.update(state='observed', observed_at=now, next='')
        return dict(row)


# A landing's behaviour check (KPIS.md 4; references/contracts-and-outcomes.md § Works in real use). The landing's own row
# holds which clauses changed and two that worked before; the rows of bin/ask_audit.py hold what a reader then saw. So the
# check is open or closed by those readings alone and nothing here has to be kept in step.
READ_WITHIN_S = 24 * 3600


def clause_numbers(body):
    """The clauses on a commit's `Clause:` lines, `43` or `B12`; a remark in brackets or words names none."""
    out = []
    for line in re.findall(r'^Clause:[ \t]*(\S.*)$', body, re.M):
        parts = re.split(r'[,;&]|\band\b', re.sub(r'\([^)]*\)', ' ', line))
        hits = [re.match(r'\s*([A-Z]?\d{1,3})\b', part) for part in parts]
        out += [hit[1] for hit in hits if hit] if next((h for h, part in zip(hits, parts) if part.strip()), None) else []  # "items 1, 2 and 8 of the audit" names no clause
    return out


def behaviour_plan(root, sha, base, bodies):
    """What a landing changes in behaviour: each clause it names with what that commit's `Observe:` line waits for, and
    the session that drafted the branch."""
    def git(*args):
        return subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, timeout=1).stdout
    try:
        commits = git('log', '--no-merges', '--format=%B%x00', f'{base}..{sha}').split('\0') if base else [bodies]
        events = {}
        for body in commits:
            fields = metadata(body)
            for number in clause_numbers(body):
                events.setdefault(number, []).append(fields.get('observe') or fields.get('outcome') or '')
        import config_branches
        builder = config_branches.load(root, git('rev-parse', '--abbrev-ref', 'HEAD').strip()).get('session', '')
        return dict(clauses={n: '; '.join(dict.fromkeys(filter(None, e)))[:300] for n, e in events.items()}, builder=builder)
    except Exception as exc:  # said on the health list once live; a landing never waits on this
        return dict(clauses={}, builder='', error=f'{type(exc).__name__}: {exc}'[:150])


def plan_behaviour(root, sha, base, bodies):
    """Kept on the armed row by the lander before its push, while the worktree is surely there. Never stops a landing."""
    with contextlib.suppress(Exception):
        ident = record_id('config', sha)
        if ident not in read():
            return
        plan = behaviour_plan(root, sha, base, bodies)
        with transaction(skip_busy=True) as data:
            if data is not None and data.get(ident, {}).get('staged'):
                data[ident]['real_use_plan'] = plan


def activate_behaviour(row, at):
    """A landing that is live writes its behaviour check on its own row."""
    if 'real_use' in row:
        return
    if 'AGENT_OUTCOME_STATE' in os.environ and 'AGENT_AUDITOR_STATE' not in os.environ:
        return  # a test store never writes into the live rows
    try:
        plan = row.get('real_use_plan') or behaviour_plan(row['root'], row['sha'], row.get('range_base'), '')
        if plan.get('error'):
            raise RuntimeError(plan['error'])
        import ask_audit
        row['real_use'] = ask_audit.landed(row['sha'], at, plan)
    except Exception as exc:
        row['real_use'] = dict(at=at, clauses={}, kept={}, error=f'{type(exc).__name__}: {exc}'[:150])
    with contextlib.suppress(Exception):  # the count is side work: the check stands without it
        import orchestrator_log
        check = row['real_use']
        orchestrator_log._append([dict(t='behaviour-check', epoch=time.time(), sha=row['sha'], failed=int('error' in check),
                                       listed=len(check['clauses']) + len(check['kept']))],
                                 str(source_path('orchestrator-log.jsonl')))


def reading(row, since):
    """The newest result a reader marked on a clause row at or after `since`, else None."""
    return max((e for e in row.get('events', []) if e.get('marked') and e['at'] >= since), key=lambda e: e['at'], default=None)


def behaviour_gaps(records, rows, now):
    """Each clause of a live landing that no reader has settled: no result yet, or a "not seen yet" whose date passed.
    `overdue` is the ones for the health list. A clause a later landing changed again is that landing's to read."""
    out = []
    for ident, record in sorted(records.items(), key=lambda i: (i[1].get('real_use') or {}).get('at', 0)):
        check = record.get('real_use')
        if not check:
            continue
        at, base = check['at'], dict(record=ident, sha=record.get('sha', ''), at=check['at'], told=check.get('told', []))
        if check.get('error') and now - at < 7 * READ_WITHIN_S:
            out.append(dict(base, id='', why='its check was not written: ' + check['error'], event='', overdue=True,
                            key='error'))
        for clause, event in [*check['clauses'].items(), *check['kept'].items()]:
            row = rows.get(clause) or {}
            if row.get('state') == 'dropped' or row.get('live_at', 0) > at:
                continue
            got = reading(row, at)
            if got and not (got['result'] == 'unseen' and got['until'] < now):
                continue
            why = (f"not seen by {time.strftime('%d %b %H:%M', time.localtime(got['until']))}" if got else 'no result')
            out.append(dict(base, id=clause, why=why, event=event, overdue=bool(got) or now - at > READ_WITHIN_S,
                            key=f"{clause}:{got['until'] if got else ''}"))
    return out


def arm_config_observation(root, sha, bodies, now=None, base=None):
    fields = metadata(bodies)
    if set(fields) != {'outcome','observe'}:
        raise ValueError('config changes require Outcome: and Observe: fields')
    units = {'minute': 1/60, 'hour': 1, 'day': 24}
    deadlines = [float(value) * units[unit.lower()] for value, unit in
                 re.findall(r'\bwithin\s+(\d+(?:\.\d+)?)\s*(minute|hour|day)s?\b',
                            fields['observe'], re.I)]
    now = time.time() if now is None else now
    prepared = dict(staged=True,armed_at=now,range_base=base,criteria=[])
    for declaration in acceptance_rows(bodies) if re.search(r'^Acceptance:', bodies, re.I|re.M) else [MAIN_PASSES]:
        path = source_path(declaration['source'])
        stat = path.stat() if path.exists() else None
        prepared['criteria'].append(dict(declaration,live_log=str(path),offset=stat.st_size if stat else 0,
                                         inode=stat.st_ino if stat else None,device=stat.st_dev if stat else None,
                                         registered_at=now,checks=[]))
    return register('config',sha,fields['outcome'],fields['observe'],sha=sha,root=str(root),now=now,
                    within_h=min(deadlines, default=24),prepared=prepared,skip_busy=True,wait_s=LANDING_WAIT_S)


def config_landed(root, sha, bodies, now=None):
    at = time.time() if now is None else now
    ident = record_id('config',sha)
    if ident not in read():
        arm_config_observation(root,sha,bodies,at)
    with contextlib.suppress(Exception):
        import ask_audit  # read before the store is locked: a loaded machine takes seconds
    with transaction(skip_busy=True) as data:
        if data is None:
            raise BlockingIOError('observation activation busy; native landing recovery will retry')
        row = data[ident]
        if row.get('staged'):
            row.update(staged=False,landed_at=at,due_at=at+row['within_h']*3600,first_due_at=at+row['within_h']*3600)
            for c in row.get('criteria',[]):
                c.update(cycle_at=at, due_at=at+c['deadline_seconds'],next_read_at=at)
            activate_behaviour(row, at)
        return dict(row)


def recover_config_landings(now=None):
    """Native successful push history activates durable prearms after a lost background attempt."""
    import kpi
    pending = [r for r in read().values() if r.get('session')=='config' and r.get('root') and r.get('armed_at')
               and (r.get('staged') or r.get('range_base') and not r.get('mainstream_published'))]
    for root in {r['root'] for r in pending}:
        # Worktree deletion is normal after landing. Use its registered common repository when alive,
        # otherwise the canonical config checkout; only native matching SHAs can activate anything.
        repo = Path(root) if Path(root).is_dir() else Path.home()/'.agents'
        history = kpi.config_landing_history(repo,min(r['armed_at'] for r in pending if r['root']==root)-1)
        witnessed = {e['sha']:e['landed_at'] for e in history if e.get('result')=='landed'}
        with transaction(skip_busy=True) as data:
            if data is None:
                return
            for r in pending:
                at = witnessed.get(r['sha'])
                row = data.get(r['id'],{})
                if row.get('staged') and at is not None and at >= row['armed_at']-1:
                    row.update(staged=False,landed_at=at,due_at=at+row['within_h']*3600,first_due_at=at+row['within_h']*3600)
                    for c in row.get('criteria',[]):
                        c.update(cycle_at=at,due_at=at+c['deadline_seconds'],next_read_at=at)
                    activate_behaviour(row, at)
        for row in pending:
            if row['root']!=root or row['sha'] not in witnessed or not row.get('range_base') or row.get('mainstream_published'):
                continue
            try:
                import importlib.util
                spec=importlib.util.spec_from_file_location('config_land_observation_owner',Path(__file__).with_name('config-land-check.py'))
                owner=importlib.util.module_from_spec(spec);spec.loader.exec_module(owner)
                body=subprocess.check_output(['git','-C',str(repo),'log','--no-merges','--format=%B',row['range_base']+'..'+row['sha']],text=True,timeout=2)
                owner.record_mainstream_landing(str(repo),row['sha'],body)
            except Exception:
                pass  # Independent native landing history retains missing evidence for the next bounded attempt.


def config_observations(landings, records, since, now):
    """Join independently witnessed landings to checks. Repair resets preserve the original window."""
    by_sha = {row['sha']: row for row in records.values() if row.get('session') == 'config' and row.get('sha')}
    landed = {}
    for event in landings:
        at, sha = event.get('landed_at'), event.get('sha')
        if event.get('result') == 'landed' and sha and isinstance(at, (float, int)):
            landed[sha] = min(at, landed.get(sha, at))
    joined = []
    for sha, at in landed.items():
        if not since <= at <= now:
            continue
        row = by_sha.get(sha, {})
        # The direct lander registers before the marshal appends its history. Use the
        # earlier native landing timestamp when the registration came first.
        registered = row.get('first_registered_at', row.get('registered_at'))
        start = row.get('landed_at') or (min(at, registered) if registered is not None else at)
        due = row.get('first_due_at', start + row.get('within_h', 24) * 3600)
        joined.append(dict(key=sha, sha=sha, landed_at=start, due_at=due, registered_at=registered, criteria=row.get('criteria'),required=row.get('required',3),
                           checks=[h for h in row.get('history', []) if h.get('evidence') and
                                   h.get('result') in ('pass', 'fail')]))
    return joined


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
                outcomesNoResultNamed=sum(r['state']=='unnamed' for r in data.values()),
                configOutcomesPending=sum(r['session']=='config' and not r.get('staged') and r['state']!='observed' for r in data.values()),
                observedBeforeCloseSloMet=(held==len(done)),reopenedAfterCloseSloMet=(reopened==0))


BG_STARTED = re.compile(r'Command running in background with ID: ([A-Za-z0-9_-]+)')
WORKER_ADDRESS = re.compile(r'(?m)^worker address: (\S+)')
HC_FROM = re.compile(r'<hc from="([^"]+)"')
TASK_DONE = re.compile(r'<task-id>([A-Za-z0-9_-]+)</task-id>[\s\S]*?<status>(\w+)</status>')
FORWARD = re.compile(r"\bforward(?:s|ed|ing)?\b|\byours\b|\bover to you\b|\bhand(?:s|ed|ing)?\s+(?:it\s+|this\s+)?(?:off|over)\b", re.I)
FORWARD_WAIT_S = 24*3600  # a forwarded ask is looked at again a day later, the default time bound of a record
DISPATCH_WINDOW_S = 60  # the ledger stamps an ask at intake; the agent's first action can land up to a minute before


def _epoch(stamp):
    try:
        return datetime.datetime.fromisoformat(str(stamp).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return 0.0


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(b.get('text', '') if isinstance(b, dict) else str(b) for b in content)
    return ''


def hc_sends(command):
    """[(terminal, text)] for each `hc send [opts] <terminal> <text>` in a shell command."""
    import shlex
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=';&|()<>')
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        return []
    sends, i = [], 0
    while i < len(words) - 1:
        if words[i] == 'hc' and words[i+1] == 'send':
            j = i + 2
            while j < len(words) and words[j].startswith('--'):
                j += 2 if words[j] in ('--if', '--timeout') else 1
            to = j
            j += 1
            if j < len(words) and words[j] == '--':  # `hc send t1 -- 'text'`
                j += 1
            if j < len(words):
                sends.append((words[to], words[j]))
            i = j + 1
        else:
            i += 1
    return sends


def _dependency_init():
    return dict(pending={}, dispatches=[], bg={}, heard={})


def _dependency_step(state, entry, _streams):
    """Fold: delivered hc sends and worker launches, live background tasks, and reports heard back."""
    at = _epoch(entry.get('timestamp'))
    message = entry.get('message') or {}
    content = message.get('content')
    texts = []
    if entry.get('type') == 'attachment' and (entry.get('attachment') or {}).get('type') == 'queued_command':
        texts.append(_text(entry['attachment'].get('prompt')))
    if isinstance(content, str) and entry.get('type') == 'user':
        texts.append(content)
    for block in content if isinstance(content, list) else ():
        if not isinstance(block, dict):
            continue
        kind = block.get('type')
        if kind == 'text' and entry.get('type') == 'user':
            texts.append(block.get('text', ''))
        elif kind == 'tool_use':
            args = block.get('input') or {}
            if block.get('name') in ('KillShell', 'TaskStop'):
                state['bg'].pop(str(args.get('shell_id') or args.get('task_id') or ''), None)
            command = str(args.get('command') or '')
            if block.get('name') == 'Bash' and (args.get('run_in_background') or 'hc send' in command or 'launch' in command):
                state['pending'][block.get('id', '')] = dict(at=at, command=command[:4000])
        elif kind == 'tool_result':
            use = state['pending'].pop(block.get('tool_use_id', ''), None)
            if not use:
                continue
            out = _text(block.get('content'))
            started = BG_STARTED.search(out)
            if started:
                state['bg'][started.group(1)] = use['at']
            if block.get('is_error'):
                continue
            sends = hc_sends(use['command'])
            receipts = []
            for line in out.splitlines():
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict) and isinstance(value.get('turn'), int) and not value.get('error'):
                    receipts.append(value['turn'])
            if sends and len(receipts) >= len(sends):
                for (target, text), turn in zip(sends, receipts):
                    state['dispatches'].append(dict(at=use['at'], target=target, text=text[:2000], receipt=f'turn {turn}'))
            for target in WORKER_ADDRESS.findall(out):
                state['dispatches'].append(dict(at=use['at'], target=target, text=use['command'][:2000], receipt='worker launch'))
            del state['dispatches'][:-300]
    for text in texts:
        for source in HC_FROM.findall(text):
            state['heard'][source.split()[0]] = at  # from="t13f mac-evidence" carries the terminal's label
        for task, status in TASK_DONE.findall(text):
            if status.lower() != 'running':
                state['bg'].pop(task, None)
    return state


def dependencies(transcript):
    """The session's recorded dependencies, read incrementally from its transcript; empty when unreadable."""
    if not transcript:
        return _dependency_init()
    import transcript_index
    try:
        return transcript_index.fold(transcript, 'outcome-dependencies', 2, _dependency_init, _dependency_step,
                                     checkpoint_bytes=4*transcript_index.CHUNK)[0]
    except (OSError, ValueError, transcript_index.Deferred):
        return _dependency_init()  # fail closed: no dependency evidence keeps the ask flagged


def _same_terminal(a, b):
    return a == b or a.endswith('/'+b) or b.endswith('/'+a)


def _quotes(ask, text):
    """The dispatch carries Simon's words: the ask's opening (up to 60 characters, at least 8) appears verbatim."""
    norm = lambda s: ' '.join(re.sub(r'\\(["\'$`\\])', r'\1', s).lower().split())
    head = norm(ask)[:60]
    return len(head) >= 8 and head in norm(text)


def _about(ask, text):
    """The ask_verdicts match rule: 40% of the ask's first 12 content words (at least 2), or its verbatim opening."""
    import obligations
    words = [w for w in obligations.WORD.findall(ask.lower()) if w not in obligations.STOP][:12]
    found = obligations._tokens(text)
    return _quotes(ask, text) or (len(words) >= 2 and len(set(words) & found) >= max(2, round(len(set(words))*0.4)))


def settle_dependencies(root, session, asks, said, transcript, now=None):
    """Asks still missing proof once recorded dependencies are counted.

    A delivered hc send that says it forwards and quotes the ask is registered as owned by its target and parked on
    its report (persisted). A status ping quoting the ask keeps it here. An ask waiting on a live recorded dependency
    (a background task started after it or named in the reply; a worker launched for it, or a dispatched worker
    named in the reply, silent since) is skipped for this Stop only, so the check re-arms once it resolves.
    """
    if not asks or not transcript:
        return asks
    deps = dependencies(transcript)
    said = said or ''
    left = []
    for ask in asks:
        since = (ask.get('ts') or 0) - DISPATCH_WINDOW_S
        text = ask.get('ask') or ''
        silent = lambda d: all(not _same_terminal(src, d['target']) or at < d['at'] for src, at in deps['heard'].items())
        forward = next((d for d in reversed(deps['dispatches']) if d['at'] >= since and d['receipt'].startswith('turn')
                        and FORWARD.search(d['text']) and _quotes(text, d['text'])), None)
        if forward:
            stamp = datetime.datetime.fromtimestamp(forward['at'], datetime.timezone.utc).strftime('%Y-%m-%dT%H:%MZ')
            try:
                row = register(session, ask['id'], f"{forward['target']} completes the forwarded ask: {text[:160]}",
                               f"{forward['target']}'s report back by hc, then the asked outcome in real use",
                               root=str(root), owner=forward['target'], now=now)
                if row.get('state') == 'pending':
                    park(row['id'], forward['target'], f"{forward['target']} reports back by hc",
                         f"read {forward['target']}'s report and verify the outcome it names",
                         f"forwarded by hc send {forward['target']} at {stamp}, delivered ({forward['receipt']})", now=now,
                         by=(time.time() if now is None else now)+FORWARD_WAIT_S)
                    continue
            except (ValueError, BlockingIOError):
                pass
        named = lambda word: bool(re.search(r'(?<![\w/-])' + re.escape(word) + r'(?![\w-])', said))
        live_bg = any(at >= since or named(task) for task, at in deps['bg'].items())
        worker = any(silent(d) and ((d['at'] >= since and d['receipt'] == 'worker launch' and _about(text, d['text']))
                                    or named(d['target'])) for d in deps['dispatches'])
        if not (live_bg or worker):
            left.append(ask)
    return left


def completion_problem(root, session, said, transcript=''):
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
    missing = settle_dependencies(root, session, missing, said, transcript)
    if not missing:
        return ''
    return ('Outcome proof is missing for '+', '.join(a['id'] for a in missing)+'. '
            f'Use outcome_verification.py register --session {session} --ask <ask-id> with the actual outcome and '
            'observation (a sentence that names no result is refused). For a human or future-event dependency, add --park --owner <role, area or live terminal> --by <date to look again> --trigger <event> '
            '--next-observation <check> --reason <dependency-evidence> to that one call (or park <ask-id> once '
            'registered). A delivered hc send that forwards and quotes the ask parks it on its target; a live background '
            'task started after it, or a silent worker launched for it or named in the reply, holds it. Keep the ask open and unobserved. '
            'Record the next step with a tool; do not send filler, repeat a status, or manufacture evidence.')


def stop_problem(root, session, said, stop_hook_active=False, transcript=''):
    """Notify once per unchanged condition; native continuation never retries an impossible wait."""
    if stop_hook_active:
        return ''
    problem = completion_problem(root, session, said, transcript)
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
        if row.get('state') in CLOSED or not (row.get('session')==session or
                                              owner and owner in (row.get('owner'),(row.get('waiting') or {}).get('terminal'))):
            continue
        if row.get('waiting'):
            wait = row['waiting']
            findings.append(('outcome:'+row['id'],f"Outcome {row['id']}: parked, unobserved; owner {row['owner']}; "
                             f"trigger {wait['trigger']}; next observation {wait['next']}"
                             + (f" by {local_time(wait['until'])}" if wait.get('until') else '') + f"; dependency {wait['reason']}. "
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
    parked=sub.add_parser('park');parked.add_argument('id',nargs='?')
    for key in ('owner','trigger','next-observation','reason','by'):parked.add_argument('--'+key,required=True)
    resumed=sub.add_parser('resume');resumed.add_argument('id');resumed.add_argument('--evidence',required=True)
    resumed.add_argument('--live-log')
    judged=sub.add_parser('judge');judged.add_argument('id');judged.add_argument('result',choices=('holds','superseded'))
    judged.add_argument('--evidence',required=True)
    sub.add_parser('scan');sub.add_parser('status');sub.add_parser('due')
    arm=sub.add_parser('config-arm');arm.add_argument('root');arm.add_argument('sha');arm.add_argument('base')
    # One call parks a new ask: register --park ... ; park also takes an ask id (park ask-... or park --ask ask-...).
    reg.add_argument('--park',action='store_true')
    for key in ('trigger','next-observation','reason','by'):reg.add_argument('--'+key,default='')
    parked.add_argument('--ask',default='');parked.add_argument('--session',default='')
    a=p.parse_args()
    if a.cmd=='config-arm':result=arm_config_observation(a.root,a.sha,sys.stdin.read(1024*1024),base=a.base)
    elif a.cmd=='register':
        policy=None
        if a.placement_events:
            if a.placement_events<1 or not a.machine or not 0<a.min_share<=1:p.error('placement window needs events, machine and share (0,1]')
            policy=dict(events=a.placement_events,machine=a.machine,min_share=a.min_share)
        if a.park:
            if not all((a.owner,a.trigger,a.next_observation,a.reason,a.by)):
                p.error('register --park needs --owner, --by, --trigger, --next-observation and --reason')
            import agent_roles
            look_again(a.by,time.time());waiting_owner(a.owner,agent_roles.seats())  # refused before anything is written
        result=register(a.session,a.ask,a.outcome,a.observe,a.live_log,a.required,a.within_h,policy,root=a.root or os.getcwd(),owner=a.owner)
        if a.park:result=park(result['id'],a.owner,a.trigger,a.next_observation,a.reason,by=a.by)
    elif a.cmd=='observe':result=observe(a.id,a.offset,a.quote,a.result)
    elif a.cmd=='judge':result=judge(a.id,a.result,a.evidence)
    elif a.cmd=='reset':result=reset(a.id,live_log=a.live_log)
    elif a.cmd=='park':
        if bool(a.id)==bool(a.ask):p.error('park takes one record id or ask id, positionally or as --ask')
        result=park(a.id or a.ask,a.owner,a.trigger,a.next_observation,a.reason,session=a.session,by=a.by)
    elif a.cmd=='resume':result=resume(a.id,a.evidence,live_log=a.live_log)
    elif a.cmd=='scan':result=scan()
    elif a.cmd=='due':
        rows=[r for r in read().values() if list_date(r,time.time())]
        result=dict(past=len(rows),onNoList=sum('listed' not in r for r in rows),noResultNamed=sum(r['state']=='unnamed' for r in read().values()),
                    rows=[dict(id=r['id'],root=r.get('root'),session=r.get('session'),sha=r.get('sha'),owner=r['owner'],date=local_time(list_date(r,time.time())),putOff=len(put_off(r)[0]),firstDue=local_time(first_due(r)),outcome=r['outcome'],listed=r.get('listed')) for r in rows])
    else:result=list(read().values())
    print(json.dumps(result,indent=1))


if __name__=='__main__':main()
