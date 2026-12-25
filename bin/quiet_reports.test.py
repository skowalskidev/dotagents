#!/usr/bin/env python3
"""The label rule on invented messages and stand-in terminals; no real send, chat, clock or private setting is touched."""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_door as door  # noqa: E402
import agent_roles  # noqa: E402
import quiet_reports as qr  # noqa: E402
import supervisor  # noqa: E402
import worker_liveness as wl  # noqa: E402

TZ = ZoneInfo('Asia/Tokyo')


def clock(text, day=5):
    hour, minute = map(int, text.split(':'))
    return dt.datetime(2026, 1, day, hour, minute, tzinfo=TZ).timestamp()


def terminal(address, parent=None, **labels):
    return address, {'address': address, 'parent': parent, 'labels': labels}


FLEET = dict([terminal('t1', role='orchestrator', profile='p'), terminal('t2', 't1', role='sub-orchestrator', profile='p'),
              terminal('t3', 't1', role='sub-orchestrator', scope='config', profile='p'), terminal('t4', 't2'), terminal('t5', role='reviewer'),
              terminal('t6'), terminal('t7', 't6')])


class Quiet(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'identity.json').write_text(json.dumps({'sleepPlacement': {'timeZone': 'Asia/Tokyo'}}))
        env = patch.dict(os.environ, AGENT_DOOR_STATE=str(self.root / 'door'), AGENT_ORCHESTRATOR_LOG=str(self.root / 'log.jsonl'),
                         AGENT_IDENTITY_FILE=str(self.root / 'identity.json'), HOME=str(self.root), HC_TERMINAL_ID='t2',
                         WORKER_LIVENESS_STATE=str(self.root / 'live'), AGENT_SENDS_STORE=str(self.root / 'sends.jsonl'))
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('CLAUDE_CODE_SESSION_ID', None)
        for stop in (patch.object(wl.subprocess, 'run', side_effect=AssertionError('a real program was started')), patch.object(qr, 'LAG_S', 0)):
            stop.start()
            self.addCleanup(stop.stop)

    def get(self, address):
        return FLEET.get(address, {})

    def try_(self, text, at='10:00', to='t1', sender='t2', transcript='', day=5):
        return qr.refusal(to, text, transcript, sender, self.get, clock(at, day))

    def send(self, text, at='10:00', to='t1', sender='t2', transcript='', day=5):
        why = self.try_(text, at, to, sender, transcript, day)
        if not why:
            qr.settle(to, text, sender, self.get, clock(at, day))
        return why

    def kept(self, sender='t2', part='kept'):
        path = qr.box_path(sender)
        return [k['text'] for k in json.loads(path.read_text())[part]] if path.exists() else []

    def chat(self, *messages):
        path = self.root / 'chat.jsonl'
        path.write_text(''.join(json.dumps(dict(type='user', timestamp=dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat(),
                                                message=dict(role='user', content=text))) + '\n' for at, text in messages))
        return str(path)

    def test_a_message_without_a_label_is_refused_and_kept_privately(self):
        for sender in ('t2', 't3', 't4'):
            why = self.try_('The table is built, all rows read.', sender=sender)
            self.assertTrue(why.startswith(qr.REFUSED), sender)
            for part in ('one of READY, BLOCKED/BLOCKER, QUESTION FOR SIMON/NEEDS SIMON, RISK, CONFLICT, ANSWER.', '11:45 to 12:30 (JST)', str(qr.box_path(sender))):
                self.assertIn(part, why)
            self.assertNotIn('PROGRESS', why)
            self.assertEqual(self.kept(sender), ['The table is built, all rows read.'])
            self.assertEqual(qr.box_path(sender).stat().st_mode & 0o777, 0o600)
            self.assertEqual(qr.box_path(sender).parent.stat().st_mode & 0o777, 0o700)
        self.try_('[from lead]  The table is built,\nall rows read.')
        self.assertEqual(len(self.kept()), 1, 'the same text is kept once')

    def test_each_label_opens_the_door(self):
        for text in ('READY: #12 at abc1234', 'READY #12 at abc1234', 'ready, preserved: abc1234, learned: x', 'REPORT: blocked | no key', 'BLOCKER: x',
                     '[from lead] RISK, the queue stands still', 'QUESTION FOR SIMON: a or b', 'NEEDS SIMON: a word', 'CONFLICT: two orders',
                     'PROGRESS: half\nRISK: the other half is lost', '\n\nRisk now: swap is full', 'READY: x\nSUMMARY: the rest\nANSWER: y', 'DONE: x\nREADY: y'):
            self.assertEqual(self.try_(text), '', text)
        for text in ('t2: DONE it is', 'All fine.\nREADY: x', '> READY: quoted', 'Undone: x', 'PROGRESS: half', 'REPORT: progress'):
            self.assertIn('NOT SENT', self.try_(text), text)

    def test_done_waits_and_ready_goes(self):
        for text in ('DONE: #12 is live', 'done, preserved: abc1234', 'REPORT: done', 'DONE: ready: merge #12'):
            why = self.try_(text)
            self.assertIn('it asks nothing of the Orchestrator now', why, text)
            for line in ('READY is a result it must act on now: merge, put to Simon, or release something or someone that waits.',
                         'ANSWER carries the fact, verdict or choice it asked for, or a question back; a "seen", "started" or "still running" waits.',
                         'a correction of something it or Simon acts on, or a warning inside a good result, is RISK', 'Everything else, DONE included'):
                self.assertIn(line, why)
        self.assertEqual(len(self.kept()), 4)
        self.assertEqual(self.send('READY: merge #12'), '')
        self.assertNotIn('DONE: ready: merge #12', self.kept(), 'the same news under the right label leaves the file')

    def test_a_computed_label_is_named_and_not_kept(self):
        why = self.try_('$(cat /nowhere/x.md)')
        self.assertIn('computed by the shell', why)
        self.assertEqual(self.kept(), [])
        self.assertEqual(self.try_('READY: $(cat /nowhere/x.md)'), '')

    def test_who_is_never_held_back(self):
        for to, sender in (('t5', 't2'), ('t2', 't4'), ('t4', 't2'), ('t1', 't5'), ('t1', 't6'), ('t6', 't7'), ('gone', 't2'), ('t1', 'gone'), ('t1', '')):
            self.assertEqual(self.try_('plain words', to=to, sender=sender), '', (to, sender))
        with patch.object(qr, 'upward', side_effect=RuntimeError('fixture')):
            self.assertEqual(self.try_('plain words'), '')
        self.assertEqual(self.kept(), [])

    def test_answer_passes_once_per_question(self):
        ask = self.chat((clock('09:00'), '<hc from="box/t1">Which head is final?</hc>'))
        self.assertEqual(self.send('ANSWER: abc1234', transcript=ask), '')
        self.assertIn('asked you nothing', self.try_('ANSWER: and one more thing', '10:05', transcript=ask))
        self.assertEqual(self.kept(), ['ANSWER: and one more thing'])
        again = self.chat((clock('09:00'), '<hc from="t1">Which head is final?</hc>'), (clock('10:10'), '[from t1] Please send me the link.'))
        self.assertEqual(self.send('RISK: something else', '10:11', transcript=again), '')
        self.assertEqual(self.try_('ANSWER: the link', '10:12', transcript=again), '', 'a risk in between uses up no question')
        for words in ('<hc from="t1">#12 is in the queue since 10:00.</hc>', '<hc from="t9">Which head is final?</hc>', 'Which head is final?',
                      '<hc from="t1">See https://x.example/?a=1</hc>'):
            self.assertIn('NOT SENT', self.try_('ANSWER: x', sender='t4', transcript=self.chat((clock('09:00'), words))), words)
        self.assertEqual(self.try_('ANSWER: x', transcript=str(self.root / 'none.jsonl')), '', 'an unreadable chat lets it through')

    def test_a_question_the_chat_file_shows_a_moment_later_still_counts(self):
        late = self.chat((clock('09:00'), 'work goes on'))
        arrive = lambda _s: self.chat((clock('09:00'), 'work goes on'), (clock('09:59'), '<hc from="t1">Which head?</hc>'))  # noqa: E731
        with patch.object(qr.time, 'sleep', side_effect=arrive):
            self.assertEqual(self.try_('ANSWER: abc1234', transcript=late), '')

    def test_summary_once_per_window_in_the_orchestrators_timezone(self):
        for at in ('11:45', '12:30', '15:45', '16:30', '19:45', '20:30'):
            self.assertEqual(self.try_('SUMMARY: nothing new', at, sender='t4'), '', at)
        for at, following in (('11:44', '11:45 to 12:30'), ('12:31', '15:45 to 16:30'), ('18:00', '19:45 to 20:30'), ('23:00', '11:45 to 12:30')):
            why = self.try_('SUMMARY: nothing new', at, sender='t4')
            self.assertIn('only in its window', why, at)
            self.assertIn(following, why, at)
        self.assertEqual(self.send('SUMMARY: one', '11:50'), '')
        self.assertIn('of this window is out', self.try_('SUMMARY: two', '12:10'))
        self.assertIn('15:45 to 16:30', self.try_('SUMMARY: two', '12:10'))
        self.assertEqual(self.send('SUMMARY: two, kept: 1', '15:50'), '')

    def test_a_summary_cannot_forget_what_was_kept(self):
        self.try_('first news')
        self.try_('PROGRESS: second news')
        why = self.try_('SUMMARY: all calm', '12:00')
        for part in ('2 kept texts', '`kept: 2`', '1. first news', '2. PROGRESS: second news', str(qr.box_path('t2'))):
            self.assertIn(part, why)
        self.assertEqual(len(self.kept()), 2, 'the refused summary itself is sent again at once, so it is not kept')
        self.assertIn('kept: 2', self.try_('SUMMARY: all calm, kept: 1', '12:00'))
        self.assertEqual(self.send('SUMMARY: first and second news. kept: 2', '12:00'), '')
        self.assertEqual((self.kept(), self.kept(part='told')), ([], ['first news', 'PROGRESS: second news']))
        logged = [json.loads(x) for x in (self.root / 'log.jsonl').read_text().splitlines()]
        self.assertEqual([(r['t'], r.get('why', r.get('kept'))) for r in logged], [('quiet-refusal', w) for w in (
            'no-label', 'routine', 'kept-left-out', 'kept-left-out')] + [('quiet-summary', 2)])
        self.assertNotIn('news', json.dumps(logged))
        self.assertEqual({k['by'] for k in json.loads(qr.box_path('t2').read_text())['told']}, {'summary'})

    def test_a_text_sent_again_under_a_label_leaves_the_file(self):
        self.try_('the disk is full')
        self.try_('a small thing')
        self.assertEqual(self.send('[from lead] RISK: the disk is full', '10:40'), '')
        self.assertEqual(self.kept(), ['a small thing'])
        row, = json.loads(qr.box_path('t2').read_text())['told']
        self.assertEqual((row['by'], row['told'] - row['at']), ('risk', 2400))

    def test_without_a_timezone_a_summary_passes_and_still_names_the_kept(self):
        (self.root / 'identity.json').write_text('{}')
        self.assertIn('next SUMMARY.', self.try_('news'))
        self.assertIn('kept: 1', self.try_('SUMMARY: x', '03:00'))
        self.assertEqual(self.try_('SUMMARY: x kept: 1', '03:00'), '')

    def hook(self, command, event='PreToolUse', **extra):
        with patch.object(wl, 'hc_json', side_effect=lambda args, *a, **k: self.get(args[1])), patch.object(door, '_get', self.get), \
                patch.object(qr.refusal, '__defaults__', ('', None, self.get, None)), patch.object(qr.settle, '__defaults__', (None, self.get, None)), \
                patch.object(wl, 'count_sends') as counted, patch('builtins.print') as out, \
                patch.object(sys, 'stdin', io.StringIO(json.dumps(dict(hook_event_name=event, session_id='s', tool_input=dict(command=command), **extra)))):
            wl.main(['delivery-hook'])
        said = [json.loads(c.args[0])['hookSpecificOutput'] for c in out.call_args_list]
        return (said[0] if said else {}), counted.called

    def test_the_send_hook_denies_before_the_send_is_noted_and_settles_after_it(self):
        said, counted = self.hook("hc send t1 'some news'")
        self.assertEqual((said['permissionDecision'], counted), ('deny', False))
        self.assertFalse((self.root / 'sends.jsonl').exists(), 'a refused text left no note of a send')
        said, counted = self.hook("cd /r && hc send t1 'RISK: some news'")
        self.assertEqual((said.get('permissionDecision'), counted), (None, True))
        self.assertEqual(self.kept(), ['some news'], 'before the send nothing is settled')
        self.hook("cd /r && hc send t1 'RISK: some news'", 'PostToolUse', tool_response='{"error": {"kind": "x", "message": "y"}}')
        self.assertEqual(self.kept(), ['some news'], 'an undelivered send settles nothing')
        self.hook("cd /r && hc send t1 'RISK: some news'", 'PostToolUse', tool_response='{"turn": 3}')
        self.assertEqual(self.kept(), [])

    def dispatch(self, text, **kwargs):
        with patch.object(wl, 'untagged_sender', return_value=[]), patch.object(wl, 'confirm_send', return_value=dict(delivered=True)) as sent, \
                patch('machine_allocator.machine_alias', return_value=None), patch('machine_allocator.read_registry', return_value={}), \
                patch('machine_allocator.start_order_guard', side_effect=lambda *a, **k: contextlib.nullcontext(True)), patch.object(door, 'check'), \
                patch.object(qr.refusal, '__defaults__', ('', None, self.get, None)), patch.object(qr.settle, '__defaults__', (None, self.get, None)):
            return wl.dispatch('t1', text, **kwargs), sent.called

    def test_a_typed_report_command_is_judged_and_a_programs_message_is_not(self):
        result, sent = self.dispatch('some news', typed=True)
        self.assertEqual((result['delivered'], result.get('refused'), sent), (False, True, False))
        self.assertIn('NOT SENT', result['next'])
        self.assertTrue(self.dispatch('RISK: some news', typed=True)[0]['delivered'])
        self.assertEqual(self.kept(), [], 'the sent text is settled')
        result, sent = self.dispatch('ALERT: a deploy broke production')
        self.assertEqual((result['delivered'], sent), (True, True))

    def test_the_command_lines_say_that_an_agent_typed_the_message(self):
        with patch.object(wl, 'dispatch', return_value=dict(delivered=False, refused=True, next='NOT SENT: x')) as sent, contextlib.redirect_stdout(io.StringIO()), \
                patch.object(agent_roles, 'profile_here', return_value=('p', True)), patch.object(agent_roles, 'find', return_value=dict(address='t1', status='idle')):
            self.assertEqual(wl.main(['send', 't1', 'news']), 1)
            self.assertEqual(agent_roles.main(['send', 'orchestrator', '--cwd', '/r', 'news']), 4)
            with patch.object(agent_roles, 'reply_route', return_value=dict(role='orchestrator', profile='p')), \
                    patch.object(agent_roles.boundaries, 'profiles', return_value={'p': {}}):
                self.assertEqual(agent_roles.main(['report-own-fault', '--cwd', '/r', 'news']), 4)
            self.assertEqual([c.kwargs.get('typed') for c in sent.call_args_list], [True] * 3)
            sent.reset_mock()
            sent.return_value = dict(delivered=True)
            with patch('ask_binding.forward_text', return_value='his words'), patch('ask_binding.transcript_for', return_value=''):
                self.assertEqual(agent_roles.main(['forward', 'orchestrator', '--cwd', '/r', '--quote', 'his words']), 0)
            agent_roles.send(agent_roles.load(), 'orchestrator', '/r', 'ALERT: production')
            self.assertEqual([c.kwargs.get('typed') for c in sent.call_args_list], [None] * 2, 'his words and a program pass')

    def test_the_session_message_tool_meets_the_same_rule(self):
        spec = importlib.util.spec_from_file_location('walk_guard', Path(__file__).resolve().parent.parent / 'hooks/orchestrator-walk-guard.py')
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        live = dict(tops={'t1'}, terms={'t1': dict(name='top-lead')})

        def call(to, message):
            payload = dict(hook_event_name='PreToolUse', tool_name='SendMessage', session_id='none', tool_input=dict(to=to, message=message))
            with patch.object(guard.roles_mod, 'seats', return_value=live), patch.object(door, 'check') as counted, \
                    patch.object(qr.refusal, '__defaults__', ('', None, self.get, None)), patch.object(qr.settle, '__defaults__', (None, self.get, None)), \
                    patch.object(guard.fwg, 'is_orchestrator', return_value=False), contextlib.redirect_stdout(io.StringIO()) as out, \
                    patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))):
                guard.main()
            return 'deny' in out.getvalue(), counted.called
        self.assertEqual(call('top-lead [ab12]', 'some news'), (True, False))
        self.assertEqual(call('t1', 'RISK: some news'), (False, True))
        self.assertEqual(self.kept(), [])
        self.assertEqual(call('my-helper', 'go on'), (False, False))

    def test_the_window_reminds_a_sender_once_and_names_an_ended_ones_file(self):
        self.try_('news one')
        self.try_('news two', sender='t4')
        ended = dict(FLEET, t4=dict(FLEET['t4'], finished_ms=5))
        out = []
        go = lambda at, day=5: qr.remind(lambda to, text: out.append((to, text)) or True, lambda a: ended.get(a, {}), clock(at, day))  # noqa: E731
        self.assertEqual((go('11:00'), out), (0, []))
        self.assertEqual(go('11:50'), 2)
        self.assertEqual([to for to, _ in out], ['t2', 't1'])
        self.assertIn('kept: 1', out[0][1])
        self.assertIn(str(qr.box_path('t4')), out[1][1])
        self.assertEqual((self.kept('t4'), self.kept('t4', 'told')), ([], ['news two']))
        self.assertEqual(go('12:20'), 0, 'once per window')
        self.assertEqual(go('15:50'), 1, 'the live sender hears it again in the next one')
        self.assertEqual(self.send('SUMMARY: kept: 1', '15:55'), '')
        self.try_('news three', '15:56')
        self.assertEqual(go('16:20'), 0, 'its summary of this window is out')
        self.assertEqual(self.send('SUMMARY: kept: 1', '19:46'), '')
        self.try_('news four', '19:47')
        self.assertEqual(go('19:50'), 0, 'a summary in this window is reminder enough')
        with patch.object(qr, 'remind', return_value=3) as asked, patch.object(supervisor, 'pass_lock', side_effect=lambda *a: contextlib.nullcontext(True)):
            self.assertEqual((supervisor.kept_pass(dry=True), asked.called), (0, False))
            self.assertEqual(supervisor.kept_pass(), 3)

    def test_the_background_pass_asks_for_the_reminder(self):
        self.assertIn('result["kept_reports"] = kept_pass(dry)', Path(supervisor.__file__).read_text())

    def test_one_command_switches_it_off_and_on(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            qr.main(['off'])
            self.assertEqual(self.try_('plain words'), '')
            qr.main(['on'])
            self.assertIn('NOT SENT', self.try_('plain words'))
        self.assertEqual(out.getvalue().split(), 'quiet reports: off on this machine quiet reports: on on this machine'.split())
        rules = door.table()
        rules['quiet_reports']['enabled'] = False
        with patch.object(door, 'table', return_value=rules):
            self.assertEqual(self.try_('plain words'), '')

    def test_the_days_counts_name_role_kind_and_reason_and_no_text(self):
        self.try_('PRIVATE FIXTURE')
        self.try_('PROGRESS: PRIVATE FIXTURE', sender='t3')
        door.check('t1', 'DONE: PRIVATE FIXTURE', 't2', self.get, clock('10:00'))
        door.check('t4', 'PRIVATE FIXTURE', 't2', self.get, clock('10:00'))
        door.check('gone', 'PRIVATE FIXTURE', 'gone', self.get, clock('10:00'))
        rows = {(r['sender'], r['kind']): r for r in qr.report(1, clock('10:01'))}
        self.assertEqual(rows['sub-orchestrator', 'unknown']['refused'], {'no-label': 1})
        self.assertEqual(rows['sub-orchestrator', 'unknown']['passed'], 0, 'a message to a worker is not counted here')
        self.assertEqual(rows['config sub-orchestrator', 'progress']['refused'], {'routine': 1})
        self.assertEqual((rows['sub-orchestrator', 'done']['passed'], rows['unread', 'unknown']['passed'], len(rows)), (1, 1, 4))
        self.assertEqual({r['day'] for r in rows.values()}, {'2026-01-05'})
        self.assertNotIn('PRIVATE', json.dumps(list(rows.values())) + (door.state_dir() / 'messages.jsonl').read_text())
        self.assertEqual(sum(r['count'] for r in door.counts(1, clock('10:01'))), 3, 'a refused try is no send')
        with patch.object(door, 'rows', return_value=None), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(qr.main(['report']), 1)


if __name__ == '__main__':
    unittest.main()
