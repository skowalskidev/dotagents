#!/usr/bin/env python3
"""What an area lead may send to its Orchestrator now, and what waits for the lead's next summary.

WHY (25 Dec 2026): 142 of 165 replies of the Orchestrator in one morning answered its leads, 66 of them "nothing needed".
Three length rules changed nothing, and a count alone changed nothing: nobody wrote the labels it counted.

  refusal()   before the send. The message opens with a label of contracts/agent_roles.json `messages.kinds`, or it stays here:
              its text goes into a private file of its sender, with an id and the time, and the refusal names that file.
              An ANSWER always goes; the log says whether an open question was found.
  settle()    after a proven send. A summary uses up its window and takes in the kept texts whose ids it names.
  remind()    bin/supervisor.py: the lead hears that its window is open.
  flush()     bin/scheduled_tasks.py, every five minutes: what is still kept FLUSH_S into a window goes out as one message per lead.
              Not proven, it stays kept and goes again, TRIES times a window; then, or LATE_S after the text was written, an alert.
  report      counts per day, sender role, kind and refusal, no text.   kept   this sender's waiting texts.
  off, on     the way back on this machine, at once and for running sessions; `off` lets everything kept go at the next look.

The safety net's list to an Orchestrator waits for the same windows, and `off` ends that too (bin/obligations.py quiet_hours).

Only the leads of `messages.quiet_reports.areas` writing to the Orchestrator of their own profile are judged. Programs send
without this check, and so do his own forwarded words. A role, zone or chat that cannot be read lets the message through, and
so does a lead without a proven way out: flush() has not looked here for WATCH_S, or the Orchestrator is on another machine.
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
DAY_S = 86400
TOLD_S = 7 * DAY_S       # a week of summarised texts, for the check whether one came too late
FLUSH_S = 900            # into a window: the lead had its time, now the program sends what is left
LATE_S = 5 * 3600        # one window missed: a kept text this old that was due is an alert
WATCH_S = 900            # three looks of the five-minute watch: without one, nothing is held
TRIES = 3                # sends without a receipt per window; each may have arrived
SEND_S, LOOK_S = 15, 20  # one send may wait for a busy receiver; a look starts no further send after LOOK_S
SHOWN = 300              # characters of each kept text in the program's message
URGENT = ('blocked', 'question', 'risk', 'conflict')
COMPUTED = re.compile(r'\s*(?:\[from [^\]]*\]\s*)?(?:REPORT:\s*)?[$`]')
OPENER = re.compile(r'\s*(?:\[from [^\]]*\]\s*)?(?:REPORT:\s*)?', re.I)
HC = re.compile(r'<hc from="([^"\s]+)[^"]*"[^>]*>(.*?)</hc>', re.S)
TAGGED = re.compile(r'\s*\[from ([^\]\s]+)[^\]]*\](.*)', re.S)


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
    """{sender, profile, kept: [{id, sender, at, to, text}], told: [...], answers, summary, reminded, tried}, changed under a lock,
    readable by its owner only, and replaced whole, so a killed write loses no text."""
    path = box_path(sender)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(os.open(path.with_suffix('.lock'), os.O_RDWR | os.O_CREAT, 0o600), 'r+', encoding='utf-8') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        data = {'sender': sender, 'profile': '', 'kept': [], 'told': [], 'answers': [], 'summary': 0, 'reminded': 0, 'tried': {}, **data}
        yield data
        atomic_file.write_text(path, json.dumps(data, indent=1, ensure_ascii=False), mode=0o600, encoding='utf-8')


def body(text, rules):
    """The words without sender tag, label and spacing: the same news under a label is the same news."""
    text = OPENER.sub('', str(text), count=1)
    labels = '|'.join(re.escape(v) for kind, data in rules['kinds'].items() for v in [*data['labels'], kind])
    return ' '.join(re.sub(r'(?i)^(?:(?:' + labels + r')\b[\s:|,.*_]*)+', '', agent_door.DECORATION.sub('', text), count=1).split())


def open_question(transcript, top, answers, since):
    """The Orchestrator wrote to this chat more often since `since` than this lead has answered. None when the chat cannot be read."""
    import ask_binding
    read, came = False, 0
    for at, raw in ask_binding._entries(ask_binding.transcript_for(transcript)):
        read = True
        if at > since:
            came += sum(_id(who) == _id(top) for who, _ in HC.findall(raw) or [m.groups() for m in [TAGGED.match(raw)] if m])
    return came > len(answers) if read else None


def urgent_names(rules):
    return '|'.join(re.escape(v) for kind in URGENT for v in rules['kinds'][kind]['labels'])


def meant(text, rules):
    """The words without a label that says there is nothing: "BLOCKED: none", "RISK: 0", "No RISK: all good". More words after it
    ("BLOCKED: none of the servers answers", "BLOCKED: no, the key is missing") may be news, so that label counts."""
    label = r'(?:' + urgent_names(rules) + r')\b[*_]*[ \t]*:'
    return re.sub(r'(?im)\bno[ \t]+[*_]*' + label + r'|\b' + label + r'[*_ \t]*(?:none|nothing|no|0)\b[*_]*'
                  r'(?=[ \t]*(?:$|[.,!]+[ \t]*(?:$|[*_]*(?:no[ \t]+)?' + label + r')|[;|()]|[-\u2013\u2014][ \t]))(?![^\n]*\bbut\b)[.,;!]*', '', str(text))


def urgent(text, rules):
    """A label that cannot wait stands anywhere in the text, outside quotes and code."""
    names = urgent_names(rules)
    plain = re.sub(r'(?ms)^\s*(```|~~~).*?^\s*\1', '', text)
    return bool(re.search(r"(?m)^(?!\s*>).*?(?<![\w`\"'])(?:" + names + r')\b[*_]*\s*:', plain))


def judge(text, at, state, rules, tz, computed=False):
    """'' when the message goes now, else why not."""
    words = meant(text, rules)
    opening, kind = agent_door.message_kind(words, rules, opening=True), agent_door.message_kind(words, rules)
    if urgent(words, rules):
        return ''
    if opening == 'unknown':
        return 'computed' if computed and COMPUTED.match(text) else 'no-label'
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
    'closed': 'a SUMMARY goes only in its window.',
    'used': 'your SUMMARY of this window is out.',
    'kept-left-out': 'a SUMMARY names the id of each kept text.',
}
NOTES = ('unasked', 'no-watch', 'other-machine')
NOT_KEPT = ('Your text is NOT kept: the shell still has to compute a part of it, or a step before the send may still change the file, so its words '
            'cannot be read before the send. Write them to a file in a command of its own, then send "$(cat <file>)" in the next one.')


def log(**row):
    """One text-free row of the shared log, where bin/outcome_verification.py finds its signals."""
    import orchestrator_log
    orchestrator_log._append([dict(row, at=time.time())], orchestrator_log.log_path())


def explain(why, state, path, at, rules, tz, computed=False):
    if why == 'kept-left-out':
        lines = [f"{k['id']} {' '.join(k['text'].split())[:160]}" for k in state['kept']]
        return (f"{REFUSED}{len(lines)} kept texts wait for this SUMMARY. Take each in, or leave it out on purpose, and write this line in it: "
                f"`kept: {', '.join(k['id'] for k in state['kept'])}`. In full: {path}\n" + '\n'.join(lines)
                + (f'\n{NOT_KEPT}' if computed else ''))
    if why == 'computed':
        return f'{REFUSED}{WHY[why]} {NOT_KEPT}'
    labels = ', '.join('/'.join(data['labels']) for kind, data in rules['kinds'].items() if not data.get('routine') and kind != 'summary')
    when = f", {said(windows(at, rules, tz)[1])}" if tz else ''
    return (f"{REFUSED}{WHY[why]} Open with one of {labels}. READY is a result it must act on now: merge, put to Simon, or release something "
            "or someone that waits. ANSWER carries the fact, verdict or choice it asked for, or a question back; a \"seen\", \"started\" or "
            "\"still running\" waits. A step you need from it is BLOCKED; a correction of something it or Simon acts on, or a warning inside a "
            f"good result, is RISK. A mixed text takes its most urgent label. Everything else, DONE included, belongs in your next SUMMARY{when}. "
            + (NOT_KEPT if computed else f"Your text is kept in {path} and goes out by itself if no SUMMARY takes it in."))


def labels(terminal):
    return terminal.get('labels') or {}


def lead(sender, rules, get):
    """The labels of a lead of the named areas, else {}: the first question about any message, one read for everybody else."""
    me = labels(get(sender)) if sender else {}
    return me if me.get('role') == 'sub-orchestrator' and me.get('area') in rules['quiet_reports']['areas'] else {}


def upward(to, sender, rules, get):
    """'sub-orchestrator' or its config form when a lead of the named areas writes to the Orchestrator of its own profile, else ''."""
    me = lead(sender, rules, get)
    top = labels(get(to)) if me and _id(to) != _id(sender) else {}
    if top.get('role') != 'orchestrator' or me.get('profile') != top.get('profile'):
        return ''
    return ('config ' if me.get('scope') == 'config' else '') + me['role']


def looked_file():
    return agent_door.state_dir() / 'kept' / 'looked'


def no_way_out(to, get, at):
    """Why a held text might never leave, or '': flush() must have looked on this machine within WATCH_S, and reach the Orchestrator here."""
    if '/' in str(get(to).get('address') or to):
        return 'other-machine'
    return 'no-watch' if watch_stands(at) else ''


def watch_stands(at):
    try:
        return abs(at - looked_file().stat().st_mtime) >= WATCH_S
    except OSError:
        return True


def once(get):
    """One read per terminal and message."""
    import functools
    return functools.lru_cache(None)(get)


def refusal(to, text, sender=None, get=agent_door._get, now=None, computed=False):
    """Why this send waits, or ''. A fault in here lets it through: a lost warning costs more than a wrong one.
    `computed`: the shell still has to work out a part of `text`, so the words are refused and never kept."""
    try:
        rules, get = agent_door.table(), once(get)
        sender = os.environ.get('HC_TERMINAL_ID', '') if sender is None else sender
        role = upward(to, sender, rules, get) if enabled(rules) else ''
        if not role:
            return ''
        at, tz = time.time() if now is None else now, zone()
        row = dict(at=at, sender=role, recipient='orchestrator', kind=agent_door.message_kind(meant(text, rules), rules), identity_known=True)
        with box(sender) as state:
            why = judge(text, at, state, rules, tz, computed)
            if not why:
                return ''
            unheld = no_way_out(to, get, at)
            if not unheld and not computed and why not in ('computed', 'kept-left-out') and body(text, rules) not in [body(k['text'], rules) for k in state['kept']]:
                state['profile'] = labels(get(sender)).get('profile', '')
                state['kept'].append({'id': short(sender, at, text), 'sender': sender, 'at': at, 'to': to, 'text': text})
            answer = '' if unheld else explain(why, state, box_path(sender), at, rules, tz, computed)
        agent_door.append(dict(row, verdict='note' if unheld else 'refused', why=unheld or why))
        with contextlib.suppress(Exception):
            log(t='quiet-unheld' if unheld else 'quiet-refusal', why=unheld or why)
        return answer
    except Exception:  # noqa: BLE001
        return ''


def settle(to, text, sender=None, get=agent_door._get, now=None, proved=True, transcript=''):
    """What a message uses up once it is out. Never raises. Not `proved`: the send may still fail, so every kept text stays.
    Returns what its sender must hear, or '': the watch stands still, so messages pass, and nothing sends the texts kept before."""
    try:
        sender = os.environ.get('HC_TERMINAL_ID', '') if sender is None else sender
        rules, at, get = agent_door.table(), time.time() if now is None else now, once(get)
        words = meant(text, rules)
        opening, kind = agent_door.message_kind(words, rules, opening=True), agent_door.message_kind(words, rules)
        summary, answer = 'summary' in (opening, kind), 'answer' in (opening, kind)
        if not box_path(sender).exists() and not summary and not answer:
            return ''
        role = upward(to, sender, rules, get)
        if not role:
            return ''
        with box(sender) as state:
            words = body(text, rules)
            out = [k for k in state['kept'] if proved and (k['id'] in text if summary else body(k['text'], rules) == words)]
            told(state, out, at, 'summary' if summary else kind, message=short(text))
            if summary:
                state['summary'] = at
            if answer:
                before = [t for t in state['answers'] if at - t < DAY_S]
                state['answers'] = [*before, at]
            waiting = [k['id'] for k in state['kept']] if watch_stands(at) else []
        if summary:
            log(t='quiet-summary', kept=len(out))
        if answer:  # after the box is free: this reads the chat
            asked = open_question(transcript, to, before, at - DAY_S)
            log(t='quiet-answer', asked=asked)
            if asked is False:
                agent_door.append(dict(at=at, sender=role, recipient='orchestrator', kind='answer', identity_known=True, verdict='note', why='unasked'))
        return (f"[from quiet-reports] The five-minute watch stands still on this machine, so messages pass, but nothing sends what was kept before. "
                f"Still waiting: {', '.join(waiting)}. In full: {box_path(sender)} . Take them into a SUMMARY now; it passes at any hour.") if waiting else ''
    except Exception:  # noqa: BLE001
        return ''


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


def chat_of(address):
    """The chat file of the Claude session in this terminal, or None."""
    import session_rotate
    import subprocess
    import worker_liveness
    pid = (worker_liveness.hc_json(['get', address], timeout=3).get('foreground') or {}).get('pid')
    if not pid:
        return None
    children = subprocess.run(['pgrep', '-P', str(int(pid))], capture_output=True, text=True, timeout=3).stdout.split()
    for one in [pid, *children]:
        for home in ['~/.claude', *session_rotate.login_homes()]:
            with contextlib.suppress(OSError, ValueError, KeyError):
                path = session_rotate.transcript(json.loads((Path(home).expanduser() / 'sessions' / f'{one}.json').read_text())['sessionId'])
                if path:
                    return path
    return None


def arrived(address, mark):
    """The receiver's chat holds the mark of a message. Its screen is asked only when no chat file is found: a screen forgets, and
    shows words that were never submitted."""
    import ask_binding
    import worker_liveness
    path = chat_of(address)
    if not path:
        return mark in str(worker_liveness.hc_json(['read', address], timeout=3).get('text') or '')
    with open(path, 'rb') as chat:
        chat.seek(max(0, os.fstat(chat.fileno()).st_size - ask_binding.TAIL_BYTES))
        return mark.encode() in chat.read()


def came(seen, address, mark):
    """`seen`, where a look that fails or runs out of time saw nothing: the text goes once more, and that is no fault of its file."""
    try:
        return bool(seen(address, mark))
    except Exception:  # noqa: BLE001
        return False


def flush(send=native_send, get=agent_door._get, seen=arrived, now=None):
    """One message per lead with every kept text that is due. Returns the alerts that hold now, each in the same words at every look:
    who hands them out (bin/scheduled_tasks.py) remembers which one was given. A text leaves the file only on a receipt or when the
    receiver's chat shows it, so it may come twice, never not at all."""
    rules, at, alerts, began = agent_door.table(), time.time() if now is None else now, [], time.monotonic()
    folder = looked_file().parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path in boxes():
        try:
            alerts.append(hand_over(path, at, rules, send, get, seen, lambda: time.monotonic() - began < LOOK_S))
        except Exception as error:  # noqa: BLE001  one lead's file never costs another lead its turn
            alerts.append(f'the kept reports in {path} cannot be handled ({type(error).__name__}); none of them goes out until that is repaired')
    alerts += [f'kept reports could not be read; they were set aside in {p}' for p in sorted(folder.glob('*.unreadable-*')) if at - p.stat().st_mtime < TOLD_S]
    looked_file().touch(mode=0o600)
    os.utime(looked_file(), (at, at))
    return [a for a in alerts if a]


