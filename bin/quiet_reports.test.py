#!/usr/bin/env python3
"""The label rule on invented messages and stand-in terminals; no real send, chat, clock or private setting is touched."""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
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


LEAD = dict(role='sub-orchestrator', profile='p')
FLEET = dict([terminal('t1', role='orchestrator', profile='p'), terminal('t2', 't1', area='pr-checks', **LEAD),
              terminal('t3', 't1', area='config', scope='config', **LEAD), terminal('t4', 't2'), terminal('t5', role='reviewer', profile='p'),
              terminal('t6'), terminal('t7', 't6'), terminal('t8', 't1', area='after-merge', **LEAD), terminal('t9', 't1'),
              terminal('t10', 't1', area='design', **LEAD), terminal('t12', 't1', role='worker', area='pr-checks', profile='p'), terminal('t11', role='orchestrator', profile='q')])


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
        stop = patch.object(wl.subprocess, 'run', side_effect=AssertionError('a real program was started'))
        stop.start()
        self.addCleanup(stop.stop)

    def get(self, address):
        return FLEET.get(address, {})

    def looked(self, at=None):
        """The five-minute watch has just looked, so a text may be held."""
        path = qr.looked_file()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch()
        os.utime(path, (at or time.time(),) * 2)

    def try_(self, text, at='10:00', to='t1', sender='t2', day=5, looked=True, get=None, computed=False):
        if looked:
            self.looked(clock(at, day))
        return qr.refusal(to, text, sender, get or self.get, clock(at, day), computed)

    def send(self, text, at='10:00', to='t1', sender='t2', transcript='', day=5):
        why = self.try_(text, at, to, sender, day)
        if not why:
            qr.settle(to, text, sender, self.get, clock(at, day), transcript=transcript)
        return why

    def logged(self, kind):
        path = self.root / 'log.jsonl'
        return [r for r in map(json.loads, path.read_text().splitlines() if path.exists() else []) if r['t'] == kind]

    def kept(self, sender='t2', part='kept'):
        path = qr.box_path(sender)
        return [k['text'] for k in json.loads(path.read_text())[part]] if path.exists() else []

    def ids(self, sender='t2'):
        return 'kept: ' + ', '.join(k['id'] for k in json.loads(qr.box_path(sender).read_text())['kept'])

    def chat(self, *messages):
        path = self.root / 'chat.jsonl'
        path.write_text(''.join(json.dumps(dict(type='user', timestamp=dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat(),
                                                message=dict(role='user', content=text))) + '\n' for at, text in messages))
        return str(path)

    def test_a_message_without_a_label_is_refused_and_kept_privately(self):
        for sender in ('t2', 't3', 't8'):
            why = self.try_('The table is built, all rows read.', sender=sender)
            self.assertTrue(why.startswith(qr.REFUSED), sender)
            for part in ('one of READY, BLOCKED/BLOCKER, QUESTION FOR SIMON/NEEDS SIMON, RISK, CONFLICT, ANSWER.', '11:45 to 12:30 (JST)', str(qr.box_path(sender))):
                self.assertIn(part, why)
            self.assertNotIn('PROGRESS', why)
            self.assertEqual(self.kept(sender), ['The table is built, all rows read.'])
            row, = json.loads(qr.box_path(sender).read_text())['kept']
            self.assertEqual((row['sender'], row['at'], row['to'], len(row['id'])), (sender, clock('10:00'), 't1', 8))
            self.assertEqual(qr.box_path(sender).stat().st_mode & 0o777, 0o600)
            self.assertEqual(qr.box_path(sender).parent.stat().st_mode & 0o777, 0o700)
        self.try_('[from lead]  The table is built,\nall rows read.')
        self.assertEqual(len(self.kept()), 1, 'the same text is kept once')

    def test_each_label_opens_the_door(self):
        for text in ('READY: #12 at abc1234', 'READY #12 at abc1234', 'ready, preserved: abc1234, learned: x', 'REPORT: blocked | no key', 'BLOCKER: x',
                     '[from lead] RISK, the queue stands still', 'QUESTION FOR SIMON: a or b', 'NEEDS SIMON: a word', 'CONFLICT: two orders',
                     'PROGRESS: half\nRISK: the other half is lost', '\n\nRisk now: swap is full', 'READY: x\nSUMMARY: the rest\nANSWER: y', 'DONE: x\nREADY: y',
                     '**READY**: #12', '- ANSWER: abc', '## READY #12', 'ANSWER: x\nDONE: y\nSUMMARY: z'):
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

    def test_words_the_shell_still_computes_are_refused_and_never_kept(self):
        for command in ('hc send t1 "$(cat /nowhere/x.md)"', 'hc send t1 "DONE: $(cat /nowhere/x.md)"', 'N=$(gh x); hc send t1 "DONE: $N rows"',
                        'hc send t1 "DONE: at $(date)"', 'hc send t1 "DONE: `git rev-parse HEAD`"', "hc send t1 \"$(cat <<EOF\nDONE: $N\nEOF\n)\"",
                        f"echo x > {self.root}/r.md; hc send t1 \"DONE: $(cat {self.root}/r.md)\"", f'python3 gen.py --out {self.root}/r.md && hc send t1 "$(cat {self.root}/r.md)"',
                        f'make report; hc send t1 "$(cat {self.root}/r.md)"'):
            (self.root / 'r.md').write_text('yesterday')
            why = self.hook(command)[0].get('permissionDecisionReason', '')
            self.assertIn('Your text is NOT kept', why, command)
            self.assertNotIn('goes out by itself', why, command)
            self.assertEqual(self.kept(), [], command)
        self.assertIn('computed by the shell', self.hook('hc send t1 "$(cat /nowhere/x.md)"')[0]['permissionDecisionReason'])
        self.assertEqual(self.hook('hc send t1 "READY: $(cat /nowhere/x.md)"')[0], {}, 'a label that can be read decides')
        self.try_('some news')
        self.assertIn('NOT kept', self.try_('SUMMARY: old words', '11:50', computed=True), 'the ids it names cannot be read')

    def test_the_kept_text_is_the_text_the_shell_would_send(self):
        (self.root / 'r.md').write_text('costs $5, see `x`')
        for command, text in (("hc send t1 \"DONE: $(cat <<'EOF'\ntable built\nThe loss was $40 a day, it's \"new\"\nEOF\n)\"", 'DONE: table built\nThe loss was $40 a day, it\'s "new"'),
                              ("hc send t1 \"$(cat <<'EOF'\nplain words\nEOF\n)\"", 'plain words'), ("hc send t1 'DONE: `x` for $5'", 'DONE: `x` for $5'),
                              ('N=4; hc send t1 "DONE: $N rows at \\$5"', 'DONE: 4 rows at $5'),
                              (f'hc send t1 "DONE: $(cat {self.root}/r.md)"', 'DONE: costs $5, see `x`')):
            self.assertIn('Your text is kept', self.hook(command)[0].get('permissionDecisionReason', ''), command)
            self.assertEqual(self.kept()[-1], text)
        self.assertEqual(self.hook("hc send t1 \"$(cat <<'EOF'\nRISK: production is down\nEOF\n)\"")[0], {}, 'an urgent heredoc goes at the first try')

    def test_a_warning_goes_at_the_first_try_however_it_is_written(self):
        for text in ('**RISK**: down', '- RISK: down', '⚠️ RISK: down', '1. BLOCKED: no key', 'SUMMARY: x\nRISK: down', 'DONE: a\n**RISK**: lost',
                     'DONE: a. RISK: money lost', 'Fixed.\nBLOCKED: no key', 'PROGRESS: x\n- CONFLICT: two orders', 'DONE: a\nNEEDS SIMON: a word'):
            self.assertEqual(self.try_(text, '18:00'), '', text)
        for text in ('DONE: a\n> RISK: quoted', 'DONE: a\n```\nRISK: code\n```', 'DONE: the label `RISK`: is counted', 'DONE: no risk: all calm'):
            self.assertIn('NOT SENT', self.try_(text, '18:00'), text)

    def test_a_label_that_says_there_is_nothing_opens_no_door(self):
        for n, text in enumerate(('BLOCKED: none', 'RISK: none', 'No RISK: all good', 'no **BLOCKER**: x', '**RISK**: None.', 'RISK: 0', 'RISK: no', 'CONFLICT: nothing!',
                                  'DONE: a\nRISK: none (read twice)\nBLOCKED: no', 'DONE: a. BLOCKED: none, RISK: none', 'RISK: none\nDONE: a', 'SUMMARY: a\nBLOCKED: none',
                                  'BLOCKED: none | RISK: none - all read')):
            self.assertIn('NOT SENT', self.try_(text, '18:00'), text)
            if 'DONE' in text:
                self.assertEqual(self.kept()[-1], text, 'the whole text is kept')
        for text in ('BLOCKED: none of the servers answers', 'RISK: 0.5% of the payments fail', 'BLOCKED: no key', 'BLOCKED: no, the key is missing', 'RISK: 0, all payments fail', 'QUESTION FOR SIMON: No. 12 or No. 13?', 'RISK: none, but one person paid twice', 'RISK: nothing works',
                     'BLOCKED: none\nRISK: money lost', 'No BLOCKER: x. RISK: money lost', 'Read? No. RISK: money lost', 'RISK: none\nREADY: #12'):
            self.assertEqual(self.try_(text, '18:00'), '', text)
        self.assertEqual(self.send('RISK: none\nSUMMARY: a ' + self.ids(), '19:50'), '')
        self.assertIn('is out', self.try_('SUMMARY: b', '19:55'), 'it used up its window')

    def test_who_is_never_held_back(self):
        self.assertIn('NOT SENT', self.try_('plain words'), 'the control: the same words of a lead to its Orchestrator')
        for case, to, sender in (("a worker to its lead", 't2', 't4'), ("a lead's worker to the Orchestrator", 't1', 't4'),
                                 ("the Orchestrator's own worker", 't1', 't9'), ("a worker with an area's label", 't1', 't12'), ("a lead to another lead", 't3', 't2'), ("a lead to its worker", 't4', 't2'),
                                 ("a lead to the Reviewer", 't5', 't2'), ("the Reviewer to the Orchestrator", 't1', 't5'),
                                 ("a lead of another area", 't1', 't10'), ("a lead to another profile's Orchestrator", 't11', 't2'),
                                 ("no role", 't1', 't6'), ("no Orchestrator", 't6', 't7'), ("unread receiver", 'gone', 't2'), ("unread sender", 't1', 'gone'),
                                 ("no sender", 't1', '')):
            self.assertEqual(self.try_('plain words', to=to, sender=sender), '', case)
        self.assertEqual([p.stem for p in qr.boxes()], ['t2'])

    def test_a_fault_lets_the_message_through(self):
        with patch.object(qr, 'upward', side_effect=RuntimeError('fixture')):
            self.assertEqual(self.try_('plain words'), '')
        self.assertEqual(self.kept(), [])

    def test_an_answer_always_goes_and_the_count_shows_the_unasked_ones(self):
        two = self.chat((clock('09:00'), '<hc from="box/t1">Check whether the refund went out.</hc>'), (clock('09:01'), '[from t1] How many rows are lost?'))
        for n, (text, at, asked) in enumerate((('ANSWER: abc1234', '10:00', True), ('ANSWER: 40 rows', '10:05', True), ('ANSWER: one more thing', '10:10', False),
                                               ('ANSWER: x\nDONE: y\nSUMMARY: z', '10:15', False))):
            self.assertEqual(self.send(text, at, transcript=two), '', text)
            self.assertIs(self.logged('quiet-answer')[n]['asked'], asked, text)
        handover = self.chat((clock('09:30'), 'you owe t1 the number of lost rows'), (clock('09:31'), '<hc from="t9">Which head?</hc>'))
        self.assertEqual(self.send('ANSWER: 40', sender='t8', transcript=handover), '', 'a restarted lead whose chat lacks the question')
        self.assertIs(self.logged('quiet-answer')[-1]['asked'], False)
        self.assertEqual(self.send('ANSWER: 40', sender='t3', transcript=str(self.root / 'none.jsonl')), '')
        self.assertIsNone(self.logged('quiet-answer')[-1]['asked'], 'an unread chat is no misuse')
        noted = {(r['sender'], r['kind']): r['noted'] for r in qr.report(1, clock('11:00'))}
        self.assertEqual(noted, {('sub-orchestrator', 'answer'): {'unasked': 3}})
        self.assertEqual([k for s in ('t2', 't3', 't8') for k in self.kept(s)], [])

    def test_nothing_is_held_without_a_proven_way_out(self):
        self.assertEqual(self.try_('news', looked=False), '', 'the watch never looked here')
        self.looked(clock('09:45'))
        self.assertEqual(self.try_('news', '10:00', looked=False), '', 'its last look is 15 minutes old')
        self.assertIn('NOT SENT', self.try_('news', '09:59', looked=False))
        far = lambda a: dict(FLEET[a], address='box/' + a) if a == 't1' else FLEET.get(a, {})  # noqa: E731
        self.assertEqual(self.try_('other news', get=far), '', 'the Orchestrator is on another machine')
        self.assertEqual(self.try_('SUMMARY: at any hour', '18:00', looked=False), '')
        self.assertEqual(self.kept(), ['news'])
        self.assertEqual([r['why'] for r in self.logged('quiet-unheld')], ['no-watch', 'no-watch', 'other-machine', 'no-watch'])
        rows = {r['kind']: (r['noted'], r['refused']) for r in qr.report(1, clock('19:00'))}
        self.assertEqual(rows, {'unknown': ({'no-watch': 2, 'other-machine': 1}, {'no-label': 1}), 'summary': ({'no-watch': 1}, {})})
        self.look('18:05')
        self.assertIn('NOT SENT', self.try_('later news', '18:06', looked=False), 'a look of the watch opens the holding again')

    def test_a_lead_hears_which_texts_wait_while_the_watch_stands_still(self):
        self.try_('news')
        self.try_('other news')
        settle = lambda text, at: qr.settle('t1', text, 't2', self.get, clock(at))  # noqa: E731
        self.assertEqual(settle('RISK: x', '10:01'), '', 'the watch looks, so they go out by themselves')
        for part in ('stands still', self.ids()[6:], str(qr.box_path('t2'))):
            self.assertIn(part, settle('plain words', '10:20'))
        with patch.object(qr, 'watch_stands', return_value=True):
            said, _ = self.hook("cd /r && hc send t1 'RISK: x'", 'PostToolUse', tool_response={'stdout': '{"turn": 3}'})
            self.assertIn(self.ids()[6:], said['additionalContext'])
            self.assertIn(self.ids()[6:], self.dispatch('RISK: x', typed=True)[0]['kept_texts'])
        self.assertEqual(settle('SUMMARY: both ' + self.ids(), '10:25'), '', 'nothing waits any more')

    def test_summary_once_per_window_in_the_orchestrators_timezone(self):
        for at in ('11:45', '12:30', '15:45', '16:30', '19:45', '20:30'):
            self.assertEqual(self.try_('SUMMARY: nothing new', at, sender='t8'), '', at)
        for at, following in (('11:44', '11:45 to 12:30'), ('12:31', '15:45 to 16:30'), ('18:00', '19:45 to 20:30'), ('23:00', '11:45 to 12:30')):
            why = self.try_('SUMMARY: nothing new', at, sender='t8')
            self.assertIn('only in its window', why, at)
            self.assertIn(following, why, at)
        self.assertEqual(self.send('SUMMARY: one', '11:50'), '')
        self.assertIn('of this window is out', self.try_('SUMMARY: two', '12:10'))
        self.assertIn('15:45 to 16:30', self.try_('SUMMARY: two', '12:10'))
        self.assertEqual(self.send('SUMMARY: two, ' + self.ids(), '15:50'), '')

    def test_a_summary_cannot_forget_what_was_kept(self):
        self.try_('first news')
        self.try_('PROGRESS: second news')
        why = self.try_('SUMMARY: all calm', '12:00')
        first, second = self.ids()[6:].split(', ')
        for part in ('2 kept texts', f'`kept: {first}, {second}`', f'{first} first news', f'{second} PROGRESS: second news', str(qr.box_path('t2'))):
            self.assertIn(part, why)
        self.assertEqual(len(self.kept()), 2, 'the refused summary itself is sent again at once, so it is not kept')
        self.assertIn(second, self.try_(f'SUMMARY: all calm, kept: {first}', '12:00'), 'one id is missing')
        text = f'SUMMARY: first and second news. kept: {first}, {second}'
        self.assertEqual(self.try_(text, '12:00'), '')
        with qr.box('t2') as state:
            state['kept'].append(dict(id='0badcafe', sender='t2', at=clock('12:00'), to='t1', text='kept while the summary was on its way'))
        qr.settle('t1', text, 't2', self.get, clock('12:00'), proved=False)
        self.assertEqual(len(self.kept()), 3, 'an unproven send takes nothing in')
        qr.settle('t1', text, 't2', self.get, clock('12:00'))
        self.assertEqual((self.kept(), self.kept(part='told')), (['kept while the summary was on its way'], ['first news', 'PROGRESS: second news']))
        self.assertEqual({k['message'] for k in json.loads(qr.box_path('t2').read_text())['told']}, {qr.short(text)})
        logged = [json.loads(x) for x in (self.root / 'log.jsonl').read_text().splitlines()]
        self.assertEqual([(r['t'], r.get('why', r.get('kept'))) for r in logged], [('quiet-refusal', w) for w in (
            'no-label', 'routine', 'kept-left-out', 'kept-left-out')] + [('quiet-summary', 0), ('quiet-summary', 2)])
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
        self.assertIn(self.ids(), self.try_('SUMMARY: x', '03:00'))
        self.assertEqual(self.try_('SUMMARY: x ' + self.ids(), '03:00'), '')

    def hook(self, command, event='PreToolUse', **extra):
        self.looked()
        with patch.object(wl, 'hc_json', side_effect=lambda args, *a, **k: self.get(args[1])), patch.object(door, '_get', self.get), \
                patch.object(qr.refusal, '__defaults__', (None, self.get, None, False)), patch.object(qr.settle, '__defaults__', (None, self.get, None, True, '')), \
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
        self.hook("cd /r && hc send t1 'RISK: some news'", 'PostToolUse', tool_response={'stdout': '', 'backgroundTaskId': 'b1'})
        self.assertEqual(self.kept(), ['some news'], 'a send in the background gave no receipt')
        self.hook("cd /r && hc send t1 'RISK: some news' && hc send t1 'RISK: more'", 'PostToolUse', tool_response={'stdout': '{"turn": 3}'})
        self.assertEqual(self.kept(), ['some news'], 'one receipt for two sends')
        self.hook("cd /r && hc send t1 'RISK: some news'", 'PostToolUse', tool_response={'stdout': '{"turn": 3}'})
        self.assertEqual(self.kept(), [])

    def dispatch(self, text, **kwargs):
        self.looked()
        with patch.object(wl, 'untagged_sender', return_value=[]), patch.object(wl, 'confirm_send', return_value=dict(delivered=True)) as sent, \
                patch('machine_allocator.machine_alias', return_value=None), patch('machine_allocator.read_registry', return_value={}), \
                patch('machine_allocator.start_order_guard', side_effect=lambda *a, **k: contextlib.nullcontext(True)), patch.object(door, 'check'), \
                patch.object(qr.refusal, '__defaults__', (None, self.get, None, False)), patch.object(qr.settle, '__defaults__', (None, self.get, None, True, '')):
            return wl.dispatch('t1', text, **kwargs), sent.called

    def test_a_typed_command_that_goes_around_an_owner_is_not_sent(self):
        with patch('decision_owner.refusal', return_value="The order of work belongs to the queue") as asked:
            result, sent = self.dispatch('RISK: these two first', typed=True)
            self.assertEqual((result['delivered'], result.get('refused'), sent), (False, True, False))
            self.assertIn('belongs to the queue Nothing was sent.', result['next'])
            asked.assert_called_once()
            self.assertTrue(self.dispatch('ALERT: a program says so')[0]['delivered'], "a program's own message always goes")
            asked.assert_called_once()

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

        def call(to, message, role='sub-orchestrator'):
            self.looked()
            payload = dict(hook_event_name='PreToolUse', tool_name='SendMessage', session_id='none', tool_input=dict(to=to, message=message))
            with patch.object(guard.roles_mod, 'seats', return_value=live) as seats, \
                    patch.object(guard.roles_mod, 'role_of', return_value=role), patch.object(door, 'check') as counted, \
                    patch.object(qr.refusal, '__defaults__', (None, self.get, None, False)), patch.object(qr.settle, '__defaults__', (None, self.get, None, True, '')), \
                    patch.object(guard.fwg, 'is_orchestrator', return_value=False), \
                    patch.object(guard, 'across_refusal', return_value=''), contextlib.redirect_stdout(io.StringIO()) as out, \
                    patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))):
                guard.main()
            self.assertEqual(seats.called, role == 'sub-orchestrator', 'only a lead pays for the whole list')
            heard.append(out.getvalue())
            return 'deny' in out.getvalue(), counted.called
        heard = []
        self.assertEqual(call('top-lead [ab12]', 'some news'), (True, False))
        self.assertEqual(call('t1', 'RISK: some news'), (False, True))
        self.assertEqual(self.kept(), ['some news'], 'nobody sees whether this tool delivered, so the text stays')
        with patch.object(qr, 'watch_stands', return_value=True):
            self.assertEqual(call('t1', 'RISK: some news'), (False, True))
        self.assertIn(self.ids()[6:], heard[-1], 'the watch stands still: it names what waits')
        self.assertEqual(call('my-helper', 'go on'), (False, False))
        self.assertEqual(call('t1', 'plain words', role='worker'), (False, False))

    def test_an_open_window_reminds_a_live_lead_once(self):
        self.try_('news one')
        self.try_('news two', sender='t8')
        ended = dict(FLEET, t8=dict(FLEET['t8'], finished_ms=5))
        out = []
        go = lambda at, day=5: qr.remind(lambda to, text: out.append((to, text)) or True, lambda a: ended.get(a, {}), clock(at, day))  # noqa: E731
        self.assertEqual((go('11:00'), out), (0, []))
        self.assertEqual((go('11:50'), [to for to, _ in out]), (1, ['t2']), 'nobody writes to an ended lead')
        self.assertIn(self.ids(), out[0][1])
        self.assertEqual(go('11:55'), 0, 'once per window')
        self.assertEqual(go('16:05'), 0, 'by then the program has sent them')
        self.assertEqual(go('15:50'), 1, 'it hears it again in the next one')
        with patch.object(qr, 'remind', return_value=3) as asked, patch.object(supervisor, 'pass_lock', side_effect=lambda *a: contextlib.nullcontext(True)):
            self.assertEqual((supervisor.kept_pass(dry=True), asked.called), (0, False))
            self.assertEqual(supervisor.kept_pass(), 3)

    def look(self, at, day=5, answer=True, fleet=FLEET, seen=False, others=()):
        out = []
        def send(to, text):
            out.append((to, text))
            if isinstance(answer, Exception):
                raise answer
            return answer
        with patch.object(agent_roles, '_terminals', side_effect=lambda *a: [dict(address=x) for x in others]):
            alerts = qr.flush(send, lambda a: fleet.get(a, {}), seen if callable(seen) else lambda to, mark: seen, clock(at, day))
        return out, alerts

    def test_what_no_summary_took_in_goes_out_by_itself(self):
        self.try_('[from lead] first line\nsecond line')
        self.try_('PROGRESS: half', '10:20')
        self.try_('other lead', sender='t8')
        for at in ('10:30', '11:45', '11:59'):
            self.assertEqual(self.look(at), ([], []), at)
        out, alerts = self.look('12:00')
        self.assertEqual(([to for to, _ in out], alerts), (['t1', 't1'], []), 'one message per lead')
        ids = [k['id'] for k in json.loads(qr.box_path('t2').read_text())['told']]
        for part in ('2 kept reports of t2', str(qr.box_path('t2')), f'\n{ids[0]} 05 Jan 10:00 first line second line\n', f'\n{ids[1]} 05 Jan 10:20 PROGRESS: half'):
            self.assertIn(part, out[0][1])
        self.assertEqual((self.kept(), self.kept(part='told')), ([], ['[from lead] first line\nsecond line', 'PROGRESS: half']), 'the full texts stay in the file')
        self.assertEqual({k['by'] for k in json.loads(qr.box_path('t2').read_text())['told']}, {'program'})
        self.assertEqual(self.look('12:05'), ([], []))
        self.try_('after the look', '12:10')
        self.assertEqual(self.look('15:55'), ([], []), 'a later text waits for the next window')
        self.assertEqual(len(self.look('16:20')[0]), 1)
        self.try_('in the evening', '21:00')
        self.assertEqual(self.look('09:00', 6), ([], []), 'the night is no alert: its window has not come yet')
        self.assertEqual(len(self.look('13:30', 6)[0]), 1, 'a watch that slept past the window sends at its first look')

    def test_a_summary_leaves_nothing_for_the_program(self):
        self.try_('news')
        self.assertEqual(self.send('SUMMARY: news ' + self.ids(), '11:50'), '')
        self.assertEqual(self.look('12:00'), ([], []))

    def test_three_sends_without_a_receipt_then_one_alert(self):
        self.try_('news')
        for at, answer in (('12:00', False), ('12:05', OSError('down')), ('12:10', False)):
            out, alerts = self.look(at, answer=answer)
            self.assertEqual((len(out), alerts, self.kept()), (1, [], ['news']), at)
        self.assertIn('It may be here already', out[0][1])
        said = set()
        for at in ('12:15', '12:20', '15:00', '15:59'):
            out, alerts = self.look(at, answer=False)
            self.assertEqual((out, len(alerts), self.kept()), ([], 1, ['news']), at)
            said.update(alerts)
        self.assertEqual(len(said), 1, 'the same words each time, so it is given once')
        for part in ('kept reports of t2', '05 Jan 10:00', 'not provably reached', str(qr.box_path('t2'))):
            self.assertIn(part, alerts[0])
        self.assertNotIn('news', alerts[0])
        self.try_('more news', '15:46')
        self.assertEqual(len(self.look('16:00', answer=False)[0]), 1)
        for at in ('16:05', '16:10'):
            self.look(at, answer=False)
        self.assertEqual(self.look('16:15', answer=False), ([], alerts), 'two wait now: the same alert, not a second one')
        self.assertEqual((len(self.look('20:00')[0]), self.kept()), (1, []), 'the next window tries again')

    def test_an_orchestrator_nobody_reaches_is_an_alert_after_five_hours(self):
        self.try_('news')
        self.assertEqual(self.look('12:00', fleet={}), ([], []))
        self.assertEqual(self.look('15:00', fleet={})[1], [], 'five hours are not over')
        self.assertEqual([len(x) for x in self.look('15:05', fleet={})], [0, 1])
        self.assertEqual((len(self.look('15:15')[0]), self.kept()), (1, []), 'a look that finds nobody is no try')

    def test_a_text_that_arrived_without_a_receipt_is_not_sent_again(self):
        self.try_('news')
        mark = self.look('12:00', answer=False)[0][0][1].split('(')[1].split(')')[0]
        self.try_('other news', '12:06')
        out, _ = self.look('16:00', answer=False, seen=lambda to, asked: (to, asked) == ('t1', mark))
        self.assertEqual((len(out), self.kept(part='told'), self.kept()), (1, ['news'], ['other news']), 'the one that came is out, the later one is sent')
        self.assertNotIn(' 10:00 news', out[0][1])

    def test_a_look_for_the_message_that_fails_saw_nothing(self):
        self.try_('news')
        self.look('12:00', answer=False)
        def late(to, mark):
            raise subprocess.TimeoutExpired('pgrep', 3)
        out, alerts = self.look('12:05', seen=late)
        self.assertEqual((len(out), alerts, self.kept()), (1, [], []), 'it goes once more and is no alert')

    def test_the_chat_file_says_what_arrived_and_the_screen_only_without_one(self):
        chat = self.root / 'chat.jsonl'
        chat.write_text('{"type":"queue-operation","content":"[from quiet-reports] (quiet 1a2b3c4d)"}\n')
        with patch.object(wl, 'hc_json', return_value={'text': 'quiet 99999999'}):
            for path, mark, want in ((chat, 'quiet 1a2b3c4d', True), (chat, 'quiet 99999999', False), (None, 'quiet 99999999', True), (None, 'quiet 1a2b3c4d', False)):
                with patch.object(qr, 'chat_of', return_value=path):
                    self.assertIs(qr.arrived('t1', mark), want, (path, mark))
        import session_rotate
        home = self.root / '.claude-own'
        (home / 'sessions').mkdir(parents=True)
        (home / 'sessions/7.json').write_text('{"sessionId": "abc"}')
        with patch.object(wl, 'hc_json', return_value={'foreground': {'pid': 6}}), patch.object(session_rotate, 'login_homes', return_value=[str(home)]), \
                patch.object(session_rotate, 'transcript', side_effect=lambda s: chat if s == 'abc' else None), \
                patch.object(wl.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '7\n', '')):
            self.assertEqual(qr.chat_of('t1'), chat, 'the session file belongs to the child of the launcher')

    def test_an_ended_lead_and_a_new_orchestrator_lose_nothing(self):
        self.try_('news')
        fleet = {'t11': FLEET['t11'], 't12': dict(FLEET['t1'], address='t12'), 't1': dict(FLEET['t1'], finished_ms=5)}
        out, _ = self.look('12:00', fleet=fleet, others=('t11', 't1', 't12'))
        self.assertEqual([to for to, _ in out], ['t12'], 'the live one of the same profile')
        self.assertEqual(self.kept(), [])

    def test_an_unreadable_file_is_set_aside_and_named_and_costs_no_other_lead(self):
        self.try_('news', sender='t8')
        qr.box_path('t2').write_text('{"kept": [')
        out, alerts = self.look('12:00')
        self.assertEqual((len(out), len(alerts)), (1, 1))
        aside, = qr.box_path('t2').parent.glob('*.unreadable-*')
        self.assertIn(str(aside), alerts[0])
        self.assertEqual(aside.read_text(), '{"kept": [')
        self.assertEqual(self.look('12:05'), ([], alerts), 'named until it is dealt with, in the same words')

    def test_one_leads_broken_file_costs_no_other_lead_its_turn(self):
        self.try_('news')
        self.try_('other news', sender='t8')
        os.chmod(qr.box_path('t2'), 0)
        self.addCleanup(os.chmod, qr.box_path('t2'), 0o600)
        out, alerts = self.look('12:00')
        self.assertEqual((len(out), self.kept('t8')), (1, []))
        self.assertEqual(len(alerts), 1)
        self.assertIn(f"{qr.box_path('t2')} cannot be handled (PermissionError)", alerts[0])
        os.chmod(qr.box_path('t2'), 0o600)
        self.try_('more news', '12:01', sender='t8')
        real = qr.atomic_file.write_text

        def full(path, *args, **kwargs):
            if Path(path).stem == 't2':  # the random folder name may hold these letters too
                raise OSError(28, 'no space')
            return real(path, *args, **kwargs)
        with patch.object(qr.atomic_file, 'write_text', side_effect=full):
            out, alerts = self.look('16:00')
        self.assertEqual((len(out), len(alerts), self.kept(), self.kept('t8')), (1, 1, ['news'], []), 'a try that cannot be written down is not made')

    def test_a_long_text_is_shown_up_to_300_characters(self):
        self.try_('Results of the day:\n1. the job paid 3 people twice\n' + 'x' * 400)
        (_, text), = self.look('12:00')[0]
        self.assertIn('Results of the day: 1. the job paid 3 people twice xxx', text)
        self.assertEqual(len(text.splitlines()[1].split(' ', 4)[4]), qr.SHOWN + 1)

    def test_without_a_timezone_the_machines_own_clock_sends(self):
        self.try_('news')
        (self.root / 'identity.json').write_text('{}')
        self.assertEqual(len(self.look('10:01', 7)[0]), 1)

    def test_off_lets_every_kept_text_go(self):
        self.try_('news')
        self.assertEqual(self.look('10:05'), ([], []))
        with contextlib.redirect_stdout(io.StringIO()):
            qr.main(['off'])
        self.assertEqual(len(self.look('10:10')[0]), 1)

    def test_only_a_native_receipt_counts_as_sent(self):
        for value, want in (({'turn': 4}, True), ({}, False), ({'error': {'kind': 'x'}}, False)):
            with patch.object(wl, 'hc_json', return_value=value) as asked:
                self.assertEqual(qr.native_send('t1', 'x'), want, value)
        self.assertEqual((asked.call_args.args, asked.call_args.kwargs), ((['send', 't1', 'x'],), dict(timeout=qr.SEND_S)))

    def test_a_killed_write_loses_no_text(self):
        self.try_('news')
        with patch.object(qr.atomic_file.os, 'replace', side_effect=OSError('killed')):
            self.assertEqual(self.try_('more news'), '', 'what cannot be kept is sent')
        self.assertEqual(self.kept(), ['news'])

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
