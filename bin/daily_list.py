#!/usr/bin/env python3
"""daily_list.py: the safety net's daily message holds what its reader does today; the whole list is a file.

bin/obligations.py typed_daily() gathers the rows and writes the whole list as before. This names, of that, what is new since the last
list and needs the reader, counts the rest, and says which closes look doubtful. The shape follows what alerting does: a notification
is for something its reader acts on (Google SRE book, "Monitoring Distributed Systems"), alike alerts go out as one message and an
unchanged one is not sent again at once (Prometheus Alertmanager, grouping and repeat_interval).

A list that says every row costs its reader the whole of it each day, though few rows are for them.
"""
import json
import os
import re
import subprocess
import time
from pathlib import Path
from shlex import quote

import atomic_file
import obligations as ob
from config_events import scrub

ROWS = 12          # named rows; with the lines around them the message stays under 20
RESERVED = 2       # of each kind that has something new, so that forty questions push no fault off
MORE = 30          # further new questions, by id and reply words on one line
DAY_S = 86400      # a typed ask or a question under a day old is not named: he still has it in front of him
AGAIN_S = 3 * DAY_S  # one that nobody carries is named once more
KEEP_DAYS = 14
HIS_STEP, NOBODY, QUESTION, FAULT, DOUBTFUL = range(5)  # the order of the message

NAMED_PR = re.compile(r'(?<![\w&])#(\d{2,6})\b|/pull/(\d+)')
NAMED_COMMIT = re.compile(r'(?i)\b(?:commit|sha|(?:merged|landed) as|pushed|head)\s+(?=[0-9a-f]*\d)([0-9a-f]{7,40})\b')
NAMED_PATH = re.compile(r'(?<![\w/.~-])(~/[\w./@+-]+|/Users/[\w./@+-]+)')
SAYS_CLOSED = re.compile(r'(?i)\b(?:clos(?:ed|ing)|unmerged|not merged|superseded|replaced)\b')


def folder():
    state = os.environ.get('DECISION_LEDGER_HOME')  # a test's own state never reaches the real folder, as in bin/raw_words.py
    return Path(state) / 'daily-list' if state else Path.home() / '.local/state/agents/daily-list'


def _slug(root):
    return re.sub(r'[^a-zA-Z0-9]+', '-', str(Path(root).resolve())).strip('-')[-60:]


def save(root, now, text):
    """The whole list of this day, for this user alone. Lists older than KEEP_DAYS go."""
    home = folder()
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    path = home / f"{_slug(root)}-{time.strftime('%Y-%m-%d', time.localtime(now))}.md"
    atomic_file.write_text(path, text + '\n', mode=0o600)
    for old in home.glob('*.md'):
        try:
            if old != path and now - old.stat().st_mtime > KEEP_DAYS * 86400:
                old.unlink()
        except OSError:
            pass
    return path