def hand_over(path, at, rules, send, get, seen, time_left):
    """Send one lead's due texts; the alert that holds now, or ''."""
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
        window = due_before(at, rules)
        due, tried, sender, profile = [k for k in state['kept'] if k['at'] <= window], state['tried'], state['sender'], state['profile']
    except (ValueError, KeyError, TypeError):
        path.rename(path.with_suffix(f'.unreadable-{int(at)}'))
        return ''
    window = window if enabled(rules) else 0
    if not due or not time_left():
        return ''
    top, done = orchestrator(due[-1]['to'], profile, get), []
    if top and tried and came(seen, top, tried['mark']):  # it came without a receipt
        done = [k for k in due if k['id'] in tried['ids']]
        with box(sender) as state:
            program_told(state, done, at, tried['mark'])
        due = [k for k in due if k not in done]
    mark = f"quiet {short(*(k['id'] for k in due))}"
    count = tried['count'] if tried and (tried['mark'], tried['window']) == (mark, window) else 0
    given_up = count >= TRIES
    if due and top and not given_up:
        with box(sender) as state:  # first: a try that cannot be written down is not made
            state['tried'] = dict(mark=mark, ids=[k['id'] for k in due], window=window, count=count + 1)
        with contextlib.suppress(Exception):
            if send(top, flushed(sender, due, mark, path, bool(tried))):
                with box(sender) as state:
                    program_told(state, due, at, mark)
                done, due = done + due, []
    waits = [k for k in due if given_up or at - k['at'] > LATE_S]
    with contextlib.suppress(Exception):
        log(t='quiet-flush', kept=len(done) + len(due), delivered=not due, late=len(waits))
    # No count in it: the alert is handed out once per wording, and a text that joins the waiting ones is no second alert.
    return (f"kept reports of {sender}, the first of {dt.datetime.fromtimestamp(waits[0]['at'], zone()):%d %b %H:%M}, have not provably "
            f"reached the Orchestrator; they stay in {path}") if waits else ''


