#!/usr/bin/env python3
"""Pins bin/unanswered.py: a message to him that no reply or reaction of his answers is counted, whoever should have
brought it; a read that is not whole is never a zero; and what is said of it carries no name and no word."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import boundaries  # noqa: E402
import connector_fresh  # noqa: E402
import unanswered  # noqa: E402

ME, ADA = 'U1', 'U2'
NOW = 1_800_000_000.0


def stamp(hours_ago):
    return '%.6f' % (NOW - hours_ago * 3600)


class Slack:
    """Slack's search, reactions and the two model runs, as the program sees them."""

    def __init__(self):
        self.messages, self.reactions, self.verdicts = [], {}, {}
        self.judged, self.runs, self.asked = [], [], []
        self.broken, self.oversize = (lambda q: False), ''

    def say(self, hours_ago, text, uid=ADA, channel='D1', where='DM', thread='', bot=False, kinds=None):
        ts = stamp(hours_ago)
        self.messages.append(dict(ts=ts, text=text, uid=uid, channel=channel, where=where, thread=thread, bot=bot, kinds=kinds))
        return ts

    def link(self, m):
        tail = '?thread_ts=%s&cid=%s' % (m['thread'], m['channel']) if m['thread'] else ''
        return 'https://acme.slack.com/archives/%s/p%s%s' % (m['channel'], m['ts'].replace('.', ''), tail)

    def found(self, q):
        """Which messages one search brings."""
        for m in self.messages:
            if not float(q['after']) <= float(m['ts']) + 1 or float(m['ts']) > float(q.get('before', 9e12)):
                continue
            direct, mine = m['where'] in ('DM', 'Group DM'), m['uid'] == ME
            f = q.get('filters', '')
            if q.get('keywords') == ['<@U1>']:
                hit = '<@U1>' in m['text'] and not direct
            elif q.get('keywords') == ['Ada']:
                hit = False
            elif q.get('keywords'):
                hit = q['keywords'][0] in m['text'] and not direct
            elif f.startswith('from:'):
                hit = mine
            elif f.startswith('with:'):
                hit = bool(m['thread']) and (m['kinds'] or 'mine-thread') == 'mine-thread'
            else:
                hit = direct
            if hit:
                yield m

    def block(self, m, n, of):
        return ('### Result %d of %d\nChannel: %s (ID: %s)\nFrom: %s <x@acme.test> (ID: %s) %s\nTime: then\nMessage_ts: %s\n'
                'Permalink: [link](%s)\nText:\n%s\n---\n'
                % (n, of, '#shop' if m['where'] == '#' else m['where'], m['channel'], 'Sam' if m['uid'] == ME else 'Bo',
                   m['uid'], '[BOT]' if m['bot'] else '', m['ts'], self.link(m), m['text']))

    def __call__(self, command, prompt, env, seconds):
        if '--strict-mcp-config' in command:   # the judge
            rows = json.loads(prompt.split('<messages>\n')[1].split('\n</messages>')[0])
            self.judged.append([r['text'] for r in rows])
            return json.dumps(dict(type='result', result=json.dumps({r['id']: self.verdicts.get(r['text'], 'yes') for r in rows}),
                                   usage=dict(input_tokens=7, output_tokens=3, note='x')))
        out, lines = [], re.findall(r'(?m)^- (\w+)\((.*)\)$', prompt)
        self.runs.append([name for name, _ in lines])
        for n, (tool, args) in enumerate(lines):
            given = {k: json.loads(v) for k, v in re.findall(r'(\w+)=(\[[^\]]*\]|"(?:[^"\\]|\\.)*"|\w+)', args)}
            def emit(ident, body):
                out.append(json.dumps(dict(message=dict(content=[dict(type='tool_use', id=ident, name='mcp__s__' + tool, input=given)]))))
                out.append(json.dumps(dict(message=dict(content=[dict(type='tool_result', tool_use_id=ident,
                                                                      content=[dict(type='text', text=body)])]))))
            if tool == 'slack_read_user_profile':
                text = 'User ID: U1\nReal Name: Sam Doe\n'
            elif tool == 'slack_get_reactions':
                text = 'thumbsup: 1 (%s)' % self.reactions.get(given['message_ts'], 'nobody')
            else:
                self.asked.append(given)
                if self.oversize and given.get('filters', '').startswith(self.oversize):
                    emit('big%d' % n, '<persisted-output>Output too large</persisted-output>')
                hits = list(self.found(given))
                text = json.dumps(dict(results='# Search Results\n' + ''.join(self.block(m, i + 1, len(hits)) for i, m in enumerate(hits)),
                                       pagination_info='use cursor `x`' if self.broken(given)
                                       else 'End of results - No more pages available.'))
            emit(str(n), text)
        return '\n'.join(out)