def told(root):
    """What the last list that went out named, and its numbers; {} before the first one."""
    try:
        return json.loads((folder() / f'{_slug(root)}.told.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def keep(root, state):
    """Written once a list is out, never for one that nothing was typed of."""
    atomic_file.write_text(folder() / f'{_slug(root)}.told.json', json.dumps(state), mode=0o600)


def _has_commit(repos, sha):
    """'' for a commit on a main branch of one of these repositories, else what is wrong with it."""
    wrong = 'names a commit that is not there'
    for repo in repos:
        try:
            got = subprocess.run(['git', '-C', str(repo), 'branch', '-r', '--contains', sha], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if got.returncode == 0:
            if re.search(r'(?m)^\s*origin/(?:HEAD|main|master)\b', got.stdout):
                return ''
            wrong = 'names a commit that is not merged'
    return wrong


def doubt(row, close, states, repos):
    """Why this close of an ask of his wants a second look, '' when what it names can be opened and is in. No model reads it."""
    proof = str(close.get('evidence') or '')
    if row.get('no_proof'):
        return 'its proof only says that it is done'
    if row.get('shows') == ob.NO_ASK or ob.WITHDRAWN.match(proof):
        return ''
    numbers = [a or b for a, b in NAMED_PR.findall(proof)]
    if waits := [n for n in numbers if states.get(n) == 'OPEN']:
        return f'names #{waits[0]}, which is not merged'
    if any(states.get(n) == 'MERGED' for n in numbers) or '://' in proof:
        return ''
    if gone := [n for n in numbers if states.get(n) == 'CLOSED']:
        return '' if SAYS_CLOSED.search(proof) else f'names #{gone[0]}, which was closed without a merge'
    paths = [p.rstrip('.') for p in NAMED_PATH.findall(proof) if '/worktrees/' not in p]
    if paths and not any(Path(p).expanduser().exists() for p in paths):
        return 'names a file that is not there'
    commits = NAMED_COMMIT.findall(proof)
    if commits:
        return _has_commit(repos, commits[0])
    # His words, closed by the chat that got them, with nothing anybody else can open.
    if close.get('session') and close['session'] == row.get('session') and not (paths or ob.NAMES_FILE.search(proof) or ob.EVIDENCE.search(proof)):
        return 'closed by the chat that got the ask, with nothing to open'
    return ''


def doubtful(root, rows):
    """[(row, why)] of these closed rows."""
    closes = {r['id']: r for r in ob.store_rows(root) if r.get('t') == 'close'}
    here = ob.origin_repo(root)
    ours = {'/'.join(here).casefold(), here[1].casefold()} if here else set()
    numbers = set()
    for row in rows:
        proof = str(closes.get(row['id'], {}).get('evidence') or '')
        if not {(a or b or c).casefold() for a, b, c in ob.OTHER_REPO_RE.findall(proof)} - ours:  # their numbers are another repository's
            numbers |= {a or b for a, b in NAMED_PR.findall(proof)}
    numbers, states = sorted(numbers), {}
    for start in range(0, len(numbers), ob.PR_READ):
        states.update(ob.pr_states(root, numbers[start:start + ob.PR_READ]))
    repos = [root, Path(os.environ.get('AGENT_HOME') or Path.home() / '.agents')]
    return [(row, why) for row in rows if (why := doubt(row, closes.get(row['id'], {}), states, repos))]


def _cut(text, limit):
    return scrub(' '.join(str(text or '').split()), limit=limit)


def items(now, typed, acts_and_questions, bundled, faults, doubts, maybe):
    """Each row that can need the reader, as dict(key, rank, id, at, line or short). `at`: since when it can need them."""
    day = lambda t: time.strftime('%Y-%m-%d', time.localtime(t))  # noqa: E731
    out = []
    add = lambda rank, ident, at, key=None, **more: out.append(dict(key=key or ident, rank=rank, id=ident, at=at, **more))  # noqa: E731
    for row in typed:
        add(NOBODY, row['id'], ob.typed_at(row, now) + DAY_S, line=f'his ask, nobody carries it | "{_cut(row.get("item"), 100)}"', nobody=True)
    for row in acts_and_questions:
        act, text = row.get('act'), str(row.get('item') or '').removeprefix('only he can: ')
        at = ob.said_time(text, row.get('ts') or now)[0] if act else None
        if at and day(at) == day(now):  # a step of his with a day stands in the message on that day, told before or not
            add(HIS_STEP, row['id'], now, key=f"{row['id']}@{day(now)}",
                line=f"his step, today {time.strftime('%H:%M', time.localtime(at))} | {_cut(text, 120)}")
            continue
        due = (row.get('ts') or 0) + DAY_S
        if now < due:  # counted and in the file
            continue
        words = ' / '.join(f'`{w}`' for w in row.get('reply_words') or [])
        asked = _cut(str(row.get('question') or '').strip('| '), 70) if words else ''
        more = (' | he wrote about it' if row.get('perhaps') else '') + (f" | maybe replaced by {maybe[row['id']]}" if row['id'] in maybe else '')
        add(QUESTION, row['id'], due, short=_cut(words or text, 60), weight=0 if row.get('perhaps') else 1 if row['id'] in maybe else 2,
            line=f"{'his step, not done' if act else 'question'} | {_cut(words or text, 110)}" + (f' | {asked}' if asked else '') + more)
    for text in bundled:
        add(QUESTION, 'bundled', now, key='bundled:' + text[:80], short=_cut(text, 60),
            line=f'asked together with others in one step, put it alone | {_cut(text, 100)}')
    for row in faults:
        add(FAULT, row['id'], row.get('ts') or now, line=f"fault, nobody carries it | {_cut(row.get('item'), 100)}", nobody=True)
    proofs = {}
    for row, why in doubts:  # one entry for one proof, however many sentences of his it closed
        proofs.setdefault((why, str(row.get('evidence') or '')), []).append(row)
    for (why, _), rows in proofs.items():
        more = f' +{len(rows) - 1}' if len(rows) > 1 else ''
        add(DOUBTFUL, rows[0]['id'], rows[0].get('closed_at') or now, short=f"{rows[0]['id']}{more} ({why})")
    return out


def pick(found, state, since, now):
    """(named rows, further new questions, new doubtful closes, what is told after this list, how many stay told and unchanged).
    `since`: when the last list went out; before this program kept its own note, what was due before it stood in that list."""
    seen = state.get('told')
    new, kept = [], {}
    for item in found:
        had = (seen or {}).get(item['key']) or ({'at': since} if seen is None and item['at'] <= since else None)
        if had and not (item.get('nobody') and not had.get('again') and now - had['at'] >= AGAIN_S):
            kept[item['key']] = had
        else:
            new.append(dict(item, had=had))
    unchanged = len(kept)
    new.sort(key=lambda i: (i['rank'], i.get('weight', 2), i['at'], i['id']))
    rows = [i for i in new if i['rank'] != DOUBTFUL]
    first = [i for rank in range(DOUBTFUL) for i in [n for n in rows if n['rank'] == rank][:RESERVED]]
    named = sorted((first + [i for i in rows if i not in first])[:ROWS], key=new.index)
    also = [i for i in rows if i not in named and i['rank'] == QUESTION][:MORE]
    doubts = [i for i in new if i['rank'] == DOUBTFUL][:MORE]
    for item in named + also + doubts:  # one that did not fit is told at a later list
        kept[item['key']] = dict(at=item['had']['at'], again=True) if item['had'] else dict(at=now)
    return named, also, doubts, kept, unchanged


def _todo(named, also, doubts):
    """Line 1: what the reader has to do."""
    count = lambda rank: sum(i['rank'] == rank for i in named + also)  # noqa: E731
    many = lambda n, one, more: f'{n} {one if n == 1 else more}'  # noqa: E731
    said = [words for n, words in ((count(HIS_STEP), 'see to ' + many(count(HIS_STEP), 'step of his today', 'steps of his today')),
                                   (count(NOBODY), 'give ' + many(count(NOBODY), 'ask of his', 'asks of his') + ' an owner'),
                                   (count(QUESTION), 'put ' + many(count(QUESTION), 'question', 'questions') + ' to him again or withdraw'),
                                   (count(FAULT), 'give ' + many(count(FAULT), 'fault', 'faults') + ' an owner'),
                                   (len(doubts), 'check ' + many(len(doubts), 'doubtful close', 'doubtful closes'))) if n]
    return ', '.join(said) + '.' if said else 'nothing new for you.'


def compose(root, now, since, full, found, ownerless, counts):
    """(the message, what to keep() once it is out). `full`: the whole list, which the message names by its path. `counts`: [(words,
    number)] of what is only counted."""
    path = save(root, now, full)
    state = told(root)
    named, also, doubts, kept, unchanged = pick(found, state, since, now)
    before = (state.get('counts') or {}).get('ownerless')
    moved = 'first count' if before is None else f'{ownerless - before:+d} since the last list'
    said = [f'without an owner {ownerless} ({moved})'] + [f'{words} {number}' for words, number in counts if number]
    if unchanged:
        said.append(f'told before and unchanged {unchanged}')
    over = sum(i['key'] not in kept for i in found)
    lines = ['[from obligation safety net] Daily list: ' + _todo(named, also, doubts)]
    lines += [f"- {i['id']} | {i['line']}" for i in named]
    if also:
        lines.append('More questions: ' + ', '.join(f"{i['id']} {i['short']}" for i in also))
    if doubts:
        lines.append('Doubtful closes (open a wrong one with block <id> "<next step>"): ' + '; '.join(i['short'] for i in doubts))
    if over:
        lines.append(ob.and_more(over, str(path), 'new ones'))
    lines.append('Only counted: ' + '; '.join(said) + '.')
    if named or also:
        lines.append(f'Close: python3 ~/.agents/bin/obligations.py close <id> --evidence "<proof>" | block <id> "<next step>" --owner <terminal>, both with --root {quote(str(root))}')
    lines.append(f'The whole list: {path}')
    return '\n'.join(lines), dict(told=kept, counts=dict(ownerless=ownerless))
