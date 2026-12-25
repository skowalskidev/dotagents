#!/usr/bin/env python3
"""What an area lead may send to its Orchestrator now, and what waits for the lead's next summary.

WHY (25 Dec 2026): 142 of 165 replies of the Orchestrator in one morning answered its leads, 66 of them "nothing needed".
Three length rules changed nothing, and a count alone changed nothing: nobody wrote the labels it counted.

  refusal()   before the send. The message opens with a label of contracts/agent_roles.json `messages.kinds`, or it stays here:
              its text goes into a private file of its sender, with an id and the time, and the refusal names that file.
  settle()    after a proven send. An answer uses up the question, a summary its window and the kept texts whose ids it names.
  remind()    bin/supervisor.py: the lead hears that its window is open.
  flush()     bin/scheduled_tasks.py, every five minutes: what is still kept FLUSH_S into a window goes out as one message per lead.
              Not delivered, it stays kept for the next look, and LATE_S after the text was written one alert names the file.
  report      counts per day, sender role, kind and refusal, no text.   kept   this sender's waiting texts.
  off, on     the way back on this machine, at once and for running sessions; `off` lets everything kept go at the next look.

Only the leads of `messages.quiet_reports.areas` writing to the Orchestrator of their own profile are judged. Programs send
without this check, and so do his own forwarded words. A role, zone or chat that cannot be read lets the message through.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_door  # noqa: E402
import atomic_file  # noqa: E402
from agent_sends import _id  # noqa: E402

REFUSED = 'NOT SENT: '   # bin/worker_liveness.py turns this opening into a denied call
TOLD_S = 7 * 86400       # a week of summarised texts, for the check whether one came too late
FLUSH_S = 900            # into a window: the lead had its time, now the program sends what is left
LATE_S = 5 * 3600        # one window missed: a kept text this old that was due is an alert
SEND_S, LOOK_S = 15, 20  # one send may wait for a busy receiver; a look starts no further send after LOOK_S
LAG_S = 1
COMPUTED = re.compile(r'\s*(?:\[from [^\]]*\]\s*)?(?:REPORT:\s*)?[$`]')
OPENER = re.compile(r'\s*(?:\[from [^\]]*\]\s*)?(?:REPORT:\s*)?', re.I)
HC = re.compile(r'<hc from="([^"\s]+)[^"]*"[^>]*>(.*?)</hc>', re.S)
TAGGED = re.compile(r'\s*\[from ([^\]\s]+)[^\]]*\](.*)', re.S)
# An order without a request is settled by READY, or by DONE in the summary.
REQUEST = re.compile(r"\?|\b(?:please|reply|answer|confirm|report|tell me|send me|give me|show me|write me|let me know|to me|"
                     r"i need|one line|yes or no|name|which|status)\b", re.I)


def off_file():
    return Path.home() / '.config/agents/quiet-reports-off'


def enabled(rules):
    return (rules.get('quiet_reports') or {}).get('enabled') is True and not off_file().exists()


def zone():
    """The Orchestrator's timezone: `sleepPlacement.timeZone` of the private identity, its one home. None when unset."""
    from zoneinfo import ZoneInfo
    try:
        path = Path(os.environ.get('AGENT_IDENTITY_FILE') or Path.home() / '.agents/identity.local.json')
        return ZoneInfo(json.loads(path.read_text())['sleepPlacement']['timeZone'])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def windows(at, rules, tz):
    """((start, end) of the window open at `at` or None, (start, end) of the next one)."""
    today, spans = dt.datetime.fromtimestamp(at, tz), []
    for day in (0, 1):
        for span in rules['quiet_reports']['windows']:
            ends = [dt.datetime.combine(today.date() + dt.timedelta(days=day), dt.time(*map(int, clock.split(':'))), tz)
                    for clock in span.split('-')]
            spans.append(tuple(ends))
    spans.sort()
    return (next((s for s in spans if s[0].timestamp() <= at <= s[1].timestamp()), None),
            next(s for s in spans if s[0].timestamp() > at))


