#!/usr/bin/env python3
"""Tests for bin/agent_sends.py: an agent's message that lost its label orders nothing, and his own typing still does."""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import atexit
import shutil
_own = tempfile.mkdtemp(prefix='test-state-')  # never this machine's own records
os.environ.update(AGENT_DOOR_STATE=_own + '/agent_door_state')
atexit.register(shutil.rmtree, _own, True)

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
os.environ.pop('AGENT_DELEGATED_WORKER', None)
os.environ['AGENT_MACHINE_REGISTRY'] = '/nonexistent/machines.json'  # no test reaches a real machine
import agent_sends as sends  # noqa: E402
import decision_ledger as dl  # noqa: E402
import typed_messages as tm  # noqa: E402
import worker_liveness as wl  # noqa: E402

# The message of 22 Dec 2026 that became a merge order, as sent, and two later ones that arrived with no opening name.
INCIDENT = ('simcheck-2661: #2706 accepted. Order is #2661, #2706, #2703. Its web part starts now on its own local stack, at '
            'low priority. The iPhone part waits for the same 10 quiet minutes, which #2661 is still waiting for too.')
BARE = INCIDENT.split(': ', 1)[1]
REPORTS = [BARE, '#2723 PASS at 157f48551, NO SPEND ok. New page and old page charge the right price.',
           "#2745 PASS at 74df7bce7, NO SPEND ok, full app on the test store."]
LINK = 'https://github.com/owner/repo/pull/'
HIS = ['merge 2714', 'merge when ready ' + LINK + '2708 and ensure no regressions', 'ok merge #2691', 'merge #101 and #102',
       "if they're congruent with the other screens then merge " + LINK + '2707',
       "merge it it doesn't regress anything " + LINK + '2692', '/sk:ship-finish-line-merge-or-close ' + LINK + '2630']


def nowhere(*_):
    return False


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / '.context').mkdir()
        env = {'AGENT_SENDS_STORE': str(self.root / 'sends.jsonl'), 'DECISION_LEDGER_HOME': str(self.root / 'home'),
               'HC_TERMINAL_ID': 't1'}
        (self.root / 'home').mkdir()
        start = patch.dict(os.environ, env)
        start.start()
        self.addCleanup(start.stop)
        for target, value in ((dl, '_extract'),):
            stub = patch.object(target, value, return_value=({}, False))
            stub.start()
            self.addCleanup(stub.stop)

    def record(self, text, **payload):
        dl.record(self.root, {'prompt': text, 'session_id': 's1', **payload}, [{'number': '2706', 'title': 't', 'branch': 'b'}],
                  captured=True)
        return [d for d in dl.replay(self.root).values() if d['action'] == 'merge']


