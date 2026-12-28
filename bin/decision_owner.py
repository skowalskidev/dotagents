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
              agent_roles.py send). A CLEAR stop or first place outside the sender's area is held, and the owner's command is printed.
              Clear means no other reading is likely. A doubtful one goes out, and so does every order that places work or starts or
              ends a worker: a word check that held those would hold normal talk.
  arrival()   bin/prompt_hook.py: one that came in by `hc send` all the same tells its reader whose decision it is. A SendMessage comes in
              under another tag and is not seen here.
  day()       bin/noticed.py: what went through, what was held, what passed as an emergency.
  his_stop()  the one answer to "do these words of his order a stop, and where": here and for `work_queue.py pause --his-words`.

WHAT PASSES: a lead to its own workers, anybody to an agent above it, a text whose order stands at its owner already (the queue's
written order; for "start nothing new" the sender's own pause), his own typed words for the stop they order and the machine they name,
a named emergency. A terminal or a sender that cannot be read lets the message through and leaves a row that says so. A clear stop whose
quote of him could not be looked up in time is held.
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
# One call of the check inside a hook of 5 s: terminals, a machine's memory and his words together. Measured on 28 Dec 2026 on a Mac at load 30:
# his words in the sender's own chat (1.3 GB, indexed) 0.05 s; in all 72 chats of the day 17 s for a rare word, over 58 s for usual ones. So the
# hook finds what he typed to the sender; a command (`agent_roles.py send`, `work_queue.py pause`) waits for the whole search.
READ_S = 3
SEARCH_S = 60
CLIMB = 8

QUOTE = re.compile(r"""(?:(?<=[\s(:,])|^)(?:'(?=\S)(.{3,400}?)(?<=\S)'(?![\w])|"(?=\S)(.{3,400}?)(?<=\S)"|\u201c(.{3,400}?)\u201d|\u2018(.{3,400}?)\u2019(?![\w]))""", re.S)
LINES = re.compile(r'(?m)(?:^[ \t]*>.*(?:\n|\Z))+|`[^`\n]{3,400}`')  # the other two ways to write what he typed
MARKS = re.compile(r'(?m)^\s*(?:[-*+\u2022]|\d+[.)])\s+|\*\*|__')  # a list or bold sign changes no order
CODE = re.compile(r'(?ms)^\s*(```|~~~).*?^\s*\1[^\n]*$|^\s*>.*?$|`[^`\n]*`')
LABEL = re.compile(r'\s*(?:\[from [^\]]*\]\s*)?(?:REPORT:\s*)?(?:READY|FYI|STATUS|RESULT|DONE|ANSWER)\b(?=\s*[:.,;!])', re.I)  # what follows reports
OPENER = re.compile(r'\s*(?:\[from [^\]]*\]\s*)?')
EMERGENCY = re.compile(r'\s*(?:\[from [^\]]*\]\s*)?(?:RISK:\s*)?EMERGENCY[:,]?\s+(production break|money fault|memory line)\b(?:\s+on\s+([\w.-]+))?', re.I)
CLAUSE = re.compile(r'[^.;!?\n]+(?:\.(?=\w)[^.;!?\n]+)*[.;!?\n]?')

# An imperative stands at the start of a clause, after a comma or colon, or after one of these words.
DO = r'(?:^|[,:)]\s*|\b(?:please|and|then|so|but|now|also|you(?: must| have to)?)\s+)(?:\d+[.)]\s*)?'
WORK = r'(?:runs?|builds?|builders?|tests?|workers?|readers?|checks?|landings?|steps?|jobs?|work|suites?|processes)'
EVERY = r'(?:any|every|all|both|each)(?: other)? (?:machines?|servers?)'
MACHINE = r'(?:' + EVERY + r'|the (?:mac|servers?)|this mac|(?:the )?@MACHINES@)'
STOP = r'(?:stop|pause|hold|freeze|halt|park)'
ENDS = r'(?=\s*(?:[,.;!:]|$|and\b))'
NOW = r'(?:\s+(?:now|at once|immediately|right away))'
WHEN = r'(?:\s+(?:until|from now|tonight)\b)'
# Clear forms; one with True needs BOUND in its clause as well: how long, or all machines. Without it "nothing else runs on box" is a report.
BOUND = re.compile(r'\buntil\b(?! now\b| today\b)|\bfrom (?:now|this minute)\b|\btonight\b|\b' + EVERY, re.I)
CLEAR = {
    'pause': (
        (r'\bnothing(?: (?:else|new|heavy|of [\w-]+(?: [\w-]+)?))+ (?:may |can )?(?:runs?|starts?)\b(?! out)', True),
        (r'\b(?:nothing|no (?:other )?' + WORK + r') (?:may |can )?(?:runs?|starts?) (?:here |there )?on ' + MACHINE + r'\b', True),
        (r'\bnothing else (?:heavy )?on ' + MACHINE + r'\b.*\buntil\b', False),
        (DO + r'(?:start|take|launch|run|build) (?:nothing|no)\b(?! second| other one| without| unless)', True),
        (DO + r'(?:start|take|launch) (?:nothing(?: else| new)?|no (?:new|other|more|further) (?:[\w-]+ )?work)' + ENDS + r'(?!:)', False),
        (DO + r"(?:don['\u2019]?t|do not|never) (?:start|run|launch|build) (?:anything|any)\b", True),
        (r'(?:^|[,:]\s*)no (?:(?:new|other|more|further) )?' + WORK + r'\b.*\b(?:on ' + MACHINE + r'|of (?:another|any other) (?:pr|pull request))\b', True),
        (DO + r'(?:keep|leave) ' + MACHINE + r' (?:empty|idle|free|quiet|calm|alone)\b', True),
        (r'\bonly (?:these|those|the two|the three|two|three|#\d+)\b.{0,60}\b(?:runs?|(?:have|has|gets?) (?:the )?right of way)\b', True),
        (r'\b(?:everything|everyone|all other (?:[\w-]+ ){1,3}?)(?:else )?(?:on ' + MACHINE + r' |there )(?:waits?|rests?|stops?|pauses?|stands still)\b', True),
        (DO + STOP + r'(?: now)? (?:every|all|any|everything)\b(?! (?:your|its) own)(?: (?!own\b|finished\b)[\w-]+){0,5}?(?: (?:on ' + MACHINE + r'|here|there))?(?:' + NOW + ENDS + '|' + WHEN + ')', False),
        (DO + STOP + r' (?:your|their|its) (?!own\b|finished\b)(?:[\w-]+ ){0,3}' + WORK + r'(?: (?:on ' + MACHINE + r'|here|there))?(?:' + NOW + ENDS + '|' + WHEN + ')', False),
    ),
    'order': (
        (r"(?:#\d+|\b(?:these|those)\b).{0,20}\b(?:is|are|has|have|gets?|stays?)\b.{0,20}\b(?:first|top|highest|absolute) priority(?: now| from now on)" + ENDS, False),
        (r'\b(?:have|has|gets?) (?:the )?right of way\b', True),
        (r'\b(?:goes|go|comes?) (?:first and alone\b|(?:ahead of|before) (?:everything|all (?:the )?(?:other|rest))\b(?! else you)(?! you))', True),
        (r"(?:^|\border:\s*|\bso )(?:these|those) (?:two|three|\d+)(?: asks| ones| prs?| pull requests)?(?: are| go| come)? first(?: and alone| now)?(?=\s*(?:[,.;!]|$))", False),
    ),
}
# Doubtful: goes out, its reader is told who decides.
UNCLEAR = {
    'pause': (DO + r'(?:' + STOP + r'|kill|end) (?!at\b|when\b|if\b|only\b|your own\b)(?:[\w#-]+ ){0,6}?' + WORK + r'\b',
              DO + STOP + r'(?: now)? (?:everything|it all)\b', DO + r'take (?:[\w-]+ )?work (?:away|off)\b', DO + r'(?:switch|turn|shut) (?:off |down )?' + MACHINE,
              r'\b(?:everything|everyone) else (?:on ' + MACHINE + r' |there )?(?:waits?|rests?|stops?|pauses?)\b', r'\ball other (?:[\w-]+ ){1,3}(?:waits?|rests?|stops?|pauses?)\b',
              r'\bnothing (?:else|of yours|new|heavy)\b.{0,30}\b(?:runs|run|starts|start|goes)\b', r'\bnothing (?:else |new )?(?:heavy )?on ' + MACHINE + r'\b.*\buntil\b',
              r'\b(?:nothing|no ' + WORK + r') (?:may |can )?(?:runs|starts?)\b.*\b(?:until|on ' + MACHINE + r')\b', DO + r'(?:start|take|launch|run) (?:nothing|no (?:new|other|more|further))\b(?! one\b)', DO + r'(?:start|take|launch|run|build) no\b.*\bon ' + MACHINE,
              DO + r'(?:keep|leave) ' + MACHINE + r' (?:empty|idle|free|quiet|calm|alone)\b', r'\bonly (?:these|those|#\d+)\b.{0,60}\b(?:runs?|right of way)\b'),
    'place': (DO + r'(?:run|start|build|place|move|put) (?:(?!by machine_allocator|nothing\b|no\b)[^,]){0,60}\b(?:on|to|onto) ' + MACHINE + r'\b',),
    'worker': (DO + r'(?:start|launch|spawn) (?:a|an|another|one|two|three|four|\d+|more|new) (?:[\w-]+ ){0,3}(?:workers?|readers?|builders?|agents?)\b',
               DO + r'(?:kill|end|stop) (?:your|their|its|the) (?!own\b|finished\b)(?:[\w-]+ ){0,3}(?:workers?|readers?|builders?|agents?)\b'),
    'order': (r'#\d+(?:,? (?:and|then|before) #\d+)+ (?:go |goes |come |comes |stay |stays )?first\b(?=\s*(?:[,.:;!)]|$))',
              r'#\d+,? then #\d+', r'#\d+ (?:goes |comes |stays )?first(?=\s*(?:[,.:;!)]|$))', r'\bboth go first\b',
              r"\b(?:is|are) (?:[\w'\u2019-]+ ){0,2}(?:first|top|highest|absolute) priority\b", r'\b(?:have|has|gets?) (?:the )?right of way\b',
              r'\b(?:goes|go|comes?) (?:first and alone\b|(?:ahead of|before) (?:everything|all (?:the )?(?:other|rest))\b(?! else you)(?! you))',
              r"(?:\b(?:these|those)(?: two| three)?|\b(?:the|\w+['\u2019]s?) (?:two|three)) (?:asks |ones |prs? |pull requests |are |go |come )*first\b(?=\s*(?:[,.;!)]|$|and alone\b))"),
}
# One of these makes a clear form doubtful: a request ("please", a bounded time, the sender's own
# need), a clock time (a booked slot is a fact), a wait for the reader's word, a report or an offer, an objection that repeats the order.
CLOCK = r"\buntil (?:\w+ ){0,2}(?:\d{1,2}(?:[:.]\d\d|\s*(?:am|pm|o'clock)\b)|noon\b|midnight\b)"
DOUBT = re.compile(CLOCK + r"|\bplease\b|\bask\b|\bmy\b|\bmine\b|\buntil your?\b|\bfor (?:about |the next |another )?(?:\d+|an?|a few|a couple of|two|three|four|five|ten|fifteen|twenty|thirty) ?(?:s|sec\w*|m|min\w*|h|hours?)\b"
                   r"|\babout (?:\d+|ten|twenty) min\w*|\b(?:is|are) (?:yours|free|empty|idle)\b|\btake it\b|\byou (?:can|may)\b(?! not)|\b(?:because|since)\b"
                   r"|\bthe order was\b|\byour order\b|\byou (?:wrote|said|ordered)\b|\b(?:means?|ran|failed|passed|found|was|were)\b|\b(?:would|could|might) leave\b", re.I)
OBJECTS = re.compile(r'\b(?:I object|my objection|objection:|not your decision)\b', re.I)
# The clause speaks of its sender, tells what was, is a condition of the reader's own task, or takes an order back.
SELF = re.compile(r"\b(?:I|we)\b[^,:]{0,40}$|\b(?:I'll|I'm|I\u2019ll)\b[^,:]{0,40}$")
NOT = re.compile(r"\b(?:don['\u2019]?t|do not|never|not|no need to|without)\s*$", re.I)
OURS = re.compile(r'\b(?:of (?:mine|ours|my\b|our\b)|from me)\b', re.I)
BACK = re.compile(r'\b(?:withdrawn|lifted|was wrong|no longer|take back|taken back)\b', re.I)
IF = re.compile(r'^\W*(?:\d+[.)]\s*)?(?:if|when|once|should|as soon as|whether|did|does|do you|can|could|would)\b', re.I)
# A form that only keeps new work from starting: the one kind of stop the sender's own pause covers. Running work goes on under a pause.
STARTS = re.compile(r"\b(?:start|take|launch)\b.{0,12}\b(?:nothing|no|anything|any)\b|\b(?:nothing|no) new\b", re.I)
RUNNING = re.compile(r'\b(?:' + STOP + r'|kill|end|empty|runs?|running)\b', re.I)
MEMORY = re.compile(r'\b(?:out of memory|memory line|memory pressure|swap (?:is )?(?:nearly |almost )?full)\b', re.I)
# What stands before words given as his: up to a sentence away, "Simon typed this a minute ago. '...'".
HIS = re.compile(r"\b(?:Simon|he|his)\b[^\n]{0,80}\s*\Z", re.I)
TELLS = re.compile(r"\b(?:Simon|he) (?:(?:just|also|now) )?(?:says?|said|wants?|wanted|asks?|asked|tells?|told|orders?|ordered)(?: that)?"
                   r"(?: (?:you|us|me|everyone|all of you))?(?: to)? (?P<his>[^.!?\n]{3,400})", re.I)  # his order without a quotation mark
STOPPED = re.compile(r'\bwants?(?:ed)?\b.*\b' + WORK + r'\b.*\b(?:stopped|paused|halted|parked)\b', re.I)
# He orders with a question too: "can you stop the tests?". Any other question of his, and "you stop ..." as a complaint, orders nothing.
ASKS = re.compile(r'(?:^|(?<=,))\W*(?:(?:hey|ok|okay|so|and|then|also|please)\W+)*(?:can|could|would|will) you\s+', re.I)
WHY = re.compile(r'^\W*(?:why|what|how|who)\b', re.I)
BARE_YOU = re.compile(r'\W*you\s+(?!must\b|have to\b)', re.I)
SENTENCE = re.compile(r'[.!?;](?=\s|\Z)|\n')
# The kinds of work he can stop one by one. Words for all of it, or none of these, mean every kind.
KINDS = {'test': r'tests?|suites?', 'build': r'builds?|builders?', 'worker': r'workers?|agents?', 'reader': r'readers?', 'check': r'checks?', 'landing': r'landings?'}
ALL_WORK = re.compile(r'\b(?:everything|everyone|nothing|(?:all|any|no|every|other|new) (?:\w+ )?(?:work|jobs?|steps?|processes))\b', re.I)
OF_WHAT = re.compile(r'\b' + WORK + r' (?:of|for) (?:the )?([\w-]+(?: (?!on\b|now\b|until\b|tonight\b|and\b)[\w-]+)?)', re.I)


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
    return bool(NOT.search(clause[:m.start()]) or READ.search(clause[:m.start()]) or not again and SELF.search(clause[:m.start()] + ' '))


def judge(text, names=None, his=False):
    """[(kind, clear, the words)] of what a text decides for others, the clear ones first. Quotes, code and quoted lines decide nothing. A text
    that opens as a report is doubtful at most. `his`: he typed it, so "you stop the tests" tells what an agent did."""
    names = machines() if names is None else names
    plain = MARKS.sub('', CODE.sub(' ', QUOTE.sub(' ', OPENER.sub('', str(text or ''), count=1))))
    one_of = '(?:' + '|'.join(map(re.escape, names or ['\0'])) + ')'
    objects, found = OBJECTS.search(plain) or LABEL.match(str(text or '')), []

    def hit(pattern, clause):
        return any(not own_words(clause, m) and not (his and BARE_YOU.match(m[0]))
                   for m in re.finditer(pattern.replace('@MACHINES@', one_of), clause, re.I))
    for clause in CLAUSE.findall(plain):
        clause = ' '.join(clause.split())
        if clause.endswith('?') or IF.search(clause) or BACK.search(clause) or OURS.search(clause):
            continue
        bound, doubt = BOUND.search(clause), objects or DOUBT.search(clause)
        for kind in dict.fromkeys((*CLEAR, *UNCLEAR)):
            clear = any((bound or not needs) and hit(pattern, clause) for pattern, needs in CLEAR.get(kind, ()))
            if clear or any(hit(pattern, clause) for pattern in UNCLEAR[kind]):
                found.append((kind, bool(clear and not doubt), clause))
    return sorted(found, key=lambda f: not f[1])


def places(text, names):
    """The machines a text names: registered names in small letters, 'servers', 'mac', or 'all' for every machine."""
    found = {n.lower() for n in names if re.search(r'(?<![\w-])' + re.escape(n) + r'(?![\w-])', text, re.I)}
    for word, pattern in (('all', r'\b(?:any|every|all|each)(?: other)? machines?\b'), ('servers', r'\bservers?\b'), ('mac', r'\b(?:the|this|my) mac\b')):
        found |= {word} if re.search(pattern, text, re.I) else set()
    return found


def his_stop(words, names=None):
    """None when these words of his order no stop, else the machines they are about, empty for all. judge() reads them as it reads an agent's
    text: "don't stop the tests" and "hold the merge" stop no work, and "why did you stop the tests?" is no order."""
    names, said = machines() if names is None else names, []
    for sentence in filter(str.strip, re.split(r'(?<=[.!?;])\s+|\n', str(words))):
        asked = ASKS.sub(' ', sentence)
        if asked != sentence:
            sentence = asked.strip().rstrip('?')
        if not WHY.match(sentence):
            said += [clause for kind, _, clause in judge(sentence.strip(), names, his=True) if kind == 'pause']
    if not said:
        return None
    where = places(' '.join(said), names)
    return set() if 'all' in where else where


def his_order(quote, message, names=None):
    """(the machines, the sentence) of the stop he ordered where he typed this quote, None when the whole sentence orders none: a quote cut out
    of "don't stop all the tests" proves nothing."""
    m = re.search(r'\s+'.join(map(re.escape, str(quote).lower().split())), str(message).lower())
    if not m:
        return None
    start = max([e.end() for e in SENTENCE.finditer(message) if e.end() <= m.start()], default=0)
    sentence = message[start:min([e.end() for e in SENTENCE.finditer(message) if e.end() >= m.end()], default=len(message))].strip()
    where = his_stop(sentence, names)
    return None if where is None else (where, sentence)


def same_work(his, clause):
    """The work he named holds the work of this clause: "stop the tests of the price page" stops no builds, and no other tests."""
    def kinds(text):
        return {k for k, words in KINDS.items() if re.search(r'\b(?:' + words + r')\b', text, re.I)}
    of = OF_WHAT.search(his)
    if of and of[1].lower() not in clause.lower():
        return False
    named = set() if ALL_WORK.search(his) else kinds(his)
    return not named or bool(kinds(clause)) and kinds(clause) <= named and not ALL_WORK.search(clause)


def covers(his, clause, names):
    """The place he named holds the place of this clause. "the servers" holds every named machine that is no Mac."""
    if not his:
        return True
    here = places(clause, names)
    return bool(here) and all(p in his or 'servers' in his and p not in ('all', 'mac') and 'mac' not in p for p in here)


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
    """The owner holds this decision already: the pull requests the clause names stand in the queue's written order, in front when the clause
    puts them before all other work, or this sender wrote an order just now, or a pause while the clause only keeps new work from starting.
    A terminal is compared without its machine: t1 is box/t1 elsewhere."""
    import agent_sends
    import work_queue
    now = now or time.time()

    def mine(kept):
        return (agent_sends._id(kept.get('by')) or kept.get('by')) == (agent_sends._id(sender) or sender) and now - float(kept.get('at', 0)) < FRESH_S
    if kind == 'order':
        kept = work_queue.lead_order(now)
        named = set(re.findall(r'#(\d+)', clause))
        if not kept or not named:
            return bool(kept) and mine(kept)
        ahead = re.search(r'\bpriority\b|\bright of way\b|\bfirst\b|\b(?:ahead of|before) (?:everything|all)\b', clause, re.I)
        return named <= set(kept['prs'][:len(named)] if ahead else kept['prs'])
    if kind == 'pause' and STARTS.search(clause) and not RUNNING.search(clause) and work_queue.paused():
        return mine(json.loads(work_queue.pause_path().read_text()))
    return False


def typed_by_him(quote, transcript=''):
    """The message he typed in the last day that holds these words, '' without one. The newest of the sender's own chat comes first."""
    import human_record
    words = human_record._flat(quote)
    if len(words) < 12:
        return ''
    since = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(time.time() - 86400))
    if transcript and Path(transcript).is_file():
        for text, at in reversed(list(human_record._typed_stamped(transcript))):
            if words in human_record._flat(text) and human_record._iso(at) >= since and not human_record.is_brief(text):
                return text
    return human_record.typed_message(quote)


