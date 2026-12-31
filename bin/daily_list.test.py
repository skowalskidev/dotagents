#!/usr/bin/env python3
"""Tests for bin/daily_list.py and the questions a newer one replaces (bin/asked_questions.py): the message holds what is new and needs
its reader, the whole list stands in a file, and nothing he typed is ever closed by a replacement."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HOME = tempfile.TemporaryDirectory(prefix='daily-list-state-')  # never this machine's lists, chats or journals
for _name in ('CLAUDE_PROJECTS_DIR', 'CODEX_HOME', 'WORKER_LIVENESS_STATE', 'AGENT_PROMPT_STATE', 'AGENT_QUESTIONS_DIR'):
    os.environ[_name] = str(Path(HOME.name) / _name.lower())
    os.makedirs(os.environ[_name], exist_ok=True)
os.environ.update(AGENT_OBLIGATION_EVENTS=str(Path(HOME.name) / 'state' / 'events.jsonl'), AGENT_ORCHESTRATOR_LOG=str(Path(HOME.name) / 'log.jsonl'),
                  AGENT_OUTCOME_STATE=str(Path(HOME.name) / 'outcomes.json'), DECISION_LEDGER_HOME=str(Path(HOME.name) / 'state'),
                  AGENT_MACHINE_HEALTH='off', AGENT_DELEGATED_WORKER='0', OBLIGATIONS_PR_STATES='{}', OBLIGATIONS_LIVE='')
os.environ.pop('HC_TERMINAL_ID', None)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import asked_questions as aq  # noqa: E402
import daily_list  # noqa: E402
import obligations as ob  # noqa: E402

DAY = 86400
AT = time.mktime((2026, 12, 20, 12, 0, 0, 0, 0, -1))


class Ledger(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        (self.root / ob.STORE).parent.mkdir(parents=True, exist_ok=True)
        (self.root / ob.STORE).write_text('')
        for p in (patch.object(aq, 'keep', lambda *_a, **_k: (0, 0, [])), patch.object(ob, 'live_terminals', return_value=None)):
            p.start()
            self.addCleanup(p.stop)

    def add(self, ident, **more):
        ob.store_add(self.root, dict(dict(t='open', id=ident, session='s', owner='orchestrator', pr='', ts=AT - 2 * DAY), **more))

    def question(self, ident, words, text, ts=AT - DAY, prs=(), **more):
        self.add(ident, ts=ts, source=aq.SOURCE, owner='simon', prs=list(prs), reply_words=words, question=text,
                 item=('only he can' if more.get('act') else ' / '.join(words)) + ': ' + text, next=aq.NEXT, **more)

    def states(self, *ids):
        rows = ob.store_state(self.root)[0]
        return [rows[i]['state'] for i in ids]

    def send(self, at=AT, answer=True):
        sent = []
        ob.typed_daily(self.root, lambda _root, text: sent.append(text) or answer, at)
        return sent[0] if sent else ''

    @staticmethod
    def whole(message):
        return Path(message.rsplit('The whole list: ', 1)[1])


class Message(Ledger):
    def test_many_rows_make_a_short_message_and_the_file_holds_them_all(self):
        for n in range(90):
            self.add(f'typed-{n:02}', source='request', item=f'add the button number {n}', next=ob.TYPED_NEXT, ts=AT - 2 * DAY + n)
            self.question(f'q{n:02}', [f'shed {n} yes', f'shed {n} no'], f'Should I paint shed {n}?', ts=AT - DAY - 100 + n)
        self.question('a1', [], 'put the key in at 15:00 on 20 Dec', act=True, ts=AT - 2 * DAY)
        message = self.send()
        lines = message.split('\n')
        self.assertLessEqual(len(lines), 20, message)
        self.assertLess(len(message), 6000)
        self.assertIn('see to 1 step of his today', lines[0])
        self.assertTrue(lines[1].startswith('- a1 | his step, today 15:00 | put the key in'), lines[1])
        self.assertIn('typed-00', message, 'what nobody carries comes before the questions')
        self.assertRegex(message, r'and \d+ more new ones, in /')
        path = self.whole(message)
        text = path.read_text()
        for n in range(90):
            self.assertIn(f'typed-{n:02} ', text)
            self.assertIn(f'q{n:02} ', text)
        self.assertEqual((path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777), (0o600, 0o700))

    def test_a_question_is_named_after_a_day_without_an_answer_and_a_step_of_today_at_once(self):
        self.question('fresh', ['bench yes', 'bench no'], 'Should I buy the bench?', ts=AT - DAY + 60)
        self.question('waited', ['shed yes', 'shed no'], 'Should I paint the shed?', ts=AT - DAY - 60)
        self.question('today', [], 'put the key in at 15:00 on 20 Dec', act=True, ts=AT - 60)
        first = self.send()
        self.assertIn('- waited |', first)
        self.assertIn('- today | his step, today 15:00', first)
        self.assertNotIn('fresh', first.rsplit('The whole list: ', 1)[0])
        self.assertIn('questions open to him 3', first)
        self.assertIn('fresh |', self.whole(first).read_text())
        self.assertIn('- fresh |', self.send(AT + DAY + 60), 'a day without an answer')

    def test_the_first_list_names_what_came_due_after_the_last_one_of_the_old_program(self):
        ob.store_add(self.root, dict(t='typed-list', ts=AT - DAY - 100, count=1))
        self.add('typed', source='request', item='make the export faster', next=ob.TYPED_NEXT, ts=AT - DAY - 200)
        self.question('q1', ['bench yes', 'bench no'], 'Should I buy the bench?', ts=AT - DAY - 200)
        message = self.send()
        self.assertIn('- typed |', message, 'a day old only since that list')
        self.assertIn('- q1 |', message)

    def test_what_was_told_is_only_counted_and_one_nobody_carries_comes_back_once(self):
        self.add('typed', source='request', item='make the export faster', next=ob.TYPED_NEXT)
        self.question('q1', ['bench yes', 'bench no'], 'Should I buy the bench?')
        first = self.send()
        self.assertIn('- typed |', first)
        self.assertIn('- q1 |', first)
        second = self.send(AT + DAY + 60)
        self.assertNotIn('- typed |', second)
        self.assertNotIn('q1', second.rsplit('The whole list', 1)[0])
        self.assertIn('nothing new for you', second)
        self.assertIn('told before and unchanged 2', second)
        self.assertIn('typed ', self.whole(second).read_text())
        third, fourth, fifth = (self.send(AT + n * DAY + n * 60) for n in (2, 3, 4))
        self.assertEqual(['- typed |' in m for m in (third, fourth, fifth)], [False, True, False], 'once, on the third day')

    def test_the_number_without_an_owner_shows_its_change(self):
        part = dict(source='request', next=ob.TYPED_NEXT, part=1, owner='orchestrator', source_message=dict(session='s', at=AT - 3 * DAY, key='k', transcript=''))
        self.add('p-1', item='an ask', **part)
        self.assertIn('without an owner 1 (first count)', self.send())
        self.add('p-2', item='another ask', **part)
        self.assertIn('without an owner 2 (+1 since the last list)', self.send(AT + DAY + 60))

    def test_a_list_nothing_was_typed_of_has_told_nothing(self):
        self.question('q1', ['bench yes', 'bench no'], 'Should I buy the bench?')
        self.assertIn('- q1 |', self.send(answer=False))
        self.assertIn('- q1 |', self.send(AT + 300), 'still new at the next pass')

    def test_a_message_that_shows_no_receipt_is_looked_up_by_the_same_text(self):
        self.question('q1', ['bench yes', 'bench no'], 'Should I buy the bench?')
        first = self.send(answer='pending')
        self.add('typed', source='request', item='make the export faster', next=ob.TYPED_NEXT)
        self.assertEqual(self.send(AT + 300), first)

    def test_old_lists_are_thrown_away_after_two_weeks(self):
        old = daily_list.save(self.root, AT, 'old')
        os.utime(old, (AT, AT))
        new = daily_list.save(self.root, AT + 15 * DAY, 'new')
        self.assertEqual((old.exists(), new.exists()), (False, True))


class Doubtful(Ledger):
    def close(self, ident, evidence, session='s', states=None, **more):
        self.add(ident, source='request', item=f'the ask of {ident}', next=ob.TYPED_NEXT, part=1,
                 source_message=dict(session='s', at=AT - 3 * DAY, key='k', transcript=''))
        ob.store_add(self.root, dict(t='close', id=ident, ts=AT - 60, evidence=evidence, reason=evidence, shows=evidence, session=session, **more))

    def test_only_what_cannot_be_checked_or_is_not_in_is_named(self):
        for ident, evidence, more in (('merged', '#4100 merged', {}), ('open-pr', 'built in #4200', {}), ('said-closed', 'Read PR #4300: closed unmerged on his word', {}),
                                      ('silent-closed', 'done in #4300', {}), ('bare', 'done', dict(no_proof=True)), ('own-word', 'it is written where agents read it', {}),
                                      ('other-word', 'it is written where agents read it', dict(session='reviewer')), ('link', 'see https://example.test/x', {}),
                                      ('gone-file', 'read in ~/no/such/file.md', {})):
            self.close(ident, evidence, **more)
        states = json.dumps({'4100': 'MERGED', '4200': 'OPEN', '4300': 'CLOSED'})
        with patch.dict(os.environ, OBLIGATIONS_PR_STATES=states):
            rows = [r for r in ob.store_state(self.root)[0].values()]
            named = {r['id'] for r, _ in daily_list.doubtful(self.root, rows)}
            message = self.send()
        self.assertEqual(named, {'open-pr', 'silent-closed', 'bare', 'own-word', 'gone-file'})
        self.assertIn('check 5 doubtful closes', message)
        self.assertIn('names #4200, which is not merged', message)
        self.assertNotIn('said-closed', message)


class Replaced(Ledger):
    def close_replaced(self):
        return aq.close_replaced(self.root, AT)

    def test_a_longer_merge_line_and_a_new_sum_replace_the_older_question(self):
        self.question('one', ['merge 4100', 'hold 4100'], 'May we merge the bar?', prs=['4100'])
        self.question('both', ['merge 4100 4200'], 'May we merge the bar and then the menu?', ts=AT - 100, prs=['4100', '4200'])
        self.question('refund-old', ['refund $12'], 'May we refund $12 to the member who paid twice?')
        self.question('refund-new', ['refund $18'], 'May we refund $18 to the member who paid twice?', ts=AT - 100)
        self.assertEqual(self.close_replaced(), 2)
        self.assertEqual(self.states('one', 'both', 'refund-old', 'refund-new'), ['withdrawn', 'open', 'withdrawn', 'open'])
        self.assertIn('replaced by both', ob.store_state(self.root)[0]['one']['evidence'])
        self.assertEqual(self.close_replaced(), 0, 'once')

    def test_two_questions_stay_two_and_a_doubt_is_only_marked(self):
        pairs = (('merge or text', (['merge 4100'], 'May we merge the bar?', ['4100']), (['short text', 'long text'], 'Which text for the bar?', ['4100']), -1),
                 ('two orders', (['refund it', 'no refund'], 'Refund order 4411?', []), (['refund it', 'no refund'], 'Refund order 4412?', []), 0),
                 ('two pages', (['blue frame', 'red frame'], 'Which frame for the export page?', []), (['blue frame', 'red frame'], 'Which frame for the login page?', []), 0),
                 ('merge or close', (['merge 4100', 'close 4100'], 'Merge it or close it?', ['4100']), (['merge 4100 4200'], 'May we merge both?', ['4100', '4200']), 0),
                 ('a shorter line', (['merge 4100 4200'], 'May we merge both?', ['4100', '4200']), (['merge 4100'], 'May we merge the first?', ['4100']), -1),
                 ('two sums', (['refund $12'], 'Refund $12 for order 1?', []), (['refund $18'], 'Refund $18 for order 2?', []), 0))
        for name, old, new, verdict in pairs:
            row = lambda side, ts: dict(id=name, source=aq.SOURCE, ts=ts, state='open', reply_words=side[0], question=side[1], prs=side[2])  # noqa: E731
            self.assertEqual(aq.replaces(row(old, 1), row(new, 2)), verdict, name)

    def test_no_ask_of_his_no_step_of_his_and_nothing_he_wrote_about_is_closed(self):
        newer = dict(words=['merge 4100 4200'], text='May we merge both?', prs=['4100', '4200'])
        self.question('new', newer['words'], newer['text'], ts=AT - 100, prs=newer['prs'])
        self.add('typed', source='request', item='merge 4100', next=ob.TYPED_NEXT, reply_words=['merge 4100'], prs=['4100'])
        self.question('act', ['merge 4100'], 'sign in', prs=['4100'], act=True)
        self.question('heard', ['merge 4100'], 'May we merge the bar?', prs=['4100'])
        ob.store_add(self.root, dict(t='perhaps', id='heard', ts=AT - 50, reply='only after the menu'))
        self.assertEqual(self.close_replaced(), 0)
        self.assertEqual(self.states('typed', 'act', 'heard', 'new'), ['open'] * 4)
        self.assertEqual(aq.replacements(ob.store_state(self.root)[0].values())[1], {'heard': 'new'})

    def test_the_daily_list_closes_them_and_a_part_that_waited_waits_for_the_newer_one(self):
        self.question('one', ['merge 4100'], 'May we merge the bar?', prs=['4100'])
        self.question('both', ['merge 4100 4200'], 'May we merge both?', ts=AT - 100, prs=['4100', '4200'])
        part = dict(question='one', source_message=dict(at=AT - 2 * DAY))
        message = self.send()
        self.assertIn('closed as replaced 1', message)
        self.assertNotIn('- one |', message)
        self.assertIn('replaced by both', self.whole(message).read_text())
        self.assertEqual(ob.asks_him(ob.store_state(self.root)[0], part).get('id'), 'both')
        circle = {a: dict(id=a, state='withdrawn', source=aq.SOURCE, ts=AT, evidence=f'withdrawn: replaced by {b}') for a, b in (('one', 'two'), ('two', 'one'))}
        self.assertEqual(ob.asks_him(circle, part), {}, 'two that name each other end the search')


class Leads(Ledger):
    def test_an_ask_a_live_lead_holds_goes_to_that_lead(self):
        import agent_roles
        term = lambda address, parent, **labels: dict(address=address, parent=parent, name='', state='live', agent='codex', labels=labels)  # noqa: E731
        seats = json.dumps([term('t1', None, role='orchestrator', profile='fixture'),
                            term('t10', 't1', role='sub-orchestrator', scope='project', profile='fixture', area='pr-checks'), term('t11', 't10')])
        self.add('held', owner='t11', source='request', item='make the export faster', next=ob.TYPED_NEXT)
        self.add('mine', source='request', item='tidy the menu', next=ob.TYPED_NEXT)
        sent = []
        with patch.dict(os.environ, AGENT_SEATS=seats, OBLIGATIONS_LIVE=seats), patch.object(agent_roles, 'profile_here', return_value=('fixture', False)):
            message = self.send()
            ob.alert_overdue(self.root, lambda _root, text, target='': sent.append((target, text)) or True, AT + 60)
        self.assertIn('- mine |', message)
        self.assertNotIn('- held |', message)
        self.assertIn('asks a live lead has 1', message)
        self.assertEqual([t for t, text in sent if '- held |' in text], ['area:fixture:pr-checks'], sent)


if __name__ == '__main__':
    unittest.main()
