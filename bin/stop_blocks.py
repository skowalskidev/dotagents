#!/usr/bin/env python3
"""Find Stop checks that hold a reply for nothing, and queue their repair before Simon has to paste one.

  stop_blocks.py check [--hours 24] [--dry]   score the logged Stop blocks; queue a repair for each rule that is due
  stop_blocks.py list [--hours 24] [--json]   every scored block: rule, reply hash, outcome
  stop_blocks.py hook                         the background prompt handler (contracts/prompt_hooks.json)

WHY: on 2026-12-22 Simon pasted a "Stop hook reported a problem" at least four times before anyone repaired the rule.
Every block was already in the event log (bin/config_events.py, kind hook_block, event Stop), with no outcome beside it.

OUTCOME of a block, from what the agent did next in the same transcript. Doubt counts as true, so a good check is
never sent for repair on a guess:
  false    a rule that asks for a read: no tool ran, and the next reply still makes the held step, unmarked by `guess:`,
           or says it was checked before.
           A rule that asks for words: every line of the next reply was already one line of the held reply.
  pasted   Simon pasted the block back, in any chat. That is a report on its own: one is enough.
  true     the agent read something, withdrew or marked the step, or added what was missing.
  open     no reply after it yet.
A rule is due at FALSE_PER_DAY false blocks in a day, or one pasted. Blocks from before the rule's own file last changed
on main do not count: that repair is already live. The repair is ONE queue row per rule (label fix-stop-rule-<rule>), so
nothing is launched twice, and its brief carries the held replies as test cases.
Only an unanswered native human input can hold Stop. Retired writing/advice rules are no longer active rows.
The background pass also counts every native Stop hold by reason for the daily acceptance signal.
Reply text stays in state/stop-blocks/ (untracked, credentials masked). A failure here never holds a prompt or a reply.
"""
# mainstream: the alert-quality practice of the Google SRE Workbook (precision of an alert,
# https://sre.google/workbook/alerting-on-slos/); no package scores Claude Code Stop hooks.
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config_events  # noqa: E402
import typed_messages  # noqa: E402

HERE = Path(__file__).resolve().parent
LIVE = Path(os.environ.get('AGENTS_HOME') or Path.home() / '.agents')
STATE = Path(os.environ.get('STOP_BLOCKS_HOME') or LIVE / 'state' / 'stop-blocks')
FALSE_PER_DAY = 2
SAME_STEP = 0.6     # share of the held step's words the next reply must still hold
EVERY_S = 600        # one background pass per ten minutes; a pasted block runs at once
BEFORE, AFTER = 400_000, 3_000_000  # bytes of transcript read around a block

# rule, the words its message holds, what it asks for, the file that owns it
RULES = (
    ('unanswered-human-input', 'Reply to Simon’s message', 'words', 'bin/obligations.py'),
)

SUMMARY = 'This session is being continued from a previous conversation'
PASTE = re.compile(r'stop hooks?\s+reported a problem|\bran \d+ stop hooks?\b', re.I)
STANDS = re.compile(r"\bnothing (?:has )?change[sd]\b|\b(?:hasn't changed|unchanged|same as before)\b|"
                    r'\b(?:checked|confirmed|verified|read)\b.{0,40}\b(?:last turn|earlier|before|already)\b', re.I)
NOTE = ('STOP BLOCK REPORT: Simon pasted a Stop check back. It is logged, and bin/stop_blocks.py queues its repair. Give '
        'it one line and go on with his work; do not repair it here. Anything else he wrote is still his ask.')
UNKNOWN = ('STOP BLOCK REPORT: Simon pasted a Stop check back, and bin/stop_blocks.py does not know this one, so nothing is '
           'queued. Hand it to the config session (or queue it with machine_allocator.py park) with his paste, in one '
           'line to him, and go on with his work.')


def rule_of(text):
    return next((r for r in RULES if r[1] in (text or '')), None)


def _words(text):
    return {w.strip('.:/-') for w in re.findall(r"[\w#$%.:/-]+", (text or '').lower())} - {''}


def _text(entry):
    content = (entry.get('message') or {}).get('content')
    if isinstance(content, str):
        return content
    return '\n'.join(b.get('text') or '' for b in content or [] if isinstance(b, dict) and b.get('type') == 'text')