def said(span):
    return f"{span[0]:%H:%M} to {span[1]:%H:%M} ({span[0]:%Z})"


def box_path(sender):
    return agent_door.state_dir() / 'kept' / (re.sub(r'[^\w-]', '_', sender) + '.json')


def short(*parts):
    return hashlib.sha256('\0'.join(map(str, parts)).encode()).hexdigest()[:8]


@contextlib.contextmanager
def box(sender):
    """{sender, profile, kept: [{id, sender, at, to, text}], told: [...], answered, summary, reminded, tried}, changed under a lock,
    readable by its owner only, and replaced whole, so a killed write loses no text."""
    path = box_path(sender)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(os.open(path.with_suffix('.lock'), os.O_RDWR | os.O_CREAT, 0o600), 'r+', encoding='utf-8') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        data = {'sender': sender, 'profile': '', 'kept': [], 'told': [], 'answered': 0, 'summary': 0, 'reminded': 0, 'tried': '', **data}
        yield data
        atomic_file.write_text(path, json.dumps(data, indent=1, ensure_ascii=False), mode=0o600, encoding='utf-8')


def body(text, rules):
    """The words without sender tag, label and spacing: the same news under a label is the same news."""
    text = OPENER.sub('', str(text), count=1)
    labels = '|'.join(re.escape(v) for kind, data in rules['kinds'].items() for v in [*data['labels'], kind])
    return ' '.join(re.sub(r'(?i)^(?:(?:' + labels + r')\b[\s:|,.]*)+', '', text, count=1).split())


def asked(transcript, top, since):
    """The Orchestrator asked this chat something after `since`. None when the chat cannot be read."""
    import ask_binding
    read = False
    for at, raw in ask_binding._entries(ask_binding.transcript_for(transcript)):
        read = True
        if at <= since:
            continue
        came = HC.findall(raw) or [m.groups() for m in [TAGGED.match(raw)] if m]
        if any(_id(who) == _id(top) and REQUEST.search(re.sub(r'https?://\S+', ' ', words)) for who, words in came):
            return True
    return False if read else None


def asked_now(transcript, top, since):
    """asked(), read once more after a moment: the chat's file may lag behind the message that began this turn
    (https://code.claude.com/docs/en/hooks, transcript_path)."""
    found = asked(transcript, top, since)
    if found is False:
        time.sleep(LAG_S)
        found = asked(transcript, top, since)
    return found


def judge(text, at, state, rules, tz, asks):
    """'' when the message goes now, else why not. `asks` answers whether the Orchestrator asked since the last answer."""
    opening, kind = agent_door.message_kind(text, rules, opening=True), agent_door.message_kind(text, rules)
    if opening == 'unknown':
        return 'computed' if COMPUTED.match(text) else 'no-label'
    if kind == 'answer':
        return 'not-asked' if asks() is False else ''
    if kind == 'summary':
        if tz:
            now, _next = windows(at, rules, tz)
            if not now:
                return 'closed'
            if state['summary'] >= now[0].timestamp():
                return 'used'
        return 'kept-left-out' if any(k['id'] not in text for k in state['kept']) else ''
    return 'routine' if rules['kinds'][kind].get('routine') else ''


WHY = {
    'no-label': 'it opens with no label.',
    'routine': 'it asks nothing of the Orchestrator now.',
    'computed': 'its label is computed by the shell, so nobody can read it before the send. Write the label itself: "READY: $(cat <file>)".',
    'not-asked': 'the Orchestrator asked you nothing since your last ANSWER (if it did a moment ago, send this again).',
    'closed': 'a SUMMARY goes only in its window.',
    'used': 'your SUMMARY of this window is out.',
}


def log(**row):
    """One text-free row of the shared log, where bin/outcome_verification.py finds its signals."""
    import orchestrator_log
    orchestrator_log._append([dict(row, at=time.time())], orchestrator_log.log_path())


