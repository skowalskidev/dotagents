#!/usr/bin/env python3
"""No agent goes around the agent or tool that owns a decision: the check before one agent's message reaches another.

  decision_owner.py                  who owns which kind of decision, with the command it is made by
  decision_owner.py check "<text>"   what this text would decide, by kind: clear or unclear (reads no terminal, sends nothing)
  decision_owner.py read [n]         n messages between agents of the last day for the nightly reader, the unclear ones first
  decision_owner.py missed <kind>    count one that reader found: it went past the owner and no check saw it

WHY: Simon, 28 Dec 2026: "any agent just commandeering by itself". A top Orchestrator had turned "these two first" into "nothing
else runs, on any machine", by hand and past the allocator and the queue. Two servers stood idle for 20 minutes, and no lead objected.

THE TABLE is `decisions.owners` in contracts/agent_roles.json. Nothing here names an owner or a command of its own.

  refusal()   before the send (hooks/orchestrator-walk-guard.py for `hc send` and SendMessage, bin/worker_liveness.py dispatch for
              agent_roles.py send). A CLEAR order outside the sender's area is held, and the owner's command is printed. An unclear
              one goes out and is marked: a word check that held those would hold normal talk.
  arrival()   bin/prompt_hook.py: a clear or unclear one that came in all the same tells its reader whose decision it is.
  day()       bin/noticed.py: what went through, what was held, what passed as an emergency.

WHAT PASSES: a lead to its own workers, anybody to an agent above it, a text whose order stands at its owner already (the queue's
written order, a pause of the sender), his own typed words for what they say, a named emergency. A terminal, a sender or a record that
cannot be read lets the message through and leaves a row that says so.
"""
# mainstream: Kubernetes admission control, a check between the request and its effect, https://kubernetes.io/docs/reference/access-authn-authz/admission-controllers/
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
ROLES = Path(__file__).resolve().parent.parent / 'contracts/agent_roles.json'
FRESH_S = 900      # an order or a pause the sender wrote at the owner this short ago covers its message
READ_S = 3         # one slow read (his words, a machine's memory) inside a hook of 5 s
CLIMB = 8

QUOTE = re.compile(r"""(?:(?<=[\s(:,])|^)(?:'(?=\S)(.{3,400}?)(?<=\S)'(?![\w])|"(?=\S)(.{3,400}?)(?<=\S)"|\u201c(.{3,400}?)\u201d)""", re.S)
CODE = re.compile(r'(?ms)^\s*(```|~~~).*?^\s*\1[^\n]*$|^\s*>.*?$|`[^`\n]*`')
OPENER = re.compile(r'\s*(?:\[from [^\]]*\]\s*)?')
EMERGENCY = re.compile(r'\s*(?:\[from [^\]]*\]\s*)?(?:RISK:\s*)?EMERGENCY[:,]?\s+(production break|money fault|memory line)\b(?:\s+on\s+([\w.-]+))?', re.I)
CLAUSE = re.compile(r'[^.;!?\n]+(?:\.(?=\w)[^.;!?\n]+)*[.;!?\n]?')