def his_quotes(text, names):
    """[(words, the machines they stop, given as his)] of each quote in a text that orders a stop by his_stop(): in quotation marks, backticks,
    a quoted line, or told as his ("Simon says to stop all tests")."""
    text, out = str(text), []
    found = [(m.start(), next(filter(None, m.groups()))) for m in QUOTE.finditer(text)]
    found += [(m.start(), re.sub(r'(?m)^[ \t]*>[ \t]?|`', '', m[0]).replace('\n', ' ')) for m in LINES.finditer(text)]
    for start, words in found:
        for part in re.split(r'\u2026|\.\.\.', words):
            where = his_stop(part, names)
            if where is not None:
                out.append((part.strip(), where, bool(HIS.search(text[max(0, start - 120):start]))))
    for m in TELLS.finditer(CODE.sub(' ', QUOTE.sub(' ', text))):
        where = his_stop(m['his'], names)
        if where is None and STOPPED.search(m[0]) and not re.search(r"\b(?:not|never|no)\b|n['\u2019]t\b", m[0], re.I):
            where = places(m['his'], names) - {'all'}
        if where is not None:
            out.append((m['his'].strip(), where, True))
    return out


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


def verdict(to, text, sender, transcript='', get=None, names=None, typed=None, read=None, until=None):
    """(how, kind, the words): held, late (held, his words could not be looked up), unclear, not-found and not-checked (unclear, and what became
    of the words given as his), his-words, emergency, unread, or ('', '', '') for a text that decides nothing outside its sender's area. A quote
    alone holds nothing. `until`: when the caller must have its answer."""
    typed = typed or typed_by_him
    names = machines() if names is None else names
    found, quotes = judge(text, names), his_quotes(text, names)
    given = [(words, where) for words, where, his in quotes if his]
    if not found and not given:
        return '', '', ''
    clear = [(kind, words) for kind, sure, words in found if sure]
    if re.search(r'[$`]', to):  # a loop over names: nobody can see who gets it
        return ('held', *clear[0]) if clear else ('unread', (found or [('pause',)])[0][0], '')
    where = relation(sender, to, get) if sender else ''
    if not where:
        return 'unread', (found or [('pause',)])[0][0], ''
    if where != 'outside':
        return '', '', ''
    named = EMERGENCY.match(text)
    if named and named[1].lower() != 'memory line':
        return 'emergency', named[1].lower(), ''
    if (named or clear) and MEMORY.search(text) and memory_line(text, read):
        return 'emergency', 'memory line', ''
    asked = {}

    def his(words):
        """his_order() of the message he typed with these words, False without one, None when the search did not end in time or failed."""
        if words not in asked:
            try:
                said = within(max(.05, (until or time.time() + READ_S) - time.time() - .2), lambda: typed(words, transcript))
                asked[words] = said and his_order(words, said, names) or False
            except (Exception, SystemExit):  # noqa: BLE001 - not read is not proven
                asked[words] = None
        return asked[words]

    def frees(answer, words):
        return bool(answer) and covers(answer[0], words, names) and same_work(answer[1], words)
    freed = False
    for kind, words in clear:
        if stands(kind, words, sender):
            continue
        answers = [his(quote) for quote, place, _ in quotes if covers(place, words, names)] if kind == 'pause' else []
        if not any(frees(a, words) for a in answers):
            return 'late' if None in answers else 'held', kind, words
        freed = True
    if freed:
        return 'his-words', 'pause', ''
    answers = [his(quote) for quote, _ in given]
    for how, answer in (('not-found', False), ('not-checked', None)):
        if answer in answers:
            return how, 'pause', given[answers.index(answer)][0]
    left = [(kind, words) for kind, sure, words in found if not sure and not stands(kind, words, sender)
            and not (kind == 'pause' and any(frees(a, words) for a in answers))]
    return ('unclear', *left[0]) if left else ('his-words', 'pause', '') if answers else ('', '', '')