def _entries(blob):
    for line in blob.split(b'\n'):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and not entry.get('isSidechain'):
            yield entry


def pasted(text):
    """Simon's own paste of a Stop block. An agent's message, a harness event or a summary that quotes one is not his."""
    text = typed_messages.SYSTEM_BLOCK_RE.sub('', text or '').strip()
    if re.search(r'<hc from=|<agent-message\b', text) or typed_messages.PEER_OPENER_RE.match(text) or text.startswith(SUMMARY):
        return False
    return bool(PASTE.search(text))


def report(payload):
    """In the prompt path: keep his paste for the background pass, and say what happens with it ('' when none)."""
    text = payload.get('prompt') or ''
    if os.environ.get('AGENT_DELEGATED_WORKER') == '1' or not pasted(text):
        return ''
    rules = [r[0] for r in RULES if r[1].lower() in text.lower()]
    if not rules:
        return UNKNOWN
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(STATE / 'reports.jsonl', 'a') as f:
        for rule in rules:
            f.write(json.dumps({'at': time.time(), 'rule': rule, 'session': payload.get('session_id')}) + '\n')
    return NOTE


def reports(since):
    try:
        rows = [json.loads(line) for line in (STATE / 'reports.jsonl').read_text().splitlines()]
    except (OSError, ValueError):
        return []
    return [r for r in rows if r['at'] >= since]


def around(path, offset):
    """(held reply, tools used before the next reply, next reply or '')."""
    with open(path, 'rb') as f:
        f.seek(max(0, offset - BEFORE))
        before, after = f.read(min(offset, BEFORE)), f.read(AFTER).split(b'\n', 1)[-1]  # after the block's own line
    held = ''
    for e in _entries(before):
        if e.get('type') == 'assistant' and _text(e).strip():
            held = _text(e)
    tools = 0
    for e in _entries(after):
        if e.get('type') == 'assistant':
            content = (e.get('message') or {}).get('content') or []
            tools += sum(isinstance(b, dict) and b.get('type') == 'tool_use' for b in content)
            if (e.get('message') or {}).get('stop_reason') == 'end_turn' and _text(e).strip():
                return held, tools, _text(e)
        elif e.get('type') == 'user' and not e.get('isMeta') and typed_messages.typed_origin(e) and _text(e).strip():
            break  # he wrote before the agent answered the block: nothing to score
    return held, tools, ''


def outcome(rule, reason, held, tools, reply):
    if not reply:
        return 'open'
    if rule[2] == 'read':
        if tools or re.search(r'\bguess:', reply, re.I):
            return 'true'
        quoted = re.search(re.escape(rule[1]) + r'[^(]{0,40}\((.+?)\)(?: but this| with no|$)', reason or '', re.S)
        step = _words(quoted.group(1)) if quoted else set()
        return 'false' if STANDS.search(reply) or len(step & _words(reply)) >= SAME_STEP * len(step) else 'true'
    lines = [_words(line) for line in held.splitlines()]
    return 'false' if all(any(_words(new) <= old for old in lines) for new in reply.splitlines() if _words(new)) else 'true'


def scored(hours=24, projects=None, state=None, now=None):
    now = now or time.time()
    root, rows = Path(projects or config_events.PROJECTS), []
    for e in config_events.query(('hook_block',), now - hours * 3600, state):
        rule = rule_of(e.get('reason')) if e.get('hook_event') == 'Stop' else None
        if not rule:
            continue
        ref = e.get('source_ref') or {}
        try:
            held, tools, reply = around(root / ref['file'], int(ref['offset']))
        except (OSError, KeyError, TypeError, ValueError):
            continue
        rows.append({'at': config_events.parse_ts(e.get('ts') or '') or 0, 'rule': rule[0], 'owner': rule[3],
                     'reply': hashlib.sha256(held.encode()).hexdigest()[:16], 'outcome': outcome(rule, e.get('reason'), held, tools, reply),
                     'session': e.get('session_id'), 'source': ref,
                     'case': {'reason': e.get('reason'), 'held': config_events.scrub(held, limit=6000),
                              'next': config_events.scrub(reply, limit=2000), 'tools_between': tools}})
    rows.sort(key=lambda r: r['at'])
    for said in reports(now - hours * 3600):  # his paste is about the rule's newest block, in his chat if it has one
        mine = [r for r in rows if r['rule'] == said['rule'] and r['at'] <= said['at']]
        mine = [r for r in mine if r['session'] == said['session']] or mine
        if mine:
            mine[-1]['outcome'] = 'pasted'
    return rows


