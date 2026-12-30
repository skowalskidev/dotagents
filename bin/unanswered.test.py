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
        self.broken, self.judged, self.runs = set(), [], []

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
            return json.dumps({r['id']: self.verdicts.get(r['text'], 'yes') for r in rows})
        out, lines = [], re.findall(r'(?m)^- (\w+)\((.*)\)$', prompt)
        self.runs.append([name for name, _ in lines])
        for n, (tool, args) in enumerate(lines):
            given = {k: json.loads(v) for k, v in re.findall(r'(\w+)=(\[[^\]]*\]|"(?:[^"\\]|\\.)*"|\w+)', args)}
            if tool == 'slack_read_user_profile':
                text = 'User ID: U1\nReal Name: Sam Doe\n'
            elif tool == 'slack_get_reactions':
                text = 'thumbsup: 1 (%s)' % self.reactions.get(given['message_ts'], 'nobody')
            else:
                hits = list(self.found(given))
                text = json.dumps(dict(results='# Search Results\n' + ''.join(self.block(m, i + 1, len(hits)) for i, m in enumerate(hits)),
                                       pagination_info='use cursor `x`' if self.broken & {given.get('filters', '')[:4]}
                                       else 'End of results - No more pages available.'))
            out.append(json.dumps(dict(message=dict(content=[dict(type='tool_use', id=str(n), name='mcp__s__' + tool, input=given)]))))
            out.append(json.dumps(dict(message=dict(content=[dict(type='tool_result', tool_use_id=str(n),
                                                                  content=[dict(type='text', text=text)])]))))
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

    def test_his_reaction_answers_it_and_what_came_before_it(self):
        say = self.slack.say
        say(5, 'one?')
        say(4, 'two?')
        after = say(2, 'three?')
        self.slack.reactions[stamp(4)] = 'U1'
        self.slack.reactions[after] = 'U12'   # somebody else's
        self.assertEqual(self.look(), [after])

    def test_the_small_model_drops_only_its_no_and_an_unread_answer_is_unsure(self):
        say = self.slack.say
        say(3, 'fyi nothing for you')
        doubt = say(2, '', channel='D2')
        self.slack.verdicts.update({'fyi nothing for you': 'no', '(a file or voice message, no text)': 'unsure'})
        record = unanswered.look('acme', now=NOW)
        self.assertEqual([(m['ts'], m['verdict']) for m in record['open']], [(doubt, 'unsure')])
        self.assertIn('(voice message or file)', unanswered.rows(record['open'])[0])
        with mock.patch.object(unanswered, '_run', lambda *a: 'I cannot say'):
            self.assertEqual(unanswered.judge('acme', [dict(kind='dm', name='Bo', text='x', channel='D1', ts=doubt)], []), ['unsure'])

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

    def test_a_read_that_is_not_whole_is_never_a_zero(self):
        self.assertIn('unread', unanswered.kpi_text(now=NOW), 'never read')
        self.assertEqual(self.look(), [])
        self.slack.broken = {'with'}
        unanswered.look('acme', now=NOW + 1800)
        record = unanswered._kept('acme')
        self.assertEqual((record['short'], record['read_to']), ('not every page of: threads', NOW))
        self.assertIn('not been read whole since', unanswered.line(now=NOW + 4 * 3600))
        self.assertIn('unread', unanswered.kpi_text(now=NOW + 4 * 3600))

    def test_a_failed_read_is_kept_as_failed_and_not_tried_at_once(self):
        with mock.patch.object(connector_fresh, 'login_env', side_effect=ValueError('no login')):
            record = unanswered.guarded_look('acme')
        self.assertIn('failed', record['short'])
        self.assertIn('not been read whole yet', unanswered.line())
        with mock.patch.object(sys, 'argv', ['x']), mock.patch.dict(sys.modules), mock.patch.object(unanswered.subprocess, 'Popen') as run:
            del sys.modules['unittest']
            self.assertEqual(unanswered.start_due(), [])
            self.assertEqual(unanswered.start_due(time.time() + unanswered.PACE_S + 1), [], 'a failed one waits longer')
            self.assertEqual(unanswered.start_due(time.time() + unanswered.SHORT_PACE_S + 1), ['acme'])
        self.assertEqual(run.call_args.args[0][2:5], ['look', '--profile', 'acme'])
        self.assertEqual(unanswered.start_due(time.time() + 99999), [], 'a test starts no read')

    def test_the_line_names_no_one_and_quotes_nothing(self):
        for hours in range(20, 10, -1):
            self.slack.say(hours, 'secret words %d?' % hours)
        self.reader_log((30, ''))
        unanswered.look('acme', now=NOW)
        line = unanswered.line(now=NOW)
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
        self.assertNotIn('no reader', unanswered.line(now=NOW), 'nothing read yet')
        self.assertNotIn('no reader', '\n'.join(unanswered.rows(unanswered.look('acme', now=NOW)['open'])))
        self.reader_log((3, ''), (1.95, ''), (0.95, 'claude: no-whole-read'))
        unanswered._save('unanswered-acme.json', {})
        record = unanswered.look('acme', now=NOW)
        self.assertEqual([m['reader'] for m in record['open']], [None, True, False])
        self.assertIn('(1 came while no reader ran)', unanswered.line(now=NOW))

    def test_a_machine_that_watches_no_profile_says_nothing(self):
        with mock.patch.object(boundaries, 'profiles', return_value=dict(own={})):
            self.assertEqual((unanswered.line(), unanswered.kpi_text(), unanswered.start_due()), ('', '', []))


if __name__ == '__main__':
    unittest.main()