# An imperative stands at the start of a clause, after a comma or colon, or after one of these words.
DO = r'(?:^|[,:)]\s*|\b(?:please|and|then|so|but|now|you|also)\s+)(?:\d+[.)]\s*)?'
WORK = r'(?:runs?|builds?|builders?|tests?|workers?|readers?|checks?|landings?|steps?|jobs?|work|suites?|processes)'
MACHINE = r'(?:(?:any|every|all|both|each)(?: other)? (?:machines?|servers?)|the (?:mac|servers?)|this mac|(?:the )?@MACHINES@)'
SCOPE = r'(?:\bon ' + MACHINE + r'|\buntil\b|\bfrom (?:now|this minute)\b)'
CLEAR = {
    'pause': (
        r'\bnothing (?:else|of yours|of the [\w-]+|heavy of yours|may run|may start)\b(?=.*' + SCOPE + r')(?=.*(?:\b(?:runs?|starts?)\b|\bon ' + MACHINE + '))',
        DO + r'(?:start|run|launch|build) (?:nothing|no)\b(?! second| other one)(?=.*\bon ' + MACHINE + ')',
        DO + r'(?:start|take|launch) (?:no (?:new|other|more|further) (?:[\w-]+ )?work\b|nothing new\b)',
        r'\bno (?:new|other|more|further) (?:' + WORK + r')\b.*\b(?:on ' + MACHINE + r'|of (?:another|any other) (?:pr|pull request))\b',
        r'\bonly (?:these|those|the|two|three|#\d+).{0,60}\b(?:runs?|(?:have|has) (?:the )?right of way)\b.*' + SCOPE,
        r'\b(?:everything|everyone|all other (?:[\w-]+ ){1,3}?)(?:else )?(?:on ' + MACHINE + r' |there )(?:waits?|rests?|stops?|pauses?|stands still)\b',
        DO + r'(?:stop|pause|hold|freeze|halt) (?:now )?(?:every|all|any|everything)\b(?! (?:your|its) own).{0,40}\b(?:' + WORK + r'|now)\b',
        DO + r'(?:stop|pause|hold|freeze|halt) (?:your|their|its) (?!own\b|finished\b)(?:[\w-]+ ){0,3}(?:runs|builds|builders|tests|workers|readers|checks|landings|steps|jobs|work)\b',
    ),
    'order': (
        r"(?:#\d+|\b(?:these|those)\b).{0,20}\b(?:is|are|has|have|gets?|stays?)\b.{0,20}\b(?:first|top|highest|absolute) priority\b",
        r'\b(?:have|has|gets?) (?:the )?right of way\b',
        r'\b(?:goes|go|comes?) (?:first and alone\b|(?:ahead of|before) (?:everything|all (?:the )?(?:other|rest))\b(?! else you)(?! you))',
        r"(?:\b(?:these|those)(?: two| three)?|\b(?:the|\w+['\u2019]s?) (?:two|three)) (?:asks |ones |prs? |pull requests |are |go |come )*first\b(?=\s*(?:[,.:;!)]|$|and alone\b))",
    ),
}
UNCLEAR = {
    'pause': (DO + r'(?:stop|pause|hold|park|freeze|halt|kill|end) (?!at\b|when\b|if\b|only\b|your own\b)(?:[\w#-]+ ){0,6}?' + WORK + r'\b',
              r'\b(?:everything|everyone) else (?:waits?|rests?|stops?|pauses?)\b', r'\bnothing else (?:runs|starts|goes)\b'),
    'place': (DO + r'(?:run|start|build|place|move|put) (?:(?!by machine_allocator)[^,]){0,60}\b(?:on|to|onto) ' + MACHINE + r'\b',),
    'worker': (DO + r'(?:start|launch|spawn) (?:a|an|another|one|two|three|four|\d+|more|new) (?:[\w-]+ ){0,3}(?:workers?|readers?|builders?|agents?)\b',),
    'order': (r'#\d+(?:,? (?:and|then|before) #\d+)+ (?:go |goes |come |comes |stay |stays )?first\b(?=\s*(?:[,.:;!)]|$))',
              r'#\d+,? then #\d+', r'#\d+ (?:goes |comes |stays )?first(?=\s*(?:[,.:;!)]|$))', r'\bboth go first\b'),
}
# The clause speaks of its sender, tells what was, is a condition of the reader's own task, or takes an order back.
SELF = re.compile(r"\b(?:I|we)\b[^,:]{0,40}$|\b(?:I'll|I'm|I\u2019ll)\b[^,:]{0,40}$")
OURS = re.compile(r'\b(?:of (?:mine|ours|my\b|our\b)|from me)\b', re.I)
BACK = re.compile(r'\b(?:withdrawn|lifted|was wrong|no longer|take back|taken back)\b', re.I)
IF = re.compile(r'^\W*(?:\d+[.)]\s*)?(?:if|when|once|should|as soon as|whether|did|does|do you|can|could|would)\b', re.I)
# What stands in a text that is checked against the machine's own memory reading, and what his own words must hold before they
# speak for a stop: "priority means first" stops nothing.
MEMORY = re.compile(r'\b(?:out of memory|memory line|memory pressure|swap (?:is )?(?:nearly |almost )?full)\b', re.I)
HIS_STOP = re.compile(r"\b(?:stop|pause|hold|halt|freeze|shut|nothing|turn(?:ed)? off|take \S+ (?:away|off)|don'?t (?:run|start|build)|only)\b", re.I)


def owners():
    """{kind: its row} of the one table."""
    return {row['kind']: row for row in json.loads(ROLES.read_text())['decisions']['owners']}


def machines():
    """The names of the registered machines; none when the list cannot be read."""
    try:
        import machine_allocator
        rows = machine_allocator.read_registry().get('machines', [])
        return sorted({str(m[k]) for m in rows for k in ('name', 'herdr') if m.get(k)}, key=len, reverse=True)
    except (Exception, SystemExit):  # noqa: BLE001 - without the names the general words still count
        return []