def owner_changed(owner, repo=None):
    """When main last changed this rule's own file; 0 for obligations.py, which changes daily for other reasons."""
    if owner == 'bin/obligations.py':
        return 0
    r = subprocess.run(['git', '-C', str(repo or LIVE), 'log', '-1', '--format=%ct', '--', owner],
                       capture_output=True, text=True, timeout=10)
    return int(r.stdout.strip() or 0) if r.returncode == 0 else 0


def _load(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _save(path, value):
    import atomic_file
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps(value, indent=1) + '\n')


def due(rows, seen, changed=owner_changed):
    """{rule: its false blocks} for each rule a repair is due for."""
    out = {}
    for name, _, _, owner in RULES:
        bad = [r for r in rows if r['rule'] == name and r['outcome'] in ('false', 'pasted') and r['at'] > seen.get(name, 0)]
        if not bad:
            continue
        since = changed(owner)
        bad = [r for r in bad if r['at'] > since]
        if len(bad) >= FALSE_PER_DAY or any(r['outcome'] == 'pasted' for r in bad):
            out[name] = bad
    return out


def brief(rule, bad, folder):
    name, words, _, owner = next(r for r in RULES if r[0] == rule)
    path = folder / f'{name}.brief.md'
    cases = folder / f'{name}.cases.json'
    _save(cases, [dict(r['case'], outcome=r['outcome'], reply=r['reply'], at=r['at']) for r in bad])
    path.write_text(f"""# Repair the Stop check "{name}": it held {len(bad)} replies for nothing

Own-config repair in ~/.agents, through /sk:agent-config-update. Simon asked for this on 2026-12-22: a false Stop block
is found and repaired without him pasting it.

- The check: `{owner}`, the message holding "{words}".
- The held replies, with what the agent did next: `{cases}`. Read each one first and say whether the block was right.
- If every block was right, change nothing: report that, and why it looked false.
- Otherwise narrow the match so these replies pass. Add each false one as a test case that must pass, and keep a control
  case beside it that must still be held (a verified native human input with no final reply).
- Keep the sole unanswered-input rule. Writing shape, links, completion claims and operational advice never hold Stop.
  The two retained evidence findings are silent next-turn records, not controls that must hold. Send an unresolved
  change of that policy to the config lead with the case and the behaviour before and after.
- The replies are private: put a made-up reply of the same shape in the test, never his text, names or numbers.
- Land it on its own, then report one line: the rule, the cases, the commit.
""")
    return path


def queue(rule, path, run=subprocess.run):
    r = run([sys.executable, str(HERE / 'machine_allocator.py'), 'park', '--label', f'fix-stop-rule-{rule}', '--state',
             'queued', '--priority', 'high', '--boundary', 'personal', '--cwd', str(LIVE), '--brief',
             f'Read and do the brief in {path}'], capture_output=True, text=True, timeout=30)
    return r.returncode == 0


def queued_rules():
    import machine_allocator
    return {str(r.get('label'))[len('fix-stop-rule-'):] for r in machine_allocator.read_parked()
            if str(r.get('label')).startswith('fix-stop-rule-')}