def explain(why, state, path, at, rules, tz):
    if why == 'kept-left-out':
        lines = [f"{k['id']} {' '.join(k['text'].split())[:160]}" for k in state['kept']]
        return (f"{REFUSED}{len(lines)} kept texts wait for this SUMMARY. Take each in, or leave it out on purpose, and write this line in it: "
                f"`kept: {', '.join(k['id'] for k in state['kept'])}`. In full: {path}\n" + '\n'.join(lines))
    if why == 'computed':
        return REFUSED + WHY[why]
    labels = ', '.join('/'.join(data['labels']) for kind, data in rules['kinds'].items() if not data.get('routine') and kind != 'summary')
    when = f", {said(windows(at, rules, tz)[1])}" if tz else ''
    return (f"{REFUSED}{WHY[why]} Open with one of {labels}. READY is a result it must act on now: merge, put to Simon, or release something "
            "or someone that waits. ANSWER carries the fact, verdict or choice it asked for, or a question back; a \"seen\", \"started\" or "
            "\"still running\" waits. A step you need from it is BLOCKED; a correction of something it or Simon acts on, or a warning inside a "
            f"good result, is RISK. A mixed text takes its most urgent label. Everything else, DONE included, belongs in your next SUMMARY{when}. "
            f"Your text is kept in {path} and goes out by itself if no SUMMARY takes it in.")


def labels(terminal):
    return terminal.get('labels') or {}


def upward(to, sender, rules, get):
    """'sub-orchestrator' or its config form when a lead of the named areas writes to the Orchestrator of its own profile, else ''."""
    top, me = labels(get(to)) if sender else {}, labels(get(sender)) if sender else {}
    if (top.get('role') != 'orchestrator' or me.get('role') != 'sub-orchestrator' or _id(to) == _id(sender)
            or me.get('area') not in rules['quiet_reports']['areas'] or me.get('profile') != top.get('profile')):
        return ''
    return ('config ' if me.get('scope') == 'config' else '') + me['role']


def refusal(to, text, transcript='', sender=None, get=agent_door._get, now=None):
    """Why this send waits, or ''. A fault in here lets it through: a lost warning costs more than a wrong one."""
    try:
        rules = agent_door.table()
        sender = os.environ.get('HC_TERMINAL_ID', '') if sender is None else sender
        role = upward(to, sender, rules, get) if enabled(rules) else ''
        if not role:
            return ''
        at, tz = time.time() if now is None else now, zone()
        with box(sender) as state:
            why = judge(text, at, state, rules, tz, lambda: asked_now(transcript, to, state['answered']))
            if not why:
                return ''
            if why not in ('computed', 'kept-left-out') and body(text, rules) not in [body(k['text'], rules) for k in state['kept']]:
                state['profile'] = labels(get(sender)).get('profile', '')
                state['kept'].append({'id': short(sender, at, text), 'sender': sender, 'at': at, 'to': to, 'text': text})
            answer = explain(why, state, box_path(sender), at, rules, tz)
        agent_door.append(dict(at=at, sender=role, recipient='orchestrator', kind=agent_door.message_kind(text, rules),
                               verdict='refused', why=why, identity_known=True))
        with contextlib.suppress(Exception):
            log(t='quiet-refusal', why=why)
        return answer
    except Exception:  # noqa: BLE001
        return ''


def settle(to, text, sender=None, get=agent_door._get, now=None, proved=True):
    """What a message uses up once it is out. Never raises. Not `proved`: the send may still fail, so every kept text stays."""
    try:
        sender = os.environ.get('HC_TERMINAL_ID', '') if sender is None else sender
        rules, at = agent_door.table(), time.time() if now is None else now
        kind = agent_door.message_kind(text, rules)
        if not box_path(sender).exists() and kind not in ('answer', 'summary') or not upward(to, sender, rules, get):
            return
        with box(sender) as state:
            words = body(text, rules)
            out = [k for k in state['kept'] if proved and (k['id'] in text if kind == 'summary' else body(k['text'], rules) == words)]
            told(state, out, at, kind, message=short(text))
            if kind in ('answer', 'summary'):
                state['answered' if kind == 'answer' else 'summary'] = at
        if kind == 'summary':
            log(t='quiet-summary', kept=len(out))
    except Exception:  # noqa: BLE001
        pass