class Unanswered(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        self.slack = Slack()
        for patch in (mock.patch.dict(os.environ, UNANSWERED_STATE=folder.name, TZ='UTC'),
                      mock.patch.object(unanswered, '_run', self.slack),
                      mock.patch.object(connector_fresh, 'login_env', return_value={}),
                      mock.patch.object(boundaries, 'profiles', return_value=dict(acme=dict(watchMessages=True), own={}))):
            patch.start()
            self.addCleanup(patch.stop)
        time.tzset()

    def look(self, now=NOW):
        record = unanswered.look('acme', now=now)
        return [m['ts'] for m in record['open']]

    def test_what_counts_as_a_message_to_him(self):
        say = self.slack.say
        dm = say(5, 'can you check the price?')
        group = say(4, 'which one do we take?', channel='G1', where='Group DM')
        named = say(3, '<@U1> your call', channel='C1', where='#')
        thread = say(2, 'and this?', channel='C1', where='#', thread=stamp(9))
        say(2.5, 'two others talk', channel='C2', where='#')
        say(2.4, 'Thanks a lot!', channel='D2')
        say(2.3, ':tada: :tada:', channel='D3')
        say(2.2, 'build passed', channel='D4', bot=True)
        self.assertEqual(self.look(), [dm, group, named, thread])

    def test_a_later_message_of_his_answers_that_conversation_only(self):
        say = self.slack.say
        say(5, 'first?')
        say(4, 'second?', channel='G1', where='Group DM')
        first = say(3, 'thread one?', channel='C1', where='#', thread=stamp(9))
        second = say(3, '<@U1> another thread?', channel='C1', where='#', thread=stamp(8))
        say(2, 'yes', uid=ME)
        say(2, 'the first one', uid=ME, channel='G1', where='Group DM', thread=stamp(9))
        say(1, 'done', uid=ME, channel='C1', where='#', thread=stamp(8))
        self.assertEqual(self.look(), [first])

    def test_his_reaction_clears_its_message_and_that_go_never_an_earlier_question(self):
        say = self.slack.say
        question = say(5, 'which one?')
        apart = say(4, 'an earlier note')
        lead = say(2.05, 'here it is')
        asked = say(2.02, 'can you look?')
        stands = say(2, 'the link is inside')
        later = say(1, 'and one more thing')
        self.slack.reactions[stands] = 'U1'
        self.slack.reactions[later] = 'U12'   # somebody else's
        self.assertEqual(self.look(), [question, apart, asked, later])
        self.assertNotIn(lead, self.look(NOW + 60))

    def test_a_question_mark_is_never_dropped_unseen(self):
        say = self.slack.say
        texts = ['ok?', 'sounds good?', '?', '']
        for n, text in enumerate(texts):
            say(5 - n, text, channel='D%d' % n)
        say(1, 'thanks', channel='D8')
        say(0.9, 'fyi <https://acme.test/x?a=1|here>', channel='D9')
        self.slack.verdicts.update({t: 'no' for t in ['ok?', 'sounds good?', '?', '(a file or voice message, no text)',
                                                     'fyi <https://acme.test/x?a=1|here>']})
        record = unanswered.look('acme', now=NOW)
        self.assertEqual([(m['verdict'], m['channel']) for m in record['open']], [('maybe', 'D%d' % n) for n in range(4)])
        line = unanswered.line('acme', now=NOW)
        self.assertTrue(line.startswith('Maybe also waiting: '), line)
        self.assertEqual(line.count('https://'), 4)
        self.assertEqual(unanswered.kpi_text(now=NOW), 'messages to you without an answer: 0')

    def test_what_slack_indexes_late_or_edits_is_read_again_and_judged_once_for_one_text(self):
        self.slack.say(5, 'nothing to do', channel='D2')
        self.slack.verdicts['nothing to do'] = 'no'
        recent = self.slack.say(1, 'fyi done', channel='D3')
        self.slack.verdicts['fyi done'] = 'no'
        self.assertEqual(self.look(), [])
        late = self.slack.say(1.5, 'indexed late?')
        self.assertEqual(self.look(NOW + 1800), [late])
        self.assertEqual(self.slack.judged[1:], [['indexed late?']], 'the same text is not asked about twice')
        next(m for m in self.slack.messages if m['ts'] == recent)['text'] = 'now it needs you'
        self.assertEqual(self.look(NOW + 2400), [late, recent])

    def test_the_small_model_drops_only_its_no_and_an_unread_answer_is_unsure(self):
        say = self.slack.say
        say(3, 'fyi nothing for you')
        doubt = say(2, '', channel='D2')
        self.slack.verdicts.update({'fyi nothing for you': 'no', '(a file or voice message, no text)': 'unsure'})
        record = unanswered.look('acme', now=NOW)
        self.assertEqual([(m['ts'], m['verdict']) for m in record['open']], [(doubt, 'unsure')])
        self.assertIn('(voice message or file)', unanswered.rows(record['open'])[0])
        with mock.patch.object(unanswered, '_run', lambda *a: 'I cannot say'):
            self.assertEqual(unanswered.judge('acme', [dict(kind='dm', name='Bo', text='x', channel='D1', ts=doubt)], []), [None])
        with mock.patch.object(unanswered, '_run', side_effect=lambda command, *a: 'garbled' if '--strict-mcp-config' in command
                               else self.slack(command, *a)):
            unanswered._save('unanswered-acme.json', {})
            self.assertEqual({m['verdict'] for m in unanswered.look('acme', now=NOW)['open']}, {'unsure'})
        self.assertEqual(unanswered._kept('acme')['judged'], {}, 'no answer is not remembered as one')
        spent = (self.state / 'unanswered-reads-acme.jsonl').read_text()
        self.assertIn('"input_tokens": 7, "output_tokens": 3', spent)

    def test_the_next_read_asks_only_for_what_is_new_and_keeps_what_stood(self):
        old = self.slack.say(30, 'still open?')
        self.assertEqual(self.look(), [old])
        judged = len(self.slack.judged)
        self.assertEqual(self.look(NOW + 1800), [old])
        self.assertEqual(len(self.slack.judged), judged, 'a standing one is not judged again')
        self.assertLess(len(self.slack.runs[-2]) , 6)
        self.slack.say(-0.5, 'yes, do it', uid=ME)
        self.assertEqual(self.look(NOW + 3600), [], 'answered later than the window that first brought it')

    def test_a_long_window_is_read_a_day_at_a_time(self):
        first = self.slack.say(6 * 24, 'six days old?')
        last = self.slack.say(1, 'today?', channel='D2')
        self.assertEqual(self.look(), [first, last])
        self.assertEqual({len(run) for run in self.slack.runs[1:-1]}, {1}, 'one search for each run')
        self.assertEqual(self.look(NOW + 1.5 * 86400), [last], 'the older one is past its 7 days')

    def read(self, when):
        with mock.patch.object(unanswered.time, 'time', return_value=when):
            return unanswered.guarded_look('acme')

    def test_a_read_that_is_not_whole_is_said_at_once_and_tried_again_sooner(self):
        self.assertIn('unread', unanswered.kpi_text(now=NOW), 'never read')
        self.assertIn('not been read whole yet', unanswered.line('acme', now=NOW))
        self.read(NOW)
        self.assertEqual(unanswered.line('acme', now=NOW), '')
        self.slack.broken = lambda q: q.get('filters', '').startswith('with')
        self.read(NOW + 60)
        record = unanswered._kept('acme')
        self.assertEqual((record['short'], record['read_to']), ('not every page of: threads', NOW))
        self.assertIn('not been read whole since', unanswered.line('acme', now=NOW + 61))
        self.assertIn('unread', unanswered.kpi_text(now=NOW + 61))
        for n, wait in enumerate([600, 1800, 3600, 3600]):
            began = unanswered._kept('acme')['checked_at']
            self.assertFalse(unanswered.due(unanswered._kept('acme'), began + wait - 5), n)
            self.assertTrue(unanswered.due(unanswered._kept('acme'), began + wait + 5), n)
            self.read(began + wait + 5)
        self.slack.broken = lambda q: False
        self.read(NOW + 20000)
        record = unanswered._kept('acme')
        self.assertEqual((record['fails'], record['short']), (0, ''))
        self.assertFalse(unanswered.due(record, NOW + 20000 + 1700))

    def test_a_read_that_broke_any_way_or_off_is_said(self):
        with mock.patch.object(unanswered, 'look', side_effect=KeyError('shape')):
            self.assertIn('KeyError', self.read(NOW)['short'])
        unanswered._save('unanswered-acme.json', dict(at=NOW, read_to=NOW, short='', checked_at=NOW + 60))
        self.assertEqual(unanswered.line('acme', now=NOW + 120), '', 'it may still run')
        self.assertIn('not been read whole', unanswered.line('acme', now=NOW + 60 + unanswered.UNFINISHED_S + 1))

    def test_a_partial_read_moves_on_by_whole_days_and_never_starts_the_week_anew(self):
        floor = NOW - unanswered.DAYS * 86400
        self.slack.broken = lambda q: float(q['after']) >= floor + 4 * 86400
        record = unanswered.look('acme', now=NOW)
        self.assertEqual(record['read_to'], floor + 4 * 86400)
        self.slack.broken, self.slack.asked = (lambda q: False), []
        self.assertEqual(unanswered.look('acme', now=NOW)['read_to'], NOW)
        self.assertEqual(min(float(q['after']) for q in self.slack.asked), floor + 4 * 86400 - unanswered.OVERLAP_S)

    def test_a_page_too_large_to_hand_over_makes_the_read_not_whole(self):
        self.slack.oversize = 'with'
        self.assertEqual(unanswered.look('acme', now=NOW)['short'], 'not every page of: threads')

    def test_a_failed_read_is_kept_as_failed_and_not_tried_at_once(self):
        with mock.patch.object(connector_fresh, 'login_env', side_effect=ValueError('no login')):
            record = unanswered.guarded_look('acme')
        self.assertIn('failed', record['short'])
        with mock.patch.object(sys, 'argv', ['x']), mock.patch.dict(sys.modules), mock.patch.object(unanswered.subprocess, 'Popen') as run:
            del sys.modules['unittest']
            self.assertEqual(unanswered.start_due(), [])
            self.assertEqual(unanswered.start_due(time.time() + 601), ['acme'])
        self.assertEqual(run.call_args.args[0][2:5], ['look', '--profile', 'acme'])
        self.assertEqual(unanswered.start_due(time.time() + 99999), [], 'a test starts no read')

    def test_links_and_counts_stay_in_their_own_profile(self):
        self.slack.say(2, 'for the one profile?')
        unanswered.look('acme', now=NOW)
        other = dict(link='https://zeta.slack.com/archives/D5/p1', ts=stamp(1), verdict='yes')
        unanswered._save('unanswered-zeta.json', dict(open=[other], read_to=NOW))
        with mock.patch.object(boundaries, 'profiles', return_value=dict(acme=dict(watchMessages=True), zeta=dict(watchMessages=True))):
            self.assertNotIn('zeta', unanswered.line('acme', now=NOW))
            self.assertNotIn('acme.slack', unanswered.line('zeta', now=NOW))
            self.assertEqual(unanswered.line('own', now=NOW), '')
            self.assertEqual(unanswered.kpi_text(now=NOW), 'messages to you without an answer: 2')
            import pr_status
            with mock.patch.object(connector_fresh, 'profile_of', return_value='own'), mock.patch.object(unanswered.time, 'time', return_value=NOW):
                self.assertEqual(pr_status.unanswered_lines('/x'), [])
            with mock.patch.object(connector_fresh, 'profile_of', return_value='zeta'), mock.patch.object(unanswered.time, 'time', return_value=NOW):
                self.assertIn('zeta.slack', pr_status.unanswered_lines('/x')[1])

    def test_another_reader_logs_its_search_runs_where_it_says(self):
        spent, row = [], json.dumps(dict(type='result', usage=dict(output_tokens=4)))
        with mock.patch.object(unanswered, '_run', lambda *a: row):
            unanswered.search('acme', unanswered.queries(ME, 'Sam', NOW), True, log=lambda *a: spent.append(a))
        self.assertIn(('acme', dict(output_tokens=4)), spent)
        self.assertFalse((self.state / 'unanswered-reads-acme.jsonl').exists())

    def test_old_words_leave_even_when_no_read_works(self):
        unanswered._save('unanswered-words-gone.json', dict(a=dict(at=time.time() - 8 * 86400, text='old'),
                                                            b=dict(at=time.time(), text='new')))
        with mock.patch.object(connector_fresh, 'login_env', side_effect=ValueError('no login')):
            unanswered.guarded_look('acme')
        self.assertEqual(list(unanswered._load('unanswered-words-gone.json')), ['b'])
        unanswered._save('unanswered-words-acme.json', dict(a=dict(at=NOW - 8 * 86400, text='old')))
        unanswered.look('acme', now=NOW)
        self.assertEqual(unanswered._load('unanswered-words-acme.json'), {}, 'after a good read too')

    def test_the_line_names_no_one_and_quotes_nothing(self):
        for hours in range(20, 10, -1):
            self.slack.say(hours, 'secret words %d?' % hours)
        self.reader_log((30, ''))
        unanswered.look('acme', now=NOW)
        line = unanswered.line('acme', now=NOW)
        self.assertTrue(line.startswith('10 messages to you without an answer, oldest '), line)
        self.assertIn('and 2 more', line)
        self.assertIn('(10 came while no reader ran)', line)
        self.assertEqual(line.count('https://'), 8)
        listed = '\n'.join(unanswered.rows(unanswered._kept('acme')['open']))
        for text in (line, listed):
            self.assertNotIn('secret', text)
            self.assertNotIn('Bo', text.replace('About', ''))
        self.assertEqual(unanswered.kpi_text(now=NOW), 'messages to you without an answer: 10')
        link = unanswered._kept('acme')['open'][0]['link']
        with mock.patch('builtins.print') as said:
            self.assertEqual(unanswered.main(['show', '--profile', 'acme', link]), 0)
        self.assertIn('secret words 20?', said.call_args.args[0])

    def reader_log(self, *reads):
        (self.state / 'reply-watch-reads-acme.jsonl').write_text(''.join(
            json.dumps(dict(at=NOW - hours * 3600, why=why)) + '\n' for hours, why in reads))

    def test_only_a_whole_read_of_the_listening_counts_and_no_log_claims_nothing(self):
        self.slack.say(2, 'seen by the listening?')
        self.slack.say(5, 'before its log began?', channel='D2')
        self.slack.say(1, 'its read failed?', channel='D3')
        self.assertNotIn('no reader', unanswered.line('acme', now=NOW), 'nothing read yet')
        self.assertNotIn('no reader', '\n'.join(unanswered.rows(unanswered.look('acme', now=NOW)['open'])))
        self.reader_log((3, ''), (1.95, ''), (0.95, 'claude: no-whole-read'))
        unanswered._save('unanswered-acme.json', {})
        record = unanswered.look('acme', now=NOW)
        self.assertEqual([m['reader'] for m in record['open']], [None, True, False])
        self.assertIn('(1 came while no reader ran)', unanswered.line('acme', now=NOW))

    def test_a_machine_that_watches_no_profile_says_nothing(self):
        with mock.patch.object(boundaries, 'profiles', return_value=dict(own={})):
            self.assertEqual((unanswered.line('acme'), unanswered.kpi_text(), unanswered.start_due()), ('', '', []))


if __name__ == '__main__':
    unittest.main()