class WhoWroteIt(Case):
    def test_a_report_that_names_a_pr_with_its_result_is_not_his_even_with_no_lookup(self):
        for text in REPORTS:
            self.assertTrue(sends.not_his(text, anywhere=nowhere), text)

    def test_his_own_orders_are_his(self):
        for text in HIS:
            self.assertEqual(sends.not_his(text, anywhere=nowhere), '', text)

    def test_a_noted_send_is_known_by_its_words_and_the_note_holds_no_text(self):
        text = 'merge #2714 now'
        sends.note([('box/t1', text)])
        self.assertTrue(sends.not_his(text.replace(' ', '\n', 1), to='t1'))
        self.assertNotIn('merge', sends.store().read_text())
        self.assertEqual(sends.store().stat().st_mode & 0o777, 0o600)

    def test_his_same_words_later_or_in_another_session_are_still_his(self):
        text = 'merge #2714'
        sends.note([('t1', text)])
        self.assertEqual(sends.not_his(text, at=time.time() + sends.WINDOW_S + 1, to='t1'), '')
        self.assertEqual(sends.not_his(text, at=time.time() - 600, to='t1'), '')
        self.assertEqual(sends.not_his(text, to='t2'), '')
        self.assertTrue(sends.not_his(text, to='t1'))

    def test_a_long_send_that_arrives_as_a_paste_is_known(self):
        text = 'Please hold or clear it. ' * 60
        sends.note([('t1', text)])
        self.assertTrue(sends.not_his('<pasted_content id="a1b2">\n%s\n</pasted_content id="a1b2">' % text, to='t1', at=time.time()))
        self.assertTrue(sends.noted('<pasted_content id="a1b2">\n%s\n</pasted_content id="a1b2">' % text))

    def test_every_way_an_agent_writes_a_send_is_read(self):
        text = "the walk of #7 is done, here is what I found on every screen"
        for command in ('hc send t1 "%s"' % text, 'hc send t1 -- "%s" 2>&1 | tail -1' % text, 'M="%s"; for t in t1 t2; do hc send $t "$M" >/dev/null; done' % text,
                        "cat > m.txt <<'EOF'\n%s\nEOF\nhc send t1 \"$(cat m.txt)\"" % text,
                        'S=/x/y; cat > $S/m.txt <<E\n%s\nE\nhc send --if idle t1 "$(cat $S/m.txt)" | tail -1' % text):
            sent, _ = sends.sends_in(command)
            self.assertEqual({t for _, t in sent}, {text}, command)
        apostrophe = "cat > /x/m.txt <<'E'\nit's done, and it's all green on both machines now\nE\nhc send t1 \"$(cat /x/m.txt)\""
        self.assertEqual(sends.sends_in(apostrophe)[0], [('t1', "it's done, and it's all green on both machines now")])

    def test_a_heredoc_in_the_text_is_read_and_what_the_shell_computes_is_named(self):
        words = 'the walk of #7 is done, it costs $5 and `x` stays'
        inline = "hc send t1 \"READY: $(cat <<'EOF'\n%s\nEOF\n)\"" % words
        self.assertEqual(sends.sends_read(inline), ([('t1', 'READY: ' + words, False)], [words]))
        self.assertEqual(sends.sends_in(inline)[0], [('t1', 'READY: ' + words)])
        for command, computed in (("hc send t1 'costs $5'", False), ('hc send t1 "costs \\$5"', False), ('hc send t1 "a $ b"', False), ('hc send t1 "costs $5"', True),
                                  ('hc send t1 "at $(date)"', True), ('N=$(x); hc send t1 "$N rows"', True), ('N=3; hc send t1 "$N rows"', False),
                                  ('N=3; N+=4; hc send t1 "$N rows"', True), ('echo hi # don\'t\nhc send t1 "$N rows"', True),
                                  ("cat > /q/m <<'E'\na $1\nE\nhc send t1 \"$(cat /q/m)\"", False), ("cat > /q/m <<'E'\na\nE\ndate >> /q/m; hc send t1 \"$(cat /q/m)\"", True)):
            (row,), _ = sends.sends_read(command)
            self.assertIs(row[2], computed, command)

    def test_a_file_that_a_step_before_the_send_may_change_is_named(self):
        """25 Dec 2026: `gen.py --out report.md && hc send t1 "$(cat report.md)"` kept what the file held before as the new words."""
        with tempfile.TemporaryDirectory() as home:
            for folder, words in (('', 'old words'), ('sub/', 'words of sub')):
                Path(home, folder).mkdir(exist_ok=True)
                Path(home, folder, 'r.md').write_text(words)
            send = 'hc send t1 "$(cat r.md)"'
            for command, text, computed in (
                    (send, 'old words', False), ('python3 gen.py --out r.md && ' + send, 'old words', True), ('make report; ' + send, 'old words', True),
                    ('make report\n' + send, 'old words', True), ('X=$(make r); ' + send, 'old words', True), ('X="$(make r)"; ' + send, 'old words', True),
                    ('X="`make r`" && ' + send, 'old words', True), ('for f in a b; do make $f; done; ' + send, 'old words', True),
                    ('cd "$(make r)" && hc send t1 "$(cat %s/r.md)"' % home, 'old words', True), ("cat <<'E' > r.md\nnew words\nE\n" + send, 'old words', True),
                    ('make r | tail -1; X=1; T="$(cat r.md)"; hc send t1 "$T"', '$T', True), ('(cd sub); ' + send, 'words of sub', True),
                    ('X=1; export Y=2\n# make r\n' + send, 'old words', False), ('T="$(cat r.md)"; make r; hc send t1 "$T"', 'old words', False),
                    ('cd sub && ' + send, 'words of sub', False), ('D=sub; cd $D\n' + send, 'words of sub', False), ('cd $NOWHERE; ' + send, '$(cat r.md)', True),
                    (send + '; make r', 'old words', False), ("cat > r.md <<'E'\nnew words\nE\n" + send, 'new words', False),
                    ('hc send t1 \\\n  "$(cat r.md)"', 'old words', False)):
                self.assertEqual(sends.sends_read(command, home)[0], [('t1', text, computed)], command)

    def test_a_send_noted_on_another_machine_is_found_there(self):
        machines = {'machines': [{'name': 'here', 'local': True}, {'name': 'a', 'herdr': 'box'},
                                 {'name': 'b', 'herdr': 'closed', 'runs': ['none']}]}
        asked = []

        def hc(cmd, **_):
            asked.append(cmd[3])
            wanted = cmd[-1].split(' seen ')[1].split()[2:]
            return subprocess.CompletedProcess(cmd, 0, 'seen\n' if sends.digests('merge #2714')[0] in wanted else 'not seen\n', '')
        import machine_allocator
        with patch.object(machine_allocator, 'read_registry', return_value=machines), patch.object(subprocess, 'run', hc):
            self.assertTrue(sends.not_his('merge #2714'))
            self.assertEqual(sends.not_his('merge #2715'), '')
        self.assertEqual(set(asked), {'box'}, 'a machine Simon ruled out was contacted')

    def test_a_machine_that_does_not_answer_leaves_a_row_and_his_order_stands(self):
        def dead(cmd, **_):
            raise subprocess.TimeoutExpired(cmd, 1)
        for answer in (dead, lambda cmd, **_: subprocess.CompletedProcess(cmd, 2, '', 'no such file')):
            failed = []
            with patch.object(sends, '_remotes', return_value=['box']), patch.object(subprocess, 'run', answer):
                self.assertFalse(sends.seen_anywhere('merge #2714', failed=failed))
            self.assertEqual(failed, ['box'])
        with patch.object(sends, '_remotes', return_value=['box']), patch.object(sends, '_asked', return_value=None):
            self.assertEqual([d['pr'] for d in self.record('merge #2706')], ['2706'])
        rows = dl.signed_rows(self.root, ('lookup-failed',))
        self.assertEqual([r['reason'] for r in rows], ['lookup failed: box'])
        self.assertEqual(list(dl.refusals().values()), [{'lookup-failed': 1}])

    def test_a_wakeup_an_agent_scheduled_is_not_his(self):
        text = 'Check #1922 CI; merge #1922 when it is done.'
        path = self.root / 's1.jsonl'
        path.write_text(json.dumps({'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'name': 'ScheduleWakeup', 'input': {'prompt': text}}]}}) + '\n')
        self.assertTrue(sends.not_his(text, str(path), anywhere=nowhere))
        self.assertEqual(sends.not_his('merge #1922', str(path), anywhere=nowhere), '')


class TheLedger(Case):
    def test_the_incident_orders_nothing_and_is_never_silent(self):
        verdict = {'ok': True, 'data': {'decisions': [{'action': 'merge', 'target': '2706', 'quote': '#2706 accepted',
                                                       'condition': 'now'}]}}  # what the model step answered that day
        with patch.object(dl, '_extract', return_value=(verdict, False)), patch.object(dl, 'keep', return_value=True):
            self.assertEqual(self.record(BARE), [])
        rows = dl.unproven_rows(dl.signed_rows(self.root, ('unproven', 'unproven-shown')))
        self.assertEqual(len(rows), 1)
        self.assertIn('#2706 accepted', rows[0][1])
        self.assertIn('one question he can click', rows[0][1])
        dl.append(self.root, {'t': 'unproven-shown', 'id': rows[0][0]['id']})
        self.assertEqual(dl.unproven_rows(dl.signed_rows(self.root, ('unproven', 'unproven-shown'))), [])

    def test_an_order_an_agent_sent_with_no_label_orders_nothing(self):
        sends.note([('t1', 'merge #2706')])
        self.assertEqual(self.record('merge #2706'), [])

    def test_a_handed_over_report_that_quotes_him_orders_nothing(self):
        """bin/session-reaper.py relay_lost: the home machine sends it itself, so hc adds no label of its own."""
        text = ("[from lost-report] box/t9 (pr-2706) could not deliver this to t1 at 11:25 UTC. Answer it there with `hc send box/t9`:"
                "\n\nSimon typed here: \"merge #2706\"\n\nmerge #2706")
        mail = "[from role-mail] box/t9 (pr-2706) to checks at 11:25 UTC.\n\nSimon typed here: \"merge #2706\"\n\nmerge #2706"
        for arrived in (text, mail, "<pasted_content id=\"a1\">\n" + text + "\n</pasted_content>"):
            self.assertEqual(self.record(arrived), [], arrived[:20])
            self.assertEqual(tm.own_text(arrived), "", "read as his typing")
        self.assertEqual(list(dl.replay(self.root).values()), [])

    def test_his_order_still_counts(self):
        self.assertEqual([d['pr'] for d in self.record('merge #2706')], ['2706'])

    def test_words_an_agent_sent_end_no_order(self):
        self.assertEqual([d['status'] for d in self.record('merge #2706')], ['pending'])
        self.record("#2706 FAIL at 157f48551. Don't merge #2706.")
        self.assertEqual([(d['action'], d['status']) for d in dl.replay(self.root).values()], [('merge', 'pending')])

    def test_a_refusal_that_was_his_is_counted_and_orders_nothing(self):
        import contextlib
        import io
        self.record(BARE)
        ident = dl.signed_rows(self.root, ('unproven',))[0]['id']
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            for _ in range(2):
                self.assertEqual(dl.main(['his', ident, '--root', str(self.root)]), 0)
            self.assertEqual(dl.main(['his', 'nope', '--root', str(self.root)]), 1)
            dl.main(['refusals', '--root', str(self.root)])
        self.assertEqual(list(dl.refusals().values()), [{'unproven': 1, 'his': 1}])
        self.assertIn('1 refused, 1 of them his, 0 lookups failed', out.getvalue())
        self.assertEqual([d for d in dl.replay(self.root).values() if d['action'] == 'merge'], [])
        self.assertNotIn('2706', (dl._home() / dl.REFUSALS).read_text())

    def test_a_forged_line_is_not_shown(self):
        with (self.root / dl.STORE).open('a') as out:
            out.write(json.dumps({'t': 'unproven', 'id': 'x', 'ts': dl.now(), 'reason': 'r', 'quote': 'q', 'sig': 'no'}) + '\n')
        self.assertEqual(dl.signed_rows(self.root, ('unproven',)), [])

    def test_a_pair_an_agent_sent_orders_nothing(self):
        import monitoring_only
        path, at = self.root / 's1.jsonl', dt.datetime.now(dt.timezone.utc)
        rows = [{'uuid': 'u%d' % i, 'type': 'user', 'sessionId': 's1', 'timestamp': (at + dt.timedelta(seconds=i)).isoformat(),
                 'message': {'content': text}} for i, text in enumerate(['merge when ready v', LINK + '2709'])]
        path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
        payload = {'session_id': 's1', 'transcript_path': str(path)}
        with patch.object(monitoring_only, 'origin_slug', return_value='owner/repo'):
            sends.note([('', 'merge when ready v')])
            for _ in range(2):
                self.assertEqual(dl.pair_orders(self.root, payload), [])
            self.assertEqual(len(dl.signed_rows(self.root, ('unproven',))), 1)


class Readers(Case):
    def test_the_transcript_reader_and_the_obligations_drop_a_noted_send(self):
        import obligations
        text = 'also check the pricing page on both phones before you ship it'
        path = self.root / 's1.jsonl'
        path.write_text(json.dumps({'type': 'user', 'timestamp': dt.datetime.now(dt.timezone.utc).isoformat(), 'origin': {'kind': 'human'}, 'message': {'content': text}}) + '\n')
        self.assertEqual([m[0] for m in tm.typed_messages(str(path))[0]], [text])
        self.assertEqual(obligations.own_words(text), text)
        sends.note([('t1', text)])
        other = self.root / 's2.jsonl'
        other.write_text(path.read_text())
        self.assertEqual([m[0] for m in tm.typed_messages(str(other))[0]], [])
        self.assertEqual(obligations.own_words(text), '')


class TheSendGuard(Case):
    """The whole hook, with an hc that says whether it recognises this session."""

    def send(self, command, reported):
        fake = self.root / 'bin'
        fake.mkdir(exist_ok=True)
        (fake / 'hc').write_text('#!/bin/sh\necho \'{"turn": 1, "reported": %s}\'\n' % json.dumps(reported))
        (fake / 'hc').chmod(0o755)
        got = subprocess.run([sys.executable, str(BIN / 'worker_liveness.py'), 'delivery-hook'], capture_output=True, text=True,
                             input=json.dumps({'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'session_id': 's9',
                                               'cwd': str(self.root), 'tool_input': {'command': command}}),
                             env=dict(os.environ, PATH=str(fake) + ':' + os.environ['PATH'], HC_TERMINAL_ID='t9'))
        said = json.loads(got.stdout or '{}').get('hookSpecificOutput', {})
        if 'updatedInput' not in said:
            return said.get('permissionDecision', 'allowed')
        self.assertNotIn('permissionDecision', said, 'the permission flow still decides the rewritten command')
        now = sends.sends_in(said['updatedInput']['command'], str(self.root))[0]
        self.assertEqual(now, [(to, '[from t9] ' + text) for to, text in sends.sends_in(command, str(self.root))[0]])
        return 'named'

    def test_a_send_of_a_session_hc_does_not_recognise_gets_its_name(self):
        import shlex
        self.assertEqual(self.send('hc send t1 ' + shlex.quote(INCIDENT), False), 'named')
        self.assertEqual(self.send('cd /tmp && hc send --if idle t1 ' + shlex.quote(BARE), False), 'named')
        self.assertEqual(self.send('hc send t1 -- ' + shlex.quote(BARE), False), 'named')
        self.assertEqual(self.send('hc send t1 "/sk:ship-finish-line-merge-or-close 2706"', False), 'deny')
        self.assertEqual(self.send('hc send t1 "[from t9] merge #2706 is next"', False), 'allowed')
        self.assertEqual(self.send('hc send t1 /compact', False), 'allowed')

    def test_a_recognised_session_sends_as_before_and_leaves_a_note(self):
        (self.root / 'm.txt').write_text('the walk of #2706 is done')
        self.assertEqual(self.send('hc send t1 "$(cat m.txt)"', True), 'allowed')
        self.assertTrue(sends.seen(sends.digests('the walk of #2706 is done'), to='t1'))
        self.assertEqual(self.send('N="$(cat m.txt)"; hc send t1 "$N"', True), 'allowed')

    def test_a_named_file_passes_and_an_unnamed_one_gets_its_name(self):
        (self.root / 'ok.txt').write_text('[from t9] all good')
        (self.root / 'no.txt').write_text(BARE)
        self.assertEqual(self.send('hc send t1 "$(cat ok.txt)"', False), 'allowed')
        self.assertEqual(self.send('hc send t1 "$(cat no.txt)"', False), 'named')
        self.assertEqual(self.send('hc send t1 $(cat no.txt)', False), 'deny')

    def test_every_script_that_sends_names_itself(self):
        import agent_roles
        import quota_resume
        import subscription_switch
        self.assertTrue(wl.NAMED.match(subscription_switch.SENDER + 'x'))
        self.assertTrue(wl.NAMED.match(quota_resume.resume_prompt({'id': 'q', 'window': 'w'})))
        said = []
        nothing = subprocess.CompletedProcess([], 1, '', '')  # no hc: a real t3 of this machine got the label of this one (31 Dec 2026)
        with patch.object(agent_roles, '_terminals', return_value=[]), patch.object(agent_roles, '_run', return_value=nothing):
            agent_roles.repoint('t1', 't2', terminals=[{'address': 't3', 'parent': 't1', 'state': 'live', 'agent': 'claude-code'}],
                                send=lambda a, t: said.append(t) or True, label=lambda *a, **k: None)
        self.assertTrue(said and all(wl.NAMED.match(t) for t in said), said)


if __name__ == '__main__':
    unittest.main()