def told(state, out, at, by, message):
    """Move kept texts to `told`, each with what took it in: `by` a label or 'program', `message` the id of that message."""
    ids = {k['id'] for k in out}
    state['told'] = [k for k in state['told'] if at - k['told'] < TOLD_S] + [dict(k, told=at, by=by, message=message) for k in out]
    state['kept'] = [k for k in state['kept'] if k['id'] not in ids]


def boxes():
    return sorted((agent_door.state_dir() / 'kept').glob('*.json'))


def remind(send, get=agent_door._get, now=None):
    """Once per window a live lead with kept texts hears that it is open. `send(address, text)` is true on delivery."""
    rules, tz, at, count = agent_door.table(), zone(), time.time() if now is None else now, 0
    span = windows(at, rules, tz)[0] if tz and enabled(rules) else None
    for path in boxes() if span else []:
        try:
            state = json.loads(path.read_text(encoding='utf-8'))
            native = get(state['sender'])
            if (not state['kept'] or max(state['summary'], state['reminded']) >= span[0].timestamp() or at >= span[0].timestamp() + FLUSH_S
                    or not native or native.get('finished_ms')):
                continue
            if send(state['sender'], f"[from quiet-reports] Your SUMMARY window is open until {span[1]:%H:%M (%Z)}. {len(state['kept'])} kept texts "
                                     f"wait in {path} . Send the Orchestrator one SUMMARY with this line in it: "
                                     f"`kept: {', '.join(k['id'] for k in state['kept'])}`. What is left {FLUSH_S // 60} minutes into the window "
                                     "goes out by itself."):
                count += 1
                with box(state['sender']) as state:
                    state['reminded'] = at
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return count


def due_before(at, rules):
    """Texts kept up to this moment are due: FLUSH_S into the newest window that far open. Switched off, all of them are."""
    if not enabled(rules):
        return at
    tz = zone() or dt.datetime.fromtimestamp(at).astimezone().tzinfo  # without the setting the machine's own zone: late beats lost
    today = dt.datetime.fromtimestamp(at, tz).date()
    opened = [dt.datetime.combine(today - dt.timedelta(days=back), dt.time(*map(int, span.split('-')[0].split(':'))), tz).timestamp() + FLUSH_S
              for back in (0, 1) for span in rules['quiet_reports']['windows']]
    return max(t for t in opened if t <= at)


def orchestrator(kept_to, profile, get):
    """The live Orchestrator of this profile: the one the text was written to, or the one that took over from it."""
    import agent_roles
    def candidates():
        yield kept_to
        yield from (t['address'] for t in agent_roles._terminals('role=orchestrator'))  # asked only when the first one is gone
    for address in candidates():
        native = get(address)
        if labels(native).get('role') == 'orchestrator' and labels(native).get('profile', '') == profile and not native.get('finished_ms'):
            return address
    return ''


def native_send(address, text):
    """True only on Herdr's own receipt. Anything else may or may not have arrived."""
    import worker_liveness
    return bool(worker_liveness.send_receipt(worker_liveness.hc_json(['send', address, text], timeout=SEND_S)))


def on_screen(address, mark):
    import worker_liveness
    return mark in str(worker_liveness.hc_json(['read', address], timeout=3).get('text') or '')


