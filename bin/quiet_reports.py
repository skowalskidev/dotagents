#!/usr/bin/env python3
"""What an area lead or a worker may send to the Orchestrator now, and what waits for its next summary.

WHY (25 Dec 2026): 142 of 165 replies of the Orchestrator in one morning answered its leads, 66 of them "nothing needed".
Three length rules changed nothing, and a count alone changed nothing: nobody wrote the labels it counted.

  refusal()   before the send. The message opens with a label of contracts/agent_roles.json `messages.kinds`, or it stays here:
              its text goes into a private file of its sender and the refusal names that file.
  settle()    after the send. An answer uses up the question, a summary its window and the kept texts it covers.
  remind()    bin/supervisor.py: the sender hears that its window is open, and the Orchestrator hears of a sender that ended.
  report      counts per day, sender role, kind and refusal, no text.   kept   this sender's waiting texts.
  off, on     the way back on this machine, at once and for running sessions.

Only a lead or worker writing to a terminal labelled Orchestrator is judged. Programs send without this check, and so do
his own forwarded words. A role, zone or chat that cannot be read lets the message through.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_door  # noqa: E402
from agent_sends import _id  # noqa: E402

REFUSED = 'NOT SENT: '   # bin/worker_liveness.py turns this opening into a denied call
TOLD_S = 7 * 86400       # a week of summarised texts, for the check whether one came too late
ORPHAN_S = 86400         # a sender nobody can find for a day has ended
LAG_S = 1
KEPT = re.compile(r'\bkept:?\s*(\d+)', re.I)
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


@contextlib.contextmanager
def box(sender):
    """{sender, kept: [{at, to, text}], told: [...], answered, summary, reminded}, changed under a lock, readable by its owner only."""
    path = box_path(sender)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), 'r+', encoding='utf-8') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        raw = stream.read()
        data = json.loads(raw) if raw.strip() else {}
        data = {'sender': sender, 'kept': [], 'told': [], 'answered': 0, 'summary': 0, 'reminded': 0, **data}
        yield data
        stream.seek(0)
        stream.truncate()
        stream.write(json.dumps(data, indent=1, ensure_ascii=False))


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
        count = KEPT.search(text)
        return 'kept-left-out' if state['kept'] and (not count or int(count[1]) != len(state['kept'])) else ''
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
        lines = [f"{n}. {' '.join(k['text'].split())[:160]}" for n, k in enumerate(state['kept'], 1)]
        return (f"{REFUSED}{len(lines)} kept texts wait for this SUMMARY. Take each in, or leave it out on purpose, and write "
                f"`kept: {len(lines)}` in it. In full: {path}\n" + '\n'.join(lines))
    if why == 'computed':
        return REFUSED + WHY[why]
    labels = ', '.join('/'.join(data['labels']) for kind, data in rules['kinds'].items() if not data.get('routine') and kind != 'summary')
    when = f", {said(windows(at, rules, tz)[1])}" if tz else ''
    return (f"{REFUSED}{WHY[why]} Open with one of {labels}. READY is a result it must act on now: merge, put to Simon, or release something "
            "or someone that waits. ANSWER carries the fact, verdict or choice it asked for, or a question back; a \"seen\", \"started\" or "
            "\"still running\" waits. A step you need from it is BLOCKED; a correction of something it or Simon acts on, or a warning inside a "
            f"good result, is RISK. A mixed text takes its most urgent label. Everything else, DONE included, belongs in your next SUMMARY{when}. "
            f"Your text is kept in {path} .")


def upward(to, sender, get):
    """'sub-orchestrator', 'worker' or their config form when such a sender writes to an Orchestrator, else ''."""
    labels = lambda t: t.get('labels') or {}  # noqa: E731
    if not sender or labels(get(to)).get('role') != 'orchestrator':
        return ''
    me = get(sender)
    role = labels(me).get('role') or ('worker' if me.get('parent') else '')
    if role not in ('worker', 'sub-orchestrator') or _id(to) == _id(sender):
        return ''
    return ('config ' if labels(me).get('scope') == 'config' else '') + role


def refusal(to, text, transcript='', sender=None, get=agent_door._get, now=None):
    """Why this send waits, or ''. A fault in here lets it through: a lost warning costs more than a wrong one."""
    try:
        rules = agent_door.table()
        sender = os.environ.get('HC_TERMINAL_ID', '') if sender is None else sender
        role = upward(to, sender, get) if enabled(rules) else ''
        if not role:
            return ''
        at, tz = time.time() if now is None else now, zone()
        with box(sender) as state:
            why = judge(text, at, state, rules, tz, lambda: asked_now(transcript, to, state['answered']))
            if not why:
                return ''
            if why not in ('computed', 'kept-left-out') and body(text, rules) not in [body(k['text'], rules) for k in state['kept']]:
                state['kept'].append({'at': at, 'to': to, 'text': text})
            answer = explain(why, state, box_path(sender), at, rules, tz)
        agent_door.append(dict(at=at, sender=role, recipient='orchestrator', kind=agent_door.message_kind(text, rules),
                               verdict='refused', why=why, identity_known=True))
        with contextlib.suppress(Exception):
            log(t='quiet-refusal', why=why)
        return answer
    except Exception:  # noqa: BLE001
        return ''


def settle(to, text, sender=None, get=agent_door._get, now=None):
    """What a delivered message uses up. Never raises: the message is out."""
    try:
        sender = os.environ.get('HC_TERMINAL_ID', '') if sender is None else sender
        rules, at = agent_door.table(), time.time() if now is None else now
        kind = agent_door.message_kind(text, rules)
        if not box_path(sender).exists() and kind not in ('answer', 'summary') or not upward(to, sender, get):
            return
        with box(sender) as state:
            words = body(text, rules)
            out = state['kept'] if kind == 'summary' else [k for k in state['kept'] if body(k['text'], rules) == words]
            state['told'] = [k for k in state['told'] if at - k['told'] < TOLD_S] + [dict(k, told=at, by=kind) for k in out]
            state['kept'] = [k for k in state['kept'] if k not in out]
            if kind in ('answer', 'summary'):
                state['answered' if kind == 'answer' else 'summary'] = at
        if kind == 'summary':
            log(t='quiet-summary', kept=len(out))
    except Exception:  # noqa: BLE001
        pass


def remind(send, get=agent_door._get, now=None):
    """Once per window: a sender with kept texts hears that the window is open; the Orchestrator hears where the texts of an
    ended sender are. `send(address, text)` is true on delivery. Returns how many were told."""
    rules, tz, at, told = agent_door.table(), zone(), time.time() if now is None else now, 0
    span = windows(at, rules, tz)[0] if tz and enabled(rules) else None
    for path in sorted((agent_door.state_dir() / 'kept').glob('*.json')) if span else []:
        try:
            state = json.loads(path.read_text())
            if not state['kept'] or max(state['summary'], state['reminded']) >= span[0].timestamp():
                continue
            who, count = state['sender'], len(state['kept'])
            native = get(who)
            ended = bool(native.get('finished_ms')) or not native and at - state['kept'][-1]['at'] > ORPHAN_S
            if not native and not ended:
                continue
            if ended:
                done = send(state['kept'][-1]['to'], f"[from quiet-reports] {who} ended with {count} kept texts it never summarised. Read them: {path}")
            else:
                done = send(who, f"[from quiet-reports] Your SUMMARY window is open until {span[1]:%H:%M (%Z)}. {count} kept texts wait in "
                                 f"{path} . Send the Orchestrator one SUMMARY that says `kept: {count}`.")
            if done:
                told += 1
                with box(who) as state:
                    state['reminded'] = at
                    if ended:
                        state['told'], state['kept'] = state['told'] + [dict(k, told=at, by='ended') for k in state['kept']], []
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return told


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