def whose(kind):
    own = owners()[kind]
    return f"{own['what']} belongs to {own['owner']}: {own['command']}"


def refusal(to, text, sender=None, transcript='', seconds=READ_S, **more):
    """Why this message stays here, or ''. It never raises and answers inside `seconds`: a terminal that cannot be read lets it out, with a row."""
    sender = os.environ.get('HC_TERMINAL_ID', '') if sender is None else sender
    try:
        how, kind, words = within(seconds, lambda: verdict(to, text, sender, transcript, until=time.time() + seconds, **more))
        if not how:
            return ''
        row({'late': 'held', 'not-found': 'unclear', 'not-checked': 'unclear'}.get(how, how), kind)
        if how in ('held', 'late'):
            if re.search(r'[$`]', to):
                return f'This message gives an order ("{words[:160]}") to {to}, and nobody can see who that is. Write the address, one send for each.'
            return (f'This message decides for {to} what is not yours to decide: "{words[:160]}". {whose(kind)} '
                    + ('Could not check his words in time; send the goal, or run it where he typed it: `python3 ~/.agents/bin/agent_roles.py send` '
                       'waits for the whole search. ' if how == 'late' else '')
                    + f'Then tell {to} the goal and Simon\'s own words; it decides how, and answers. Only words he typed, quoted as he typed them, '
                    'go past an owner, and only for the stop, the work and the machine they name. In an emergency open with "EMERGENCY production break", '
                    '"EMERGENCY money fault" or "EMERGENCY memory line on <machine>".')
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
    that cannot be read (with a row), and a message that passed at the sender's side as his words or an emergency say nothing. The marks of
    another machine are not here: a stop that quotes him or names a full memory is then doubtful, and nothing is counted. Words given as his
    say whether they were found."""
    me = os.environ.get('HC_TERMINAL_ID', '') if me is None else me
    if not me or '<hc from=' not in str(prompt) or '</hc>' not in str(prompt):
        return ''
    names = machines() if names is None else names
    for sender, text in HC.findall(str(prompt)):
        text = html.unescape(text)
        found, quotes = judge(text, names), his_quotes(text, names)
        found = found or [('pause', False, words) for words, _, his in quotes if his]
        if not found or EMERGENCY.match(text):
            continue
        try:
            passed = _mark(text).read_text()
        except OSError:
            passed = ''
        if passed in ('his-words', 'emergency'):
            continue
        try:
            if within(1, lambda: relation(sender, me, get)) != 'outside':
                continue
            left = [f for f in found if not stands(f[0], f[2], sender)]
        except (Exception, SystemExit) as error:  # noqa: BLE001 - what cannot be read is said in the log and tells the reader nothing
            row('unread', type(error).__name__, side='arrival')
            continue
        if not left:
            continue
        kind, clear, words = left[0]
        clear = clear and not (kind == 'pause' and (quotes or MEMORY.search(text)))
        proof = '' if not any(his for _, _, his in quotes) else 'His words were not found as an order to stop. ' if passed == 'not-found' else (
            'His words are not checked yet, ask before you follow it. ')
        if clear:
            row('through', kind, side='arrival')
        said = f'WHOSE DECISION: {sender} writes "{words[:120]}". {proof}'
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