def flush(send=native_send, get=agent_door._get, seen=on_screen, now=None):
    """One message per lead with every kept text that is due, each by its first line. Returns the alerts: a due text older than
    LATE_S, or a file nobody can read, once each. A text leaves the file only after a receipt, so it may come twice, never not at all."""
    rules, at, alerts, began = agent_door.table(), time.time() if now is None else now, [], time.monotonic()
    for path in boxes():
        try:
            state = json.loads(path.read_text(encoding='utf-8'))
            due = [k for k in state['kept'] if k['at'] <= due_before(at, rules)]
            sender, profile = state['sender'], state['profile']
        except (ValueError, KeyError, TypeError):
            aside = path.with_suffix(f'.unreadable-{int(at)}')
            path.rename(aside)
            alerts.append(f'kept reports cannot be read any more; the file is {aside}')
            continue
        except OSError:
            continue
        if not due:
            continue
        mark, done = f"quiet {short(*(k['id'] for k in due))}", False
        try:
            top = orchestrator(due[-1]['to'], profile, get) if time.monotonic() - began < LOOK_S else ''
            if top and not (done := state['tried'] == mark and seen(top, mark)):
                again = ' It may be here already: the last send got no receipt.' if state['tried'] == mark else ''
                with box(sender) as state:
                    state['tried'] = mark
                done = bool(send(top, flushed(sender, due, mark, path, again)))
        except Exception:  # noqa: BLE001  not delivered: the next look tries again
            done = False
        late = [k for k in due if at - k['at'] > LATE_S and not k.get('alerted')] if not done else []
        with box(sender) as state:
            if done:
                told(state, [k for k in state['kept'] if k['id'] in {x['id'] for x in due}], at, 'program', mark)
                state['tried'] = ''
            for k in state['kept']:
                k.update({'alerted': at} if k['id'] in {x['id'] for x in late} else {})
        if late:
            alerts.append(f"{len(late)} kept reports of {sender}, the first of {dt.datetime.fromtimestamp(late[0]['at'], zone()):%d %b %H:%M}, are over "
                          f"{LATE_S // 3600} hours old and the Orchestrator cannot be reached; they are in {path}")
        with contextlib.suppress(Exception):
            log(t='quiet-flush', kept=len(due), delivered=done, late=len(late))
    return alerts


def flushed(sender, due, mark, path, again=''):
    tz = zone()
    first = lambda text: next((x for x in (OPENER.sub('', line, count=1).strip() for line in text.splitlines()) if x), '')  # noqa: E731
    lines = [f"{k['id']} {dt.datetime.fromtimestamp(k['at'], tz):%d %b %H:%M} {first(k['text'])[:160]}" for k in due]
    return (f"[from quiet-reports] {len(due)} kept reports of {sender}, sent by the program because no SUMMARY took them in ({mark}).{again} "
            f"First lines only; in full: {path}\n" + '\n'.join(lines))


def report(days, now=None):
    """[{day, sender, kind, passed, refused: {why: n}}] of the messages to an Orchestrator, and one row for unread roles."""
    rows, by, tz, known = agent_door.rows(days, now), {}, zone(), set(agent_door.table()['kinds'])
    if rows is None:
        raise ValueError('unobserved counter source')
    for row in rows:
        if row.get('identity_known') and row.get('recipient') != 'orchestrator':
            continue
        kind = row.get('kind') if row.get('kind') in known else 'unknown'
        sender = row['sender'] if row.get('sender') in agent_door.NAMES else 'unread'
        day = f"{dt.datetime.fromtimestamp(row['at'], tz):%Y-%m-%d}"
        out = by.setdefault((day, sender, kind), dict(day=day, sender=sender, kind=kind, passed=0, refused={}))
        if row.get('verdict') == 'refused':
            why = row.get('why') if row.get('why') in (*WHY, 'kept-left-out') else 'other'
            out['refused'][why] = out['refused'].get(why, 0) + 1
        else:
            out['passed'] += 1
    return [by[key] for key in sorted(by)]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('report').add_argument('--days', type=float, default=1)
    for name in ('kept', 'off', 'on'):
        sub.add_parser(name)
    args = parser.parse_args(argv)
    if args.cmd in ('off', 'on'):
        off_file().parent.mkdir(parents=True, exist_ok=True)
        off_file().touch() if args.cmd == 'off' else off_file().unlink(missing_ok=True)
        print('quiet reports: ' + ('on' if enabled(agent_door.table()) else 'off') + ' on this machine')
        return 0
    if args.cmd == 'kept':
        path = box_path(os.environ.get('HC_TERMINAL_ID', ''))
        print(path.read_text() if path.exists() else 'nothing is kept')
        return 0
    try:
        print('\n'.join(json.dumps(row) for row in report(args.days)))
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        print('quiet-report counts unavailable: ' + type(error).__name__, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