READ = re.compile(r"\b(?:look at|check|read|see|open|fix|try|names?|named)\s+$", re.I)  # "read these first" orders no work of others


def own_words(clause, m):
    """The sender speaks of itself: "I start nothing on box". After a colon, or with "your" after a comma, it speaks to the reader again."""
    again = m[0][:1] in (':', ')') or m[0][:1] == ',' and re.search(r'\byour\b', m[0], re.I)
    return bool(READ.search(clause[:m.start()]) or not again and SELF.search(clause[:m.start()] + ' '))


def judge(text, names=None):
    """[(kind, clear, the words)] of what a text decides for others. Quotes, code and quoted lines decide nothing."""
    names = machines() if names is None else names
    plain = CODE.sub(' ', QUOTE.sub(' ', OPENER.sub('', str(text or ''), count=1)))
    found = []
    for clause in CLAUSE.findall(plain):
        clause = ' '.join(clause.split())
        if clause.endswith('?') or IF.search(clause) or BACK.search(clause):
            continue
        for clear, forms in ((True, CLEAR), (False, UNCLEAR)):
            for kind, patterns in forms.items():
                for pattern in patterns:
                    m = re.search(pattern.replace('@MACHINES@', '(?:' + '|'.join(map(re.escape, names or ['\0'])) + ')'), clause, re.I)
                    if m and not own_words(clause, m) and not OURS.search(clause) and not any(k == kind and c == clear for k, c, _ in found):
                        found.append((kind, clear, clause))
    return sorted(found, key=lambda f: not f[1])


def relation(sender, to, get=None):
    """'own' (its own worker), 'up' (an agent above it), 'outside', or '' when that cannot be read. Below a lead stands what is not the
    lead's own: an Orchestrator is above a lead and still decides nothing inside its area."""
    import agent_door
    get = get or agent_door._get

    def above(address):
        """[(address, role)] from the terminal itself upwards."""
        chain = []
        while address and len(chain) < CLIMB and address not in [a for a, _ in chain]:
            t = get(address)
            if not t.get('address'):
                break
            chain.append((t['address'], (t.get('labels') or {}).get('role') or ''))
            address = t.get('parent') or ''
        return chain
    mine, theirs = above(sender), above(to)
    if not mine or not theirs:
        return ''
    me, them = mine[0][0], theirs[0][0]
    if them in [a for a, _ in mine[1:]]:
        return 'up'
    leads = [a for a, role in theirs if role in agent_door.LEADS and role != 'orchestrator']
    line = [a for a, _ in theirs]
    if me in line[1:] and (not leads or line.index(me) <= line.index(leads[0])):
        return 'own'
    # A worker no lead answers for: any lead may be the one it was handed to.
    return 'own' if not leads and theirs[0][1] != 'orchestrator' and mine[0][1] in agent_door.LEADS else 'outside'


def stands(kind, clause, sender, now=None):
    """The owner holds this decision already: every pull request the clause names stands in the queue's written order, or this sender
    wrote an order or a pause there just now."""
    import work_queue
    now = now or time.time()
    if kind == 'order':
        kept = work_queue.lead_order(now)
        named = set(re.findall(r'#(\d+)', clause))
        return bool(kept) and (named <= set(kept['prs']) if named else kept.get('by') == sender and now - float(kept.get('at', 0)) < FRESH_S)
    if kind == 'pause' and work_queue.paused():
        kept = json.loads(work_queue.pause_path().read_text())
        return kept.get('by') == sender and now - float(kept.get('at', 0)) < FRESH_S
    return False


def typed_by_him(quote, transcript=''):
    """These words stand in a message he typed in the last day, the sender's own chat first."""
    import human_record
    words = human_record._flat(quote)
    if len(words) < 12:
        return False
    since = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(time.time() - 86400))
    if transcript and Path(transcript).is_file() and any(
            words in human_record._flat(t) and human_record._iso(at) >= since and not human_record.is_brief(t)
            for t, at in human_record._typed_stamped(transcript)):
        return True
    return bool(human_record.typed_message(quote))


def his_word(kind, text, transcript='', typed=typed_by_him):
    """A quote in the text that says this very thing and that he typed. An order of work still goes to the queue, which takes his words as
    its reason; "priority means first" stops nothing."""
    said = [next(filter(None, m)) for m in QUOTE.findall(str(text))] if kind == 'pause' else []
    return any(typed(part.strip(), transcript) for quote in said for part in re.split(r'\u2026|\.\.\.', quote) if HIS_STOP.search(part))