def daily_counts(now=None, state=None, extracted=None):
    """One completed Claude day after this machine first ran the change; missing input is unknown."""
    now = time.time() if now is None else now
    try:
        clock = STATE/'daily.json'
        if not clock.exists():
            _save(clock, dict(first_run=now, last_day=''))
            return None
        seen = json.loads(clock.read_text())
        first = float(seen['first_run'])
        if not isinstance(extracted, dict) or extracted.get('complete') is not True or extracted.get('skipped'):
            return None
        logs = Path(state or config_events.STATE)
        if not any(p.is_file() and p.stat().st_size for p in logs.glob('events-*.jsonl')):
            return None
        prior = datetime.date.fromisoformat(seen['last_day']) if seen.get('last_day') else datetime.date.fromtimestamp(first)
        start = lambda date: time.mktime(date.timetuple())
        date, today = prior + datetime.timedelta(days=1), datetime.date.fromtimestamp(now)
        if date >= today:
            return None
        rows = [(config_events.parse_ts(row.get('ts') or '') or 0, row) for row in config_events.query(None, start(date), state) if row.get('kind')]
        while date < today:  # a day with no readable event stays unknown and never holds up the days after it
            midnight, ended = start(date), start(date + datetime.timedelta(days=1))
            dated = [row for at, row in rows if first <= midnight <= at < ended]
            if dated:
                break
            date += datetime.timedelta(days=1)
        else:
            return None
        day = date.isoformat()
        events = [row for row in dated if row.get('kind') == 'hook_block' and row.get('hook_event') == 'Stop']
        counts = {}
        for row in events:
            rule = rule_of(row.get('reason'))
            reason = rule[0] if rule else str(row.get('component') or 'other')
            counts[reason] = counts.get(reason, 0) + 1
        result = dict(day=day, complete=True, after_change=True, held=len(events), by_reason=counts)
        import orchestrator_log
        orchestrator_log._append([dict(t='stop-daily', at=orchestrator_log._now(), epoch=now, **result)], orchestrator_log.log_path())
        _save(clock, dict(seen, last_day=day))
        return result
    except Exception:
        return None


def check(hours=24, dry=False, projects=None, state=None, now=None, changed=owner_changed, open_rules=None, send=queue, extracted=None):
    """Score, record, and queue what is due. Returns {rule: false blocks} it queued (or would, with dry)."""
    now = now or time.time()
    if not dry:
        import fcntl
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = open(STATE / 'check.lock', 'a')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {}  # another session's pass is scoring the same blocks
        daily_counts(now, state, extracted)
    rows, seen = scored(hours, projects, state, now), _load(STATE / 'repairs.json')
    waiting = queued_rules() if open_rules is None else set(open_rules)
    for rule in waiting:  # a repair is under way: blocks until it ends belong to it
        seen[rule] = now
    out = due(rows, seen, changed)
    if dry:
        return out
    _save(STATE / 'blocks.json', [{k: v for k, v in r.items() if k != 'case'} for r in rows])
    for rule, bad in list(out.items()):
        if send(rule, brief(rule, bad, STATE)):
            seen[rule] = now
        else:
            out.pop(rule)
    _save(STATE / 'repairs.json', seen)
    return out


def hook(payload):
    """Background pass at a prompt: at once when he pasted a block, else at most every EVERY_S."""
    if os.environ.get('AGENT_DELEGATED_WORKER') == '1':
        return {}
    import config_home
    stamp = STATE / 'last-pass'
    fresh = stamp.exists() and time.time() - stamp.stat().st_mtime < EVERY_S
    told = STATE / 'reports.jsonl'
    if fresh and told.exists() and told.stat().st_mtime > stamp.stat().st_mtime:
        fresh = False  # he pasted one since the last pass
    if fresh or not config_home.is_home()[0]:
        return {}
    stamp.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp.touch()
    extracted = config_events.update(budget_s=15)
    return check(extracted=extracted)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('check', 'list'):
        p = sub.add_parser(name)
        p.add_argument('--hours', type=float, default=24)
        p.add_argument('--dry' if name == 'check' else '--json', action='store_true')
    sub.add_parser('hook')
    a = ap.parse_args(argv)
    if a.cmd == 'hook':
        try:
            hook(json.load(sys.stdin))
        except Exception:  # noqa: BLE001 - config_health.py reads the log on its own pass; a prompt never waits on this
            pass
        return 0
    if a.cmd == 'check':
        for rule, bad in check(a.hours, a.dry).items():
            print(f"{'due' if a.dry else 'queued'} fix-stop-rule-{rule}: {len(bad)} false")
        return 0
    rows = scored(a.hours)
    if a.json:
        print(json.dumps([{k: v for k, v in r.items() if k != 'case'} for r in rows]))
    else:
        for r in rows:
            print(time.strftime('%d %b %H:%M', time.localtime(r['at'])), r['outcome'].ljust(6), r['rule'], r['reply'], str(r['session'])[:8])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
