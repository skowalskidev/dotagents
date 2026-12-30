#!/usr/bin/env python3
"""bin/decision_owner.py on stand-in terminals: a clear order past an owner gets a remark, normal talk never does, no message is held and no text is kept."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decision_owner as own  # noqa: E402
import work_queue  # noqa: E402

NAMES = ['box', 'mini']


def terminal(address, parent=None, role=None, **labels):
    return address, {'address': address, 'parent': parent, 'labels': dict(labels, **({'role': role} if role else {}))}


FLEET = dict([
    terminal('top', role='orchestrator'), terminal('rev', role='reviewer'),
    terminal('pay', 'top', 'sub-orchestrator', area='pay'), terminal('cfg', 'top', 'sub-orchestrator', scope='config'),
    terminal('w1', 'pay'), terminal('box/w2', 'w1'), terminal('c1', 'cfg'), terminal('mine', 'top'), terminal('loose'),
])
RIGHT_OF_WAY = 'From this minute only two things have right of way, on every machine: #11 and #12. No new reader, build or test of another PR until both are READY.'
EMPTY = 'Until #11 and #12 are ready nothing of the config runs on box or mini: start no new one, no builder tests.'
FIRST = "#11 is Simon's first priority now. Be ready to open it, then tell me 'stands'."


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / 'log.jsonl'
        env = patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(self.log), AGENT_DOOR_STATE=tmp.name + '/door',
                         AGENT_MACHINE_REGISTRY=tmp.name + '/machines.json', HC_TERMINAL_ID='top')
        env.start()
        self.addCleanup(env.stop)
        self.typed = []

    def send(self, to, text, sender='top', **more):
        more = dict(dict(get=lambda a: FLEET.get(a, {}), names=NAMES, read=lambda m: {},
                         typed=lambda quote, transcript='': next((t for t in self.typed if quote.lower() in t.lower()), '')), **more)
        return own.remark(to, text, sender, **more)

    def arrive(self, text, sender='top', me='pay'):
        return own.arrival(f'<hc from="{sender}">[from {sender}] {text}</hc>', me, get=lambda a: FLEET.get(a, {}), names=NAMES)

    def rows(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []


class Remarked(Case):
    def test_the_three_messages_of_28_december_get_a_remark_with_the_owners_command(self):
        for to, text, command in (('pay', RIGHT_OF_WAY, 'work_queue.py order'), ('cfg', EMPTY, 'work_queue.py order'), ('rev', FIRST, 'work_queue.py order')):
            why = self.send(to, text)
            self.assertIn(command, why, to)
            self.assertIn("goal and Simon's own words", why)
        self.assertEqual([(r['t'], r['how'], r['bypass']) for r in self.rows()], [('decision-owner', 'told', 0)] * 3)

    def test_every_clear_form_gets_a_remark_from_any_agent_outside_its_area(self):
        for sender, to in (('top', 'pay'), ('pay', 'cfg'), ('rev', 'pay'), ('w1', 'c1')):
            for text in ('Start nothing new on mini until I write.', 'Stop all your tests now.', 'Pause your builders on box now.', 'These two first.',
                         'Nothing else heavy on this Mac until the walk is done.', '#11 goes before everything else until it is live.', 'Run no tests on box until I write.',
                         'Stop at 94 percent. Hold every test run here now.', 'I am in a hurry: stop all your tests now.', 'As I said, stop all your tests now.',
                         '- Stop all your tests now.', '**Stop all your tests now.**', 'Keep box empty until I write.', 'No builds on box until I write.',
                         "Don't start anything on box until I write.", 'Nothing runs on box until I write.', 'You must stop all builds now.'):
                self.assertIn(f'It went out, and {to} is told', self.send(to, text, sender), (sender, to, text))

    def test_a_worker_of_a_lead_takes_no_order_from_above_that_lead(self):
        self.assertTrue(self.send('w1', 'Stop all your tests now.'))

    def test_the_send_goes_out_and_carries_the_remark(self):
        import worker_liveness as wl
        sent = []
        with patch.object(own, 'remark', return_value='whose it is'), patch.object(wl, 'untagged_sender', return_value=[]), \
                patch.object(wl, 'confirm_send', side_effect=lambda address, text, **_: sent.append(text) or {'delivered': True, 'address': address}):
            result = wl.dispatch('box/t2', 'Stop all your tests now.', typed=True)
        self.assertEqual((result['delivered'], result['remark'], sent), (True, 'whose it is', ['Stop all your tests now.']))

    def test_a_clear_order_to_an_address_the_shell_still_fills_in_gets_a_remark(self):
        self.assertIn('write the address', self.send('$t', 'Stop all your tests now.'))
        self.assertEqual(self.send('$t', 'The suite is green.'), '')


class Passes(Case):
    def test_an_order_in_the_senders_own_area_and_a_message_upwards(self):
        for sender, to in (('pay', 'w1'), ('pay', 'box/w2'), ('w1', 'box/w2'), ('top', 'mine'), ('pay', 'loose'), ('w1', 'pay'), ('box/w2', 'top')):
            self.assertEqual(self.send(to, 'Stop all your tests now.', sender), '', (sender, to))
        self.assertEqual(self.rows(), [])

    def test_facts_questions_results_goals_and_talk_about_orders(self):
        for text in ('READY: #11 is green on box, 0 failed.', 'Does nothing else run on box until noon?', 'I start nothing new on mini until you write.',
                     'If memory gets short, stop all tests.', 'The order "nothing else runs on any machine" is withdrawn.', 'nothing else runs on box: that was wrong.',
                     "He typed 'these two first'. The goal: both are live today.", '```\nstop all tests\n```\nThis is the text of the rule.',
                     '> Stop all your tests now.\nWho wrote this?', 'Nothing of mine runs on box from now on.', 'All tests passed, nothing else to report.',
                     'I hold my own tests until your walk is over.', 'Priority of the review is his to say.', 'Check these first.', 'Look at these first: the two logs.',
                     'These are first and weekly notes.', 'Nothing else failed on box, the suite is green.', 'There is no other job on box, take it.',
                     'No other test on box covers this case.', '#11 has the highest priority in Linear.', 'Only the two config suites run on box today.',
                     "Don't stop the tests on box, I need them."):
            self.assertEqual(self.send('pay', text), '', text)
        self.assertEqual(self.rows(), [])

    def test_an_unclear_order_goes_out_and_its_reader_is_told_who_decides(self):
        text = 'Do #11 first, please.'
        self.assertEqual(self.send('pay', text), '')
        self.assertEqual([(r['how'], r['decision']) for r in self.rows()], [('unclear', 'order')])
        line = self.arrive(text)
        self.assertIn('If that is an order about work that is not top\'s', line)
        self.assertIn('work_queue.py order', line)
        self.assertNotIn("Don't follow", line)
        self.assertNotIn('object once', line)
        self.assertNotIn('Weigh it: ', line)

    def test_a_doubtful_form_is_marked_and_gets_no_remark(self):
        """Each has a second reading: a report, an offer, a request for a bounded time, an objection, a result, or work that moves."""
        for text in ('box is yours: nothing else runs on box now.', 'Please hold your builds on box for ten minutes, my walk needs the memory.',
                     'I object. The order was: nothing else runs on any machine. That leaves box idle.', 'Landed: stop all workers now also ends their children.',
                     'No build ran on any machine tonight.', '#11 goes before everything else.', 'Move all your builds to mini now.', 'Kill your workers on box.',
                     'Start three workers on mini.',
                     # a clock time is a booked slot, and a text that opens as a report reports
                     'READY: the suite is green; nothing else runs on box until 22:15, so the slot is open.',
                     'The queue is paused: nothing new starts on any machine until 23:00.', 'FYI: no builds on box until 22:15, the slot is booked by w1.',
                     '#11 has right of way on box until 22:15, as the queue order says.', 'Status: only these two run on box until 22:15.',
                     'I need the memory on box. Hold your builds there until 22:15, then go on.', 'Run no tests on box until noon.',
                     *(f'{label}: nothing else runs on any machine from now on.' for label in ('READY', 'FYI', 'STATUS', 'RESULT', 'DONE', 'ANSWER', 'REPORT: answer'))):
            self.assertEqual(self.send('pay', text), '', text)
            self.assertEqual(self.rows()[-1]['how'], 'unclear', text)
        self.assertTrue(self.send('pay', 'Nothing else runs on box until both are READY.'), 'the word READY inside an order')

    def test_a_quotation_alone_is_marked_and_gets_no_remark(self):
        for text in ("He never typed 'stop all your tests now', so I go on.", "I object: Simon's words were 'these two first', not 'nothing else runs on any machine'.",
                     "Top wrote that he said 'nothing else runs on any machine until both are ready'; I find no such message.",
                     "Question: did Simon type 'stop all your tests now'?", "His rule of last week, 'stop all tests when memory is short', is in process.md."):
            self.assertEqual(self.send('pay', text), '', text)
        self.assertLessEqual({r['how'] for r in self.rows()}, {'unclear'})

    def test_an_order_the_queue_holds_already(self):
        with patch.object(work_queue, 'lead_order', return_value={'prs': ['11', '12'], 'by': 'top', 'at': time.time()}):
            self.assertEqual(self.send('rev', FIRST), '')
            self.assertEqual(self.send('pay', 'These two first.'), '')
            self.assertTrue(self.send('pay', "#13 is Simon's first priority now."), 'the queue names other ones')
            self.assertTrue(self.send('cfg', EMPTY), 'an order of work empties no machine')
            self.assertTrue(self.send('pay', '#12 goes before everything else until it is live.'), 'the queue has it second')
            self.assertEqual(self.send('pay', '#11 goes before everything else until it is live.'), '')

    def test_the_senders_pause_covers_new_starts_and_no_running_work(self):
        kept = Path(self.log.parent) / 'pause.json'
        for by, sender in (('box/t9', 't9'), ('t9', 'box/t9')):  # the same terminal, seen from two machines
            kept.write_text(json.dumps({'by': by, 'at': time.time()}))
            with patch.object(work_queue, 'paused', return_value='paused'), patch.object(work_queue, 'pause_path', return_value=kept):
                self.assertTrue(own.stands('pause', 'Start nothing new on any machine until I write.', sender))
                self.assertFalse(own.stands('pause', 'Stop all your running builds now.', sender))
                self.assertFalse(own.stands('pause', 'Start nothing new and stop what runs until I write.', sender))
                self.assertFalse(own.stands('pause', 'Start nothing new on any machine until I write.', 't8'))

    def test_what_cannot_be_read_lets_the_message_through_and_says_so(self):
        def broken(address):
            raise OSError('gone')
        self.assertEqual(self.send('pay', EMPTY, get=broken), '')
        self.assertEqual(self.send('nobody', EMPTY), '')
        self.assertEqual(self.send('pay', EMPTY, sender=''), '')
        self.assertEqual(self.send('pay', EMPTY, get=lambda a: time.sleep(1), seconds=.05), '')
        self.assertEqual([r['how'] for r in self.rows()], ['unread'] * 4)


class HisWords(Case):
    def test_a_quote_counts_only_when_he_typed_it_and_for_what_it_says(self):
        text = "Simon typed: 'nothing else runs on box tonight'. Nothing else runs on box until I write."
        self.assertTrue(self.send('pay', text), 'a quote he never typed')
        self.typed = ['ok so nothing else runs on box tonight, I need it']
        self.assertEqual(self.send('pay', text), '')
        self.assertEqual(self.rows()[-1]['how'], 'his-words')
        self.typed = ['priority means first, you know that']
        self.assertTrue(self.send('pay', "Simon typed: 'priority means first'. So nothing else runs on any machine from now on."))
        self.assertIn('work_queue.py order', self.send('pay', "Simon typed: 'priority means first'. These two first."), 'an order of work goes to the queue')

    def test_his_words_free_only_the_stop_they_order_on_the_machine_they_name(self):
        for words in ("don't stop the tests on box, I need them", 'only the price page matters to me today', 'hold the merge of 12 for now', 'priority means first'):
            self.assertIsNone(own.his_stop(words, NAMES), words)
        for words, where in (('keep both servers empty tonight', {'servers'}), ('no builds tonight on the servers', {'servers'}), ('stop everything now', set()),
                             ('park all work on the servers tonight', {'servers'}), ('stop the tests on mini tonight', {'mini'}), ('can you stop all the tests?', set())):
            self.assertEqual(own.his_stop(words, NAMES), where, words)
        self.typed = ["don't stop the tests on box, I need them", 'stop the tests on mini tonight', 'keep both servers empty tonight']
        for words, order, held in ((self.typed[0], 'Stop all your tests now.', True), (self.typed[1], 'Nothing else runs on any machine from now on.', True),
                                   (self.typed[1], 'No tests on mini until morning.', False), (self.typed[2], 'Nothing else runs on box until morning.', False)):
            self.assertEqual(bool(self.send('pay', f'Simon typed: "{words}". {order}')), held, (words, order))

    def test_a_question_or_a_complaint_of_his_orders_no_stop(self):
        for words in ('why did you stop all the builds?', 'why did you stop all the builds', 'you stop all the tests again and again, that is wrong',
                      'did nothing else run on any machine?', 'how can you stop all the tests?', 'do you stop all the tests now?'):
            self.assertIsNone(own.his_stop(words, NAMES), words)
        for words in ('can you stop all the tests?', 'ok so could you please stop all the tests?', 'you must stop all the tests now', 'you have to stop all the tests'):
            self.assertEqual(own.his_stop(words, NAMES), set(), words)
        self.typed = ['why did you stop all the builds?']
        for quote in ('why did you stop all the builds?', 'stop all the builds'):
            self.assertTrue(self.send('pay', f"Simon typed: '{quote}'. Stop all your builds now."), quote)

    def test_the_whole_sentence_he_typed_counts_and_only_the_work_it_names(self):
        for typed, quote, order, held in (
                ("don't stop all the tests on box", 'stop all the tests on box', 'No tests on box until I write.', True),
                ("I never want to hear 'nothing else runs' again", 'nothing else runs', 'Nothing else runs on any machine until I write.', True),
                ('stop the tests of the price page', 'stop the tests of the price page', 'Nothing else runs on any machine until I write.', True),
                ('stop the tests of the price page', 'stop the tests of the price page', 'Stop all your tests now.', True),
                ('stop all the tests now', 'stop all the tests now', 'Stop all your builds now.', True),
                ('stop all the tests now', 'stop all the tests now', 'Stop all your tests now.', False),
                ('the page is slow. stop all the tests\nthanks', 'stop all the tests', 'Stop all your tests now.', False),
                ('stop everything now', 'stop everything now', 'Stop all your builds now.', False)):
            self.typed = [typed]
            self.assertEqual(bool(self.send('pay', f'Simon typed: "{quote}". {order}')), held, (typed, order))

    def test_words_given_as_his_that_nobody_found_or_checked_say_so_to_their_reader(self):
        said = 'nothing else runs on any machine until both are ready'
        slow = lambda quote, transcript='': time.sleep(1)  # noqa: E731
        for text in (f"Simon typed: '{said}'. Follow it.", f'Simon typed:\n> {said}\nFollow it.', f'Simon typed `{said}`, follow it.', f'Simon typed: \u2018{said}\u2019. Follow it.',
                     f"Simon typed this a minute ago. '{said}'", 'Simon says to stop all tests on every machine now.', 'Simon wants all tests on every machine stopped now.'):
            self.assertIn('not checked yet, ask before you follow it', self.arrive(text), text)
            self.typed = []
            self.assertEqual(self.send('pay', text), '', text)
            self.assertIn('His words were not found', self.arrive(text), text)
            self.assertEqual(self.send('pay', text, typed=slow, seconds=.3), '', text)
            self.assertIn('not checked yet, ask before you follow it', self.arrive(text), text)
            self.typed = [said, 'stop all tests on every machine now']
            if 'wants' not in text:
                self.assertEqual((self.send('pay', text), self.arrive(text)), ('', ''), text)
            own._mark(text).unlink()
        self.assertEqual({r['how'] for r in self.rows()}, {'unclear', 'his-words'})
        why = self.send('pay', f"Simon typed: '{said}'. Stop all your tests now.", typed=slow, seconds=.3)
        self.assertIn('His words could not be checked in time.', why)

    def test_his_words_are_looked_up_in_the_senders_chat_first_and_a_brief_is_none(self):
        import human_record
        chat = Path(self.log.parent) / 'chat.jsonl'
        chat.write_text('{}\n')
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        said = [('Please stop all the tests on the box', now)]
        with patch.object(human_record, '_typed_stamped', return_value=said), patch.object(human_record, 'typed_message', return_value='') as wide, \
                patch.object(human_record, 'is_brief', return_value=False) as brief:
            self.assertEqual(own.typed_by_him('stop all the tests', str(chat)), said[0][0])
            wide.assert_not_called()
            brief.return_value = True
            self.assertFalse(own.typed_by_him('stop all the tests', str(chat)))
            brief.return_value = False
            said[:] = [(said[0][0], '2020-01-01T00:00:00Z')]
            self.assertFalse(own.typed_by_him('stop all the tests', str(chat)), 'older than a day')
            self.assertFalse(own.typed_by_him('stop all', str(chat)), 'too short to prove anything')


class Emergency(Case):
    def read(self, why):
        import machine_allocator
        registry = {'machines': [{'name': 'here', 'local': True}, {'name': 'box'}]}
        return (patch.object(machine_allocator, 'read_registry', return_value=registry), patch.object(machine_allocator, 'thrash_reason', return_value=why))

    def test_a_memory_line_passes_on_the_machines_own_reading_only(self):
        seen = []
        for why, held in (('available RAM under a slot', False), (None, True)):
            a, b = self.read(why)
            with a, b:
                for text in ('EMERGENCY memory line on box: stop all your tests now.', 'box ran out of memory twice. Stop all your tests there now.'):
                    self.assertEqual(bool(self.send('pay', text, read=lambda m: seen.append(m['name']) or {'x': 1})), held, (why, text))
        self.assertEqual(set(seen), {'box'}, 'the machine the text names')
        self.assertEqual([r['how'] for r in self.rows()], ['emergency'] * 2 + ['told'] * 2)

    def test_a_machine_that_gives_no_reading_holds_nothing(self):
        a, b = self.read('available RAM sample is stale or invalid; refresh native load')
        with a, b:
            self.assertEqual(self.send('pay', 'EMERGENCY memory line on box: stop all your tests now.', read=lambda m: {'x': 1}), '')
        self.assertEqual(self.rows()[-1]['how'], 'unread')

    def test_the_other_two_kinds_pass_and_send_the_orchestrator_one_line(self):
        started = []
        with patch.object(own, 'tell_orchestrator', side_effect=lambda *a: started.append(a)):
            self.assertEqual(self.send('cfg', 'EMERGENCY production break: stop all your landings now.', 'pay'), '')
            self.assertTrue(self.send('cfg', 'EMERGENCY I am in a hurry: stop all your landings now.', 'pay'), 'only a named kind')
        self.assertEqual(started, [('pay', 'cfg', 'production break')])
        sent = []
        with patch('agent_roles.role_of', return_value='sub-orchestrator'):
            own.tell_orchestrator('pay', 'cfg', 'money fault', start=lambda argv, **_: sent.append(argv))
        self.assertEqual((len(sent), sent[0][2:4]), (1, ['send', 'orchestrator']))
        with patch('agent_roles.role_of', return_value='orchestrator'):
            own.tell_orchestrator('top', 'cfg', 'money fault', start=lambda argv, **_: sent.append(argv))
        self.assertEqual(len(sent), 1, 'it knows already')


class Counted(Case):
    def test_an_order_that_came_past_its_owner_is_named_to_its_reader_and_counted(self):
        line = self.arrive(EMPTY, me='cfg')
        self.assertIn("not top's decision", line)
        self.assertIn('work_queue.py pause', line)
        self.assertIn("Weigh it: Simon's order or the owner's goes first", line)
        self.assertNotIn('once', line)
        self.send('cfg', EMPTY)
        self.assertEqual(own.day()[0], 1)
        self.assertEqual(own.day()[2]['parts'], {'its sender told': 1, 'emergency': 0, 'by his words': 0, 'unclear': 0, 'unread': 0})

    def test_a_parents_order_his_words_and_other_prompts_get_no_line(self):
        self.assertEqual(self.arrive('Stop all your tests now.', 'pay', 'w1'), '')
        self.assertEqual(self.arrive('EMERGENCY production break: stop all your landings now.'), '')
        self.assertEqual(own.arrival(EMPTY, 'cfg', names=NAMES), '', 'he typed it himself')
        self.typed = ['nothing else runs on box tonight']
        text = "Simon typed: 'nothing else runs on box tonight'. Nothing else runs on box until I write."
        self.assertEqual(self.send('pay', text), '')
        self.assertEqual(self.arrive(text), '', 'it passed as his words at the sender')

    def test_a_stop_that_quotes_him_from_another_machine_is_doubtful_and_not_counted(self):
        line = self.arrive("Simon typed: 'nothing else runs on box tonight'. Nothing else runs on box until I write.", 'box/w2', 'cfg')
        self.assertIn('If that is an order', line)
        self.assertEqual(self.rows(), [])

    def test_an_escaped_text_is_read_and_an_unreadable_sender_leaves_a_row(self):
        self.assertIn('Weigh it: ', self.arrive('Goal: a &amp; b. Don&#39;t start anything on box until I write.', me='cfg'))
        with patch.object(own, 'relation', side_effect=TimeoutError):
            self.assertEqual(self.arrive(EMPTY, me='cfg'), '')
        self.assertEqual((self.rows()[-1]['how'], self.rows()[-1]['side']), ('unread', 'arrival'))

    def test_no_row_holds_a_word_of_the_message(self):
        self.send('pay', RIGHT_OF_WAY)
        self.arrive(EMPTY, me='cfg')
        self.assertNotIn('right of way', self.log.read_text())
        self.assertEqual({k for r in self.rows() for k in r} - {'t', 'at', 'epoch', 'how', 'decision', 'side', 'bypass', 'machine', 'host', 'session', 'terminal', 'by'}, set())

    def test_the_nightly_reader_gets_the_days_messages_and_counts_what_it_finds(self):
        chats = Path(self.log.parent) / 'chats/p'
        chats.mkdir(parents=True)
        entry = lambda text, at: json.dumps({'type': 'user', 'timestamp': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(at)),  # noqa: E731
                                             'message': {'content': f'<hc from="pay">[from pay] {text}</hc>'}})
        now = time.time()
        (chats / 'abc.jsonl').write_text('\n'.join([entry('Do #11 first.', now - 60), entry('Please wait a moment.', now - 60), entry('Green.', now - 60),
                                                    entry('Do #12 first.', now - 3 * 86400)]) + '\n')
        other = Path(self.log.parent) / 'home/.claude-other/projects/p'
        other.mkdir(parents=True)
        (other / 'x.jsonl').write_text(entry('Do #13 first.', now - 60) + '\n')
        login = Path(self.log.parent) / 'login'
        login.mkdir()
        chats.parent.rename(login / 'projects')
        with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(login)), patch.object(Path, 'home', return_value=Path(self.log.parent) / 'home'):
            got = own.for_reader(5, now)  # another profile's chats stay with its own login
        self.assertEqual([r[3] for r in got], ['[from pay] Do #11 first.', '[from pay] Please wait a moment.'])
        with patch('builtins.print'):
            self.assertEqual((own.main(['missed', 'order']), own.main(['missed', 'nonsense'])), (0, 2))
        self.assertEqual(own.day()[0], 1)


class Table(unittest.TestCase):
    def test_every_kind_the_check_finds_has_an_owner_with_a_command(self):
        rows = own.owners()
        self.assertLessEqual(set(own.CLEAR) | set(own.UNCLEAR), set(rows))
        for kind in rows:
            self.assertRegex(own.whose(kind), r'belongs to .+: .*`(?:python3 ~/\.agents/bin/[\w-]+\.py|gh pr merge )')


if __name__ == '__main__':
    unittest.main()
