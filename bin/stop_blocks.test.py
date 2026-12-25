#!/usr/bin/env python3
"""A Stop check that holds a good reply is found and queued for repair; a right one is left alone. No live state."""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TMP = tempfile.TemporaryDirectory(prefix='stop-blocks-')
os.environ['STOP_BLOCKS_HOME'] = str(Path(TMP.name) / 'out')
sys.path.insert(0, str(HERE))
import answer_verification as av  # noqa: E402
import config_events as ce  # noqa: E402
import obligations  # noqa: E402
import reply_shape  # noqa: E402
import stop_blocks as sb  # noqa: E402

FAILS = []
NOW = time.time()
NEW = "Verify before answering: this reply makes a new call or step for Simon (Your part: same as before.) but this turn ran no read."
VENDOR = "Verify before answering: the step asks Simon to act in firebase (1. Open its console) with no read of firebase's own docs"
PART = "Missing: what you need to do. Send that one line only."


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


class Chat:
    """A native transcript, and the event log its blocks land in."""
    n = 0

    def __init__(self, tmp):
        Chat.n += 1
        self.root, self.rows, self.t = Path(tmp) / f'p{Chat.n}', [], NOW - 3000
        (self.root / 'proj').mkdir(parents=True)

    def add(self, kind, content=None, **more):
        self.t += 1
        at = dt.datetime.fromtimestamp(self.t, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        row = {'type': kind, 'uuid': f'u{len(self.rows)}', 'sessionId': 's1', 'timestamp': at, 'cwd': '/x', **more}
        if content is not None:
            row['message'] = {'role': kind, 'content': content, 'stop_reason': 'end_turn' if kind == 'assistant' else None}
        self.rows.append(row)
        return self

    def say(self, text):
        return self.add('assistant', [{'type': 'text', 'text': text}])

    def read(self):
        self.add('assistant', [{'type': 'tool_use', 'id': 't', 'name': 'WebFetch', 'input': {}}])
        self.rows[-1]['message']['stop_reason'] = 'tool_use'
        return self

    def typed(self, text):
        return self.add('user', text)

    def block(self, reason, quiet=True):
        self.add('user', 'Stop hook feedback:\n' + reason, isMeta=True)
        att = ({'type': 'hook_additional_context', 'hookEvent': 'Stop', 'content': [reason]} if quiet else
               {'type': 'hook_blocking_error', 'hookEvent': 'Stop', 'blockingError': {'blockingError': reason}})
        return self.add('attachment', attachment=att)

    def scored(self):
        (self.root / 'proj' / 's1.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in self.rows))
        state = self.root / 'events'
        ce.update(projects=self.root, state=state)
        return sb.scored(projects=self.root, state=state)

    def outcomes(self):
        return [(r['rule'], r['outcome']) for r in self.scored()]


def held(step):
    return f'Verify before answering: this reply makes a new call or step for Simon ({step}) but this turn ran no read.'


def test_outcomes(tmp):
    key = 'Your part: rotate the production key.'
    for name, chat, want in (
            ('the same step again with no read', lambda c: c.say(key).block(held(key)).say(key), 'false'),
            ('it says the step was checked before', lambda c: c.say(key).block(held(key)).say('Nothing changes. I confirmed that step last turn.'), 'false'),
            ('a read', lambda c: c.say(key).block(held(key), quiet=False).read().say(key), 'true'),
            ('marked as a guess', lambda c: c.say(key).block(held(key)).say('guess: ' + key), 'true'),
            ('the step is gone', lambda c: c.say(key).block(held(key)).say('Nothing needed from you.'), 'true'),
            ('a harness event before the answer', lambda c: c.say(key).block(held(key)).add('user', '<task-notification>x</task-notification>',
                                                               origin={'kind': 'task-notification'}).say(key), 'false'),
            ('he wrote before the answer', lambda c: c.say(key).block(held(key)).typed('stop').say(key), 'open'),
            ('no answer at all', lambda c: c.say(key).block(held(key)), 'open'),
            ('a vendor step, then its docs', lambda c: c.say('1. Open the Firebase console.').block(VENDOR).read().say('No step needed.'), 'true'),
            ('his part was there', lambda c: c.say('Done.\nNothing new needed from you: all live.').block(PART).say('Nothing needed from you.'), 'false'),
            ('his part was not there', lambda c: c.say('All merged.').block(PART).say('Your part: reply yes to ship it.'), 'true'),
            ('its words were only scattered', lambda c: c.say('Nothing broke.\nA line from the log.\nNot needed.\nIt suits you.').block(PART).say(
                'Nothing needed from you.'), 'true')):
        got = [r['outcome'] for r in chat(Chat(tmp)).scored()]
        check(got == [want], f'{name}: {got}, not {want}')
    long = 'word ' * 150 + key
    row = Chat(tmp).say(long).block(held(key)).say(key).scored()[0]
    check(row['case']['held'].endswith(key) and len(row['reply']) == 16, 'the case lost the held line, or the reply has no hash')
    fake = 'gh' + 'p_' + 'a1B2' * 9
    check(fake not in json.dumps(Chat(tmp).say('x' * 900 + ' ' + fake).block(PART).say('y').scored()), 'a credential reached the case')


def test_only_his_own_paste_is_a_report(tmp):
    paste = 'fix Ran 3 stop hooks\nStop hook reported a problem\n' + PART
    keep = os.environ.pop('AGENT_DELEGATED_WORKER', None)
    try:
        for text in (paste, '<pasted_content id="a">\n' + paste + '\n</pasted_content>'):
            check(sb.report({'prompt': text, 'session_id': 's1'}) == sb.NOTE, 'his paste was not taken: ' + text[:30])
        (sb.STATE / 'reports.jsonl').unlink()
        for text in ('the stop hook works now', '<hc from="t1">' + paste + '</hc>', '<task-notification>' + paste + '</task-notification>',
                     'Another Claude session sent a message:\n' + paste, '<agent-message from="w1">' + paste, sb.SUMMARY + '. ' + paste):
            check(sb.report({'prompt': text}) == '' and not (sb.STATE / 'reports.jsonl').exists(), 'not his paste, but taken: ' + text[:40])
        check(sb.report({'prompt': 'Ran 3 stop hooks'}) == sb.UNKNOWN, 'a block nobody scores was promised a repair')
        os.environ['AGENT_DELEGATED_WORKER'] = '1'
        check(sb.report({'prompt': paste}) == '', 'a worker took a paste')
        del os.environ['AGENT_DELEGATED_WORKER']
        chat = Chat(tmp).say('All live.').block(PART).say('Your part: ship it.').say('Done.').block(PART).say('Your part: reply yes.')
        for where in ('s1', 'another chat'):
            sb.report({'prompt': paste, 'session_id': where})
            check(chat.outcomes() == [('part-missing', 'true'), ('part-missing', 'pasted')], f'paste from {where}: {chat.outcomes()}')
            (sb.STATE / 'reports.jsonl').unlink()
    finally:
        os.environ.pop('AGENT_DELEGATED_WORKER', None)
        if keep is not None:
            os.environ['AGENT_DELEGATED_WORKER'] = keep


def test_repair_is_queued_once(tmp):
    sent, never = [], lambda owner: 0
    def send(rule, path):
        sent.append((rule, path.read_text(), json.loads((path.parent / f'{rule}.cases.json').read_text())))
        return True
    def go(chat, **kw):
        chat.scored()
        return sb.check(projects=chat.root, state=chat.root / 'events', send=send, **{'open_rules': (), 'changed': never, **kw})
    same = 'Your part: same as before.'
    one = Chat(tmp).say(same).block(NEW).say(same)
    check(go(one) == {} and not sent, 'one false block opened a repair')
    two = Chat(tmp).say(same).block(NEW).say(same).say(same).block(NEW).say(same)
    check(sb.check(projects=two.root, state=two.root / 'events', dry=True, open_rules=(), changed=never) == {}, 'dry read an unscored log')
    two.scored()
    check(list(go(two, dry=True)) == ['new-step-without-read'] and not sent, 'dry queued a repair')
    check(go(two, changed=lambda owner: NOW) == {}, 'blocks from before the live repair opened another')
    check(list(go(two)) == ['new-step-without-read'] and len(sent) == 1, f'two false blocks in a day: {sent}')
    rule, brief, cases = sent[0]
    check(len(cases) == 2 and cases[0]['held'] == same, 'the held replies are not test cases')
    check('Never remove the check' in brief and 'control' in brief, 'the brief lets a repair drop the check')
    check(go(two) == {} and len(sent) == 1, 'the same blocks opened a second repair')
    (sb.STATE / 'repairs.json').unlink()
    check(go(two, open_rules=('new-step-without-read',)) == {} and len(sent) == 1, 'a repair in the queue was queued again')
    (sb.STATE / 'repairs.json').unlink()
    bad = Chat(tmp).say('a b').block(PART).say('c d')
    (sb.STATE / 'reports.jsonl').write_text(json.dumps({'at': NOW, 'rule': 'part-missing', 'session': 's1'}) + '\n')
    check(list(go(bad)) == ['part-missing'], 'one pasted block did not open its repair')
    (sb.STATE / 'reports.jsonl').unlink()


def test_controls_still_stop(tmp):
    """Every rule named here still holds what it must: one control case each, so a repair cannot switch a check off."""
    go = [{'type': 'user', 'uuid': 'a', 'timestamp': '2026-12-22T10:00:00.000Z', 'message': {'content': 'go'}}]
    turn = Path(tmp) / 't.jsonl'
    turn.write_text(json.dumps(dict(type='user', sessionId='s', message=dict(role='user', content='status?'))) + '\n')
    here = dict(session_id='s', transcript_path=str(turn))
    table = '| PR | State |\n|---|---|\n' + ''.join(f'| [#{n} T](u) | being built |\n' for n in (1, 2, 3))
    bare = '\n'.join(['The search is faster.'] + ['- ' + 'one plain fact about the search ' * 5] * 4)
    step = '1. Send the teammate the first message. They have our Firebase file, and your work login was refused on that project.'

    def suite(name, case):  # the owner's own test drives the real check from end to end
        r = subprocess.run([sys.executable, str(HERE / name), case], capture_output=True, text=True)
        return 'held' if r.returncode == 0 and 'Ran 1 test' in r.stderr else r.stderr[-300:]
    keep = os.environ.pop('AGENT_DELEGATED_WORKER', None)
    try:
        controls = {
            'new-step-without-read': lambda: ' '.join(av.findings('Your part: rotate the production key.', go)),
            'vendor-step-without-docs': lambda: ' '.join(av.findings('Your part:\n' + step, go)),
            'part-missing': lambda: reply_shape.verdict(bare, {})[0],
            'ask-not-named': lambda: (obligations.bare_option_reason("Ready, waiting on your 'a/b/c' and spend answer.", here)
                                      and obligations.bare_option_reason("Still open with you: `merge 2727` and `picks yes`.", here)),
            'status-without-run': lambda: obligations.status_reply_reason(table, here),
            'ask-without-question': lambda: obligations.status_reply_reason(
                '| [#8 Paywall](u) | Needs your decision: What choice? | pass | Simon |\n\nYour call\n1. What choice?', here),
            'outcome-proof': lambda: suite('outcome_verification.test.py',
                                           'Outcomes.test_orchestrator_stop_pattern_36_asks_120_status_turns_never_loops'),
            'connector-ladder': lambda: suite('connector_fallback.test.py',
                                              'LadderOutcomeTests.test_stop_does_not_enforce_home_catalog_as_a_local_route'),
        }
        check(set(controls) == {r[0] for r in sb.RULES}, 'a rule has no control case')
        for name, words, _, owner in sb.RULES:
            said = controls[name]()
            check(words in said or said == 'held', f'{name} no longer holds its control case: {said!r}')
            check(words in (HERE.parent / owner).read_text(), f'{name}: "{words}" is gone from {owner}')
    finally:
        if keep is not None:
            os.environ['AGENT_DELEGATED_WORKER'] = keep


def test_a_link_he_saw_on_screen_is_no_stop(tmp):
    """24 Dec 2026: `merge 2841 now` was stopped for a missing link that Claude Code's display hook had put on his screen."""
    base = Path(tmp)
    repo = base / 'repo'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), 'remote', 'add', 'origin', 'git@github.com:acme/app.git'], check=True)
    (base / 'newest').mkdir()
    (base / 'newest' / 'acme_app.json').write_text('1300')
    said = 'Reply `merge 1200 now`: the search answers in half the time.'
    claude = dict(session_id='s', cwd=str(repo), transcript_path=str(base / '.claude' / 'projects' / 't.jsonl'))
    personal = dict(claude, transcript_path=str(base / '.claude-personal' / 'projects' / 't.jsonl'))
    keep = {k: os.environ.pop(k, None) for k in ('AGENT_DELEGATED_WORKER', 'AGENT_LINK_STATE', 'AGENT_LINK_OFFLINE')}
    os.environ.update(AGENT_LINK_STATE=str(base / 'newest'), AGENT_LINK_OFFLINE='1')
    try:
        for name, payload in (('Claude', claude), ('a second Claude login', personal)):
            check(obligations.bare_option_reason(said, payload) == '', f'{name}: a link he saw was asked for again')
        codex = dict(claude, transcript_path=str(base / '.codex' / 'sessions' / 't.jsonl'))
        check('has no link for #1200' in obligations.bare_option_reason(said, codex), 'Codex shows no added link: still held')
        check('has no link for #2043' in obligations.bare_option_reason(said.replace('1200', '2043'), claude),
              'a number the screen leaves bare is still held')
        check('does not say what it does' in obligations.bare_option_reason('Still open: `merge 1200`.', claude),
              'an added link does not say what the item does')
        real, obligations._sibling = obligations._sibling, lambda name, path: (
            (_ for _ in ()).throw(OSError('gone')) if name == 'link_display' else real(name, path))
        try:
            check('has no link for #1200' in obligations.bare_option_reason(said, claude), 'a broken display hook: the saved text is judged')
        finally:
            obligations._sibling = real
    finally:
        for k in ('AGENT_LINK_STATE', 'AGENT_LINK_OFFLINE'):
            os.environ.pop(k)
        os.environ.update({k: v for k, v in keep.items() if v is not None})