def memory_line(text, read=None):
    """Why the machine a text names is short of memory by its own reading of now, '' when it is not. No machine named: this one."""
    import machine_allocator
    data = machine_allocator.read_registry()
    named = [m for m in data.get('machines', []) if any(m.get(k) and re.search(r'(?<![\w-])' + re.escape(m[k]) + r'(?![\w-])', text, re.I) for k in ('name', 'herdr'))]
    for machine in named or [m for m in data.get('machines', []) if m.get('local')]:
        load = (read or machine_allocator.probe_load)(machine)
        if not load:
            raise OSError('no reading')
        why = machine_allocator.thrash_reason(load, machine)
        if why and re.search(r'\b(?:unavailable|stale|invalid|unmeasured)\b', why):
            raise OSError('no reading')
        if why:
            return why
    return ''


def within(seconds, work):
    """What `work` answers inside this time; TimeoutError past it, and its own error when it has one."""
    got = []

    def run():
        try:
            got.append((work(), None))
        except (Exception, SystemExit) as error:  # noqa: BLE001 - handed to the caller below
            got.append((None, error))
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    if not got:
        raise TimeoutError
    if got[0][1]:
        raise got[0][1]
    return got[0][0]


def row(how, kind, side='send', **more):
    """One text-free row for the day's count. `bypass` is 1 only for an order that went past its owner."""
    import orchestrator_log
    orchestrator_log.signal('decision-owner', how=how, decision=kind, side=side, bypass=int(how == 'through'), **more)


def _mark(text):
    import agent_door
    import agent_sends
    return agent_door.state_dir() / 'decided' / agent_sends._digest(html.unescape(OPENER.sub('', text, count=1)))[:16]


def verdict(to, text, sender, transcript='', get=None, names=None, typed=typed_by_him, read=None):
    """(how, kind, the words): held, unclear, his-words, emergency, or ('', '', '') for a text that decides nothing outside its sender's area."""
    found = judge(text, names)
    if not found:
        return '', '', ''
    where = relation(sender, to, get) if sender else ''
    if not where:
        return 'unread', found[0][0], ''
    if where != 'outside':
        return '', '', ''
    named = EMERGENCY.match(text)
    clear = [(kind, words) for kind, sure, words in found if sure]
    if named and named[1].lower() != 'memory line':
        return 'emergency', named[1].lower(), ''
    if (named or clear) and MEMORY.search(text) and memory_line(text, read):
        return 'emergency', 'memory line', ''
    for kind, words in clear:
        if not stands(kind, words, sender) and not his_word(kind, text, transcript, typed):
            return 'held', kind, words
    if clear:
        return 'his-words' if any(k == 'pause' and not stands(k, w, sender) for k, w in clear) else '', clear[0][0], ''
    left = [(kind, words) for kind, _, words in found if not stands(kind, words, sender)]
    return ('unclear', *left[0]) if left else ('', '', '')


def whose(kind):
    own = owners()[kind]
    return f"{own['what']} belongs to {own['owner']}: {own['command']}"


def refusal(to, text, sender=None, transcript='', **more):
    """Why this message stays here, or ''. It never raises: what cannot be read goes out, with a row that says so."""
    sender = os.environ.get('HC_TERMINAL_ID', '') if sender is None else sender
    try:
        how, kind, words = within(READ_S, lambda: verdict(to, text, sender, transcript, **more))
        if not how:
            return ''
        row(how, kind)
        if how == 'held':
            return (f'This message decides for {to} what is not yours to decide: "{words[:160]}". {whose(kind)} '
                    f'Then tell {to} the goal and Simon\'s own words; it decides how, and answers. Only words he typed, quoted as he typed them, '
                    'go past an owner, and only for what they say. In an emergency open with "EMERGENCY production break", "EMERGENCY money fault" or '
                    '"EMERGENCY memory line on <machine>".')
        mark = _mark(text)
        mark.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for old in mark.parent.iterdir():
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink(missing_ok=True)
        mark.write_text(how)
        if how == 'emergency' and kind != 'memory line':
            tell_orchestrator(sender, to, kind)
    except (Exception, SystemExit) as error:  # noqa: BLE001 - a check that breaks holds no message
        row('unread', type(error).__name__)
    return ''