def program_told(state, out, at, mark):
    ids = {k['id'] for k in out}
    told(state, [k for k in state['kept'] if k['id'] in ids], at, 'program', mark)
    state['tried'] = {}


def flushed(sender, due, mark, path, again):
    def shown(text):
        words = ' '.join(OPENER.sub('', text, count=1).split())
        return words[:SHOWN] + ('…' if len(words) > SHOWN else '')
    lines = [f"{k['id']} {dt.datetime.fromtimestamp(k['at'], zone()):%d %b %H:%M} {shown(k['text'])}" for k in due]
    return (f"[from quiet-reports] {len(due)} kept reports of {sender}, sent by the program because no SUMMARY took them in ({mark})."
            + (' It may be here already: an earlier send got no receipt.' if again else '')
            + f" Up to {SHOWN} characters of each; in full: {path}\n" + '\n'.join(lines))


def report(days, now=None):
    """[{day, sender, kind, passed, refused: {why: n}, noted: {why: n}}] of the messages to an Orchestrator, and one row for unread
    roles. Noted: an ANSWER with no open question, and what passed because nothing could be held."""
    rows, by, tz, known = agent_door.rows(days, now), {}, zone(), set(agent_door.table()['kinds'])
    if rows is None:
        raise ValueError('unobserved counter source')
    for row in rows:
        if row.get('identity_known') and row.get('recipient') != 'orchestrator':
            continue
        kind = row.get('kind') if row.get('kind') in known else 'unknown'
        sender = row['sender'] if row.get('sender') in agent_door.NAMES else 'unread'
        day = f"{dt.datetime.fromtimestamp(row['at'], tz):%Y-%m-%d}"
        out = by.setdefault((day, sender, kind), dict(day=day, sender=sender, kind=kind, passed=0, refused={}, noted={}))
        if row.get('verdict') in ('refused', 'note'):
            why = row.get('why') if row.get('why') in (*WHY, *NOTES) else 'other'
            counts = out['refused' if row['verdict'] == 'refused' else 'noted']
            counts[why] = counts.get(why, 0) + 1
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