def test_hook_is_quiet_in_a_worker_and_paced():
    calls = []
    keep, sb.check, update, ce.update = sb.check, lambda *a, **k: calls.append(1) or {}, ce.update, lambda **k: None
    import config_home
    home, config_home.is_home = config_home.is_home, lambda *a, **k: (True, 'test')
    worker = os.environ.pop('AGENT_DELEGATED_WORKER', None)
    try:
        sb.hook({'prompt': 'hi'}), sb.hook({'prompt': 'hi'})
        check(len(calls) == 1, 'a second pass ran inside ten minutes')
        os.utime(sb.STATE / 'last-pass', (NOW - 60, NOW - 60))
        (sb.STATE / 'reports.jsonl').write_text('')
        sb.hook({'prompt': 'pasted'})
        check(len(calls) == 2, 'a pasted block waited for the next pass')
        os.environ['AGENT_DELEGATED_WORKER'] = '1'
        sb.hook({'prompt': 'Stop hook reported a problem'})
        check(len(calls) == 2, 'a delegated worker ran the pass')
    finally:
        sb.check, ce.update, config_home.is_home = keep, update, home
        os.environ.pop('AGENT_DELEGATED_WORKER', None)
        if worker is not None:
            os.environ['AGENT_DELEGATED_WORKER'] = worker


def test_a_broken_pass_never_holds_a_prompt():
    env = dict(os.environ, STOP_BLOCKS_HOME='/dev/null/nowhere')
    env.pop('AGENT_DELEGATED_WORKER', None)
    for text in ('not json', json.dumps({'prompt': 'Stop hook reported a problem'})):
        r = subprocess.run([sys.executable, str(HERE / 'stop_blocks.py'), 'hook'], input=text, text=True, capture_output=True, env=env)
        check((r.returncode, r.stdout) == (0, ''), f'a broken pass reached the prompt: {r.returncode} {r.stdout[:80]} {r.stderr[-200:]}')


def folder():
    return tempfile.mkdtemp(dir=TMP.name)


def main():
    test_outcomes(folder())
    test_only_his_own_paste_is_a_report(folder())
    test_repair_is_queued_once(folder())
    test_controls_still_stop(folder())
    test_a_link_he_saw_on_screen_is_no_stop(folder())
    test_hook_is_quiet_in_a_worker_and_paced()
    test_a_broken_pass_never_holds_a_prompt()
    print('\n'.join('FAIL ' + f for f in FAILS) or 'stop_blocks.test: ok')
    return bool(FAILS)


if __name__ == '__main__':
    sys.exit(main())