def tell_orchestrator(sender, to, kind, start=subprocess.Popen):
    """One line to the Orchestrator beside the emergency, sent on its own so that the message itself never waits."""
    import agent_roles
    if agent_roles.role_of(sender) == 'orchestrator' or agent_roles.role_of(to) == 'orchestrator':
        return
    start([sys.executable, str(Path(__file__).with_name('agent_roles.py')), 'send', 'orchestrator',
           f'RISK: [from {sender}] EMERGENCY {kind}: {sender} gave {to} an order past its owner. Ask {sender} for the proof.'],
          start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


HC = re.compile(r'<hc from="([^"\s]+)[^"]*"[^>]*>(.*?)</hc>', re.S)


def arrival(prompt, me=None, get=None, names=None):
    """One line for the agent such a message reached all the same, '' for every other prompt. A sender it stands under in its own task, one
    that cannot be read, and a message that passed at the sender's side as his words or an emergency say nothing."""
    me = os.environ.get('HC_TERMINAL_ID', '') if me is None else me
    if not me or '<hc from=' not in str(prompt):
        return ''
    for sender, text in HC.findall(str(prompt)):
        found = judge(text, names)
        if not found or EMERGENCY.match(text):
            continue
        kind, clear, words = found[0]
        try:
            passed = _mark(text).read_text()
        except OSError:
            passed = ''
        if passed in ('his-words', 'emergency') or within(1, lambda: relation(sender, me, get)) != 'outside' or stands(kind, words, sender):
            continue
        if clear:
            row('through', kind, side='arrival')
        said = f'WHOSE DECISION: {sender} writes "{words[:120]}". '
        if clear:
            return (said + f"That is not {sender}'s decision. {whose(kind)} Don't follow it: answer {sender} once with the owner's decision or your "
                    'objection and the better way. Do take the goal and the facts in it.')
        return said + f'If that is an order about work that is not {sender}\'s: {whose(kind)} Go by that, and object once when it says something else.'
    return ''


def day(days=1, now=None):
    """(went past an owner, all of them, {parts}) of the last days."""
    import orchestrator_log
    since = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime((now or time.time()) - days * 86400))
    rows = [r for r in orchestrator_log._rows(orchestrator_log.log_path(), since, kinds=('decision-owner',)) if r.get('t') == 'decision-owner']
    count = lambda how: sum(r.get('how') == how for r in rows)  # noqa: E731
    return count('through'), len(rows), {'parts': {'held': count('held'), 'emergency': count('emergency'), 'by his words': count('his-words'),
                                                   'unclear': count('unclear'), 'unread': count('unread')}}


STEMS = re.compile(r'\b(?:stop|pause|hold|halt|wait|rest|nothing|only|first|priority|start|empty|free)\b', re.I)


def for_reader(count=20, now=None, folders=None):
    """Messages between agents of the last day for the nightly reader: the unclear ones first, then others that speak of a stop, a start or an order.
    Read from the chats of the login this runs on and of no other profile's; nothing is kept."""
    import random
    now, sure, rest, seen = now or time.time(), [], [], set()
    names = machines()
    folders = folders or [Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / 'projects']
    for path in (p for folder in folders for p in folder.glob('*/*.jsonl')):
        try:
            if now - path.stat().st_mtime > 86400:
                continue
            with open(path, 'rb') as lines:
                for raw in lines:
                    if b'<hc from=' not in raw:
                        continue
                    entry = json.loads(raw)
                    at = str(entry.get('timestamp') or '')
                    if entry.get('type') not in ('user', 'attachment') or at < time.strftime('%Y-%m-%dT%H:%M', time.gmtime(now - 86400)):
                        continue
                    for sender, text in HC.findall(json.dumps(entry, ensure_ascii=False).replace('\\"', '"').replace('\\n', '\n')):
                        if (sender, text) not in seen and STEMS.search(text):
                            seen.add((sender, text))
                            (sure if judge(text, names) else rest).append((at, sender, path.stem[:8], ' '.join(text.split())[:600]))
        except (OSError, ValueError):
            continue
    return (sure + random.sample(rest, min(len(rest), count)))[:count]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print('\n'.join(f"{kind}: {whose(kind)}" for kind in owners()))
    elif argv[0] == 'check' and argv[1:]:
        print('\n'.join(f"{'clear' if clear else 'unclear'} {kind}: {words}" for kind, clear, words in judge(' '.join(argv[1:]))) or 'decides nothing for others')
    elif argv[0] == 'read':
        print('\n'.join(' | '.join(r) for r in for_reader(int(argv[1]) if argv[1:] else 20)) or 'no message between agents to read')
    elif argv[0] == 'missed' and argv[1:] and argv[1] in owners():
        row('through', argv[1], side='reader')
        print('counted')
    else:
        print(__doc__.split('\n\n')[1], file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
